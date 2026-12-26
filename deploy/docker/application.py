"""Supervise web readiness and durable scheduler workloads independently."""

from contextlib import contextmanager
import logging
import os
from pathlib import Path
import signal
import subprocess
import threading
import time

from viberr_app.scheduler_progress import (
    STALE_SECONDS,
    read_report,
    report_path,
    write_report,
)


STARTUP_LOCK = 839150276410
logger = logging.getLogger(__name__)


def signal_group(process, signum):
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass


def group_running(process):
    for directory in Path("/proc").iterdir():
        if not directory.name.isdigit():
            continue
        try:
            fields = (directory / "stat").read_text().rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if int(fields[2]) == process.pid and fields[0] != "Z":
            return True
    return False


def wait_groups(processes, timeout):
    deadline = time.monotonic() + timeout
    while True:
        for process in processes:
            process.poll()
        if not any(group_running(process) for process in processes):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def stop_processes(processes, timeout=20):
    for process in processes:
        signal_group(process, signal.SIGTERM)
    if not wait_groups(processes, timeout):
        for process in processes:
            signal_group(process, signal.SIGKILL)
        if not wait_groups(processes, 5):
            raise RuntimeError("Application child termination is unconfirmed.")
    for process in processes:
        process.wait(timeout=0.1)


def startup_command(command, stop, timeout=600):
    if stop.is_set():
        return False
    process = subprocess.Popen(command, start_new_session=True)
    deadline = time.monotonic() + timeout
    try:
        while process.poll() is None:
            if stop.wait(0.1):
                return False
            if time.monotonic() >= deadline:
                raise RuntimeError("Application startup command timed out.")
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command)
        return not stop.is_set()
    finally:
        stop_processes([process])


@contextmanager
def database_startup_lock(connection, stop, timeout=120):
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while not stop.is_set():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [STARTUP_LOCK])
                acquired = cursor.fetchone()[0]
            if acquired:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("Application initialization lock timed out.")
            stop.wait(0.1)
        yield acquired
    finally:
        try:
            if acquired:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s)", [STARTUP_LOCK])
        finally:
            connection.close()


def watch_scheduler(process, workload, stop, deadline):
    last_progress = time.monotonic()
    stamp = read_report(workload)["progress_at"]
    while not stop.wait(0.2):
        if process.poll() is not None:
            return "retrying"
        current = read_report(workload)["progress_at"]
        now = time.monotonic()
        if current != stamp:
            stamp = current
            last_progress = now
        if now - last_progress >= deadline:
            return "stale"
    return None


def supervise_scheduler(workload, command, deadline, stop, shutdown_timeout):
    delay = 1
    while not stop.is_set():
        process = None
        started = time.monotonic()
        completed = read_report(workload)["completed_at"]
        status = "retrying"
        try:
            write_report(workload, "starting")
            if stop.is_set():
                return
            process = subprocess.Popen(command, start_new_session=True)
            status = watch_scheduler(process, workload, stop, deadline)
        except OSError:
            logger.warning("Could not start or monitor scheduler %s.", workload)
        finally:
            if process is not None:
                try:
                    timeout = (
                        min(shutdown_timeout, 2)
                        if status == "stale"
                        else shutdown_timeout
                    )
                    stop_processes([process], timeout)
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    # An unconfirmed process group must never be replaced.
                    logger.error("Scheduler %s termination is unconfirmed.", workload)
                    status = "stale"
                    try:
                        write_report(workload, status)
                    except OSError:
                        pass
                    return
        if stop.is_set() or status is None:
            return
        if (
            time.monotonic() - started >= 60
            and read_report(workload)["completed_at"] != completed
        ):
            delay = 1
        try:
            write_report(workload, status)
        except OSError:
            logger.warning("Could not record scheduler %s progress.", workload)
        logger.warning(
            "Scheduler %s is %s; restarting in %s seconds.", workload, status, delay
        )
        stop.wait(delay)
        delay = min(delay * 2, 30)


def supervise(web_command, stop, *, workloads=(), shutdown_timeout=20):
    if stop.is_set():
        return 0
    web = subprocess.Popen(web_command, start_new_session=True)
    threads = []
    try:
        for workload, command, deadline in workloads:
            thread = threading.Thread(
                target=supervise_scheduler,
                args=(workload, command, deadline, stop, shutdown_timeout),
            )
            thread.start()
            threads.append(thread)
        while not stop.wait(0.1):
            if web.poll() is not None:
                return 1
    finally:
        stop.set()
        try:
            stop_processes([web], shutdown_timeout)
        finally:
            for thread in threads:
                thread.join()
    return 0


def main():
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    for workload in STALE_SECONDS:
        report_path(workload).unlink(missing_ok=True)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "viberr_app.settings")
    import django
    from django.db import OperationalError, connection

    django.setup()
    deadline = time.monotonic() + 120
    while not stop.is_set():
        try:
            connection.ensure_connection()
            break
        except OperationalError:
            connection.close()
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Application database did not become ready."
                ) from None
            stop.wait(1)
    if stop.is_set():
        connection.close()
        return 0
    with database_startup_lock(connection, stop) as acquired:
        if not acquired:
            return 0
        if not startup_command(["python", "manage.py", "migrate", "--noinput"], stop):
            return 0
        command = [
            "python",
            "manage.py",
            "docker_bootstrap_runner",
            os.environ.get("VIBERR_RUNNER_NAME", "docker-runner"),
        ]
        if not startup_command(command, stop):
            return 0
    web_command = [
        "gunicorn",
        "viberr_app.wsgi:application",
        "--bind",
        "0.0.0.0:8000",
        "--workers",
        "2",
        "--timeout",
        "90",
        "--access-logfile",
        "-",
        "--error-logfile",
        "-",
    ]
    workloads = [
        (workload, ["python", "manage.py", "run_scheduler", workload], deadline)
        for workload, deadline in STALE_SECONDS.items()
    ]
    return supervise(web_command, stop, workloads=workloads)


if __name__ == "__main__":
    raise SystemExit(main())

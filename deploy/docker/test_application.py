from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest.mock import Mock, call, patch

from django.db import connection
from django.test import TransactionTestCase

from viberr_app.scheduler_progress import (
    read_scheduler_progress,
    report_path,
    write_report,
)

from .application import (
    STARTUP_LOCK,
    database_startup_lock,
    group_running,
    startup_command,
    stop_processes,
    supervise,
    supervise_scheduler,
)


class ApplicationProcessTests(unittest.TestCase):
    def command(self, source):
        return [sys.executable, "-c", source]

    def test_successful_startup_command_returns_true(self):
        self.assertTrue(startup_command(self.command("pass"), threading.Event()))

    def test_failed_startup_command_preserves_failure(self):
        with self.assertRaises(subprocess.CalledProcessError) as error:
            startup_command(self.command("raise SystemExit(7)"), threading.Event())
        self.assertEqual(error.exception.returncode, 7)

    def test_canceled_startup_does_not_launch_a_command(self):
        stop = threading.Event()
        stop.set()
        with patch("deploy.docker.application.subprocess.Popen") as launch:
            self.assertFalse(startup_command(self.command("pass"), stop))
        launch.assert_not_called()

    def test_timed_out_startup_command_is_terminated(self):
        command = self.command("import time; time.sleep(60)")
        launched = []
        original = subprocess.Popen

        def launch(*args, **kwargs):
            process = original(*args, **kwargs)
            launched.append(process)
            return process

        with patch("deploy.docker.application.subprocess.Popen", side_effect=launch):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                startup_command(command, threading.Event(), timeout=0)
        self.assertFalse(group_running(launched[0]))

    def test_unexpected_successful_web_exit_fails_supervisor(self):
        self.assertEqual(supervise(self.command("pass"), threading.Event()), 1)

    def test_stop_before_supervision_does_not_start_children(self):
        stop = threading.Event()
        stop.set()
        with patch("deploy.docker.application.subprocess.Popen") as launch:
            self.assertEqual(supervise(self.command("pass"), stop), 0)
        launch.assert_not_called()

    def test_hung_child_is_killed_within_shutdown_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "ready"
            source = "import signal,time; from pathlib import Path; "
            source += "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
            source += f"Path({str(marker)!r}).write_text('ready'); time.sleep(60)"
            process = subprocess.Popen(self.command(source), start_new_session=True)
            self.addCleanup(stop_processes, [process], 0.1)
            deadline = time.monotonic() + 3
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            started = time.monotonic()
            stop_processes([process], timeout=0.1)
            self.assertEqual(process.returncode, -signal.SIGKILL)
            self.assertLess(time.monotonic() - started, 3)

    def test_stop_during_supervision_terminates_running_children(self):
        stop = threading.Event()
        timer = threading.Timer(0.2, stop.set)
        self.addCleanup(timer.cancel)
        timer.start()
        started = time.monotonic()
        command = self.command("import time; time.sleep(60)")
        self.assertEqual(supervise(command, stop, shutdown_timeout=0.1), 0)
        self.assertLess(time.monotonic() - started, 3)

    def check_scheduler_recovery(self, workload, first_attempt):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            web = self.command(
                "from http.server import HTTPServer, SimpleHTTPRequestHandler\n"
                "from pathlib import Path\n"
                "server = HTTPServer(('127.0.0.1', 0), SimpleHTTPRequestHandler)\n"
                f"Path({str(root / 'port')!r}).write_text(str(server.server_port))\n"
                "server.serve_forever()"
            )
            setup = (
                "import fcntl, os, signal, time\n"
                "from pathlib import Path\n"
                "from viberr_app import scheduler_progress as progress\n"
                f"progress.REPORT_DIRECTORY = root = Path({directory!r})\n"
            )
            failing = self.command(
                setup
                + "lock = (root / 'lock').open('w')\n"
                + "fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                + "if not (root / 'attempt').exists():\n"
                + "    (root / 'attempt').write_text(str(os.getpid()))\n"
                + f"    {first_attempt}\n"
                + f"progress.write_report({workload!r}, 'idle', progress=True, completed=True)\n"
                + "time.sleep(60)"
            )
            healthy = next(
                name for name in ("imports", "publications") if name != workload
            )
            other = self.command(
                setup
                + "while True:\n"
                + f"    progress.write_report({healthy!r}, 'idle', progress=True, completed=True)\n"
                + "    time.sleep(0.05)"
            )
            stop = threading.Event()
            result = []
            supervisor = threading.Thread(
                target=lambda: result.append(
                    supervise(
                        web,
                        stop,
                        workloads=[(workload, failing, 0.7), (healthy, other, 0.7)],
                        shutdown_timeout=0.1,
                    )
                ),
            )
            with patch("viberr_app.scheduler_progress.REPORT_DIRECTORY", root):
                supervisor.start()
                try:
                    deadline = time.monotonic() + 7
                    during_failure = False
                    while time.monotonic() < deadline:
                        reports = read_scheduler_progress()
                        if (
                            not during_failure
                            and reports[workload]["status"] in {"retrying", "stale"}
                            and reports[healthy]["status"] == "idle"
                            and (root / "port").exists()
                        ):
                            port = (root / "port").read_text()
                            with urllib.request.urlopen(
                                f"http://127.0.0.1:{port}/", timeout=2
                            ) as response:
                                self.assertEqual(response.status, 200)
                            during_failure = True
                        if during_failure and reports[workload]["status"] == "idle":
                            break
                        time.sleep(0.05)
                    self.assertTrue(during_failure)
                    self.assertEqual(reports[workload]["status"], "idle")
                    self.assertIsNotNone(reports[workload]["completed_at"])
                finally:
                    stop.set()
                    supervisor.join(5)
            self.assertEqual(result, [0])

    def test_scheduler_exit_preserves_web_and_recovers(self):
        self.check_scheduler_recovery("imports", "raise SystemExit(7)")

    def test_stalled_github_read_does_not_block_imports(self):
        self.check_scheduler_recovery(
            "publications",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        )

    def test_stalled_login_cleanup_does_not_block_imports(self):
        self.check_scheduler_recovery(
            "login_cleanup",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        )

    def test_scheduler_retries_cap_at_thirty_seconds(self):
        stop = Mock()
        stop.is_set.side_effect = [False] * 21 + [True]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("viberr_app.scheduler_progress.REPORT_DIRECTORY", Path(directory)),
            patch(
                "deploy.docker.application.subprocess.Popen",
                side_effect=FileNotFoundError("private"),
            ),
            self.assertLogs("deploy.docker.application", level="WARNING"),
        ):
            supervise_scheduler("imports", self.command("pass"), 180, stop, 20)
        self.assertEqual(
            stop.wait.call_args_list,
            [call(delay) for delay in (1, 2, 4, 8, 16, 30, 30)],
        )

    def test_scheduler_progress_distinguishes_idle_stale_and_missing(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("viberr_app.scheduler_progress.REPORT_DIRECTORY", Path(directory)),
            patch(
                "viberr_app.scheduler_progress.time.time", return_value=1000
            ) as clock,
        ):
            write_report("imports", "idle", progress=True, completed=True)
            report_path("publications").write_text("x" * 513)
            reports = read_scheduler_progress()
            self.assertEqual(reports["imports"]["status"], "idle")
            self.assertEqual(reports["publications"]["status"], "unknown")
            self.assertEqual(reports["login_cleanup"]["status"], "unknown")
            clock.return_value += 181
            stale = read_scheduler_progress()["imports"]
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["completed_at"], 1000)

    def test_exited_leader_does_not_leave_a_surviving_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "ready"
            child = "import signal,time; from pathlib import Path; "
            child += "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
            child += f"Path({str(marker)!r}).write_text('ready'); time.sleep(60)"
            parent = f"import subprocess,sys; subprocess.Popen([sys.executable,'-c',{child!r}])"
            process = subprocess.Popen(self.command(parent), start_new_session=True)
            self.addCleanup(stop_processes, [process], 0.1)
            deadline = time.monotonic() + 3
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            self.assertEqual(process.wait(timeout=3), 0)
            self.assertTrue(group_running(process))
            stop_processes([process], timeout=0.1)
            self.assertFalse(group_running(process))

    def test_disappearing_process_group_is_harmless(self):
        process = subprocess.Popen(self.command("pass"), start_new_session=True)
        process.wait(timeout=3)
        stop_processes([process], timeout=0.1)
        self.assertEqual(process.returncode, 0)


class DatabaseStartupLockTests(TransactionTestCase):
    def contender(self):
        contender = connection.copy(alias="startup-test")
        self.addCleanup(contender.close)
        return contender

    def can_acquire(self, contender):
        with contender.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [STARTUP_LOCK])
            acquired = cursor.fetchone()[0]
            if acquired:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [STARTUP_LOCK])
        return acquired

    def test_duplicate_app_start_cannot_enter_migrations(self):
        first, second = self.contender(), self.contender()
        with database_startup_lock(first, threading.Event()) as acquired:
            self.assertTrue(acquired)
            self.assertFalse(self.can_acquire(second))
        self.assertTrue(self.can_acquire(second))
        self.assertIsNone(first.connection)

    def test_migration_failure_releases_startup_lock(self):
        first, second = self.contender(), self.contender()
        with self.assertRaisesRegex(RuntimeError, "migration failed"):
            with database_startup_lock(first, threading.Event()):
                raise RuntimeError("migration failed")
        self.assertTrue(self.can_acquire(second))
        self.assertIsNone(first.connection)

    def test_waiting_startup_has_a_bounded_deadline(self):
        first, second = self.contender(), self.contender()
        with database_startup_lock(first, threading.Event()):
            with self.assertRaisesRegex(RuntimeError, "lock timed out"):
                with database_startup_lock(second, threading.Event(), timeout=0):
                    self.fail("Contending startup must not enter migration")
        self.assertIsNone(second.connection)

    def test_canceled_startup_does_not_acquire_a_lock(self):
        contender = self.contender()
        stop = threading.Event()
        stop.set()
        with database_startup_lock(contender, stop) as acquired:
            self.assertFalse(acquired)
        self.assertIsNone(contender.connection)

import logging
import signal
import threading
import time

from django.core.management.base import BaseCommand
from django.db import DatabaseError, close_old_connections

from credentials.browser_login import retry_cleanup
from runner_control.publication_observations import observe_delivered_publications
from runner_control.retention import purge_expired_build_outputs, purge_retained_fixes
from viberr_app.scheduler_progress import STALE_SECONDS, write_report
from work_queue.import_jobs import tick


logger = logging.getLogger(__name__)


def run_workload(workload, stop):
    reported = 0.0

    def checkpoint():
        nonlocal reported
        now = time.monotonic()
        if now - reported >= 1:
            write_report(workload, "working", progress=True)
            reported = now

    def import_issues():
        purge_retained_fixes()
        purge_expired_build_outputs()
        tick(progress=checkpoint)

    def observe_publications():
        observe_delivered_publications(limit=1)

    operation = {
        "imports": import_issues,
        "publications": observe_publications,
        "login_cleanup": retry_cleanup,
    }[workload]
    while not stop.is_set():
        try:
            # Entering a new pass is an observation. Its result or an import
            # checkpoint is required to prove progress during that pass.
            write_report(workload, "working")
            close_old_connections()
            operation()
            close_old_connections()
            write_report(workload, "idle", progress=True, completed=True)
        except DatabaseError:
            logger.warning("Scheduler %s could not reach the database.", workload)
            return 1
        except Exception:
            logger.error("Scheduler %s pass failed.", workload)
            return 1
        stop.wait(5)
    return 0


class Command(BaseCommand):
    help = "Run one supervised durable scheduler workload."

    def add_arguments(self, parser):
        parser.add_argument("workload", choices=tuple(STALE_SECONDS))

    def handle(self, *args, **options):
        stop = threading.Event()
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: stop.set())
        if run_workload(options["workload"], stop):
            raise SystemExit(1)

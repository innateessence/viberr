import argparse
import logging
from .environment import getenv
from pathlib import Path
import signal
import threading

from .client import APIError, Client
from .controller import Controller
from .journal import Journal, JournalError
from .maintenance import Maintenance
from .worker_health import WorkerHealth


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Recoverable native queue supervisor with isolated execution and independent validation."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Authenticate and read configuration once, without claims.",
    )
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    try:
        client = Client(
            getenv("VIBERR_URL", "http://viberr:8000"),
            getenv("VIBERR_RUNNER_API_TOKEN", ""),
            max_bytes=8388608,
        )
        directory = Path(getenv("VIBERR_RUNNER_STATE_DIR", "/var/lib/viberr"))
        mediation = None
        token_file = getenv("VIBERR_MEDIATION_CONTROLLER_TOKEN_FILE", "")
        if token_file:
            from .compact_connections import MediationClient

            mediation = MediationClient(
                getenv("VIBERR_MEDIATION_URL", "http://127.0.0.1:8792"),
                Path(token_file).read_text().strip(),
            )
        with Journal(directory) as journal:
            maintenance = Maintenance(
                client,
                journal,
                directory / "workspaces",
                mediation=mediation,
                worker_health=WorkerHealth(),
            )
            Controller(
                client,
                journal,
                stop,
                maintenance=maintenance,
                completed=maintenance.acknowledge,
                connection_maintenance=maintenance.occupied_connections,
            ).run(check=arguments.check)
    except (APIError, JournalError, ValueError, OSError) as exc:
        logging.error(
            "Runner stopped (%s). Check bootstrap configuration and private journal.",
            type(exc).__name__,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

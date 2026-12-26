"""Private replay records for acknowledged connection operations."""

import os
from pathlib import Path

from viberr_executor.contracts import Conflict, canonical, identifier, sha256
from viberr_executor.managed_login import bounded_json
from viberr_executor.runtime import durable


CONNECTION_LIMIT = 1000
CONNECTION_BATCH = 100
CAPACITY_REASON = (
    "Connection journal capacity requires acknowledged retention before new work."
)
CONNECTION_COUNTS = (
    "connection_records",
    "connection_finished",
    "connection_unresolved",
    "connection_removed",
    "connection_blocked",
    "connection_limit",
    "connection_checked_at",
    "connection_last_cleanup_at",
)
CONNECTION_REASONS = ("connection_blocking_reason", "connection_recovery_reason")


def sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class ConnectionReplay:
    def __init__(self, directory: Path):
        self.directory = directory / "retired"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        sync_directory(self.directory)
        sync_directory(directory)

    def path(self, operation_id):
        return self.directory / (identifier(operation_id) + ".json")

    def require_new(self, operation_id):
        if self.path(operation_id).exists():
            raise Conflict(
                "Connection operation was retired after terminal acknowledgement."
            )

    def retire(self, path, record, finish_digest):
        scope = record["scope"]
        manifest = record["worker_manifest"]
        receipt = {
            "schema_version": 1,
            "scope": scope,
            "run_id": identifier(manifest["run_id"]),
            "manifest_digest": sha256(manifest["manifest_digest"]),
            "finish_digest": sha256(finish_digest),
            "returned_digest": record.get("returned_digest", ""),
        }
        tombstone = self.path(scope["operation_id"])
        if tombstone.exists():
            if bounded_json(tombstone) != receipt:
                raise Conflict("Connection retention receipt changed.")
            sync_directory(self.directory)
        else:
            durable(tombstone, canonical(receipt))
        # The full record is redundant only after the replay receipt is durable.
        path.unlink()
        sync_directory(path.parent)

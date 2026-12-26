import fcntl
import os
import shutil
from time import monotonic
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

from .client import APIError, AuthenticationError, Client, InvalidResponse
from .journal import Journal, JournalError
from datetime import UTC, datetime

MINIMUM_FREE_BYTES = 1024 * 1024 * 1024
OCCUPIED_CLEANUP_INTERVAL = 30


class Maintenance:
    def __init__(
        self,
        client: Client,
        journal: Journal,
        workspaces: Path,
        *,
        disk_usage: Callable = shutil.disk_usage,
        mediation=None,
        worker_health: Callable[[], dict] | None = None,
    ):
        self.client = client
        self.journal = journal
        self.workspaces = workspaces
        self.disk_usage = disk_usage
        self.mediation = mediation
        self.next_occupied_cleanup = 0.0
        self.worker_health = worker_health

    def has_disk_capacity(self) -> bool:
        return self.disk_usage(self.journal.directory).free >= MINIMUM_FREE_BYTES

    def acknowledge(
        self, state, run_id: str, claim_token: str, finish_digest: str
    ) -> None:
        if (
            state.get("operation")
            or (state.get("request") or {}).get("status") == "pending"
        ):
            raise JournalError(
                "Unresolved metadata operations protect completion evidence."
            )
        if any(
            record.get("status") != "stopped"
            for record in state.get("processes", {}).values()
        ):
            raise JournalError(
                "Confirm every child process stopped before completion acknowledgement."
            )
        run_id = str(UUID(run_id))
        self.client.request(
            "POST",
            f"/api/v1/runner/runs/{run_id}/retention/ack/",
            {
                "claim_token": claim_token,
                "finish_digest": finish_digest,
            },
        )
        self.compact(state, run_id, finish_digest)

    def compact(self, state, run_id, finish_digest):
        for key in ("budgets",):
            state.get(key, {}).pop(run_id, None)
        state["processes"] = {
            key: record
            for key, record in state.get("processes", {}).items()
            if record.get("status") != "stopped"
        }
        gate = state.get("gates", {})
        for key in ("attempts", "attempt_accounts", "waits"):
            gate.get(key, {}).pop(run_id, None)
        referenced = set(gate.get("attempts", {}).values())
        pending = gate.get("pending_claim") or {}
        if pending.get("interval_id"):
            referenced.add(pending["interval_id"])
        current = ((gate.get("checkpoint") or {}).get("interval") or {}).get("id")
        if current:
            referenced.add(current)
        for interval_id, end in list(gate.get("interval_ends", {}).items()):
            if interval_id not in referenced and datetime.fromisoformat(
                end
            ) <= datetime.now(UTC):
                gate.get("counts", {}).pop(interval_id, None)
                gate["interval_ends"].pop(interval_id, None)
        receipts = state.setdefault("completion_receipts", [])
        receipt = {"run_id": run_id, "finish_digest": finish_digest}
        if receipt not in receipts:
            receipts.append(receipt)
        state["completion_receipts"] = receipts[-100:]
        self.journal.save(state)

    def __call__(self, state: dict[str, Any], configuration: dict[str, Any]) -> bool:
        self.connection_cleanup(state)
        report = self.client.request("POST", "/api/v1/runner/retention/", {})
        candidates = report.get("workspaces")
        if (
            report.get("schema_version") != 1
            or not isinstance(candidates, list)
            or len(candidates) > 100
        ):
            raise InvalidResponse(
                "Retention plan is invalid; local data was preserved."
            )
        counters = state.setdefault(
            "maintenance", {"removed": 0, "missing": 0, "busy": 0}
        )
        protected = {
            state.get("remote_active_run_id"),
            (state.get("run") or {}).get("run", {}).get("id"),
        }
        if state.get("operation"):
            protected.add(state["operation"].get("run_id"))
        for resource, candidates in (
            ("workspace", candidates),
            ("logs", report.get("logs", [])),
        ):
            if not isinstance(candidates, list) or len(candidates) > 100:
                raise InvalidResponse("Retention candidates are invalid.")
            for candidate in candidates:
                run_id = str(UUID(candidate))
                if candidate != run_id:
                    raise InvalidResponse("Retention workspace identity is invalid.")
                if run_id in protected:
                    continue
                from .native_resources import NativeResources

                resources = NativeResources(self.journal.directory)
                if resources.path(run_id).exists():
                    from viberr_executor.client import Client as ExecutorClient

                    resources.purge(run_id, ExecutorClient.from_environment(), resource)
                root = (
                    self.workspaces
                    if resource == "workspace"
                    else self.journal.directory / "logs"
                )
                status = self.remove(run_id, root)
                counters[status] = counters.get(status, 0) + 1
                self.journal.save(state)
                if status == "busy":
                    continue
                self.client.request(
                    "POST",
                    f"/api/v1/runner/runs/{run_id}/retention/workspace/",
                    {"status": status, "resource": resource},
                )
        free = self.disk_usage(self.journal.directory).free
        counters["free_bytes"] = free
        counters["minimum_free_bytes"] = MINIMUM_FREE_BYTES
        counters["blocking_reason"] = (
            ""
            if free >= MINIMUM_FREE_BYTES
            else "Disk pressure: less than 1 GiB free; preserve recoverable work and expand or clean eligible storage."
        )
        self.journal.save(state)
        self.report_health(counters)
        return not counters["blocking_reason"]

    def connection_cleanup(self, state):
        if self.mediation is None:
            return
        from viberr_executor.contracts import Conflict, identifier, sha256

        from .connection_retention import (
            CONNECTION_BATCH,
            CONNECTION_COUNTS,
            CONNECTION_REASONS,
        )

        counters = state.setdefault(
            "maintenance", {"removed": 0, "missing": 0, "busy": 0}
        )
        protected = {
            state.get("remote_active_run_id"),
            (state.get("run") or {}).get("run", {}).get("id"),
            (state.get("operation") or {}).get("run_id"),
        }
        for entry in state.get("native_preflight", {}).get("accounts", {}).values():
            if entry.get("pending"):
                protected.add(entry["request"]["run_id"])
        cursor = state.get("connection_retention_cursor", "")
        try:
            page = self.mediation.request(
                "/v4/connections/retention/candidates", {"after": cursor}
            )
            run_ids = page.get("run_ids")
            next_cursor = page.get("next_cursor")
            if not isinstance(run_ids, list) or len(run_ids) > CONNECTION_BATCH:
                raise InvalidResponse("Connection retention candidates are invalid.")
            if next_cursor != "" and identifier(next_cursor) <= cursor:
                raise InvalidResponse("Connection retention cursor did not advance.")
            selected = sorted({identifier(run_id) for run_id in run_ids} - protected)
            receipts = {}
            if selected:
                report = self.client.request(
                    "POST",
                    "/api/v1/runner/retention/connections/",
                    {"run_ids": selected},
                )
                receipts = report.get("receipts")
                if not isinstance(receipts, dict) or set(receipts) - set(selected):
                    raise InvalidResponse("Connection retention receipts are invalid.")
                for finish_digest in receipts.values():
                    sha256(finish_digest)
            result = self.mediation.request(
                "/v4/connections/retention/compact",
                {"after": cursor, "receipts": receipts},
            )
        except Conflict:
            counters["connection_blocking_reason"] = (
                "Connection retention is unavailable; retrying."
            )
            return
        except ValueError as exc:
            raise InvalidResponse(
                "Connection retention returned invalid evidence."
            ) from exc

        count_fields = set(CONNECTION_COUNTS) - {"connection_last_cleanup_at"}
        for key in count_fields:
            if type(result.get(key)) is not int or not 0 <= result[key] < 2**63:
                raise InvalidResponse("Connection retention counters are invalid.")
        for key in CONNECTION_REASONS:
            reason = result.get(key)
            if not isinstance(reason, str) or len(reason) > 500:
                raise InvalidResponse("Connection retention reason is invalid.")
        counters.update(
            {key: result[key] for key in (*count_fields, *CONNECTION_REASONS)}
        )
        if result["connection_removed"]:
            counters["connection_last_cleanup_at"] = result["connection_checked_at"]
        state["connection_retention_cursor"] = next_cursor
        self.journal.save(state)

    def occupied_connections(self, state):
        now = monotonic()
        if self.mediation is None or now < self.next_occupied_cleanup:
            return
        self.next_occupied_cleanup = now + OCCUPIED_CLEANUP_INTERVAL
        try:
            self.connection_cleanup(state)
        except AuthenticationError:
            raise
        except APIError:
            state["maintenance"][
                "connection_blocking_reason"
            ] = "Connection retention could not verify acknowledgement; retrying."
            self.journal.save(state)

    def blocked(self, state, reason):
        self.occupied_connections(state)
        counters = dict(
            state.get("maintenance", {"removed": 0, "missing": 0, "busy": 0})
        )
        counters.update(
            free_bytes=self.disk_usage(self.journal.directory).free,
            minimum_free_bytes=MINIMUM_FREE_BYTES,
            blocking_reason=reason[:500],
        )
        self.report_health(counters)

    def report_health(self, counters):
        worker = self.worker_health() if self.worker_health is not None else {}
        self.client.request("POST", "/api/v1/runner/health/", {**counters, **worker})

    def remove(self, run_id: str, root: Path) -> str:
        directory = root / run_id
        if root.is_symlink() or directory.is_symlink():
            raise InvalidResponse("Retention refuses symbolic-link workspace roots.")
        if not directory.exists():
            return "missing"
        descriptor = os.open(
            directory / "workspace.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
            shutil.rmtree(directory)
        finally:
            os.close(descriptor)
        return "removed"

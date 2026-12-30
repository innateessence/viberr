"""Selected connections and revocable egress grants owned by the trusted runner."""

import fcntl
import argparse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from viberr_executor.build_plan import PACKAGE_HOSTS
from viberr_executor.client import ExecutorRejected, ExecutorUnavailable
from viberr_executor.contracts import (
    Conflict,
    Rejected,
    canonical,
    digest,
    identifier,
    sha256,
)
from viberr_executor.dynamic_build import SETUP_PROFILE_ID
from viberr_executor.project_setup import PROJECT_PROFILES
from viberr_executor.tool_resolution import (
    TOOL_RESOLUTION_HOSTS,
    TOOL_RESOLUTION_PROFILE_ID,
)
from viberr_executor.login_lease import LoginLease
from viberr_executor.managed_login import (
    FILES,
    ROOT,
    account_fingerprint,
    bounded_json,
    bounded_login,
    encoded_login_record,
    live_login_record,
    login_disconnected,
    login_file_path,
    login_files,
    login_record,
    mark_login_disconnected,
    write_login_record,
)
from viberr_executor.ollama_relay import external_endpoint
from viberr_executor.runtime import durable
from viberr_executor.worker import task_pids
from viberr_executor.worker_resources import MEMORY_SETTING
from .browser_login import BrowserLogin
from .bootstrap_files import private_json
from .connection_retention import (
    CAPACITY_REASON,
    CONNECTION_BATCH,
    CONNECTION_LIMIT,
    ConnectionReplay,
)
from .environment import getenv
from .login_protocol import FINGERPRINT, PREFIX, authorization_key

SCOPE_FIELDS = {
    "operation_id",
    "phase",
    "worker_instance",
    "worker_boot",
    "binding_digest",
    "source_digest",
    "context_digest",
}
HOSTS = {
    "codex": {"chatgpt.com", "auth.openai.com"},
    "claude": {"api.anthropic.com", "claude.ai", "platform.claude.com"},
    "setup": {"pypi.org", "files.pythonhosted.org"},
}
MAX_BODY = 32768
LOGIN_HOSTS = {**HOSTS, "claude": {"platform.claude.com"}}
CONTROLLER_UID = 10001


def checked_scope(value):
    if not isinstance(value, dict) or set(value) != SCOPE_FIELDS:
        raise Rejected("Connection scope is incomplete.")
    for key in ("operation_id", "worker_instance", "worker_boot"):
        identifier(value[key])
    for key in ("binding_digest", "source_digest", "context_digest"):
        sha256(value[key])
    if value["phase"] not in {"agent", "setup", "validation"}:
        raise Rejected("Unknown connection phase.")
    return value


def connection_manifest(binding):
    return {
        key: binding[key] for key in ("run_id", "manifest_digest") if key in binding
    }


def setup_hosts(binding):
    if "build_setup" not in binding:
        return HOSTS["setup"]
    setup = binding["build_setup"]
    if (
        binding["scope"]["phase"] != "setup"
        or not isinstance(setup, dict)
        or set(setup) != {"profile_id", "hosts"}
        or setup["profile_id"]
        not in (
            SETUP_PROFILE_ID,
            TOOL_RESOLUTION_PROFILE_ID,
            PROJECT_PROFILES["acquire"],
        )
        or not isinstance(setup["hosts"], list)
    ):
        raise Rejected("Build setup egress differs from the registered profile.")
    approved = (
        TOOL_RESOLUTION_HOSTS
        if setup["profile_id"] == TOOL_RESOLUTION_PROFILE_ID
        else PACKAGE_HOSTS
    )
    if not all(isinstance(host, str) and host in approved for host in setup["hosts"]):
        raise Rejected("Build setup egress differs from the registered profile.")
    return set(setup["hosts"])


def _verified_connection_manifest(record):
    manifest = record.get("worker_manifest", {})
    if not isinstance(manifest, dict) or set(manifest) != {"run_id", "manifest_digest"}:
        return {}
    try:
        identifier(manifest["run_id"])
        sha256(manifest["manifest_digest"])
    except ValueError:
        return {}
    return manifest


class CompactConnections:
    def __init__(
        self,
        directory,
        worker,
        *,
        login_root=ROOT,
        now=time.time,
        retention_worker=None,
    ):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        self.manager_lock = (self.directory / "manager.lock").open("a")
        try:
            fcntl.flock(self.manager_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.manager_lock.close()
            raise Conflict(
                "Another connection controller owns this runner state."
            ) from None
        self.login_root = Path(login_root)
        self.login_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.login_root.chmod(0o700)
        self.worker, self.now = worker, now
        self.retention_worker = worker if retention_worker is None else retention_worker
        self.lock = threading.RLock()
        self.login_lock = None
        self.login_grants = {}
        self.replay = ConnectionReplay(self.directory)
        self.browser_login = BrowserLogin(self)
        self._restore_lock()

    def _restore_lock(self):
        if any(
            self._read(path.stem)["state"] != "finished"
            for path in self.directory.glob("*.json")
        ):
            self._lock_login()

    def _lock_login(self):
        if self.login_lock is not None:
            return
        self._prune_login_grants()
        if self.login_grants:
            raise Conflict(
                "A managed login operation still owns authentication egress."
            )
        stream = (self.login_root / "execution.lock").open("a")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            raise Conflict("Another native login operation owns the runner.") from None
        if task_pids():
            stream.close()
            raise Conflict("A prior login process must be cleaned up before coding.")
        self.login_lock = stream

    def _unlock_if_idle(self):
        if any(
            self._read(path.stem)["state"] != "finished"
            for path in self.directory.glob("*.json")
        ):
            return
        if self.login_lock is not None:
            self.login_lock.close()
            self.login_lock = None
        (self.login_root / "execution-lease.json").unlink(missing_ok=True)

    def _path(self, operation_id):
        return self.directory / (identifier(operation_id) + ".json")

    def _read(self, operation_id):
        return bounded_json(self._path(operation_id))

    def _save(self, record):
        durable(self._path(record["scope"]["operation_id"]), canonical(record))
        if record["state"] != "finished":
            durable(
                self.login_root / "execution-lease.json", canonical(record["scope"])
            )

    def _save_new(self, record):
        operation_id = record["scope"]["operation_id"]
        self.replay.require_new(operation_id)
        records = list(self.directory.glob("*.json"))
        if len(records) >= CONNECTION_LIMIT:
            raise Conflict(CAPACITY_REASON)
        if any(self._read(path.stem)["state"] != "finished" for path in records):
            raise Conflict("Another connection operation needs reconciliation.")
        self._lock_login()
        try:
            self._save(record)
        except OSError:
            self._unlock_if_idle()
            raise

    def _login_path(self, provider, credential_id):
        return login_file_path(provider, credential_id, root=self.login_root)

    def _login(self, provider, credential_id):
        return login_files(
            login_record(self._login_path(provider, credential_id), provider)
        )

    def status(self, provider, credential_id, account=""):
        with self.lock:
            try:
                record = live_login_record(
                    self._login_path(provider, credential_id), provider
                )
                files = login_files(record)
            except (OSError, ValueError, KeyError):
                return {"available": False}
            if account and account != record["account"]:
                return {"available": False}
            return {"available": True, "login_digest": digest(canonical(files))}

    def completed_login(self, scope, *, provider, credential_id, model):
        checked_scope(scope)
        with self.lock:
            try:
                record = self._read(scope["operation_id"])
                intent = record["intent"]
                selected = intent["connection"]
                if (
                    scope["phase"] != "agent"
                    or record["scope"] != scope
                    or record["state"] != "finished"
                    or selected["provider"] != provider
                    or selected["credential_id"] != credential_id
                    or intent["model"] != model
                ):
                    return {"available": False}
                returned_digest = sha256(record["returned_digest"])
                current = self.status(provider, credential_id)
            except (OSError, ValueError, KeyError, TypeError):
                return {"available": False}
            if current.get("login_digest") != returned_digest:
                return {"available": False}
            return {"available": True, "login_digest": returned_digest}

    def usage(self, provider, credential_id, account=""):
        from datetime import UTC
        from .subscription_usage import read_subscription_usage
        from .gates import stamp

        with self.lock:
            if self.login_lock is None and (self._login_lease_held() or task_pids()):
                raise Conflict("Subscription authorization owns the login lease.")
            if not isinstance(account, str) or not FINGERPRINT.fullmatch(account):
                raise Rejected("Verify the selected subscription before reading usage.")
            record = live_login_record(
                self._login_path(provider, credential_id), provider
            )
            if account != record["account"]:
                raise Rejected("Selected subscription identity changed.")
            files = login_files(record)
        reading = read_subscription_usage(
            provider, files, datetime.now(UTC), account=account
        )
        result = {
            "supported": reading.supported,
            "windows": [
                {
                    "window_id": window.window_id,
                    "remaining_percent": window.remaining_percent,
                    "observed_at": stamp(window.observed_at),
                    "reset_at": stamp(window.reset_at),
                }
                for window in reading.windows
            ],
        }
        capability = reading.codex_weekly_only
        if capability is not None:
            if (
                provider != "codex"
                or capability.account != account
                or not self.status(provider, credential_id, account)["available"]
            ):
                raise Rejected(
                    "Subscription capability differs from the selected account."
                )
            result["codex_weekly_only"] = {
                "account": account,
                "observed_at": stamp(capability.observed_at),
            }
        return result

    def _current_scope(self, scope, *, worker=None):
        checked_scope(scope)
        worker = self.worker if worker is None else worker
        capabilities = worker.capabilities()
        expected = {
            "worker_instance": capabilities.get("instance_id"),
            "worker_boot": capabilities.get("worker_boot"),
            "binding_digest": capabilities.get("binding_digest"),
        }
        if any(scope[key] != value for key, value in expected.items()):
            raise Conflict("Connection scope belongs to another worker boot.")
        bound = worker.request(
            f"/v4/operations/{scope['operation_id']}/connection-binding"
        )
        if bound.get("scope") != scope:
            raise Conflict(
                "Connection scope differs from the registered worker operation."
            )
        return bound

    def _termination_observation(self, record, capabilities):
        scope = record["scope"]
        if scope["worker_instance"] != capabilities.get("instance_id"):
            return (
                False,
                "Restore the original worker state to reconcile the connection.",
            )
        if scope["worker_boot"] == capabilities.get("worker_boot"):
            if scope["binding_digest"] != capabilities.get("binding_digest"):
                return False, "Worker binding changed; verify the original operation."
            try:
                observation = self._current_scope(scope)
            except (ExecutorRejected, Rejected):
                return (
                    False,
                    "Worker evidence is unavailable; verify the original operation.",
                )
            terminated = (
                observation.get("state") == "exited"
                and observation.get("descendants_terminated") is True
            )
            return terminated, ""

        if self._historical_termination(record, capabilities):
            return True, ""
        return (
            False,
            "Confirm termination for the original operation on the original worker.",
        )

    def _historical_termination(self, record, capabilities, *, worker=None):
        scope = record["scope"]
        worker = self.worker if worker is None else worker
        try:
            proof = worker.request(
                f"/v4/operations/{scope['operation_id']}/connection-termination"
            )
            current_boot = identifier(proof["current_boot"])
            receipt = proof["receipt"]
            identifier(receipt["run_id"])
            sha256(receipt["manifest_digest"])
            sha256(receipt["receipt_digest"])
            # Existing records still bind the worker instance, operation and input digests.
            original_manifest = record.get("worker_manifest", {})
            if (
                proof["scope"] == scope
                and current_boot == capabilities.get("worker_boot")
                and type(receipt["schema_version"]) is int
                and receipt["schema_version"] == 1
                and receipt["operation_id"] == scope["operation_id"]
                and receipt["instance_id"] == scope["worker_instance"]
                and receipt["state"] == "exited"
                and receipt["resources_terminated"] is True
                and all(
                    receipt[key] == value for key, value in original_manifest.items()
                )
            ):
                return receipt
        except (ExecutorUnavailable, KeyError, ValueError, TypeError):
            pass
        return None

    def _retention_binding(self, record):
        manifest = record.get("worker_manifest", {})
        if not isinstance(manifest, dict):
            return {}
        if set(manifest) == {"run_id", "manifest_digest"}:
            return _verified_connection_manifest(record)
        # Earlier runners did not save the worker's run and manifest identities.
        scope = record["scope"]
        worker = self.retention_worker
        try:
            capabilities = worker.capabilities()
            if capabilities.get("instance_id") != scope["worker_instance"]:
                return {}
            if capabilities.get("worker_boot") == scope["worker_boot"]:
                observation = self._current_scope(scope, worker=worker)
                if (
                    observation.get("state") != "exited"
                    or observation.get("descendants_terminated") is not True
                ):
                    return {}
            else:
                observation = (
                    self._historical_termination(record, capabilities, worker=worker)
                    or {}
                )
            binding = connection_manifest(observation)
            identifier(binding["run_id"])
            sha256(binding["manifest_digest"])
            if any(binding[key] != value for key, value in manifest.items()):
                return {}
        except (ExecutorUnavailable, KeyError, ValueError, TypeError):
            return {}
        with self.lock:
            try:
                if self._read(scope["operation_id"]) != record:
                    return {}
            except FileNotFoundError:
                return {}
            self._save({**record, "worker_manifest": binding})
        return binding

    def _retention_page(self, after):
        if after != "":
            identifier(after)
        paths = sorted(self.directory.glob("*.json"))
        return [path for path in paths if path.stem > after][: CONNECTION_BATCH + 1]

    def retention_candidates(self, after):
        with self.lock:
            page = self._retention_page(after)
            records = [self._read(path.stem) for path in page[:CONNECTION_BATCH]]
        run_ids = set()
        processed = 0
        for record in records:
            processed += 1
            if record["state"] != "finished":
                continue
            manifest = record.get("worker_manifest", {})
            unbound = isinstance(manifest, dict) and set(manifest) != {
                "run_id",
                "manifest_digest",
            }
            binding = self._retention_binding(record)
            if binding:
                run_ids.add(identifier(binding["run_id"]))
            # Old records may need worker requests. Resolve at most one per pass.
            if unbound:
                break
        next_cursor = page[processed - 1].stem if len(page) > processed else ""
        return {"run_ids": sorted(run_ids), "next_cursor": next_cursor}

    def compact_connections(self, after, receipts):
        if not isinstance(receipts, dict) or len(receipts) > CONNECTION_BATCH:
            raise Rejected("Invalid connection retention receipts.")
        for run_id, finish_digest in receipts.items():
            identifier(run_id)
            sha256(finish_digest)
        with self.lock:
            page = self._retention_page(after)[:CONNECTION_BATCH]
            removed = 0
            for path in page:
                record = self._read(path.stem)
                if record["state"] != "finished":
                    continue
                manifest = _verified_connection_manifest(record)
                finish_digest = receipts.get(manifest.get("run_id"))
                if finish_digest:
                    if record["scope"]["operation_id"] != path.stem:
                        raise Conflict(
                            "Connection journal identity differs from its operation."
                        )
                    self.replay.retire(path, record, finish_digest)
                    removed += 1
            remaining = [
                self._read(path.stem) for path in self.directory.glob("*.json")
            ]
            finished = sum(record["state"] == "finished" for record in remaining)
            unresolved = next(
                (record for record in remaining if record["state"] != "finished"), None
            )
            recovery_reason = ""
            if unresolved is not None:
                recovery_reason = (
                    unresolved.get("recovery_reason")
                    or "Wait for the original connection operation to finish."
                )
            blocking_reason = ""
            if len(remaining) >= CONNECTION_LIMIT:
                blocking_reason = CAPACITY_REASON
            elif page and not removed:
                blocking_reason = "No connection records in this batch have verified terminal acknowledgement."
            return {
                "connection_records": len(remaining),
                "connection_finished": finished,
                "connection_unresolved": len(remaining) - finished,
                "connection_removed": removed,
                "connection_blocked": len(page) - removed,
                "connection_limit": CONNECTION_LIMIT,
                "connection_checked_at": int(self.now()),
                "connection_blocking_reason": blocking_reason,
                "connection_recovery_reason": recovery_reason,
            }

    def admission(self):
        with self.lock:
            paths = list(self.directory.glob("*.json"))
            for path in paths:
                record = self._read(path.stem)
                if record["state"] != "finished":
                    return {
                        "ready": False,
                        "reason": record.get("recovery_reason")
                        or "Wait for the original connection operation to finish.",
                        "operation_id": record["scope"]["operation_id"],
                    }
            if len(paths) >= CONNECTION_LIMIT:
                return {"ready": False, "reason": CAPACITY_REASON}
            return {"ready": True}

    def prepare(self, scope, connection, *, model, deadline):
        with self.lock:
            bound = self._current_scope(scope)
            if scope["phase"] != "agent" or not isinstance(connection, dict):
                raise Rejected("Only an agent receives a selected native connection.")
            if type(deadline) not in {int, float} or not math.isfinite(deadline):
                raise Rejected("Connection deadline is invalid.")
            if not self.now() < deadline <= self.now() + 3600:
                raise Rejected("Connection deadline is outside its bound.")
            if not isinstance(model, str) or not model or len(model) > 200:
                raise Rejected("Select the bound native model.")
            provider = connection.get("provider")
            if bound.get("provider") != provider or bound.get("model") != model:
                raise Rejected(
                    "Selected provider or model differs from the registered native operation."
                )
            if type(bound.get("credential_id")) is not int or bound[
                "credential_id"
            ] != connection.get("credential_id"):
                raise Rejected(
                    "Selected account differs from the registered native operation."
                )
            allowed = {"provider", "credential_id", "login_digest"}
            if provider == "opencode":
                allowed = {"provider", "credential_id", "endpoint"}
            if (
                set(connection) != allowed
                or type(connection.get("credential_id")) is not int
                or connection["credential_id"] < 1
            ):
                raise Rejected("Selected native connection is invalid.")
            selected = dict(connection)
            files = None
            login_started_at = None
            if provider == "opencode":
                selected["endpoint"] = external_endpoint(selected["endpoint"])
            elif provider in FILES:
                login = live_login_record(
                    self._login_path(provider, selected["credential_id"]), provider
                )
                files = login_files(login)
                login_started_at = login["changed_at"]
                if selected["login_digest"] != digest(canonical(files)):
                    raise Conflict("Selected login changed; repeat native readiness.")
            else:
                raise Rejected("Unsupported selected native provider.")
            intent = {
                "scope": scope,
                "connection": selected,
                "model": model,
                "deadline": deadline,
            }
            path = self._path(scope["operation_id"])
            if path.exists():
                record = self._read(scope["operation_id"])
                if record["intent"] != intent or record["state"] in {
                    "finished",
                    "revoked",
                }:
                    raise Conflict(
                        "Connection operation already binds another intent or is terminal."
                    )
            else:
                record = {
                    "scope": scope,
                    "intent": intent,
                    "token": secrets.token_urlsafe(48),
                    "expires_at": deadline,
                    "state": "prepared",
                }
                record["worker_manifest"] = connection_manifest(bound)
                if login_started_at is not None:
                    record["login_started_at"] = login_started_at
            if files is not None:
                selected = {**selected, "files": files}
            envelope = {
                "schema_version": 1,
                "scope": dict(scope),
                "connection": selected,
                "grant": {"token": record["token"], "expires_at": record["expires_at"]},
            }
            if len(canonical(envelope)) > 16384:
                raise Rejected(
                    "Selected operation connection exceeds the worker credential bound."
                )
            if not path.exists():
                self._save_new(record)
            return envelope

    def _bound(self, scope, token):
        self._current_scope(scope)
        record = self._read(scope["operation_id"])
        if (
            record["scope"] != scope
            or not isinstance(token, str)
            or not hmac.compare_digest(record["token"], token)
        ):
            raise Rejected("Connection grant differs from the bound operation.")
        return record

    def activate(self, scope, token="", *, model=""):
        with self.lock:
            bound = self._current_scope(scope)
            if scope["phase"] == "validation":
                raise Rejected("Validation has no public egress grant.")
            if scope["phase"] == "setup":
                self.authorized_setup_hosts(bound)
                project_acquisition = (
                    bound.get("build_setup", {}).get("profile_id")
                    == PROJECT_PROFILES["acquire"]
                )
                path = self._path(scope["operation_id"])
                if not path.exists():
                    deadline = datetime.fromisoformat(bound["deadline"]).timestamp()
                    if deadline <= self.now():
                        raise Conflict("Connection grant expired or is terminal.")
                    self._save_new(
                        {
                            "scope": scope,
                            "intent": {
                                "connection": {"provider": "setup"},
                                "model": "",
                            },
                            "token": secrets.token_urlsafe(48),
                            "expires_at": min(deadline, self.now() + 1800),
                            "state": "prepared",
                            "worker_manifest": connection_manifest(bound),
                            **(
                                {"project_acquisition": True}
                                if project_acquisition
                                else {}
                            ),
                        }
                    )
                record = self._read(scope["operation_id"])
                if (
                    record["scope"] != scope
                    or record.get("project_acquisition", False) != project_acquisition
                ):
                    raise Conflict("Setup scope changed during replay.")
            else:
                record = self._bound(scope, token)
                if model != record["intent"]["model"]:
                    raise Rejected("Model differs from the selected connection.")
            if (
                record["state"] in {"finished", "revoked"}
                or self.now() >= record["expires_at"]
                or self._login_revoked(record)
            ):
                raise Conflict("Connection grant expired or is terminal.")
            record["state"] = "active"
            self._save(record)
            return {
                "token": record["token"],
                "expires_at": record["expires_at"],
                "provider": record["intent"]["connection"]["provider"],
            }

    def suspend(self, scope, token):
        with self.lock:
            record = self._bound(scope, token)
            if record["state"] == "revoked" or self._login_revoked(record):
                return {"suspended": True}
            if record["state"] not in {"active", "suspended"}:
                raise Conflict(
                    "Only an active operation can suspend its network grant."
                )
            record["state"] = "suspended"
            self._save(record)
            return {"suspended": True}

    def revoke(self, scope, token):
        with self.lock:
            record = self._bound(scope, token)
            if record["state"] != "finished":
                record["state"] = "revoked"
                self._save(record)
            return {"revoked": True}

    def revoke_login(self, provider, credential_id, *, before, permanent):
        with self.lock:
            mark_login_disconnected(
                self._login_path(provider, credential_id), before, permanent
            )
            for path in self.directory.glob("*.json"):
                record = self._read(path.stem)
                connection = record["intent"]["connection"]
                if (
                    record["state"] in {"prepared", "active", "suspended"}
                    and connection["provider"] == provider
                    and connection.get("credential_id") == credential_id
                    and (permanent or record.get("login_started_at", 0) <= before)
                ):
                    record["state"] = "revoked"
                    self._save(record)

    def _login_revoked(self, record):
        selected = record["intent"]["connection"]
        provider = selected["provider"]
        return provider in FILES and login_disconnected(
            self._login_path(provider, selected["credential_id"]),
            record.get("login_started_at", 0),
        )

    def grant(self, token, *, host=None, model=None):
        with self.lock:
            if not isinstance(token, str) or not token:
                raise Rejected("Operation egress grant is missing.")
            self._prune_login_grants()
            login = self.login_grants.get(token)
            if login is not None:
                if (
                    self.login_lock is not None
                    or model is not None
                    or host not in LOGIN_HOSTS[login["provider"]]
                ):
                    raise Rejected(
                        "Login grant is expired or outside provider authentication."
                    )
                return {"provider": login["provider"]}
            matching = [self._read(path.stem) for path in self.directory.glob("*.json")]
            matching = [
                record
                for record in matching
                if hmac.compare_digest(record["token"], token)
            ]
            if len(matching) != 1:
                raise Rejected("Operation egress grant is unknown.")
            record = matching[0]
            if (
                record["state"] != "active"
                or self.now() >= record["expires_at"]
                or self._login_revoked(record)
            ):
                raise Rejected("Operation egress grant is inactive or expired.")
            bound = self._current_scope(record["scope"])
            if bound.get("state") != "running":
                raise Rejected("Operation egress requires the active worker task.")
            selected = record["intent"]["connection"]
            provider = selected["provider"]
            if (
                record.get("project_acquisition")
                and bound.get("build_setup", {}).get("profile_id")
                != PROJECT_PROFILES["acquire"]
            ):
                raise Rejected(
                    "Project acquisition lost its original registered setup profile."
                )
            allowed = (
                self.authorized_setup_hosts(bound)
                if provider == "setup"
                else HOSTS.get(provider, set())
            )
            if host is not None and host not in allowed:
                raise Rejected("Destination is outside the active phase.")
            if model is not None and (
                provider != "opencode" or model != record["intent"]["model"]
            ):
                raise Rejected("Inference differs from the selected external model.")
            return selected

    def authorized_setup_hosts(self, bound):
        hosts = setup_hosts(bound)
        selected = bound.get("build_setup", {})
        if selected.get("profile_id") != PROJECT_PROFILES["acquire"]:
            return hosts
        scope = bound["scope"]
        path = (
            self.directory.parent
            / "connection-inputs"
            / (scope["operation_id"] + ".json")
        )
        try:
            manifest = private_json(path, maximum=MAX_BODY, owner=CONTROLLER_UID)
        except (OSError, ValueError, RecursionError):
            raise Rejected(
                "Project acquisition requires a private runner-authorized manifest."
            ) from None
        if (
            not isinstance(manifest, dict)
            or digest(canonical(manifest)) != bound.get("manifest_digest")
            or manifest.get("run_id") != bound.get("run_id")
            or manifest.get("deadline") != bound.get("deadline")
            or manifest.get("profile_id") != PROJECT_PROFILES["acquire"]
            or manifest.get("network_hosts") != selected["hosts"]
            or any(
                manifest.get(key) != scope[key]
                for key in ("operation_id", "source_digest", "context_digest", "phase")
            )
        ):
            raise Rejected(
                "Project acquisition differs from its runner-authorized manifest."
            )
        return hosts

    def _login_lease_held(self):
        with (self.login_root / "execution.lock").open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def relay(self, token, model=None):
        with self.lock:
            selected = self.grant(token)
            if selected["provider"] != "opencode":
                raise Rejected(
                    "Only the selected external Ollama connection permits relay access."
                )
            records = [self._read(path.stem) for path in self.directory.glob("*.json")]
            record = next(
                record
                for record in records
                if hmac.compare_digest(record["token"], token)
            )
            if model is not None and model != record["intent"]["model"]:
                raise Rejected("Inference differs from the selected external model.")
            return {
                "endpoint": selected["endpoint"],
                "model": record["intent"]["model"],
            }

    def _prune_login_grants(self):
        for token, grant in tuple(self.login_grants.items()):
            if self.now() >= grant["expires_at"] or not grant["lease"].live():
                self.end_login(token)

    def begin_login(self, provider, *, until=None, stream=None, owner=None):
        with self.lock:
            self._prune_login_grants()
            if (
                provider not in FILES
                or self.login_lock is not None
                or self.login_grants
            ):
                raise Conflict("Another coding or login operation owns the runner.")
            if not self._login_lease_held():
                raise Conflict("A managed login process must hold the login lease.")
            if task_pids():
                raise Conflict(
                    "A prior login process must be cleaned up before signing in."
                )
            lease = LoginLease(
                self.login_root / "execution.lock", stream=stream, owner=owner
            )
            if not lease.live():
                lease.close()
                raise Conflict(
                    "The managed login lease no longer belongs to this process."
                )
            token = secrets.token_urlsafe(48)
            self.login_grants[token] = {
                "provider": provider,
                "expires_at": until if until is not None else self.now() + 900,
                "lease": lease,
            }
            return {
                "token": token,
                "expires_at": self.login_grants[token]["expires_at"],
            }

    def end_login(self, token):
        with self.lock:
            grant = self.login_grants.pop(token, None)
            if grant is not None:
                grant["lease"].close()
            return {"revoked": True}

    def finish(self, scope, token, *, files=None, terminated=False):
        with self.lock:
            record = self._bound(scope, token)
            if terminated is not True:
                raise Conflict(
                    "Confirm task termination before returning a connection."
                )
            provider = record["intent"]["connection"]["provider"]
            new_digest = digest(canonical(files)) if files is not None else ""
            if (
                record.get("returned_digest")
                and record["returned_digest"] != new_digest
            ):
                raise Conflict("Connection renewal replay changed.")
            if record["state"] == "finished":
                if record.get("returned_digest", "") != new_digest:
                    raise Conflict("Connection completion replay changed.")
                return {"finished": True, "login_digest": new_digest}
            if provider in FILES and files is None:
                raise Conflict(
                    "Return the selected subscription login before releasing its fence."
                )
            if files is not None:
                bounded_login(provider, files)
                selected = record["intent"]["connection"]
                current = self._login(provider, selected["credential_id"])
                path = self._login_path(provider, selected["credential_id"])
                persisted = login_record(path, provider)
                new_account = account_fingerprint(provider, files)
                if persisted["account"] and persisted["account"] != new_account:
                    raise Rejected("Refreshed login differs from the selected account.")
                if provider == "codex" and (
                    current[".codex/auth.json"]["tokens"]["account_id"]
                    != files[".codex/auth.json"]["tokens"]["account_id"]
                    or not persisted["account"]
                    and new_account
                ):
                    raise Rejected("Refreshed login belongs to another account.")
                if provider == "claude" and files != current:
                    old = current.get(".claude.json", {}).get("oauthAccount", {})
                    new = files.get(".claude.json", {}).get("oauthAccount", {})
                    identity = {
                        key: old[key]
                        for key in ("accountUuid", "organizationUuid")
                        if old.get(key)
                    }
                    if not identity or any(
                        new.get(key) != value for key, value in identity.items()
                    ):
                        raise Rejected(
                            "Refreshed Claude login lacks the selected account identity; reconcile the original login."
                        )
                current_digest = digest(canonical(current))
                if current_digest not in {selected["login_digest"], new_digest}:
                    raise Conflict("Selected login changed during the operation.")
                persisted = {**persisted, "files": files}
                encoded_login_record(persisted)
                record["state"] = "returning"
                record["returned_digest"] = new_digest
                self._save(record)
                write_login_record(path, persisted)
            record.update(state="finished", returned_digest=new_digest)
            self._save(record)
            self._unlock_if_idle()
            return {"finished": True, "login_digest": new_digest}

    def close(self):
        self.browser_login.close()
        for token in tuple(self.login_grants):
            self.end_login(token)
        if self.login_lock is not None:
            self.login_lock.close()
            self.login_lock = None
        self.manager_lock.close()

    def reconcile(self):
        with self.lock:
            self._prune_login_grants()
            capabilities = None
            for path in self.directory.glob("*.json"):
                record = self._read(path.stem)
                if record["state"] == "finished":
                    continue
                if capabilities is None:
                    capabilities = self.worker.capabilities()
                terminated, reason = self._termination_observation(record, capabilities)
                if not terminated:
                    if reason and (
                        record["state"] != "revoked"
                        or record.get("recovery_reason") != reason
                    ):
                        record.update(state="revoked", recovery_reason=reason)
                        self._save(record)
                    continue
                provider = record["intent"]["connection"]["provider"]
                if provider in FILES:
                    selected = record["intent"]["connection"]
                    returned = record.get("returned_digest")
                    try:
                        persisted = digest(
                            canonical(self._login(provider, selected["credential_id"]))
                        )
                    except (OSError, ValueError, KeyError, TypeError):
                        persisted = None
                    if not returned or persisted != returned:
                        reason = "Verify the original subscription login return before releasing its fence."
                        if record.get("recovery_reason") != reason:
                            record.update(
                                state="revoked",
                                renewal_unverified=True,
                                recovery_reason=reason,
                            )
                            self._save(record)
                        continue
                record.update(
                    state="finished", returned_digest=record.get("returned_digest", "")
                )
                record.pop("recovery_reason", None)
                record.pop("renewal_unverified", None)
                self._save(record)
            self._unlock_if_idle()


class ConnectionServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address, connections, controller_token, worker_token, *, browser_key=None
    ):
        if (
            len(controller_token) < 32
            or len(worker_token) < 32
            or hmac.compare_digest(controller_token, worker_token)
        ):
            raise ValueError(
                "Use separate private controller and worker mediation credentials."
            )
        self.connections = connections
        self.controller_token, self.worker_token = controller_token, worker_token
        self.browser_key = browser_key
        super().__init__(address, ConnectionHandler)


class ConnectionHandler(BaseHTTPRequestHandler):
    server: ConnectionServer

    def log_message(self, *_args):
        pass

    def do_GET(self):
        expected = "Bearer " + self.server.controller_token
        if self.path != "/health" or not hmac.compare_digest(
            self.headers.get("Authorization", ""), expected
        ):
            self.send_error(403)
            return
        content = b'{"healthy":true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        try:
            self.connection.settimeout(10)
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get("Transfer-Encoding") or not 0 < length <= MAX_BODY:
                raise Rejected("Invalid mediation request size.")
            controller_paths = {
                "/v4/usage/read",
                "/v4/connections/admission",
                "/v4/connections/retention/candidates",
                "/v4/connections/retention/compact",
                "/v4/connections/status",
                "/v4/connections/prepare",
                "/v4/logins/begin",
                "/v4/logins/end",
            }
            browser = self.path.startswith(PREFIX)
            if browser:
                token = self.server.browser_key() if self.server.browser_key else ""
            else:
                token = (
                    self.server.controller_token
                    if self.path in controller_paths
                    else self.server.worker_token
                )
            if not token or not hmac.compare_digest(
                self.headers.get("Authorization", ""), "Bearer " + token
            ):
                raise Rejected("Mediation authentication failed.")
            body = self.rfile.read(length)
            if len(body) != length:
                raise Rejected("Incomplete mediation request.")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise Rejected("Invalid mediation request.")
            manager = self.server.connections
            if browser:
                result = manager.browser_login.request(
                    self.path.removeprefix(PREFIX), data
                )
            elif self.path == "/v4/connections/admission" and not data:
                result = manager.admission()
            elif self.path == "/v4/connections/retention/candidates" and set(data) == {
                "after",
            }:
                result = manager.retention_candidates(data["after"])
            elif self.path == "/v4/connections/retention/compact" and set(data) == {
                "after",
                "receipts",
            }:
                result = manager.compact_connections(**data)
            elif self.path == "/v4/usage/read" and set(data) == {
                "provider",
                "credential_id",
                "account",
            }:
                result = manager.usage(**data)
            elif self.path == "/v4/logins/begin" and set(data) == {"provider", "owner"}:
                result = manager.begin_login(**data)
            elif self.path == "/v4/logins/end" and set(data) == {"token"}:
                result = manager.end_login(data["token"])
            elif self.path == "/v4/connections/status" and set(data) in (
                {"provider", "credential_id"},
                {"provider", "credential_id", "account"},
            ):
                result = manager.status(**data)
            elif self.path == "/v4/connections/status" and set(data) == {
                "scope",
                "provider",
                "credential_id",
                "model",
            }:
                result = manager.completed_login(**data)
            elif self.path == "/v4/connections/prepare" and set(data) == {
                "scope",
                "connection",
                "model",
                "deadline",
            }:
                result = manager.prepare(
                    data["scope"],
                    data["connection"],
                    model=data["model"],
                    deadline=data["deadline"],
                )
            elif self.path == "/v4/connections/activate" and set(data) <= {
                "scope",
                "token",
                "model",
            }:
                result = manager.activate(
                    data["scope"], data.get("token", ""), model=data.get("model", "")
                )
            elif self.path == "/v4/connections/suspend" and set(data) == {
                "scope",
                "token",
            }:
                result = manager.suspend(data["scope"], data["token"])
            elif self.path == "/v4/connections/revoke" and set(data) == {
                "scope",
                "token",
            }:
                result = manager.revoke(data["scope"], data["token"])
            elif self.path == "/v4/connections/finish" and set(data) <= {
                "scope",
                "token",
                "files",
                "terminated",
            }:
                result = manager.finish(
                    data["scope"],
                    data["token"],
                    files=data.get("files"),
                    terminated=data.get("terminated", False),
                )
            else:
                raise Rejected("Unsupported mediation operation.")
            content = canonical(result)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        except (OSError, ValueError, KeyError, TypeError):
            if not self.path.startswith(PREFIX):
                self.send_error(
                    409,
                    "Connection operation rejected; reconcile the original operation.",
                )
                return
            self.send_response(409)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()


class MediationClient:
    def __init__(self, origin, token, *, timeout=30):
        parsed = urllib.parse.urlsplit(origin)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"runner", "127.0.0.1", "localhost"}
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise Rejected("Choose the registered private runner mediation origin.")
        if len(token) < 32:
            raise Rejected("Private mediation authentication is missing.")
        self.origin, self.token, self.timeout = origin.rstrip("/"), token, timeout
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )

    def request(self, path, data=None):
        if not path.startswith(
            ("/v4/connections/", "/v4/logins/", "/v4/usage/", PREFIX, "/health")
        ):
            raise Rejected("Unknown mediation route.")
        request = urllib.request.Request(
            self.origin + path,
            data=canonical(data) if data is not None else None,
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
            },
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                content = response.read(MAX_BODY + 1)
                if len(content) > MAX_BODY:
                    raise Rejected("Mediation response exceeds its bound.")
                result = json.loads(content)
                if not isinstance(result, dict):
                    raise Rejected("Mediation returned an invalid response.")
                return result
        except urllib.error.HTTPError as exc:
            exc.close()
            raise Conflict(
                "Mediation outcome is uncertain; reconcile the original operation."
            ) from None
        except (OSError, ValueError, urllib.error.URLError):
            raise Conflict(
                "Mediation outcome is uncertain; reconcile the original operation."
            ) from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, _request, _file, _code, _message, _headers, _url):
        return None


class CompactClient:
    def __init__(self, worker, origin, token, *, directory=None):
        self.worker = worker
        self.mediation = MediationClient(origin, token)
        root = (
            directory
            or Path(os.environ["VIBERR_RUNNER_STATE_DIR"]) / "connection-inputs"
        )
        self.directory = Path(root)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        self.compact = True
        self.integrated = False

    def __getattr__(self, name):
        return getattr(self.worker, name)

    def capabilities(self):
        capabilities = self.worker.capabilities()
        try:
            admission = self.mediation.request("/v4/connections/admission", {})
        except Conflict:
            admission = {"reason": "Runner connection reconciliation is unavailable."}
        if admission.get("ready") is not True:
            reason = (
                admission.get("reason") or "Runner connection admission is uncertain."
            )
            if admission.get("operation_id"):
                reason += " Operation " + admission["operation_id"] + "."
            return {
                **capabilities,
                "connection_hold": reason,
            }
        return capabilities

    def request(self, path, data=None):
        if path.startswith("/v3/logins/"):
            parts = path.split("/")
            if len(parts) != 5 or data is not None and set(data) != {"account"}:
                raise Rejected("Select a subscription login.")
            return self.mediation.request(
                "/v4/connections/status",
                {"provider": parts[3], "credential_id": int(parts[4]), **(data or {})},
            )
        return self.worker.request(path, data)

    def completed_login(self, scope, *, provider, credential_id, model):
        return self.mediation.request(
            "/v4/connections/status",
            {
                "scope": scope,
                "provider": provider,
                "credential_id": credential_id,
                "model": model,
            },
        )

    def prepare(self, manifest):
        operation_id = identifier(manifest.get("operation_id"))
        path = self.directory / (operation_id + ".json")
        if path.exists() and bounded_json(path) != manifest:
            raise Conflict("Native connection manifest changed during replay.")
        durable(path, canonical(manifest))
        return self.worker.prepare(manifest)

    def supply_secret(self, operation_id, secret):
        manifest = bounded_json(self.directory / (identifier(operation_id) + ".json"))
        binding = self.worker.request(
            f"/v4/operations/{operation_id}/connection-binding"
        )
        scope = checked_scope(binding["scope"])
        if any(
            scope[key] != manifest[key] for key in ("source_digest", "context_digest")
        ):
            raise Conflict(
                "Worker connection input differs from the prepared native task."
            )
        envelope = self.mediation.request(
            "/v4/connections/prepare",
            {
                "scope": scope,
                "connection": json.loads(secret),
                "model": binding["model"],
                "deadline": datetime.fromisoformat(manifest["deadline"]).timestamp(),
            },
        )
        return self.worker.supply_secret(operation_id, canonical(envelope).decode())


def _controller_identity():
    os.setgroups([])
    os.setgid(10001)
    os.setuid(10001)


def prepare_state_directory(state):
    state = Path(state).absolute()
    if state.resolve() != state:
        raise Rejected("Runner state path cannot contain links.")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(state, flags)
    try:
        os.fchmod(descriptor, 0o700)
        os.fchown(descriptor, 10001, 10001)
    finally:
        os.close(descriptor)


def controller_environment(state, token_path, profile_path):
    names = {
        "PATH",
        "VIBERR_URL",
        "VIBERR_RUNNER_STATE_DIR",
        "VIBERR_RUNNER_API_TOKEN_FILE",
        "VIBERR_EXECUTOR_URL",
        "VIBERR_EXECUTOR_TOKEN_FILE",
        "VIBERR_RUNTIME_PROTOCOL",
        MEMORY_SETTING,
    }
    return {
        **{key: value for key, value in os.environ.items() if key in names},
        "HOME": str(state),
        "VIBERR_MEDIATION_URL": "http://127.0.0.1:8792",
        "VIBERR_MEDIATION_CONTROLLER_TOKEN_FILE": str(token_path),
        "VIBERR_VALIDATION_PROFILE_FILE": str(profile_path),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["serve", "health"], default="serve", nargs="?"
    )
    args = parser.parse_args()
    if os.environ.get("VIBERR_RUNTIME_PROTOCOL") != "compact-worker-v1":
        raise Rejected(
            "Runner connection mediation requires the dedicated compact worker."
        )
    state = Path(os.environ.get("VIBERR_RUNNER_STATE_DIR", "/var/lib/viberr"))
    token_path = state / "mediation-controller-token"
    if args.action == "health":
        result = MediationClient(
            "http://127.0.0.1:8792", token_path.read_text().strip()
        ).request("/health")
        if result.get("healthy") is not True:
            raise SystemExit("Runner mediation is unhealthy.")
        return
    from contextlib import ExitStack
    from viberr_executor.client import Client
    from viberr_executor.proxy import Handler as ProxyHandler, Proxy
    from viberr_executor.ollama_relay import Handler as RelayHandler, Relay

    os.umask(0o077)
    prepare_state_directory(state)
    if not token_path.exists():
        durable(token_path, secrets.token_urlsafe(48).encode())
    os.chown(token_path, 10001, 10001)
    controller_token = token_path.read_text().strip()
    from viberr_executor.control_token import read_control_token

    worker_token = read_control_token(os.environ["VIBERR_MEDIATION_TOKEN_FILE"])
    worker_origin = os.environ["VIBERR_EXECUTOR_URL"]
    executor_token = read_control_token(os.environ["VIBERR_EXECUTOR_TOKEN_FILE"])
    worker = Client(worker_origin, executor_token)
    manager = CompactConnections(
        state / "connections",
        worker,
        retention_worker=Client(worker_origin, executor_token, timeout=5),
    )
    capabilities = worker.capabilities()
    from viberr_executor.validation_profile import ValidationProfile

    profile = ValidationProfile.parse(capabilities.get("validation_profile"))
    if capabilities.get(
        "runtime"
    ) != "compact-worker-v1" or profile.image != os.environ.get(
        "VIBERR_WORKER_IMAGE_ID"
    ):
        raise Rejected(
            "Registered validation tools differ from the selected compact worker image."
        )
    profile_path = state / "validation-profile.json"
    durable(profile_path, canonical(profile.data()))
    os.chown(profile_path, 10001, 10001)
    stop = threading.Event()

    def browser_key():
        token = getenv("VIBERR_RUNNER_API_TOKEN")
        journal = private_json(state / "journal.json", owner=10001)
        controller_secret = journal.get("controller_secret", "")
        if not token or not FINGERPRINT.fullmatch(controller_secret):
            return ""
        return authorization_key(
            token, journal["runner_id"], digest(controller_secret.encode())
        )

    with ExitStack() as stack:
        server = stack.enter_context(
            ConnectionServer(
                ("0.0.0.0", 8792),
                manager,
                controller_token,
                worker_token,
                browser_key=browser_key,
            )
        )
        proxy = stack.enter_context(Proxy(("0.0.0.0", 3128), ProxyHandler))
        denied = set()
        for host in ("app", "postgres", "runner", "worker"):
            try:
                denied.update(
                    item[4][0]
                    for item in socket.getaddrinfo(host, None, socket.AF_INET)
                )
            except OSError:
                pass
        proxy.hosts = set(PACKAGE_HOSTS).union(TOOL_RESOLUTION_HOSTS, *HOSTS.values())
        proxy.denied = denied
        proxy.authorize = lambda token, host: manager.grant(token, host=host)
        relay = stack.enter_context(Relay(("0.0.0.0", 3130), RelayHandler))
        relay.select_connection = manager.relay
        relay.denied = denied
        for service in (server, proxy, relay):
            threading.Thread(target=service.serve_forever, daemon=True).start()
        controller = subprocess.Popen(
            ["python", "-I", "-m", "viberr_runner"],
            cwd="/opt/executor",
            env=controller_environment(state, token_path, profile_path),
            preexec_fn=_controller_identity,
            start_new_session=True,
        )
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: stop.set())
        try:
            next_reconcile = 0.0
            while not stop.wait(0.5):
                if controller.poll() is not None:
                    raise RuntimeError("Controller exited; restart the runner.")
                manager.browser_login.update()
                if time.monotonic() >= next_reconcile:
                    try:
                        manager.reconcile()
                    except ExecutorUnavailable:
                        pass
                    next_reconcile = time.monotonic() + 5
        finally:
            if controller.poll() is None:
                os.killpg(controller.pid, signal.SIGTERM)
                try:
                    controller.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(controller.pid, signal.SIGKILL)
                    controller.wait()
            for service in (server, proxy, relay):
                service.shutdown()
            manager.close()


if __name__ == "__main__":
    main()

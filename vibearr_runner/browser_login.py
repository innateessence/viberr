"""Keep the short-lived browser exchange and its process lease on the runner."""

import fcntl
import math
import os
from pathlib import Path
import shutil
from subprocess import TimeoutExpired
import tempfile

from vibearr_executor.contracts import Conflict, Rejected, canonical, digest, identifier
from vibearr_executor.managed_login import (
    WrongAccount,
    account_fingerprint,
    collect_authorized,
    login_disconnected,
    login_record,
    matching_local_connections,
    remove_login,
    save_login,
)
from vibearr_executor.provider_login import ProviderLogin
from vibearr_executor.worker import task_pids

from .login_protocol import FINGERPRINT, LIFETIME


class BrowserLogin:
    def __init__(self, manager, *, work=Path("/login-work"), launch=ProviderLogin):
        self.manager, self.work, self.launch = manager, work, launch
        self.scope = None
        self.lease = self.process = self.home = self.grant = None
        self.candidate = None
        self.cleanup_state = ""
        self.result = {"state": "expired"}

    def _lease(self):
        if (
            self.manager.login_lock is not None
            or (self.manager.login_root / "execution-lease.json").exists()
        ):
            raise Conflict("Active work owns the runner.")
        stream = (self.manager.login_root / "execution.lock").open("a")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            raise Conflict("Active work or login owns the runner.") from None
        if task_pids():
            stream.close()
            raise Conflict(
                "A prior login process must be cleaned up before proceeding."
            )
        return stream

    def _finish(self, state):
        if self.grant:
            self.manager.end_login(self.grant["token"])
            self.grant = None
        try:
            if self.process:
                self.process.close()
                self.process = None
            if self.home:
                shutil.rmtree(self.home)
                self.home = None
        except (OSError, TimeoutExpired):
            self.cleanup_state = state
            self.candidate = None
            self.result = {"state": "cleanup_pending"}
            return
        if self.lease:
            self.lease.close()
            self.lease = None
        self.candidate = None
        self.cleanup_state = ""
        self.result = {"state": state}

    def update(self):
        with self.manager.lock:
            if self.lease is None:
                return
            if self.cleanup_state:
                self._finish(self.cleanup_state)
                return
            if self.manager.now() >= self.scope["expires_at"]:
                self._finish("expired")
                return
            if self.process is None:
                return
            try:
                self.process.update()
                if self.process.outcome is False:
                    self._finish("failed")
                elif self.process.outcome is True:
                    self.process.close()
                    self.process = None
                    self.candidate = collect_authorized(
                        self.scope["provider"], self.home
                    )
                    self.result = {"state": "ready"}
                elif self.process.submitted:
                    self.result = {"state": "authorizing"}
                elif self.process.response:
                    self.result = {"state": "challenge", **self.process.response}
            except (OSError, ValueError, KeyError, TypeError, TimeoutExpired):
                self._finish("failed")

    def close(self):
        with self.manager.lock:
            self._finish("expired")

    def request(self, action, data):
        with self.manager.lock:
            self.update()
            return self._request(action, data)

    def _account_result(self, state, provider, account):
        return {
            "state": state,
            "account": account,
            "matches": matching_local_connections(
                self.manager.login_root, provider, account
            ),
        }

    def _request(self, action, data):
        provider, credential_id = data["provider"], data["credential_id"]
        path = self.manager._login_path(provider, credential_id)
        identity = {"provider", "credential_id"}
        if action == "inspect" and set(data) == identity:
            record = login_record(path, provider)
            available = record["files"] is not None and not login_disconnected(
                path, record["changed_at"]
            )
            return {
                **self._account_result(
                    "connected" if available else "disconnected",
                    provider,
                    record["account"],
                ),
                "cli_at": record["changed_at"] if not record["receipt"] else 0,
            }
        if action == "disconnect" and set(data) in (
            identity | {"before", "permanent"},
            identity | {"before", "permanent", "remove"},
        ):
            remove = data.get("remove", True)
            if (
                type(data["before"]) not in {int, float}
                or not math.isfinite(data["before"])
                or type(data["permanent"]) is not bool
                or type(remove) is not bool
            ):
                raise Rejected("Disconnect requires the original revocation time.")
            self.manager.revoke_login(
                provider,
                credential_id,
                before=data["before"],
                permanent=data["permanent"],
            )
            if (
                self.scope
                and all(data[key] == self.scope[key] for key in identity)
                and (
                    data["permanent"]
                    or self.scope["expires_at"] - LIFETIME <= data["before"]
                )
            ):
                self._finish("cancelled")
            if not remove:
                return {"state": "cleanup_pending"}
            with self._lease():
                remove_login(
                    path, provider, before=None if data["permanent"] else data["before"]
                )
            return {"state": "disconnected"}
        if action not in {"start", "status", "cancel", "submit", "commit"}:
            raise Rejected("Unsupported subscription operation.")
        extras = (
            {"code"}
            if action == "submit"
            else {"approved_account"} if action == "commit" else set()
        )
        scope = {key: value for key, value in data.items() if key not in extras}
        if (
            set(scope)
            != identity
            | {
                "operation",
                "session",
                "runner",
                "version",
                "expires_at",
                "account",
            }
            or set(data) != set(scope) | extras
        ):
            raise Rejected("Invalid subscription operation.")
        identifier(scope["operation"])
        if (
            not FINGERPRINT.fullmatch(scope["session"])
            or scope["account"]
            and not FINGERPRINT.fullmatch(scope["account"])
            or type(scope["runner"]) is not int
            or type(scope["version"]) is not int
            or type(scope["expires_at"]) not in {int, float}
        ):
            raise Rejected("Invalid subscription operation scope.")
        if login_disconnected(path, scope["expires_at"] - LIFETIME):
            if self.scope == scope:
                self._finish("cancelled")
            return {"state": "expired"}
        record = login_record(path, provider)
        if (
            record["receipt"] == digest(canonical(scope))
            and record["files"] is not None
        ):
            if action == "commit" and data["approved_account"] != record["account"]:
                raise Rejected("Subscription identity changed before approval.")
            return self._account_result("connected", provider, record["account"])
        if self.scope != scope:
            if action != "start":
                return {"state": "expired"}
            if not 0 < scope["expires_at"] - self.manager.now() <= LIFETIME:
                raise Rejected("Subscription operation is expired.")
            return self._start(scope)
        if action == "cancel":
            self._finish("cancelled")
        if action == "submit":
            if not self.process or self.result["state"] != "challenge":
                raise Conflict("The authorization code is no longer required.")
            self.process.submit(data["code"])
            self.result = {"state": "authorizing"}
        if action in {"status", "commit"} and self.candidate is not None:
            account = account_fingerprint(provider, self.candidate)
            if not account or (
                record["account"] == "unverified"
                or record["files"] is not None
                and not record["account"]
            ):
                self._finish("unverified_account")
                return self.result
            if any(
                pin and account != pin for pin in (record["account"], scope["account"])
            ):
                self._finish("wrong_account")
                return self.result
            if action == "status":
                return self._account_result("candidate", provider, account)
            if data["approved_account"] != account:
                raise Rejected("Subscription identity changed before approval.")
            return self._commit(scope, account)
        return self.result

    def _start(self, scope):
        self.lease = self._lease()
        self.scope = scope
        self.result = {"state": "starting"}
        try:
            self.grant = self.manager.begin_login(
                scope["provider"], until=scope["expires_at"], stream=self.lease
            )
            self.home = Path(tempfile.mkdtemp(prefix="browser-", dir=self.work))
            os.chown(self.home, 1000, 1000)
            proxy = "http://grant:" + self.grant["token"] + "@127.0.0.1:3128"
            self.process = self.launch(scope["provider"], self.home, proxy)
        except (OSError, ValueError):
            self._finish("failed")
            raise
        return self.result

    def _commit(self, scope, account):
        try:
            save_login(
                scope["provider"],
                scope["credential_id"],
                self.candidate,
                root=self.manager.login_root,
                receipt=digest(canonical(scope)),
                expected=account,
                started_at=scope["expires_at"] - LIFETIME,
            )
        except WrongAccount:
            self._finish("wrong_account")
            return self.result
        except ValueError:
            self._finish("failed")
            return self.result
        self._finish("connected")
        return self._account_result("connected", scope["provider"], account)

import secrets
import time
from typing import Any
from uuid import UUID

from .client import ConflictError, NotFoundError
from .journal import Journal, JournalError
from .processes import ProcessTracker
from .context import check_deadline


class ReconciliationRequired(JournalError):
    pass


class DurableClient:
    def __init__(self, client, journal: Journal, state: dict[str, Any]):
        self.client, self.journal, self.state = client, journal, state

    def __getattr__(self, name):
        return getattr(self.client, name)

    def recover(self, *, timeout=None, checkpoint=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        operation = self.state.get("request")
        if not operation or operation.get("status") == "received":
            return
        body = operation["payload"]
        run_id = operation["path"].split("/")[5]
        lookup = f"/api/v1/runner/runs/{run_id}/operations/{body['operation_id']}/"
        try:
            limits = self._limits(deadline, checkpoint)
            result = self.client.request("GET", lookup, **limits)["response"]
        except NotFoundError:
            limits = self._limits(deadline, checkpoint)
            result = self.client.request("POST", operation["path"], body, **limits)
        operation.update({"status": "received", "response": result})
        self.journal.save(self.state)

    def _limits(self, deadline, checkpoint):
        remaining = check_deadline(deadline, checkpoint)
        limits = {}
        if remaining is not None:
            limits["timeout"] = remaining
        if checkpoint is not None:
            limits["checkpoint"] = checkpoint
        return limits

    def request(self, method, path, payload=None, *, timeout=None, checkpoint=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        limits = self._limits(deadline, checkpoint)
        endpoint = path.rstrip("/").split("/")[-1]
        durable = endpoint in {
            "contexts",
            "plans",
            "progress",
            "artifacts",
        }
        if method != "POST" or not durable:
            return self.client.request(method, path, payload, **limits)
        previous = self.state.get("request")
        if previous:
            same_id = previous["payload"].get("operation_id") == (payload or {}).get(
                "operation_id"
            )
            if same_id:
                if previous["path"] != path or previous["payload"] != payload:
                    raise ReconciliationRequired(
                        "Operation ID was reused with different request content."
                    )
                self.recover(**self._limits(deadline, checkpoint))
                return previous["response"]
            if previous["status"] != "received":
                self.recover(**self._limits(deadline, checkpoint))
                raise ReconciliationRequired(
                    "Recovered the previous metadata operation; acknowledge it before another mutation."
                )
            self.state["request"] = None
        if not isinstance(payload, dict) or "operation_id" not in payload:
            raise ReconciliationRequired(
                "Metadata mutation needs a durable operation ID."
            )
        self.state["request"] = {"path": path, "payload": payload, "status": "pending"}
        self.journal.save(self.state)
        result = self.client.request(
            method, path, payload, **self._limits(deadline, checkpoint)
        )
        self.state["request"].update({"status": "received", "response": result})
        self.journal.save(self.state)
        return result


class RecoveryCoordinator:
    def __init__(self, client, journal, gates, *, check_shutdown=lambda: None):
        self.client, self.journal, self.gates = client, journal, gates
        self.check_shutdown = check_shutdown

    def request(self, *args):
        self.check_shutdown()
        return self.client.request(*args)

    def remote_run(self, run_id):
        self.check_shutdown()
        return self.client.reconcile(run_id)

    def bind(self, state):
        secret = state.get("controller_secret")
        if secret is None:
            if state.get("remote_active_run_id") or state.get("run"):
                raise ReconciliationRequired(
                    "Owned work has no local volume proof; operator recovery is required."
                )
            secret = secrets.token_hex(32)
            state["controller_secret"] = secret
            self.journal.save(state)
        if not isinstance(secret, str) or len(secret) != 64:
            raise ReconciliationRequired("Invalid private controller proof.")
        self.client.controller_secret = secret
        try:
            self.request("POST", "/api/v1/runner/controller/", {})
        except ConflictError:
            from .controller import OwnershipLost

            raise OwnershipLost(
                "Controller proof no longer owns this runner identity."
            ) from None

    def reconcile(self, state):
        ProcessTracker(self.journal, state).recover()
        operation = state.get("operation")
        local = state.get("run")
        remote_id = state.get("remote_active_run_id")
        pending_claim = state.get("gates", {}).get("pending_claim")
        if pending_claim and not operation and not local:
            pending_id = pending_claim["run_id"]
            try:
                result = self.remote_run(pending_id)
            except NotFoundError:
                if remote_id:
                    raise ReconciliationRequired(
                        "Unknown remote claim conflicts with original accounting."
                    ) from None
                self.gates.abandon_claim(state, pending_id)
            else:
                self.accept_claim(state, result)
                local = state.get("run")
        if operation and operation["kind"] == "claim":
            run_id = str(UUID(operation["run_id"]))
            try:
                result = self.remote_run(run_id)
            except NotFoundError:
                if remote_id:
                    raise ReconciliationRequired(
                        "Remote owned work conflicts with the pending claim."
                    ) from None
                from .backend_registry import BackendRegistry

                self.check_shutdown()
                configuration = self.client.configuration()
                scoped = configuration.get("schema_version") == 2
                if scoped and configuration["revision"] != operation["payload"].get(
                    "configuration_revision"
                ):
                    self.seal_pending_claim(state, run_id, configuration["revision"])
                    return state.get("run")
                accounts = (
                    [*configuration["accounts"], *pending_claim.get("accounts", [])]
                    if pending_claim
                    else configuration["accounts"]
                )
                selected = (
                    pending_claim.get("accounts", [])
                    if scoped and pending_claim
                    else None
                )
                adapters = BackendRegistry(queue_client=self.client).usage_adapters(
                    accounts
                )
                for key, adapter in adapters.items():
                    self.gates.adapters.setdefault(key, adapter)
                from .controller import processing_configuration

                decision = self.gates.evaluate(
                    processing_configuration(configuration),
                    state,
                    checkpoint="claim",
                    retry_claim_id=run_id,
                    selected_accounts=selected,
                )
                self.check_shutdown()
                self.client.gate_report(decision.report_data())
                if not decision.allowed or not self.gates.current(decision):
                    if scoped:
                        self.seal_pending_claim(
                            state, run_id, configuration["revision"]
                        )
                        return state.get("run")
                    raise ReconciliationRequired(
                        "Pending claim retry is blocked by current processing gates."
                    ) from None
                result = self.request(
                    "POST", "/api/v1/runner/runs/claim/", operation["payload"]
                )
            self.accept_claim(state, result)
            local = state.get("run")
        if remote_id and (not local or local["run"]["id"] != remote_id):
            from .controller import OwnershipLost

            raise OwnershipLost(
                "Remote owned work has no matching local journal; operator recovery is required."
            )
        if not local:
            return None
        run_id = local["run"]["id"]
        remote = self.remote_run(run_id)
        if remote["run"]["state"] == "obsolete":
            from .controller import OwnershipLost

            state["reconciliation_required"] = (
                "Ownership is obsolete; execution is fenced."
            )
            self.journal.save(state)
            raise OwnershipLost(state["reconciliation_required"])
        if remote["run"]["state"] == "completed":
            if remote.get("item") and local.get("item", {}).get("claim_token"):
                remote["item"]["claim_token"] = local["item"]["claim_token"]
            state["run"] = remote
            state["remote_active_run_id"] = None
            if state.get("gates", {}).get("owned_run_id") == run_id:
                self.gates.complete_run(state, run_id)
            self.journal.save(state)
            return remote
        if remote["run"]["state"] != "active":
            raise ReconciliationRequired("Unexpected remote run state.")
        token = local.get("item", {}).get("claim_token")
        if not token:
            raise ReconciliationRequired(
                "Local claim proof is missing; do not recover a token from the server."
            )
        remote["item"]["claim_token"] = token
        state["run"] = remote
        state["remote_active_run_id"] = run_id
        if state.get("native"):
            if state["native"].get("run_id") != run_id:
                raise ReconciliationRequired("Native recovery belongs to another run.")
            self.journal.save(state)
            return remote
        self.journal.save(state)
        return remote

    def seal_pending_claim(self, state, run_id, revision):
        # Lock and settle the original ID without letting this recovery request select work.
        payload = {
            "run_id": run_id,
            "configuration_revision": revision,
            "project_ids": [],
            "review_project_ids": [],
            "analysis_project_ids": [],
        }
        try:
            result = self.request("POST", "/api/v1/runner/runs/claim/", payload)
        except ConflictError:
            try:
                result = self.remote_run(run_id)
            except NotFoundError:
                raise ReconciliationRequired(
                    "Pending claim could not be sealed; retain its original accounting."
                ) from None
        self.accept_claim(state, result)

    def accept_claim(self, state, result):
        from .gates import effective_account

        run = result["run"]
        run_id = run["id"]
        if run["state"] == "active":
            if not result.get("item", {}).get("claim_token"):
                result = self.request(
                    "POST", f"/api/v1/runner/runs/{run_id}/claim/", {}
                )
            state["run"] = result
            state["remote_active_run_id"] = run_id
            account = effective_account(
                run.get("configuration_snapshot", {}).get("effective", {})
            )
            self.gates.record_claim(state, run_id, account)
        elif run["state"] == "empty":
            pending = state["gates"].get("pending_claim")
            if pending and pending["run_id"] == run_id:
                state["operation"] = None
                self.gates.abandon_claim(state, run_id)
            elif operation := state.get("operation"):
                if operation["run_id"] != run_id:
                    raise ReconciliationRequired(
                        "Empty claim accounting does not match."
                    )
        else:
            raise ReconciliationRequired(
                "Claim result is neither owned work nor empty."
            )
        state["operation"] = None
        self.journal.save(state)

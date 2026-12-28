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


def verify_claim_identity(saved, current):
    if any(
        saved.get(key) != current.get(key)
        for key in (
            "id",
            "item_id",
            "created_at",
            "configuration_revision",
            "configuration_snapshot",
        )
    ):
        raise ReconciliationRequired("Owned claim identity or configuration changed.")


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
                self.seal_pending_claim(state, run_id)
                return state.get("run")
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
        verify_claim_identity(local["run"], remote["run"])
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

    def seal_pending_claim(self, state, run_id):
        # Lock and settle the original ID without letting this recovery request select work.
        payload = {"run_id": run_id, "settle_empty": True}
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
        from .gates import account_key, effective_account
        from .shared_dispatch import (
            TaskSelection,
            factory_enabled,
            pinned_account,
            routed_fix,
            task_route,
            workflow_of_snapshot,
        )

        run = result["run"]
        run_id = run["id"]
        operation = state.get("operation") or {}
        pending = state["gates"].get("pending_claim") or {}
        if (operation or pending) and run_id != (operation or pending)["run_id"]:
            raise ReconciliationRequired(
                "Claim response differs from the original run identity."
            )
        if run["state"] == "active":
            expected = operation.get("payload", {})
            snapshot = run.get("configuration_snapshot", {})
            account = effective_account(snapshot.get("effective", {}))
            saved = state.get("run")
            if saved:
                verify_claim_identity(saved["run"], run)
            if "profile_id" in expected:
                if (
                    type(run.get("item_id")) is not int
                    or run["item_id"] != expected["item_id"]
                    or type(snapshot.get("runner_configuration_id")) is not int
                    or snapshot.get("runner_configuration_id") != expected["profile_id"]
                    or snapshot.get("turn")
                    != ("drain" if expected["drain"] else "ordinary")
                    or pending
                    and (
                        snapshot.get("revision")
                        != pending.get("configuration_revision")
                        or account is None
                        or not any(
                            account_key(value) == account_key(account)
                            for value in pending["accounts"]
                        )
                    )
                ):
                    raise ReconciliationRequired(
                        "Claim response differs from the selected item, profile or account."
                    )
            selection = TaskSelection.restore(pending.get("selection"))
            if selection is not None:
                references = snapshot.get("credential_references", [])
                effective = snapshot.get("effective", {})
                actual = pinned_account(task_route(effective, "native"), references)
                review = (
                    pinned_account(task_route(effective, "review"), references)
                    if routed_fix(snapshot)
                    else None
                )
                if (
                    type(run.get("item_id")) is not int
                    or run["item_id"] != selection.item_id
                    or type(snapshot.get("runner_configuration_id")) is not int
                    or snapshot["runner_configuration_id"] != selection.profile_id
                    or type(snapshot.get("project_id")) is not int
                    or snapshot["project_id"] != selection.project_id
                    or snapshot.get("revision") != selection.profile_revision
                    or workflow_of_snapshot(snapshot) != selection.workflow
                    or actual != selection.account
                    or selection.workflow == "triage"
                    and (
                        not isinstance(snapshot.get("triage"), dict)
                        or type(snapshot.get("access_version")) is not int
                    )
                    or routed_fix(snapshot) != (selection.review_account is not None)
                    or review != selection.review_account
                    or routed_fix(snapshot)
                    and (
                        not factory_enabled(effective)
                        or {account_key(value) for value in pending["accounts"]}
                        != {account_key(value) for value in selection.accounts}
                    )
                ):
                    raise ReconciliationRequired(
                        "Claim response differs from the selected project, workflow, account or model."
                    )
            elif ("selection" in pending or "profile_id" in expected) and not saved:
                raise ReconciliationRequired(
                    "The pending claim has no exact task route; retain the original claim for reconciliation."
                )
            if not result.get("item", {}).get("claim_token"):
                result = self.request(
                    "POST", f"/api/v1/runner/runs/{run_id}/claim/", {}
                )
                verify_claim_identity(run, result["run"])
            state["run"] = result
            state["remote_active_run_id"] = run_id
            self.gates.record_claim(
                state, run_id, None if routed_fix(snapshot) else account
            )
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

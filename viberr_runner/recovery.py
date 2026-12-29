import secrets
import time
from typing import Any
from uuid import UUID

from .client import ConflictError, NotFoundError
from .journal import Journal, JournalError
from .native_contract import (
    ARTIFACT_KINDS,
    NativeContractError,
    canonical,
    digest,
    identifier,
    sha,
    timestamp,
)
from .processes import ProcessTracker
from .reference_docs import frozen_instruction_texts, withheld_catalog_snapshot
from .context import check_deadline


class ReconciliationRequired(JournalError):
    pass


def private_instruction_claim(claim):
    run, item = claim.get("run", {}), claim.get("item")
    snapshot = run.get("configuration_snapshot")
    item_id = run.get("item_id")
    return (
        isinstance(snapshot, dict)
        and type(item_id) is int
        and item_id > 0
        and isinstance(item, dict)
        and type(item.get("id")) is int
        and item["id"] == item_id
        and item.get("source") in ("manual", "github")
        and snapshot.get("execution_kind") == "native"
        and snapshot.get("fix_intent") == "private"
        and snapshot.get("workflow") != "triage"
        and not {
            "documentation_urls",
            "documentation_access_version",
            "followup",
            "review",
            "analysis",
            "triage",
        }.intersection(snapshot)
    )


def _matches_completed_followup_projection(saved, current, recorded, remote):
    if (
        saved.get("state") != "completed"
        or current.get("state") != "completed"
        or saved.get("finish_digest") != current.get("finish_digest")
        or saved.get("finished_at") != current.get("finished_at")
        or not isinstance(recorded, dict)
        or not isinstance(remote, dict)
        or recorded.get("execution_kind") != "native"
        or not isinstance(recorded.get("execution_policy"), dict)
    ):
        return False
    baseline = recorded.get("automatic_followup_baseline")
    if not isinstance(baseline, dict) or set(baseline) != {
        "run_id",
        "digest",
        "proposal",
    }:
        return False

    from .automatic import AutomaticChecksError, automatic_project, baseline_digest
    from .delivery import DeliveryError
    from .followup import validate_followup

    try:
        run_id = identifier(saved.get("id"))
        sha(saved.get("finish_digest"))
        timestamp(saved.get("finished_at"))
        original = identifier(baseline["run_id"])
        previous = validate_followup(recorded.get("followup"))["run_id"]
        if run_id in {original, previous} or not automatic_project(recorded):
            return False
        projection = {
            **recorded,
            "automatic_followup_baseline": {
                "run_id": original,
                "digest": baseline["digest"],
            },
        }
        return (
            canonical(remote) == canonical(projection)
            and baseline_digest(baseline["proposal"]) == baseline["digest"]
        )
    except (AutomaticChecksError, DeliveryError, NativeContractError):
        return False


def verify_claim_identity(saved, current, *, saved_item=None, current_item=None):
    if any(
        saved.get(key) != current.get(key)
        for key in (
            "id",
            "item_id",
            "created_at",
            "configuration_revision",
        )
    ):
        raise ReconciliationRequired("Owned claim identity or configuration changed.")
    recorded = saved.get("configuration_snapshot")
    remote = current.get("configuration_snapshot")
    if (
        "documentation_catalog_withheld" not in saved
        and "documentation_catalog_withheld" not in current
    ):
        if recorded != remote and not _matches_completed_followup_projection(
            saved, current, recorded, remote
        ):
            raise ReconciliationRequired(
                "Owned claim identity or configuration changed."
            )
        return current

    private_instructions = (
        private_instruction_claim({"run": saved, "item": saved_item})
        and private_instruction_claim({"run": current, "item": current_item})
        and saved_item["source"] == current_item["source"]
    )

    def catalog_binding(run, snapshot):
        if not isinstance(snapshot, dict):
            raise ReconciliationRequired("Owned documentation approval changed.")
        catalog = (
            type(snapshot.get("documentation_access_version")) is int
            and snapshot.get("issue_intake_required") is True
        )
        if not (catalog or private_instructions):
            raise ReconciliationRequired("Owned documentation approval changed.")
        projected = withheld_catalog_snapshot(snapshot)
        if "documentation_catalog_withheld" in run:
            try:
                mark = sha(run["documentation_catalog_withheld"])
            except NativeContractError:
                raise ReconciliationRequired(
                    "Owned documentation approval binding is invalid."
                ) from None
            if snapshot != projected:
                raise ReconciliationRequired(
                    "Withheld documentation approval contains URL or instruction data."
                )
            return mark, projected
        if catalog:
            urls = snapshot.get("documentation_urls")
            if not isinstance(urls, list) or not urls:
                raise ReconciliationRequired("Owned documentation approval changed.")
        elif not frozen_instruction_texts(snapshot):
            raise ReconciliationRequired(
                "Owned run has no frozen instructions to withhold."
            )
        return digest(snapshot), projected

    pinned = catalog_binding(saved, recorded)
    if pinned != catalog_binding(current, remote):
        raise ReconciliationRequired(
            "Owned documentation approval or configuration changed."
        )
    mark, safe_snapshot = pinned
    return {
        **current,
        "configuration_snapshot": safe_snapshot,
        "documentation_catalog_withheld": mark,
    }


def documentation_claim(claim):
    run = claim.get("run", {})
    snapshot = run.get("configuration_snapshot", {})
    if (
        claim.get("item", {}).get("source") != "github"
        or snapshot.get("execution_kind") != "native"
        or snapshot.get("issue_intake_required") is not True
        or type(snapshot.get("documentation_access_version")) is not int
        or snapshot.get("workflow") == "triage"
        or any(key in snapshot for key in ("followup", "triage", "review", "analysis"))
    ):
        return False
    if "documentation_catalog_withheld" in run:
        try:
            sha(run["documentation_catalog_withheld"])
        except NativeContractError:
            return False
        return snapshot == withheld_catalog_snapshot(snapshot)
    urls = snapshot.get("documentation_urls")
    return isinstance(urls, list) and bool(urls)


def native_artifact_request(run_id, claim_token, record):
    return f"/api/v1/runner/runs/{run_id}/artifacts/", {
        "operation_id": record["operation_id"],
        "claim_token": claim_token,
        "kind": record["kind"],
        "data": record["payload"],
    }


def operation_response(response, path, payload):
    if path.endswith("/artifacts/") and payload.get("kind") in ARTIFACT_KINDS | {
        "verified_delivery"
    }:
        # An incomplete 200 must stay distinguishable from an absent operation.
        return response.get("response")
    return response["response"]


def check_native_acknowledgement(
    state, run_id, claim_token, record, response, *, refresh_private_claim=None
):
    operation, kind, payload = record["operation_id"], record["kind"], record["payload"]
    evidence = response.get("evidence") if isinstance(response, dict) else None
    error = "Native metadata acknowledgement differs from the frozen operation."
    if (
        not isinstance(evidence, dict)
        or evidence.get("operation_id") != operation
        or evidence.get("kind") != kind
        or "data" not in evidence
    ):
        raise ReconciliationRequired(error)
    pending = state.get("request") or {}
    if pending.get("payload", {}).get("operation_id") != operation:
        pending = None
    elif (pending["path"], pending["payload"]) != native_artifact_request(
        run_id, claim_token, record
    ):
        raise ReconciliationRequired(error)
    if "withheld_digest" in evidence:
        claim = state.get("run", {})
        try:
            identifier(operation)
            expected_digest = digest(payload)
        except NativeContractError:
            raise ReconciliationRequired(error) from None
        if (
            evidence["data"] is not None
            or kind not in ARTIFACT_KINDS | {"verified_delivery"}
            or not isinstance(claim_token, str)
            or not claim_token
            or claim.get("run", {}).get("id") != run_id
            or claim.get("item", {}).get("claim_token") != claim_token
            or evidence["withheld_digest"] != expected_digest
        ):
            raise ReconciliationRequired(error)
        if not documentation_claim(claim):
            if kind not in ARTIFACT_KINDS - {
                "native_delivery",
                "native_private_fix",
            } or not private_instruction_claim(claim):
                raise ReconciliationRequired(error)
            if (
                "documentation_catalog_withheld" not in claim["run"]
                and refresh_private_claim is not None
            ):
                refresh_private_claim()
                claim = state["run"]
            run = claim["run"]
            snapshot = run["configuration_snapshot"]
            try:
                sha(run.get("documentation_catalog_withheld"))
            except NativeContractError:
                raise ReconciliationRequired(error) from None
            if snapshot != withheld_catalog_snapshot(snapshot):
                raise ReconciliationRequired(error)
    else:
        try:
            matches = canonical(evidence["data"]) == canonical(payload)
        except NativeContractError:
            raise ReconciliationRequired(error) from None
        if not matches:
            raise ReconciliationRequired(error)
    return pending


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
            result = operation_response(
                self.client.request("GET", lookup, **limits), operation["path"], body
            )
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
        remote["run"] = verify_claim_identity(
            local["run"],
            remote["run"],
            saved_item=local.get("item"),
            current_item=remote.get("item"),
        )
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

    def check_withheld_pending_claim(
        self, state, result, operation, pending, selection
    ):
        from .gates import account_key

        run, item = result["run"], result["item"]
        run_id, expected = run["id"], operation.get("payload", {})
        drain = expected.get("drain")
        try:
            identifier(run_id)
            sha(state.get("controller_secret"))
        except NativeContractError:
            raise ReconciliationRequired(
                "Withheld claim lacks original controller ownership."
            ) from None
        if (
            selection is None
            or selection.workflow != "native"
            or type(state.get("runner_id")) is not int
            or type(run.get("runner_id")) is not int
            or run["runner_id"] != state["runner_id"]
            or state.get("remote_active_run_id") not in (None, run_id)
            or operation.get("kind") != "claim"
            or operation.get("run_id") != run_id
            or state.get("native")
            or state.get("processes")
            or state.get("request")
            or run.get("context_reference")
            or run.get("plan_reference")
            or run.get("evidence_count")
            or pending.get("run_id") != run_id
            or pending.get("configuration_revision") != selection.profile_revision
            or run.get("state") != "active"
            or type(drain) is not bool
            or expected != {"run_id": run_id, **selection.claim_data(), "drain": drain}
            or run.get("configuration_revision") != selection.profile_revision
            or item["id"] != selection.item_id
            or item.get("project", {}).get("id") != selection.project_id
            or item.get("status") != "running"
            or item.get("execution_ref") != f"runner:{run_id}"
            or selection.manual_only
            and item["source"] != "manual"
            or {account_key(row) for row in pending["accounts"]}
            != {account_key(row) for row in selection.accounts}
        ):
            raise ReconciliationRequired(
                "Withheld claim differs from the original owned selection."
            )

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
            saved = state.get("run")
            saved_item = saved.get("item") if saved else None
            selection = TaskSelection.restore(pending.get("selection"))
            withheld_observation = (
                not saved
                and "documentation_catalog_withheld" in run
                and private_instruction_claim(result)
            )
            if withheld_observation:
                self.check_withheld_pending_claim(
                    state, result, operation, pending, selection
                )
                saved_item = result["item"]
            run = result["run"] = verify_claim_identity(
                saved["run"] if saved else run,
                run,
                saved_item=saved_item,
                current_item=result.get("item"),
            )
            snapshot = run.get("configuration_snapshot", {})
            account = effective_account(snapshot.get("effective", {}))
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
                original_item = saved_item or result.get("item")
                result = self.request(
                    "POST", f"/api/v1/runner/runs/{run_id}/claim/", {}
                )
                result["run"] = verify_claim_identity(
                    run,
                    result["run"],
                    saved_item=original_item,
                    current_item=result.get("item"),
                )
            if withheld_observation:
                self.check_withheld_pending_claim(
                    state, result, operation, pending, selection
                )
                try:
                    identifier(result["item"].get("claim_token"))
                except NativeContractError:
                    raise ReconciliationRequired(
                        "Withheld claim lacks its owned completion token."
                    ) from None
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

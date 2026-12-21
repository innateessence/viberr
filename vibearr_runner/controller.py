import logging
import threading
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from .client import (
    APIError,
    AuthenticationError,
    Client,
    InvalidResponse,
)
from .journal import Journal, JournalError
from .gates import (
    CheckpointExpired,
    DEFAULT_USAGE_MAX_AGE_SECONDS,
    GateEvaluator,
    account_key,
    effective_account,
    permits_active_prompt,
    stamp,
    utc,
)
from .backend_registry import BackendRegistry
from .drain import requested as drain_requested
from .issue_filing import publish_issue
from .recovery import RecoveryCoordinator, ReconciliationRequired
from .lifecycle import Lifecycle
from .review_feedback import REQUEST_TIMEOUT as FEEDBACK_TIMEOUT, publish_review

logger = logging.getLogger(__name__)


class ControllerStopped(Exception):
    pass


class OwnershipLost(ReconciliationRequired):
    pass


def processing_configuration(configuration):
    if configuration.get("native_dispatch_available") is True:
        return {**configuration, "execution_ready": True}
    return configuration


def verify_project_access(configuration, snapshot):
    if "access_version" not in snapshot:
        return
    from .native_lifecycle import NativeFailure

    project = next(
        (
            entry
            for entry in configuration["projects"]
            if entry["project_id"] == snapshot["project_id"]
        ),
        None,
    )
    workflow = (
        "review"
        if "review" in snapshot
        else "analysis" if "analysis" in snapshot else "native"
    )
    private = workflow == "native" and snapshot.get("fix_intent") == "private"
    if (
        project is None
        or not (private or project[f"{workflow}_dispatch_available"])
        or private
        and (
            not project["access_approved"]
            or project["mode"] == "observe"
            or (project["review_prs"] or project["analyze_project"])
            and not project["fix_issues"]
        )
        or project["access_version"] != snapshot["access_version"]
        or configuration["runner_configuration_id"]
        != snapshot["runner_configuration_id"]
        or (
            workflow == "native"
            and not private
            and project["pr_access_version"] != snapshot["pr_access_version"]
        )
    ):
        raise NativeFailure(
            "Project access changed or is unavailable; confirm access and retry explicitly."
        )


def budget_edit_only(previous, current):
    if previous.get("schema_version") == current.get("schema_version") == 2:

        def without_budgets(configuration):
            return {
                **configuration,
                "revision": "",
                "accounts": [
                    {
                        **account,
                        "token_budget": (account.get("token_budget") or {}).get("id"),
                    }
                    for account in configuration["accounts"]
                ],
            }

        return without_budgets(previous) == without_budgets(current)
    previous_controls = previous["global"]
    old_budget = previous_controls.get("token_budget")
    new_budget = current["global"].get("token_budget")
    return (
        old_budget is not None
        and new_budget is not None
        and old_budget["id"] == new_budget["id"]
        and old_budget != new_budget
        and {
            **previous,
            "revision": current["revision"],
            "global": {**previous_controls, "token_budget": new_budget},
        }
        == current
    )


class Controller:
    def __init__(
        self,
        client: Client,
        journal: Journal,
        stop: threading.Event | None = None,
        gates: GateEvaluator | None = None,
        backends: BackendRegistry | None = None,
        lifecycle_factory=Lifecycle,
        maintenance=None,
        completed=None,
    ):
        self.client = client
        self.journal = journal
        self.gates = gates if gates is not None else GateEvaluator(journal)
        self.stop = stop if stop is not None else threading.Event()
        self.backends = (
            backends if backends is not None else BackendRegistry(queue_client=client)
        )
        self.maintenance, self.completed = maintenance, completed
        self.lifecycle_factory = lifecycle_factory
        self.state: dict[str, Any] = {}

    def probe(self, state: dict[str, Any]) -> dict[str, Any]:
        self.check_shutdown()
        identity = self.client.identity()
        runner = identity.get("runner", {})
        runner_id = runner.get("id") if isinstance(runner, dict) else None
        if identity.get("schema_version") != 1 or type(runner_id) is not int:
            raise InvalidResponse("Runner identity response is invalid.")
        if state.get("runner_id") not in {None, runner_id}:
            raise JournalError("Journal belongs to a different runner identity.")
        self.check_shutdown()
        configuration = self.client.configuration()
        if configuration.get("schema_version") != 2:
            raise InvalidResponse("Runner configuration version is unsupported.")
        revision = configuration.get("revision")
        if not isinstance(revision, str) or not revision:
            raise InvalidResponse("Runner configuration revision is missing.")
        if not isinstance(configuration.get("global"), dict):
            raise InvalidResponse("Runner global configuration is missing.")
        self.check_shutdown()
        active = self.client.active()
        if (
            "run" not in active
            or active["run"] is not None
            and not isinstance(active["run"], dict)
        ):
            raise InvalidResponse("Active-run response is invalid.")
        active_id = None if active["run"] is None else active["run"].get("id")
        if active["run"] is not None and not isinstance(active_id, str):
            raise InvalidResponse("Active-run identity is invalid.")
        state["remote_active_run_id"] = active_id
        state["runner_id"] = runner_id
        self.journal.save(state)
        return configuration

    def reconcile_owned(self, run_id: str) -> bool:
        state = self.state
        self.check_shutdown()
        remote = self.client.reconcile(run_id)
        if remote["run"]["state"] != "active":
            raise OwnershipLost("Remote run no longer owns execution.")
        state["run"]["run"] = remote["run"]
        if remote["run"].get("cancellation_requested_at"):
            self.journal.save(state)
            return False
        return True

    def checkpoint(
        self, *, checkpoint="stage", verify_authority=None, resume=False
    ) -> bool:
        if self.stop.is_set():
            return False
        state = self.state
        run_id = state["run"]["run"]["id"]
        if not self.reconcile_owned(run_id):
            return False
        self.check_shutdown()
        configuration = self.client.configuration()
        verify_project_access(
            configuration, state["run"]["run"].get("configuration_snapshot", {})
        )
        if resume:
            self.check_shutdown()
            evidence = state.get("gates", {}).get("checkpoint") or {}
            controls = configuration["global"]
            return (
                checkpoint == evidence.get("checkpoint") == "periodic"
                and evidence.get("run_id") == run_id
                and evidence.get("configuration_revision") == configuration["revision"]
                and permits_active_prompt(
                    evidence.get("reasons", ()),
                    evidence.get("token_budget"),
                    evidence.get("readings", ()),
                )
                and processing_configuration(configuration).get(
                    "execution_ready", False
                )
                and controls["enabled"]
                and not controls["paused"]
                and self.gates.processing_window_open(configuration)
            )
        decision = self.gate(configuration, state, checkpoint=checkpoint, run_id=run_id)
        active_prompt = checkpoint == "periodic"
        if not (decision.permits_active_prompt if active_prompt else decision.allowed):
            return False
        if verify_authority is not None:
            verify_authority()
        if checkpoint in {"model", "periodic"}:
            if not self.reconcile_owned(run_id):
                return False
            current = self.client.configuration()
            if current["revision"] != configuration["revision"] and not (
                active_prompt and budget_edit_only(configuration, current)
            ):
                return False
            configuration = current
        self.check_shutdown()
        if active_prompt:
            return self.gates.processing_window_open(configuration)
        return self.gates.current(decision)

    def gate(
        self,
        configuration,
        state,
        *,
        checkpoint="claim",
        run_id=None,
        selected_accounts=None,
        alternatives=False,
        defer_window_limit=False,
    ):
        self.check_shutdown()
        accounts = configuration["accounts"]
        if configuration.get("schema_version") == 2:
            if run_id is not None:
                account = effective_account(
                    state["run"]["run"]
                    .get("configuration_snapshot", {})
                    .get("effective", {})
                )
                selected_accounts = [] if account is None else [account]
            if selected_accounts is not None:
                accounts = selected_accounts
        elif run_id is not None:
            frozen = state.get("gates", {}).get("attempt_accounts", {}).get(run_id, [])
            effective = (
                state["run"]["run"]
                .get("configuration_snapshot", {})
                .get("effective", {})
            )
            if effective.get("implementation_backend") and effective.get(
                "implementation_credential_id"
            ):
                configuration = {
                    **configuration,
                    "accounts": [
                        *accounts,
                        {
                            "backend": effective["implementation_backend"],
                            "credential_id": effective["implementation_credential_id"],
                        },
                    ],
                }
                accounts = configuration["accounts"]
            accounts = [*accounts, *frozen]
        self.gates.adapters.update(self.backends.usage_adapters(accounts))
        decision = self.gates.evaluate(
            processing_configuration(configuration),
            state,
            checkpoint=checkpoint,
            run_id=run_id,
            selected_accounts=selected_accounts,
            alternatives=alternatives,
            defer_window_limit=defer_window_limit,
        )
        self.check_shutdown()
        self.client.gate_report(decision.report_data())
        self.check_shutdown()
        return decision

    def fresh_claim_gate(
        self,
        state,
        revision,
        *,
        verify_authority=None,
        selected_accounts=None,
        alternatives=False,
    ):
        self.check_shutdown()
        configuration = self.client.configuration()
        if configuration["revision"] != revision:
            return None
        decision = self.gate(
            configuration,
            state,
            selected_accounts=selected_accounts,
            alternatives=alternatives,
        )
        if not decision.allowed:
            return None
        if verify_authority is not None:
            verify_authority()
        if self.client.configuration()["revision"] != revision:
            return None
        self.check_shutdown()
        return decision if self.gates.current(decision) else None

    def reconcile(self, state: dict[str, Any]) -> None:
        self.check_shutdown()
        RecoveryCoordinator(
            self.client, self.journal, self.gates, check_shutdown=self.check_shutdown
        ).reconcile(state)

    def refresh_idle_usage(self, configuration, state, authorized):
        if not authorized:
            return
        accounts = {
            str(account["credential_id"]): account
            for account in configuration["accounts"]
            if account["credential_id"] in authorized
            and account.get("subscription_verified")
            and not account.get("budget_conflict")
        }
        gate = state["gates"]
        checked = {
            key: time
            for key, time in gate.get("idle_usage_checked", {}).items()
            if key in accounts
        }
        now = utc(self.gates.clock())
        interval = timedelta(seconds=DEFAULT_USAGE_MAX_AGE_SECONDS // 2)
        due = [
            key
            for key in accounts
            if key not in checked
            or now >= datetime.fromisoformat(checked[key]) + interval
        ]
        if not due:
            return
        current = self.client.configuration()
        if current["revision"] != configuration[
            "revision"
        ] or not self.gates.processing_window_open(current):
            return
        key = min(due, key=lambda ref: checked.get(ref, ""))
        checked[key] = stamp(now)
        gate["idle_usage_checked"] = checked
        self.gate(current, state, checkpoint="idle", selected_accounts=[accounts[key]])

    def publication_gate(self, configuration):
        def allowed(*, refresh=False, unchanged=False):
            nonlocal configuration
            try:
                if (
                    self.stop.is_set()
                    or drain_requested(self.journal.directory) is not None
                ):
                    return False
                if refresh:
                    current = self.client.request(
                        "GET", "/api/v1/runner/configuration/", timeout=FEEDBACK_TIMEOUT
                    )
                    revision = current.get("revision")
                    if (
                        current.get("schema_version")
                        != configuration.get("schema_version")
                        or not isinstance(revision, str)
                        or not revision
                        or unchanged
                        and revision != configuration["revision"]
                    ):
                        return False
                    configuration = current
                controls = configuration["global"]
                return (
                    processing_configuration(configuration).get("execution_ready")
                    is True
                    and controls["enabled"] is True
                    and controls["paused"] is False
                    and self.gates.processing_window_open(configuration)
                    and drain_requested(self.journal.directory) is None
                    and not self.stop.is_set()
                )
            except (KeyError, TypeError, ValueError, OSError):
                return False

        return allowed

    def publish_review_feedback(self, local, configuration):
        publish_review(self.client, local, self.publication_gate(configuration))

    def publish_issue_filing(self, local, configuration):
        return publish_issue(self.client, local, self.publication_gate(configuration))

    def cycle(self, state, configuration):
        self.check_shutdown()
        self.state = state
        recovery = RecoveryCoordinator(
            self.client, self.journal, self.gates, check_shutdown=self.check_shutdown
        )
        recovery.bind(state)
        self.check_shutdown()
        recovery.reconcile(state)
        self.check_shutdown()
        lifecycle = self.lifecycle_factory(
            self.client, self.journal, self.checkpoint, stop=self.stop
        )
        local = state.get("run")
        if local:
            if local["run"]["state"] == "completed":
                self.publish_review_feedback(local, configuration)
                if not self.publish_issue_filing(local, configuration):
                    return "publication_pending"
                if self.completed:
                    self.completed(
                        state,
                        local["run"]["id"],
                        local["item"].get("claim_token"),
                        local["run"].get("finish_digest"),
                    )
                for field in (
                    "run",
                    "context",
                    "saved_plan",
                    "delivery",
                    "delivery_ready",
                    "failure",
                    "cancellation",
                    "stage",
                    "wait_reason",
                    "request",
                    "native",
                ):
                    state.pop(field, None)
                self.journal.save(state)
                return "completed"
            return lifecycle.step(state)
        self.check_shutdown()
        if self.maintenance and self.maintenance(state, configuration) is not True:
            return "wait"
        from .drain import acknowledge

        if acknowledge(self.journal, state):
            return "drained"
        self.check_shutdown()
        native = isinstance(lifecycle, Lifecycle)
        scoped = native and configuration.get("schema_version") == 2
        decision = self.gate(
            configuration,
            state,
            selected_accounts=[] if scoped else None,
            defer_window_limit=scoped,
        )
        revision = configuration["revision"]

        def auth_checkpoint(
            *, active_prompt=False, verify_authority=None, selected_accounts=None
        ):
            if not active_prompt:
                if scoped and not selected_accounts:
                    return False
                return (
                    self.fresh_claim_gate(
                        state,
                        revision,
                        verify_authority=verify_authority,
                        selected_accounts=selected_accounts,
                    )
                    is not None
                )
            self.check_shutdown()
            current = self.client.configuration()
            self.check_shutdown()
            if current["revision"] != revision:
                return False
            active_gate = (
                self.gate(current, state, selected_accounts=selected_accounts)
                if scoped and selected_accounts is not None
                else decision
            )
            return (
                active_gate.permits_active_prompt
                and self.gates.processing_window_open(current)
            )

        ready = (
            lifecycle.ready(
                configuration,
                state,
                dispatch_checkpoint=auth_checkpoint,
            )
            if native and decision.allowed
            else None
        )
        if not decision.allowed or not (
            ready if native else lifecycle.ready(configuration)
        ):
            pending_auth = (
                state.get("native_preflight", {}).get("accounts", {}).values()
            )
            if native and any(entry.get("pending") for entry in pending_auth):
                if not decision.allowed:
                    lifecycle.settle_preflight(
                        configuration, state, dispatch_checkpoint=auth_checkpoint
                    )
                if auth_checkpoint(active_prompt=True):
                    if any(
                        entry.get("pending") and entry.get("start_intent")
                        for entry in pending_auth
                    ):
                        return "preflight_pending"
                else:
                    self.suspend_owned(state)
            elif not decision.allowed and not decision.permits_active_prompt:
                self.suspend_owned(state)
            elif scoped and decision.allowed and lifecycle.idle_usage_credential_ids:
                self.refresh_idle_usage(
                    configuration, state, set(lifecycle.idle_usage_credential_ids)
                )
            elif native and self.maintenance and state.get("native_readiness_error"):
                self.maintenance.blocked(state, state["native_readiness_error"])
            return "wait"
        if native:
            if scoped:
                claim_lists = (
                    lifecycle.claim_project_ids,
                    lifecycle.claim_review_project_ids,
                    lifecycle.claim_analysis_project_ids,
                )
                project_accounts = {
                    project["project_id"]: effective_account(project["effective"])
                    for project in configuration["projects"]
                }
                selected = [
                    account
                    for project_id in dict.fromkeys(
                        project_id for ids in claim_lists for project_id in ids
                    )
                    if (account := project_accounts.get(project_id)) is not None
                ]
                if not selected:
                    return "wait"
                decision = self.fresh_claim_gate(
                    state, revision, selected_accounts=selected, alternatives=True
                )
                if decision is None:
                    return "wait"
                permitted = {account_key(account) for account in decision.accounts}
                for ids in claim_lists:
                    ids[:] = [
                        project_id
                        for project_id in ids
                        if (account := project_accounts.get(project_id)) is not None
                        and account_key(account) in permitted
                    ]
            else:
                decision = self.fresh_claim_gate(state, revision)
            if decision is None:
                return "wait"
        self.check_shutdown()
        run_id = str(uuid4())
        try:
            self.gates.prepare_claim(state, run_id, decision)
        except CheckpointExpired:
            return "wait"
        payload = {
            "run_id": run_id,
            "configuration_revision": configuration["revision"],
        }
        if native:
            payload["project_ids"] = lifecycle.claim_project_ids
            if lifecycle.claim_review_project_ids:
                payload["review_project_ids"] = lifecycle.claim_review_project_ids
            if lifecycle.claim_analysis_project_ids:
                payload["analysis_project_ids"] = lifecycle.claim_analysis_project_ids
            if lifecycle.claim_manual_only:
                payload["manual_only"] = True
        self.journal.prepare(state, run_id, "claim", payload)
        self.check_shutdown()
        if not self.gates.current(decision):
            state["operation"] = None
            self.gates.abandon_claim(state, run_id)
            return "wait"
        result = self.client.request("POST", "/api/v1/runner/runs/claim/", payload)
        recovery.accept_claim(state, result)
        return "claimed" if state.get("run") else "empty"

    def run(self, check: bool = False) -> None:
        state = self.journal.load()
        if state.get("controller_secret"):
            self.client.controller_secret = state["controller_secret"]
        self.state = state
        delay = 1
        while not self.stop.is_set():
            try:
                configuration = self.probe(state)
                self.check_shutdown()
                if check:
                    operation = state.get("operation")
                    if operation and operation.get("status") == "pending":
                        operation["reconciliation"] = self.client.reconcile(
                            operation["run_id"]
                        )
                        self.journal.save(state)
                    logger.info(
                        "Authenticated startup check passed; no work was claimed."
                    )
                    return
                previous_gate = state.get("gates", {}).get("checkpoint")
                result = self.cycle(state, configuration)
                poll = configuration["global"].get("polling_interval_seconds", 30)
                if type(poll) is not int or not 1 <= poll <= 86400:
                    raise InvalidResponse("Polling interval is invalid.")
                if result == "preflight_pending":
                    poll = min(poll, 5)
                delay = 1
                if result == "publication_pending":
                    self.stop.wait(min(poll, 30))
                elif result in {
                    "continue",
                    "claimed",
                    "saved",
                    "delivery_ready",
                    "completed",
                }:
                    self.stop.wait(0.01)
                else:
                    gate = state.get("gates", {}).get("checkpoint")
                    if (
                        gate is not previous_gate
                        and gate
                        and any(
                            reading.get("weekly_drain") for reading in gate["readings"]
                        )
                    ):
                        next_check = datetime.fromisoformat(gate["next_check_at"])
                        seconds = (next_check - self.gates.clock()).total_seconds()
                        self.stop.wait(min(poll, max(0.01, seconds)))
                    else:
                        self.stop.wait(poll)
            except AuthenticationError:
                self.suspend_owned(state, ownership_lost=True)
                raise
            except ControllerStopped:
                return
            except ReconciliationRequired as exc:
                self.suspend_owned(state, ownership_lost=isinstance(exc, OwnershipLost))
                state["reconciliation_required"] = str(exc)
                self.journal.save(state)
                logger.warning("Execution blocked: %s", exc)
                if self.maintenance and hasattr(self.maintenance, "blocked"):
                    try:
                        self.maintenance.blocked(state, str(exc))
                    except APIError:
                        logger.warning(
                            "Recovery status could not be reported; local journal remains authoritative."
                        )
                self.stop.wait(30)
            except APIError as exc:
                self.suspend_owned(state)
                if check:
                    raise
                logger.warning(
                    "Queue operation failed (%s); retrying after reconciliation.",
                    type(exc).__name__,
                )
                self.stop.wait(delay)
                delay = min(delay * 2, 60)
            except JournalError:
                self.suspend_owned(state, ownership_lost=True)
                raise

    def suspend_owned(self, state, *, ownership_lost=False):
        native = state.get("native") or state.get("native_preflight")
        if not native or self.stop.is_set():
            return
        try:
            lifecycle = self.lifecycle_factory(
                self.client,
                self.journal,
                self.checkpoint,
                stop=self.stop,
            )
            if hasattr(lifecycle, "suspend_owned"):
                lifecycle.suspend_owned(state, ownership_lost=ownership_lost)
        except Exception as exc:
            state["native_stop_uncertain"] = str(exc)[:500]
            self.journal.save(state)
            logger.warning(
                "Owned native operations remain fenced: %s", type(exc).__name__
            )

    def check_shutdown(self) -> None:
        if self.stop.is_set():
            raise ControllerStopped

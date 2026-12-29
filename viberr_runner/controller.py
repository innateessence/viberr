import logging
import threading
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from .client import (
    APIError,
    AuthenticationError,
    Client,
    ConflictError,
    InvalidResponse,
    UnavailableError,
)
from .journal import Journal, JournalError
from .gates import (
    CheckpointExpired,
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
from .recovery import RecoveryCoordinator, ReconciliationRequired, verify_claim_identity
from .lifecycle import Lifecycle
from .review_feedback import REQUEST_TIMEOUT as FEEDBACK_TIMEOUT, publish_review
from .shared_dispatch import (
    TaskSelection,
    candidate_page,
    factory_enabled,
    factory_review_available,
    id_order,
    pinned_account,
    profile_documents,
    routed_fix,
    selected_review_account,
    task_available,
    task_project,
    task_route,
    workflow_of_snapshot,
)
from .token_budgets import has_active_drain

logger = logging.getLogger(__name__)


class ControllerStopped(Exception):
    pass


class OwnershipLost(ReconciliationRequired):
    pass


def processing_configuration(configuration):
    if configuration.get("native_dispatch_available") is True:
        return {**configuration, "execution_ready": True}
    return configuration


def run_configuration(configuration, snapshot):
    return profile_documents(configuration).get(snapshot.get("runner_configuration_id"))


def verify_fix_review(project, credentials, snapshot, account):
    if not factory_review_available(project):
        return False
    current = task_route(project["effective"], "review")
    if not routed_fix(snapshot):
        return account_key(current) == account_key(account)
    review = pinned_account(
        task_route(snapshot["effective"], "review"), snapshot["credential_references"]
    )
    return review is not None and pinned_account(current, credentials) == review


def verify_project_access(configuration, snapshot):
    workflow = workflow_of_snapshot(snapshot)
    if "access_version" not in snapshot and workflow != "triage":
        return
    from .native_lifecycle import NativeFailure

    project = task_project(configuration, snapshot["project_id"])
    account = pinned_account(
        task_route(snapshot["effective"], "native"), snapshot["credential_references"]
    )
    private = workflow == "native" and snapshot.get("fix_intent") == "private"
    if (
        project is None
        or account is None
        or pinned_account(
            task_route(project["effective"], workflow), configuration["credentials"]
        )
        != account
        or not (private or task_available(project, workflow))
        or workflow == "native"
        and factory_enabled(snapshot["effective"])
        and not verify_fix_review(
            project, configuration["credentials"], snapshot, account
        )
        or private
        and (
            project.get("route_approved", {}).get("implementation") is not True
            or project["mode"] == "observe"
            or (project["review_prs"] or project["analyze_project"])
            and not project["fix_issues"]
        )
        or snapshot.get("access_version") != project["access_version"]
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
        connection_maintenance=None,
    ):
        self.client = client
        self.journal = journal
        self.gates = gates if gates is not None else GateEvaluator(journal)
        self.stop = stop if stop is not None else threading.Event()
        self.backends = (
            backends if backends is not None else BackendRegistry(queue_client=client)
        )
        self.maintenance, self.completed = maintenance, completed
        self.connection_maintenance = connection_maintenance
        self.lifecycle_factory = lifecycle_factory
        self.state: dict[str, Any] = {}
        self.next_gate_check: datetime | None = None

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
        profile_documents(configuration)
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
        current = verify_claim_identity(
            state["run"]["run"],
            remote["run"],
            saved_item=state["run"].get("item"),
            current_item=remote.get("item"),
        )
        state["run"]["run"] = current
        if current.get("cancellation_requested_at") or current.get(
            "documentation_catalog_withheld"
        ):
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
        snapshot = state["run"]["run"].get("configuration_snapshot", {})
        configuration = run_configuration(self.client.configuration(), snapshot)
        if configuration is None:
            return False
        verify_project_access(configuration, snapshot)
        if resume:
            self.check_shutdown()
            evidence = state.get("gates", {}).get("checkpoint") or {}
            controls = configuration["global"]
            return (
                checkpoint == evidence.get("checkpoint") == "periodic"
                and evidence.get("run_id") == run_id
                and evidence.get("configuration_revision") == configuration["revision"]
                and permits_active_prompt(evidence.get("reasons", ()))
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
            current = run_configuration(self.client.configuration(), snapshot)
            if (
                current is None
                or current["revision"] != configuration["revision"]
                and not (active_prompt and budget_edit_only(configuration, current))
            ):
                return False
            verify_project_access(current, snapshot)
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
        usage_cache=None,
    ):
        self.check_shutdown()
        if run_id is not None:
            snapshot = state["run"]["run"].get("configuration_snapshot", {})
            effective = snapshot.get("effective", {})
            account = effective_account(effective)
            selected_accounts = [] if account is None else [account]
            if routed_fix(snapshot):
                review = task_route(effective, "review")
                if review is not None:
                    selected_accounts.append(review)
        self.gates.adapters.update(
            self.backends.usage_adapters(selected_accounts or [])
        )
        decision = self.gates.evaluate(
            processing_configuration(configuration),
            state,
            checkpoint=checkpoint,
            run_id=run_id,
            selected_accounts=selected_accounts,
            usage_cache=usage_cache,
        )
        if checkpoint != "idle" and any(
            reading.get("window_limits") or reading.get("weekly_drain")
            for reading in decision.readings
        ):
            self.wake_for_gate_check(datetime.fromisoformat(decision.next_check_at))
        self.check_shutdown()
        self.client.gate_report(decision.report_data())
        self.check_shutdown()
        return decision

    def wake_for_gate_check(self, at: datetime) -> None:
        if self.next_gate_check is None or at < self.next_gate_check:
            self.next_gate_check = at

    def reconcile(self, state: dict[str, Any]) -> None:
        self.check_shutdown()
        RecoveryCoordinator(
            self.client, self.journal, self.gates, check_shutdown=self.check_shutdown
        ).reconcile(state)

    def refresh_idle_usage(self, configuration, state, authorized):
        if not authorized:
            return
        accounts: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        for profile in profile_documents(configuration).values():
            if not self.profile_open(profile):
                continue
            for account in profile["accounts"]:
                reference = account["credential_id"]
                if (
                    reference in authorized
                    and account.get("subscription_verified")
                    and not account.get("budget_conflict")
                ):
                    accounts.setdefault(str(reference), []).append((profile, account))
        if not accounts:
            return
        revision = configuration["revision"]
        saved = state.get("gates", {}).get("idle_usage_schedule", {})
        scheduled = (
            saved["accounts"] if saved.get("configuration_revision") == revision else {}
        )
        now = utc(self.gates.clock())
        deadlines = {
            key: datetime.fromisoformat(scheduled[key]) if key in scheduled else now
            for key in accounts
        }
        key = min(deadlines, key=deadlines.__getitem__)
        if now < deadlines[key]:
            self.wake_for_gate_check(deadlines[key])
            return
        if self.client.configuration()["revision"] != revision:
            return
        usage = {}
        decisions = []
        for profile, account in accounts[key]:
            if drain_requested(self.journal.directory) is not None:
                break
            if self.profile_open(profile):
                decisions.append(
                    self.gate(
                        profile,
                        state,
                        checkpoint="idle",
                        selected_accounts=[account],
                        usage_cache=usage,
                    )
                )
        if not decisions:
            return
        finished = utc(self.gates.clock())
        interval = timedelta(seconds=self.gates.max_usage_age_seconds / 2)
        boundaries = (
            boundary
            for decision in decisions
            for reading in decision.readings
            for boundary in self.gates.usage_check_boundaries(
                reading, datetime.fromisoformat(decision.checked_at)
            )
        )
        deadlines[key] = min((finished + interval, *boundaries))
        next_check = min(deadlines.values())
        # Refresh one credential per cycle and give overdue credentials a bounded retry cadence.
        self.wake_for_gate_check(
            next_check if next_check > finished else finished + timedelta(seconds=1)
        )
        gate = state["gates"]
        gate.pop("idle_usage_checked", None)
        gate["idle_usage_schedule"] = {
            "configuration_revision": revision,
            "accounts": {
                reference: stamp(deadline) for reference, deadline in deadlines.items()
            },
        }
        self.journal.save(state)

    def publication_gate(self, configuration, snapshot=None):
        snapshot = snapshot or {}
        configuration = run_configuration(configuration, snapshot)

        def allowed(*, refresh=False, unchanged=False):
            nonlocal configuration
            try:
                if (
                    self.stop.is_set()
                    or drain_requested(self.journal.directory) is not None
                ):
                    return False
                if refresh:
                    try:
                        document = self.client.configuration(timeout=FEEDBACK_TIMEOUT)
                    except ConflictError as exc:
                        raise UnavailableError(
                            "Runner configuration changed during publication refresh."
                        ) from exc
                    current = run_configuration(document, snapshot)
                    if current is None or configuration is None:
                        return False
                    revision = current.get("revision")
                    if unchanged and revision != configuration["revision"]:
                        return False
                    configuration = current
                if configuration is None:
                    return False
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
            except (InvalidResponse, KeyError, TypeError, ValueError, OSError):
                return False

        return allowed

    def publish_review_feedback(self, local, configuration):
        publish_review(
            self.client,
            local,
            self.publication_gate(
                configuration, local["run"].get("configuration_snapshot")
            ),
        )

    def publish_issue_filing(self, local, configuration):
        return publish_issue(
            self.client,
            local,
            self.publication_gate(
                configuration, local["run"].get("configuration_snapshot")
            ),
        )

    @staticmethod
    def pending_preflight(state):
        return [
            entry
            for entry in state.get("native_preflight", {}).get("accounts", {}).values()
            if entry.get("pending")
        ]

    def shared_checkpoint(
        self, state, selection, accounts, *, active_prompt=False, verify_authority=None
    ):
        self.check_shutdown()
        if (
            not accounts
            or any(
                not any(
                    account_key(account) == account_key(pinned)
                    and account.get("credential_version", pinned["credential_version"])
                    == pinned["credential_version"]
                    for pinned in selection.accounts
                )
                for account in accounts
            )
            or drain_requested(self.journal.directory) is not None
        ):
            return None
        configuration = self.client.configuration()
        profiles = profile_documents(configuration)
        profile = profiles.get(selection.profile_id)
        if (
            configuration["revision"] != selection.configuration_revision
            or not selection.matches_profile(profile)
            or not self.profile_open(profile)
        ):
            return None
        decision = self.gate(profile, state, selected_accounts=selection.accounts)
        if not (decision.permits_active_prompt if active_prompt else decision.allowed):
            return None
        if verify_authority is not None:
            verify_authority()
        if not selection.current(self.client, selection.manual_only):
            return None
        self.check_shutdown()
        current = (
            self.profile_open(profile)
            if active_prompt
            else self.gates.current(decision)
        )
        if drain_requested(self.journal.directory) is not None or not current:
            return None
        return decision

    def profile_open(self, profile):
        controls = profile["global"]
        return (
            processing_configuration(profile).get("execution_ready") is True
            and controls["enabled"] is True
            and controls["paused"] is False
            and self.gates.processing_window_open(profile)
        )

    def settle_shared_preflight(self, state, configuration, lifecycle):
        pending = self.pending_preflight(state)
        if len(pending) != 1:
            raise JournalError(
                "Multiple pending authentication operations require reconciliation."
            )
        saved = pending[0].get("selection")
        selection = TaskSelection.restore(saved)
        profiles = profile_documents(configuration)
        profile = profiles.get(selection.profile_id) if selection is not None else None
        if (
            selection is None
            or configuration["revision"] != selection.configuration_revision
            or not selection.matches_profile(profile)
            or state.get("run")
            or drain_requested(self.journal.directory) is not None
        ):
            selection = None

        def capacity_available():
            try:
                return self.maintenance is None or self.maintenance.has_disk_capacity()
            except OSError:
                return False

        def checkpoint(
            *, active_prompt=False, verify_authority=None, selected_accounts=None
        ):
            return (
                selection is not None
                and bool(selected_accounts)
                and capacity_available()
                and self.shared_checkpoint(
                    state,
                    selection,
                    selected_accounts,
                    active_prompt=active_prompt,
                    verify_authority=verify_authority,
                )
                is not None
            )

        lifecycle.settle_preflight(
            profile or {"revision": "", "projects": [], "credentials": []},
            state,
            dispatch_checkpoint=checkpoint,
            scoped=True,
            selection=selection,
        )
        if (
            selection is not None
            and pending[0].get("pending")
            and not pending[0].get("start_intent")
            and not pending[0].get("retiring")
            and not pending[0].get("retiring_before_start")
            and self.profile_open(profile)
            and capacity_available()
        ):
            lifecycle.ready(
                profile, state, dispatch_checkpoint=checkpoint, selection=selection
            )

    def select_shared_task(self, state, configuration, lifecycle, recovery):
        profiles = profile_documents(configuration)
        open_profiles = {
            identity
            for identity, profile in profiles.items()
            if self.profile_open(profile)
        }
        if not open_profiles:
            for profile in profiles.values():
                self.gate(profile, state, selected_accounts=[])
            return "wait"
        manual_only = lifecycle.candidate_mode()
        if manual_only is None:
            return "wait"
        after = None
        visited = set()
        decisions = {}
        selection_revision = None
        intake_reason = ""
        while True:
            self.check_shutdown()
            page = candidate_page(self.client, manual_only, after)
            if page["configuration_revision"] != configuration["revision"] or (
                selection_revision is not None
                and selection_revision != page["selection_revision"]
            ):
                return "wait"
            selection_revision = page["selection_revision"]
            if (
                after is None
                and manual_only
                and page.get("automatic_intake_blocked") is True
            ):
                intake_reason = (
                    "Automatic checks require qualified intake. "
                    + lifecycle.intake_readiness_error
                )
            for item in page["items"]:
                if not set(item["profile_ids"]).issubset(profiles):
                    raise InvalidResponse("Candidates named an unknown runner profile.")
                for drain, order in (
                    (True, "drain_profile_ids"),
                    (False, "profile_ids"),
                ):
                    for identity in item[order]:
                        if identity not in open_profiles:
                            continue
                        profile = profiles[identity]
                        project = task_project(profile, item["project_id"])
                        if project is None:
                            raise InvalidResponse(
                                "Candidate project is missing from its approved profile."
                            )
                        workflow = item["workflow"]
                        account = pinned_account(
                            task_route(project["effective"], workflow),
                            profile["credentials"],
                        )
                        if account is None or not task_available(project, workflow):
                            continue
                        review = selected_review_account(
                            project, profile["credentials"], workflow
                        )
                        if (
                            workflow == "native"
                            and factory_enabled(project["effective"])
                            and review is None
                        ):
                            continue
                        selection = TaskSelection(
                            item["item_id"],
                            item["project_id"],
                            workflow,
                            identity,
                            profile["revision"],
                            configuration["revision"],
                            selection_revision,
                            manual_only,
                            after,
                            account,
                            review,
                        )
                        key = identity, frozenset(map(account_key, selection.accounts))
                        decision = decisions.get(key)
                        if decision is None or not self.gates.current(decision):
                            decision = self.gate(
                                profile, state, selected_accounts=selection.accounts
                            )
                            decisions[key] = decision
                        if not decision.allowed or self.draining(decision) != drain:
                            continue
                        result = self.try_shared_task(
                            state,
                            lifecycle,
                            recovery,
                            profile,
                            selection,
                            drain,
                        )
                        if result is not None:
                            if self.maintenance and intake_reason:
                                self.maintenance.blocked(state, intake_reason)
                            return result
            if not page["items"] and after is None:
                usage_ids = page.get("usage_credential_ids", [])
                if not id_order(usage_ids):
                    raise InvalidResponse("Idle usage account references are invalid.")
                self.refresh_idle_usage(configuration, state, set(usage_ids))
            after = page["next_after"]
            if after is None:
                reason = state.get("native_readiness_error", "")
                if intake_reason:
                    reason = f"{reason} {intake_reason}".strip()
                if self.maintenance and reason:
                    self.maintenance.blocked(state, reason)
                return "wait"
            if after in visited:
                raise InvalidResponse(
                    "Shared runner candidate pagination did not advance."
                )
            visited.add(after)

    @staticmethod
    def draining(decision):
        return any(has_active_drain(reading) for reading in decision.readings)

    def try_shared_task(self, state, lifecycle, recovery, profile, selection, drain):
        def checkpoint(
            *, active_prompt=False, verify_authority=None, selected_accounts=None
        ):
            return (
                self.shared_checkpoint(
                    state,
                    selection,
                    selected_accounts,
                    active_prompt=active_prompt,
                    verify_authority=verify_authority,
                )
                is not None
            )

        if not lifecycle.ready(
            profile, state, dispatch_checkpoint=checkpoint, selection=selection
        ):
            return "preflight_pending" if self.pending_preflight(state) else None
        if self.pending_preflight(state):
            raise JournalError("Authentication still owns the execution slot.")
        decision = self.shared_checkpoint(state, selection, selection.accounts)
        if decision is None or self.draining(decision) != drain:
            return "wait"
        run_id = str(uuid4())
        try:
            self.gates.prepare_claim(state, run_id, decision, selection=selection)
        except CheckpointExpired:
            return "wait"
        payload = {"run_id": run_id, **selection.claim_data(), "drain": drain}
        self.journal.prepare(state, run_id, "claim", payload)
        worker_ready = lifecycle.claim_ready()
        self.check_shutdown()
        if (
            not worker_ready
            or not self.gates.current(decision)
            or drain_requested(self.journal.directory) is not None
        ):
            state["operation"] = None
            self.gates.abandon_claim(state, run_id)
            return "wait"
        result = self.client.request("POST", "/api/v1/runner/runs/claim/", payload)
        recovery.accept_claim(state, result)
        return "claimed" if state.get("run") else "empty"

    def cycle(self, state, configuration):
        self.check_shutdown()
        self.state = state
        self.next_gate_check = None
        profile_documents(configuration)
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
        pending_preflight = self.pending_preflight(state)
        local = state.get("run")
        if self.connection_maintenance and (pending_preflight or local):
            self.connection_maintenance(state)
        if pending_preflight:
            self.settle_shared_preflight(state, configuration, lifecycle)
            return "preflight_pending"
        if local:
            if local["run"]["state"] == "completed":
                snapshot = local["run"].get("configuration_snapshot", {})
                if workflow_of_snapshot(snapshot) != "triage":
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
        return self.select_shared_task(state, configuration, lifecycle, recovery)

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
                    if self.next_gate_check is not None:
                        seconds = (
                            self.next_gate_check - self.gates.clock()
                        ).total_seconds()
                        poll = min(poll, max(0.01, seconds))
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

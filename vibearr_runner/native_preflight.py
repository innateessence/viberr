"""Eligible-work preflight caches actual auth proof, never a readiness toggle."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
from uuid import uuid4

from .client import APIError
from .delivery import DeliveryError
from .factory_roles import BASE_ROLES
from .factory_routing import AGENT_ROLES, SURFACE_REVIEWERS, require_route_capabilities
from .native_github import preflight_repository, verified_source_grant
from .native_resources import NativeResources
from .native_sessions import NativeBackendRegistry, NativeSession, NativeSessionError
from .opencode_connection import valid_backend_model
from .policy import ExecutionPolicy
from .recovery import ReconciliationRequired
from .shared_dispatch import (
    TaskSelection,
    WORKFLOWS as SHARED_WORKFLOWS,
    grant_matches,
    task_project,
    task_route,
)
from .workspaces import WorkspaceError
from .factory_delivery import require_human_delivery


WORKFLOWS = {
    "coding": ("project_ids", "projects"),
    "review": ("review_project_ids", "reviews"),
    "analysis": ("analysis_project_ids", "analyses"),
}


def now():
    return datetime.now(timezone.utc)


def available_worker(capabilities):
    from vibearr_executor import SLOT_PROTOCOL_VERSION, SLOT_QUALIFICATION_VERSION

    identity = tuple(
        capabilities.get(key)
        for key in ("instance_id", "worker_boot", "binding_digest")
    )
    if (
        capabilities.get("runtime") != "compact-worker-v1"
        or capabilities.get("schema_version") != 1
        or capabilities.get("protocol_version") != SLOT_PROTOCOL_VERSION
        or capabilities.get("qualification_version") != SLOT_QUALIFICATION_VERSION
        or capabilities.get("qualified") is not True
        or capabilities.get("accepting_work") is not True
        or not all(isinstance(value, str) and value for value in identity)
    ):
        return None
    return (
        *identity,
        capabilities.get("profiles"),
        capabilities.get("factory_roles"),
        capabilities.get("factory_browser"),
    )


def workflow_enabled(project, workflow):
    if workflow == "coding":
        return (
            not project.get("errors")
            and project.get("native_dispatch_available") is not False
        )
    return project.get(f"{workflow}_dispatch_available") is True and not project.get(
        f"{workflow}_errors"
    )


def selected_models(project, workflow, capabilities, route):
    if route is None:
        raise NativeSessionError(
            f"Select a credential and valid native CLI model identifier for {workflow}."
        )
    factory = project["effective"].get("factory")
    if workflow != "coding":
        models = [route["model"]]
    elif factory is not None and (
        not isinstance(factory, dict) or type(factory.get("enabled", False)) is not bool
    ):
        raise NativeSessionError("Factory model configuration is invalid.")
    elif isinstance(factory, dict) and factory.get("enabled") is True:
        roles = factory.get("roles")
        if not isinstance(roles, dict) or any(
            not isinstance(roles.get(role), dict) for role in AGENT_ROLES
        ):
            raise NativeSessionError(
                "Enabled factory requires a resolved model for each role."
            )
        models = [roles[role].get("model") for role in BASE_ROLES]
        for reviewers in SURFACE_REVIEWERS.values():
            optional_models = [roles[role].get("model") for role in reviewers]
            if all(model in models for model in optional_models):
                continue
            try:
                require_route_capabilities(
                    {"required_reviewers": ["reviewer-code", *reviewers]}, capabilities
                )
            except NativeSessionError:
                continue
            models.extend(optional_models)
    else:
        models = [route["model"]]
    if any(not valid_backend_model(route["backend"], model) for model in models):
        raise NativeSessionError(
            f"Select a valid native CLI model identifier for {workflow}."
        )
    return tuple(dict.fromkeys(models))


def workflow_route(project, workflow):
    return task_route(
        project["effective"], "native" if workflow == "coding" else workflow
    )


def valid_identities(identities):
    return isinstance(identities, list) and all(
        type(value) is int and value > 0 for value in identities
    )


def account_selected(configuration, candidates, account, runtime_profile, capabilities):
    for project in configuration["projects"]:
        if project["execution_policy"].get("runtime_profile") != runtime_profile:
            continue
        for workflow, (candidate_field, _) in WORKFLOWS.items():
            identities = candidates.get(candidate_field, [])
            route = workflow_route(project, workflow)
            if (
                route is None
                or route["backend"] != account["backend"]
                or route["credential_id"] != account["credential_id"]
                or not valid_identities(identities)
                or project["project_id"] not in identities
                or not workflow_enabled(project, workflow)
            ):
                continue
            try:
                if account["model"] in selected_models(
                    project, workflow, capabilities, route
                ):
                    return True
            except NativeSessionError:
                continue
    return False


def require_analysis_validation(policy, executor, profile, capabilities, reviewer):
    from vibearr_executor.validation_profile import STDLIB_PROFILE_ID

    from .native_validation import validation_diagnostics

    if policy.validation_profile != STDLIB_PROFILE_ID:
        raise NativeSessionError(
            "Project analysis requires the Python 3.12 unittest profile."
        )
    diagnostic = validation_diagnostics(
        policy, executor, profile, capabilities=capabilities
    )
    if diagnostic.get("ready") is not True:
        raise NativeSessionError(diagnostic["reason"])
    if diagnostic["profile"]["image"] != reviewer["qualification"]["image_digest"]:
        raise NativeSessionError(
            "Project analysis requires verification on the qualified reviewer's image."
        )


class NativePreflight:
    def __init__(
        self,
        client,
        executor,
        journal,
        *,
        registry=None,
        profile=None,
        github_check=preflight_repository,
    ):
        self.client, self.executor, self.journal = client, executor, journal
        self.registry = registry or NativeBackendRegistry()
        self.profile = profile
        self.github_check = github_check
        self.resources = NativeResources(journal.directory)
        self.manual_only = False
        self.intake_readiness_error = ""
        self.review_projects = []
        self.analysis_projects = []
        self.selection = None
        self.scoped = False
        self.ready_worker = None

    def selected_grant(self, project, purpose, *, route=None):
        account = self.selection.account if self.selection is not None else None
        if route is not None:
            if account is not None and any(
                account[key] != value for key, value in route.items()
            ):
                raise NativeSessionError(
                    "Preflight route differs from the selected task."
                )
            payload = {
                "scope": "preflight",
                "backend": route["backend"],
                "credential_id": route["credential_id"],
            }
        else:
            payload = {
                "scope": "preflight",
                "backend": "github",
                "credential_id": project["effective"][f"{purpose}_credential_id"],
                "project_id": project["project_id"],
            }
        if self.selection is not None:
            payload.update(self.selection.grant_data())
        grant = self.client.request("POST", "/api/v1/runner/secrets/", payload)
        if (
            route is not None
            and account is not None
            and not grant_matches(grant, account)
        ):
            raise NativeSessionError(
                "Preflight grant differs from the selected task connection."
            )
        return grant

    def candidates(self):
        if self.scoped:
            selection = self.selection
            if selection is None:
                return {}
            response = {"configuration_revision": selection.profile_revision}
            if selection.current(self.client, self.manual_only):
                response[SHARED_WORKFLOWS[selection.workflow]] = [selection.project_id]
            response.setdefault("project_ids", [])
            return response
        query = {"include_reviews": "true", "include_analysis": "true"}
        if self.manual_only:
            query["manual_only"] = "true"
        return self.client.request("GET", "/api/v1/runner/candidates/", query=query)

    def select_candidate_mode(self, capabilities):
        from .native_conformance import require_factory_capabilities as require_roles

        self.intake_readiness_error = ""
        try:
            require_roles(capabilities, ["intake"])
        except NativeSessionError as exc:
            self.intake_readiness_error = str(exc)
        self.manual_only = bool(self.intake_readiness_error)

    def select(self, configuration, state, *, dispatch_checkpoint, selection=None):
        from vibearr_executor.client import ExecutorUnavailable

        self.selection = selection
        self.scoped = selection is not None
        self.ready_worker = None
        data = state.setdefault("native_preflight", {"accounts": {}, "projects": {}})
        data["projects"] = {}
        data["reviews"] = {}
        data["analyses"] = {}
        self.review_projects = []
        self.analysis_projects = []
        if selection is not None and not selection.matches_profile(configuration):
            return []
        try:
            capabilities = self.executor.capabilities()
        except ExecutorUnavailable as exc:
            self.intake_readiness_error = str(exc)
            return []
        self.select_candidate_mode(capabilities)
        candidates = self.candidates()
        if candidates.get("configuration_revision") != configuration["revision"]:
            return []
        candidates = self.settle_pending(
            data,
            state,
            configuration,
            candidates=candidates,
            capabilities=capabilities,
            dispatch_checkpoint=dispatch_checkpoint,
        )
        if candidates.get("configuration_revision") != configuration["revision"]:
            return []
        ready = {
            workflow: self.select_projects(
                configuration,
                state,
                candidates.get(candidate_field, None if workflow == "coding" else []),
                workflow=workflow,
                dispatch_checkpoint=dispatch_checkpoint,
            )
            for workflow, (candidate_field, _) in WORKFLOWS.items()
        }
        self.journal.save(state)
        if self.pending_accounts(data):
            return []
        self.review_projects = ready["review"]
        self.analysis_projects = ready["analysis"]
        return ready["coding"]

    def claim_ready(self):
        from vibearr_executor.client import ExecutorUnavailable

        if self.ready_worker is None:
            return False
        try:
            return self.ready_worker == available_worker(self.executor.capabilities())
        except ExecutorUnavailable:
            return False

    def select_projects(
        self, configuration, state, identities, *, workflow, dispatch_checkpoint
    ):
        from vibearr_executor.client import ExecutorUnavailable
        from .native_conformance import require_factory_capabilities as require_roles
        from .native_conformance import require_private_review

        data = state["native_preflight"]
        reports = data[WORKFLOWS[workflow][1]]
        if not valid_identities(identities):
            reports["candidates"] = {
                "ready": False,
                "reason": "Source candidate identities are invalid.",
            }
            return []

        ready = []
        for project in configuration["projects"]:
            project_id = project["project_id"]
            if project_id not in identities or not workflow_enabled(project, workflow):
                continue
            report = {"ready": False, "reason": "Native preflight has not completed."}
            reports[str(project_id)] = report
            try:
                policy = ExecutionPolicy.from_data(project["execution_policy"])
                capabilities = self.executor.capabilities()
                worker = available_worker(capabilities) if self.scoped else None
                if self.scoped and worker is None:
                    raise NativeSessionError(
                        "Worker qualification or capacity blocks the selected task."
                    )
                route = workflow_route(project, workflow)
                models = selected_models(project, workflow, capabilities, route)
                if workflow != "coding":
                    reviewer = require_roles(capabilities, ["reviewer-code"])[
                        "reviewer-code"
                    ]
                    require_private_review(reviewer, analysis=workflow == "analysis")
                    if capabilities.get("accepting_work") is not True:
                        raise NativeSessionError(
                            "Worker capacity blocks a new read-only session."
                        )
                    if workflow == "analysis":
                        require_analysis_validation(
                            policy, self.executor, self.profile, capabilities, reviewer
                        )
                else:
                    self.check_coding_project(project, policy, capabilities, report)
                reference = route["credential_id"]
                if any(
                    credential["id"] == reference and credential.get("revoked_at")
                    for credential in configuration["credentials"]
                ):
                    raise NativeSessionError(
                        "Selected credential is revoked or disconnected."
                    )
                grant = self.selected_grant(project, "implementation", route=route)

                def scoped_checkpoint(**kwargs):
                    if configuration.get("schema_version") == 2:
                        kwargs["selected_accounts"] = [
                            {"backend": route["backend"], "credential_id": reference}
                        ]
                    return dispatch_checkpoint(**kwargs)

                def verify_candidate():
                    candidates = self.candidates()
                    identities = candidates.get(WORKFLOWS[workflow][0], [])
                    if (
                        candidates.get("configuration_revision")
                        != configuration["revision"]
                        or not valid_identities(identities)
                        or project_id not in identities
                    ):
                        raise NativeSessionError(
                            "Selected workflow has no current source candidate."
                        )

                for model in models:
                    available, reason = self.account_readiness(
                        project,
                        policy,
                        capabilities,
                        state,
                        scoped_checkpoint,
                        route=route,
                        model=model,
                        grant=grant,
                        verify_candidate=verify_candidate,
                        check_before_preparing=configuration.get("schema_version") == 2,
                    )
                    if not available:
                        break
                report.update(ready=available, reason=reason)
                if available:
                    self.ready_worker = worker
                    ready.append(project_id)
            except (
                APIError,
                DeliveryError,
                WorkspaceError,
                NativeSessionError,
                ExecutorUnavailable,
                ValueError,
                OSError,
            ) as exc:
                report["reason"] = str(exc)[:500]
        return ready

    def check_coding_project(self, project, policy, capabilities, report):
        from .factory_routing import require_factory_capabilities as require_factory
        from .native_conformance import require_factory_capabilities as require_roles
        from .native_validation import validation_diagnostics

        require_human_delivery(policy)
        if not self.manual_only:
            require_roles(capabilities, ["intake"])
        validation = validation_diagnostics(
            policy, self.executor, self.profile, capabilities=capabilities
        )
        if validation.get("ready") is not True:
            raise NativeSessionError(validation["reason"])
        require_factory(project["effective"].get("factory"), capabilities)
        private = project.get("fix_intent") == "private"
        repository = self.selected_grant(project, "issue" if private else "repository")
        if private and not verified_source_grant(
            repository,
            project["effective"].get("issue_credential_id"),
            "preflight-read-only",
        ):
            raise NativeSessionError(
                "Preflight grant differs from the selected GitHub source reader."
            )
        report["repository"] = self.github_check(repository, project)
        if not private:
            self.selected_grant(project, "issue")

    def account_readiness(
        self,
        project,
        policy,
        capabilities,
        state,
        dispatch_checkpoint,
        *,
        route,
        model,
        grant,
        verify_candidate,
        check_before_preparing=False,
    ):
        provider = route["backend"]
        adapter = self.registry.create(provider, self.executor)
        key_data = [
            provider,
            grant["credential"]["id"],
            grant["credential"]["version"],
            model,
            policy.runtime_profile,
            capabilities.get("binding_digest"),
            capabilities.get("instance_id"),
            capabilities.get("worker_boot"),
        ]
        key = hashlib.sha256(json.dumps(key_data).encode()).hexdigest()
        accounts = state["native_preflight"]["accounts"]
        entry = accounts.setdefault(key, {})
        if entry.get("pending") and entry.get("retiring"):
            return False, entry["reason"]
        request = entry.get("request")
        if (
            request
            and not entry.get("session")
            and now() >= datetime.fromisoformat(request["deadline"])
        ):
            entry["pending"] = True
            return (
                False,
                "Expired authentication is awaiting original-operation retirement.",
            )
        diagnostic = adapter.diagnostics(
            policy.to_data(), grant, model=model, proof=entry.get("proof")
        )
        if diagnostic.get("native_agent_ready") is True:
            return True, diagnostic["reason"]
        if entry.get("proof"):
            self.cleanup_probe(entry)
            entry.clear()
            diagnostic = adapter.diagnostics(policy.to_data(), grant, model=model)
        if diagnostic.get("auth_available") is not True:
            raise NativeSessionError(diagnostic["reason"])
        if entry.get("retry_at"):
            if datetime.fromisoformat(entry["retry_at"]) > now():
                raise NativeSessionError(entry["reason"])
            failures = entry.get("failures", 0)
            if failures >= 3:
                raise NativeSessionError(
                    "Authentication failed repeatedly; replace the selected credential."
                )
            self.cleanup_probe(entry)
            entry.clear()
            entry["failures"] = failures
        if any(
            other.get("pending") for other in accounts.values() if other is not entry
        ):
            return False, "Another selected account diagnostic is running."
        if (
            check_before_preparing
            and not entry.get("pending")
            and not dispatch_checkpoint()
        ):
            return (
                False,
                "The selected account is waiting for processing controls or usage.",
            )
        self.probe(
            entry,
            adapter,
            project,
            grant,
            state,
            dispatch_checkpoint,
            route=route,
            model=model,
            verify_candidate=verify_candidate,
        )
        if entry.get("proof"):
            return True, "Live selected-account authentication passed."
        return False, entry.get("reason", "Selected account authentication is running.")

    @staticmethod
    def pending_accounts(data):
        return any(entry.get("pending") for entry in data["accounts"].values())

    def probe(
        self,
        entry,
        adapter,
        project,
        grant,
        state,
        dispatch_checkpoint,
        *,
        route,
        model,
        verify_candidate,
    ):
        from vibearr_executor.client import ExecutorUnavailable

        if not entry.get("request"):
            entry["request"] = {
                "run_id": str(uuid4()),
                "operation_id": str(uuid4()),
                "deadline": (now() + timedelta(seconds=120)).isoformat(),
                "model": model,
                "policy": project["execution_policy"],
            }
            entry["pending"] = True
            if self.selection is not None:
                entry["selection"] = self.selection.data()
            self.journal.save(state)
        if entry["request"]["model"] != model:
            raise ReconciliationRequired(
                "Pending authentication request differs from the selected model."
            )
        self.resources.bind(entry["request"]["run_id"], self.executor)
        self.resources.reserve(
            entry["request"]["run_id"], entry["request"]["operation_id"]
        )
        try:
            if not entry.get("session"):
                session = adapter.prepare_auth_probe(
                    **entry["request"], credential=grant
                )
                self.resources.operation(
                    session.manifest["run_id"], session.manifest, kind="auth"
                )
                entry["session"] = session.to_data()
                self.journal.save(state)
            session = NativeSession.from_data(entry["session"])
            if session.account != {
                "backend": route["backend"],
                "credential_id": grant["credential"]["id"],
                "credential_version": grant["credential"]["version"],
                "model": model,
            }:
                raise ReconciliationRequired(
                    "Prepared authentication differs from the selected account or model."
                )
            if not callable(getattr(self.executor, "termination_receipt", None)):
                raise NativeSessionError(
                    "Install the matching executor SDK with protected operation presence readback."
                )
            self.resources.verify_presence(
                self.resources.load(session.manifest["run_id"]),
                session.manifest["operation_id"],
                self.executor,
            )
            self.resources.verify_dispatched(session.manifest["run_id"], self.executor)
            observed = adapter.reconcile(session)
            if observed["state"] == "not-started":
                if now() >= datetime.fromisoformat(entry["request"]["deadline"]):
                    self.retire_unstarted_probe(entry, session, observed, state)
                    return False

                def verify_authority():
                    credential = self.selected_grant(
                        project, "implementation", route=route
                    )["credential"]
                    if (
                        credential["id"] != session.account["credential_id"]
                        or credential["version"]
                        != session.account["credential_version"]
                    ):
                        raise NativeSessionError(
                            "Selected authentication credential changed before start."
                        )
                    verify_candidate()

                def before_start():
                    try:
                        allowed = dispatch_checkpoint(verify_authority=verify_authority)
                    except (APIError, NativeSessionError):
                        entry["reason"] = (
                            "Selected authentication authority could not be confirmed."
                        )
                        self.journal.save(state)
                        return False
                    if not allowed:
                        entry["reason"] = (
                            "Current processing controls are blocking authentication."
                        )
                        self.journal.save(state)
                        return False
                    if now() >= datetime.fromisoformat(entry["request"]["deadline"]):
                        return False
                    entry["start_intent"] = True
                    self.journal.save(state)
                    self.resources.dispatch(
                        session.manifest["run_id"], session.manifest["operation_id"]
                    )
                    return True

                result = adapter.start(session, before_start=before_start)
                if result is None and not entry.get("start_intent"):
                    reason = entry.get("reason", "Authentication expired before start.")
                    self.retire_unstarted_probe(entry, session, observed, state)
                    entry["reason"] = reason
                    self.journal.save(state)
                return bool(entry.get("pending"))
            if observed["state"] in {"running", "unknown"}:
                entry["reason"] = (
                    "Authentication operation is running or awaiting exact-operation reconciliation."
                )
                return True
            if not self.probe_terminated(session, observed):
                entry["reason"] = (
                    "Authentication descendant termination is unconfirmed; retain the original operation."
                )
                self.journal.save(state)
                return True
            entry["pending"] = False
            try:
                entry["proof"] = adapter.authentication_result(session)
                entry["reason"] = "Live selected-account authentication passed."
            except (NativeSessionError, ExecutorUnavailable, ValueError) as exc:
                entry["reason"] = str(exc)[:500]
                entry["retry_at"] = (now() + timedelta(minutes=5)).isoformat()
                entry["failures"] = entry.get("failures", 0) + 1
            self.journal.save(state)
            return False
        except (NativeSessionError, ExecutorUnavailable, OSError) as exc:
            entry["reason"] = str(exc)[:500]
            self.journal.save(state)
            return True

    def retire_unstarted_probe(self, entry, session, observed, state):
        run_id = session.manifest["run_id"]
        operation = session.manifest["operation_id"]
        resources = self.resources.load(run_id)
        if observed["state"] == "not-started":
            prepared = self.resources.verify_presence(
                resources, operation, self.executor
            )
            if prepared["state"] != "not-started":
                raise ReconciliationRequired(
                    "Authentication may have started; reconcile the original operation."
                )
            entry["retiring_before_start"] = True
            self.journal.save(state)
            observed = self.executor.stop(operation)
        proof = self.resources.verify_presence(resources, operation, self.executor)
        result = observed.get("result", {})
        if (
            observed["state"] != "exited"
            or observed.get("descendants_terminated") is not True
            or proof["state"] != "exited"
            or proof.get("resources_terminated") is not True
            or result.get("operation_id") != operation
            or result.get("run_id") != run_id
            or result.get("canceled") is not True
            or "started_at" not in result
            or result["started_at"] is not None
        ):
            raise ReconciliationRequired(
                "Authentication lacks verified termination before start."
            )
        self.clear_retired_probe(entry, state, run_id, operation, purge=True)

    def clear_retired_probe(self, entry, state, run_id, operation, *, purge):
        if purge:
            self.executor.purge(operation, run_id=run_id)
        failures = entry.get("failures", 0)
        entry.clear()
        if failures:
            entry["failures"] = failures
        self.journal.save(state)
        self.resources.path(run_id).unlink(missing_ok=True)

    def retire_unprepared_probe(self, entry, state):
        from vibearr_executor.client import ExecutorRejected

        self.mark_retiring(entry, state, "Authentication preparation is being retired.")
        request = entry["request"]
        run_id, operation = request["run_id"], request["operation_id"]
        resources = self.resources.load(run_id)
        if operation in resources.get("dispatched", {}):
            raise ReconciliationRequired(
                "Dispatched authentication lacks its original session."
            )
        if not callable(getattr(self.executor, "termination_receipt", None)):
            raise NativeSessionError(
                "Authentication retirement requires protected operation presence readback."
            )
        observed = self.executor.stop(operation)
        if operation in resources["operations"]:
            receipt = self.resources.verify_presence(
                resources, operation, self.executor
            )
        else:
            try:
                receipt = self.executor.termination_receipt(operation)
            except ExecutorRejected as exc:
                if exc.http_status != 404 or observed.get("state") != "not-started":
                    raise
                self.clear_retired_probe(entry, state, run_id, operation, purge=False)
                return
        result = observed.get("result", {})
        if (
            observed.get("state") == "exited"
            and observed.get("descendants_terminated") is True
            and result.get("canceled") is True
            and result.get("operation_id") == operation
            and result.get("run_id") == run_id
            and "started_at" in result
            and result["started_at"] is None
            and receipt.get("state") == "exited"
            and receipt.get("resources_terminated") is True
            and receipt.get("operation_id") == operation
            and receipt.get("run_id") == run_id
            and receipt.get("instance_id") == resources["instance_id"]
        ):
            self.clear_retired_probe(entry, state, run_id, operation, purge=True)

    def settle_pending(
        self,
        data,
        state,
        configuration,
        *,
        dispatch_checkpoint,
        candidates=None,
        capabilities=None,
        scoped=False,
        selection: TaskSelection | None = None,
    ):
        from vibearr_executor.client import ExecutorUnavailable

        if not self.pending_accounts(data):
            return candidates
        if scoped:
            self.scoped = True
            self.selection = selection
        if capabilities is None:
            try:
                capabilities = self.executor.capabilities()
            except ExecutorUnavailable as exc:
                for entry in data["accounts"].values():
                    if entry.get("pending"):
                        entry["reason"] = str(exc)[:500]
                self.journal.save(state)
                return candidates
            self.select_candidate_mode(capabilities)
        if candidates is None:
            candidates = self.candidates()
            if (
                not self.scoped
                and candidates.get("configuration_revision")
                != configuration["revision"]
            ):
                return candidates
        for entry in data["accounts"].values():
            if not entry.get("pending"):
                continue
            try:
                request = entry["request"]
                deadline = datetime.fromisoformat(request["deadline"])
                stale = self.scoped and (
                    self.selection is None
                    or not self.selection.matches_profile(configuration)
                    or entry.get("selection") != self.selection.data()
                    or not candidates.get(SHARED_WORKFLOWS[self.selection.workflow])
                )
                if not entry.get("session"):
                    self.resources.bind(request["run_id"], self.executor)
                    if entry.get("retiring") or stale or now() >= deadline:
                        self.retire_unprepared_probe(entry, state)
                    continue
                session = NativeSession.from_data(entry["session"])
                if request["model"] != session.account["model"]:
                    raise ReconciliationRequired(
                        "Pending authentication model differs from its prepared session."
                    )
                runtime_profile = request["policy"]["runtime_profile"]
                selected = account_selected(
                    configuration,
                    candidates,
                    session.account,
                    runtime_profile,
                    capabilities,
                )
                credential: dict = next(
                    (
                        value
                        for value in configuration["credentials"]
                        if value["id"] == session.account["credential_id"]
                    ),
                    {},
                )
                current_credential = credential.get(
                    "secret_version"
                ) == session.account["credential_version"] and not credential.get(
                    "revoked_at"
                )
                if (
                    entry.get("retiring")
                    or stale
                    or not selected
                    or not current_credential
                    or capabilities.get("binding_digest")
                    != session.runtime_binding_digest
                    or self.scoped
                    and (
                        capabilities.get("qualified") is not True
                        or capabilities.get("worker_boot")
                        != session.execution_identity.get("worker_boot")
                    )
                ):
                    self.retire_stale_probe(entry, session, state)
                    continue
                self.resources.verify_dispatched(
                    session.manifest["run_id"], self.executor
                )
                if entry.get("retiring_before_start") or now() >= deadline:
                    observed = self.executor.status(session.manifest["operation_id"])
                    if (
                        entry.get("retiring_before_start")
                        or observed["state"] == "not-started"
                    ):
                        self.retire_unstarted_probe(entry, session, observed, state)
                        continue
                adapter = self.registry.create(session.adapter, self.executor)
                observed = adapter.reconcile(session)
                if observed["state"] == "running":
                    scope = (
                        {"selected_accounts": [session.account]}
                        if configuration.get("schema_version") == 2
                        else {}
                    )
                    allowed = (
                        now() < deadline
                        and dispatch_checkpoint(active_prompt=True, **scope)
                        and now() < deadline
                    )
                    paused = observed.get("paused") is True
                    operation = session.manifest["operation_id"]
                    if allowed and paused:
                        candidates = self.candidates()
                        if (
                            candidates.get("configuration_revision")
                            != configuration["revision"]
                        ):
                            break
                        if not account_selected(
                            configuration,
                            candidates,
                            session.account,
                            runtime_profile,
                            capabilities,
                        ):
                            self.retire_stale_probe(entry, session, state)
                        elif now() < deadline:
                            if self.selection is not None:
                                project = task_project(
                                    configuration, self.selection.project_id
                                )
                                grant = self.selected_grant(
                                    project,
                                    "implementation",
                                    route=self.selection.account,
                                )
                                if not grant_matches(grant, session.account):
                                    self.retire_stale_probe(entry, session, state)
                                    continue
                                if (
                                    not dispatch_checkpoint(active_prompt=True, **scope)
                                    or now() >= deadline
                                ):
                                    continue
                            self.executor.resume(operation)
                    elif not allowed and not paused:
                        self.executor.pause(operation)
                if not self.probe_terminated(session, observed):
                    continue
                entry["pending"] = False
                try:
                    entry["proof"] = adapter.authentication_result(session)
                except (NativeSessionError, ExecutorUnavailable, ValueError) as exc:
                    entry["reason"] = str(exc)[:500]
                    entry["retry_at"] = (now() + timedelta(minutes=5)).isoformat()
                    entry["failures"] = entry.get("failures", 0) + 1
            except (NativeSessionError, ExecutorUnavailable, OSError) as exc:
                entry["reason"] = str(exc)[:500]
        self.journal.save(state)
        return candidates

    def probe_terminated(self, session, observed):
        if (
            observed.get("state") != "exited"
            or observed.get("descendants_terminated") is not True
        ):
            return False
        if self.scoped:
            manifest = session.manifest
            receipt = self.resources.verify_presence(
                self.resources.load(manifest["run_id"]),
                manifest["operation_id"],
                self.executor,
            )
            return (
                receipt["state"] == "exited"
                and receipt.get("resources_terminated") is True
            )
        return True

    def mark_retiring(self, entry, state, reason):
        if not entry.get("retiring"):
            entry.update(retiring=True, reason=reason)
            self.journal.save(state)

    def retire_stale_probe(self, entry, session, state):
        self.mark_retiring(
            entry, state, "Authentication selection or eligible work changed."
        )
        run_id, operation = session.manifest["run_id"], session.manifest["operation_id"]
        self.resources.bind(run_id, self.executor)
        resources = self.resources.load(run_id)
        self.resources.verify_presence(resources, operation, self.executor)
        observed = self.executor.stop(operation)
        receipt = self.resources.verify_presence(resources, operation, self.executor)
        if (
            observed.get("state") == "exited"
            and observed.get("descendants_terminated") is True
            and receipt["state"] == "exited"
            and receipt.get("resources_terminated") is True
        ):
            self.clear_retired_probe(entry, state, run_id, operation, purge=True)

    def cleanup_probe(self, entry):
        session = entry.get("session")
        if not session:
            return
        record = NativeSession.from_data(session)
        observed = self.executor.status(record.manifest["operation_id"])
        if observed.get("state") != "exited" or not observed.get(
            "descendants_terminated"
        ):
            raise NativeSessionError(
                "Previous authentication resources are not terminated."
            )
        self.executor.purge(
            record.manifest["operation_id"], run_id=record.manifest["run_id"]
        )
        self.resources.path(record.manifest["run_id"]).unlink(missing_ok=True)

    def retire_pending_probe(self, entry, state):
        if session := entry.get("session"):
            self.retire_stale_probe(entry, NativeSession.from_data(session), state)
        else:
            self.mark_retiring(entry, state, "Authentication authority was lost.")
            self.resources.bind(entry["request"]["run_id"], self.executor)
            self.retire_unprepared_probe(entry, state)
        if entry.get("pending"):
            raise ReconciliationRequired(
                "Authentication termination remains uncertain."
            )

    def invalidate_account(self, state, account, reason):
        for entry in state.get("native_preflight", {}).get("accounts", {}).values():
            if entry.get("proof", {}).get("account") == account:
                entry.pop("proof", None)
                entry["reason"] = reason[:500]
                entry["retry_at"] = (now() + timedelta(minutes=5)).isoformat()
        self.journal.save(state)

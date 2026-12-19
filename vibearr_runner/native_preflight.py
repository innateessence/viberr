"""Eligible-work preflight caches actual auth proof, never a readiness toggle."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
from uuid import uuid4

from .client import APIError
from .delivery import DeliveryError
from .native_github import preflight_repository
from .native_resources import NativeResources
from .native_sessions import NativeBackendRegistry, NativeSession, NativeSessionError
from .policy import ExecutionPolicy
from .recovery import ReconciliationRequired
from .workspaces import WorkspaceError
from .factory_delivery import require_human_delivery


def now():
    return datetime.now(timezone.utc)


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

    def selected_grant(self, project, purpose):
        reference = project["effective"][f"{purpose}_credential_id"]
        if purpose == "implementation":
            payload = {
                "scope": "preflight",
                "backend": project["effective"]["implementation_backend"],
                "credential_id": reference,
            }
        else:
            payload = {
                "scope": "preflight",
                "backend": "github",
                "credential_id": reference,
                "project_id": project["project_id"],
            }
        return self.client.request("POST", "/api/v1/runner/secrets/", payload)

    def select(self, configuration, state, *, dispatch_checkpoint):
        from vibearr_executor.client import ExecutorUnavailable
        from .native_conformance import require_factory_capabilities as require_roles

        data = state.setdefault("native_preflight", {"accounts": {}, "projects": {}})
        data["projects"] = {}
        data["reviews"] = {}
        data["analyses"] = {}
        self.review_projects = []
        self.analysis_projects = []
        self.intake_readiness_error = ""
        try:
            capabilities = self.executor.capabilities()
        except ExecutorUnavailable as exc:
            self.intake_readiness_error = str(exc)
            return []
        try:
            require_roles(capabilities, ["intake"])
        except NativeSessionError as exc:
            self.intake_readiness_error = str(exc)
        self.manual_only = bool(self.intake_readiness_error)
        query = {"include_reviews": "true", "include_analysis": "true"}
        if self.manual_only:
            query["manual_only"] = "true"
        candidates = self.client.request(
            "GET", "/api/v1/runner/candidates/", query=query
        )
        if candidates.get("configuration_revision") != configuration["revision"]:
            return []
        self.settle_pending(
            data, state, configuration, dispatch_checkpoint=dispatch_checkpoint
        )
        ready = self.select_projects(
            configuration,
            state,
            candidates.get("project_ids"),
            workflow="coding",
            dispatch_checkpoint=dispatch_checkpoint,
        )
        reviews = self.select_projects(
            configuration,
            state,
            candidates.get("review_project_ids", []),
            workflow="review",
            dispatch_checkpoint=dispatch_checkpoint,
        )
        analyses = self.select_projects(
            configuration,
            state,
            candidates.get("analysis_project_ids", []),
            workflow="analysis",
            dispatch_checkpoint=dispatch_checkpoint,
        )
        self.journal.save(state)
        if self.pending_accounts(data):
            return []
        self.review_projects = reviews
        self.analysis_projects = analyses
        return ready

    def select_projects(
        self, configuration, state, identities, *, workflow, dispatch_checkpoint
    ):
        from vibearr_executor.client import ExecutorUnavailable
        from .native_conformance import require_factory_capabilities as require_roles
        from .native_conformance import require_private_review

        data = state["native_preflight"]
        reports = data[
            {"coding": "projects", "review": "reviews", "analysis": "analyses"}[
                workflow
            ]
        ]
        if not isinstance(identities, list) or any(
            type(value) is not int or value < 1 for value in identities
        ):
            reports["candidates"] = {
                "ready": False,
                "reason": "Source candidate identities are invalid.",
            }
            return []

        ready = []
        for project in configuration["projects"]:
            project_id = project["project_id"]
            if project_id not in identities:
                continue
            if workflow != "coding":
                if project.get(
                    f"{workflow}_dispatch_available"
                ) is not True or project.get(f"{workflow}_errors"):
                    continue
            elif (
                project.get("errors")
                or project.get("native_dispatch_available") is False
            ):
                continue
            report = {"ready": False, "reason": "Native preflight has not completed."}
            reports[str(project_id)] = report
            try:
                policy = ExecutionPolicy.from_data(project["execution_policy"])
                capabilities = self.executor.capabilities()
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
                available, reason = self.account_readiness(
                    project, policy, capabilities, state, dispatch_checkpoint
                )
                report.update(ready=available, reason=reason)
                if available:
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
        repository = self.selected_grant(project, "repository")
        report["repository"] = self.github_check(repository, project)
        self.selected_grant(project, "issue")

    def account_readiness(
        self, project, policy, capabilities, state, dispatch_checkpoint
    ):
        grant = self.selected_grant(project, "implementation")
        provider = project["effective"]["implementation_backend"]
        model = project["effective"]["implementation_model"]
        adapter = self.registry.create(provider, self.executor)
        key_data = [
            provider,
            grant["credential"]["id"],
            grant["credential"]["version"],
            model,
            policy.runtime_profile,
            capabilities.get("binding_digest"),
            capabilities.get("instance_id"),
        ]
        key = hashlib.sha256(json.dumps(key_data).encode()).hexdigest()
        accounts = state["native_preflight"]["accounts"]
        entry = accounts.setdefault(key, {})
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
        self.probe(entry, adapter, project, grant, state, dispatch_checkpoint)
        if entry.get("proof"):
            return True, "Live selected-account authentication passed."
        return False, entry.get("reason", "Selected account authentication is running.")

    @staticmethod
    def pending_accounts(data):
        return any(entry.get("pending") for entry in data["accounts"].values())

    def probe(self, entry, adapter, project, grant, state, dispatch_checkpoint):
        from vibearr_executor.client import ExecutorUnavailable

        if not entry.get("request"):
            entry["request"] = {
                "run_id": str(uuid4()),
                "operation_id": str(uuid4()),
                "deadline": (now() + timedelta(seconds=120)).isoformat(),
                "model": project["effective"]["implementation_model"],
                "policy": project["execution_policy"],
            }
            entry["pending"] = True
            self.journal.save(state)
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
                    self.retire_expired_probe(entry, session, observed, state)
                    return False

                def verify_authority():
                    credential = self.selected_grant(project, "implementation")[
                        "credential"
                    ]
                    if (
                        credential["id"] != session.account["credential_id"]
                        or credential["version"]
                        != session.account["credential_version"]
                    ):
                        raise NativeSessionError(
                            "Selected authentication credential changed before start."
                        )

                def before_start():
                    if not dispatch_checkpoint(verify_authority=verify_authority):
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
                if result is None and now() >= datetime.fromisoformat(
                    entry["request"]["deadline"]
                ):
                    self.retire_expired_probe(entry, session, observed, state)
                return bool(entry.get("pending"))
            if observed["state"] in {"running", "unknown"}:
                entry["reason"] = (
                    "Authentication operation is running or awaiting exact-operation reconciliation."
                )
                return True
            if observed.get("descendants_terminated") is not True:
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

    def retire_expired_probe(self, entry, session, observed, state):
        run_id = session.manifest["run_id"]
        operation = session.manifest["operation_id"]
        resources = self.resources.load(run_id)
        if observed["state"] == "not-started":
            prepared = self.resources.verify_presence(
                resources, operation, self.executor
            )
            if prepared["state"] != "not-started":
                raise ReconciliationRequired(
                    "Expired authentication may have started; reconcile the original operation."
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
                "Expired authentication lacks verified termination before start."
            )
        self.executor.purge(operation, run_id=run_id)
        failures = entry.get("failures", 0)
        entry.clear()
        if failures:
            entry["failures"] = failures
        self.journal.save(state)
        self.resources.path(run_id).unlink(missing_ok=True)

    def settle_pending(self, data, state, configuration, *, dispatch_checkpoint):
        from vibearr_executor.client import ExecutorUnavailable

        for entry in data["accounts"].values():
            if not entry.get("pending"):
                continue
            try:
                self.resources.bind(entry["request"]["run_id"], self.executor)
                if not entry.get("session"):
                    request = entry["request"]
                    if now() >= datetime.fromisoformat(request["deadline"]):
                        observed = self.executor.stop(request["operation_id"])
                        entry["pending"] = observed.get("state") not in {
                            "exited",
                            "not-started",
                        }
                    continue
                session = NativeSession.from_data(entry["session"])
                self.resources.verify_dispatched(
                    session.manifest["run_id"], self.executor
                )
                deadline = datetime.fromisoformat(entry["request"]["deadline"])
                if entry.get("retiring_before_start") or now() >= deadline:
                    observed = self.executor.status(session.manifest["operation_id"])
                    if (
                        entry.get("retiring_before_start")
                        or observed["state"] == "not-started"
                    ):
                        self.retire_expired_probe(entry, session, observed, state)
                        continue
                adapter = self.registry.create(session.adapter, self.executor)
                current = self.executor.capabilities()
                selected = any(
                    project["effective"].get("implementation_backend")
                    == session.account["backend"]
                    and project["effective"].get("implementation_credential_id")
                    == session.account["credential_id"]
                    and project["effective"].get("implementation_model")
                    == session.account["model"]
                    for project in configuration["projects"]
                )
                credential = next(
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
                    current.get("binding_digest") != session.runtime_binding_digest
                    or not selected
                    or not current_credential
                ):
                    observed = self.executor.stop(session.manifest["operation_id"])
                    entry["pending"] = not (
                        observed.get("state") == "exited"
                        and observed.get("descendants_terminated") is True
                    )
                    entry["reason"] = (
                        "Selected credential or runtime changed; previous authentication operation is being stopped."
                    )
                    continue
                observed = adapter.reconcile(session)
                if observed["state"] == "running":
                    allowed = (
                        now() < deadline
                        and dispatch_checkpoint(active_prompt=True)
                        and now() < deadline
                    )
                    paused = observed.get("paused") is True
                    operation = session.manifest["operation_id"]
                    if allowed and paused:
                        self.executor.resume(operation)
                    elif not allowed and not paused:
                        self.executor.pause(operation)
                if (
                    observed.get("state") != "exited"
                    or observed.get("descendants_terminated") is not True
                ):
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

    def stop_owned(self, state):
        observations = []
        for entry in state.get("native_preflight", {}).get("accounts", {}).values():
            request = entry.get("request")
            if not request or not entry.get("pending"):
                continue
            operation = request["operation_id"]
            self.resources.bind(request["run_id"], self.executor)
            self.resources.verify_dispatched(request["run_id"], self.executor)
            observed = self.executor.stop(operation)
            observations.append(observed)
            entry["pending"] = not (
                observed.get("state") == "exited"
                and observed.get("descendants_terminated") is True
            )
        self.journal.save(state)
        return observations

    def invalidate_account(self, state, account, reason):
        for entry in state.get("native_preflight", {}).get("accounts", {}).values():
            if entry.get("proof", {}).get("account") == account:
                entry.pop("proof", None)
                entry["reason"] = reason[:500]
                entry["retry_at"] = (now() + timedelta(minutes=5)).isoformat()
        self.journal.save(state)

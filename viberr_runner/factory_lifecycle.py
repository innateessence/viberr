"""Factory role sessions reuse the native claim, workspace and operation journal."""

from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
from uuid import uuid4

from .automatic import (
    AutomaticChecksError,
    append_native_visual_check,
    automatic_project,
    cache_binding,
    freeze_automatic_checks,
    load_baseline,
    proposed_tool_requests,
)
from .drain import requested as drain_requested
from .factory_contract import (
    FactoryContractError,
    MAX_PROJECT_SETUP_CORRECTION_BYTES,
    PROJECT_SETUP_FAILURE,
    artifact_document,
    coverage_receipt,
    repairs_used,
    validate_payload,
    validate_review_report,
    validate_setup_correction,
)
from .factory_references import (
    approved_urls,
    check_reference_authority,
    freeze_intake_references,
    freeze_prompt,
    prepared_prompt,
    reject_reference_echo,
    saved_references,
)
from .factory_roles import prompt, retain_criteria, validate_issue_intake
from .factory_routing import factory_progress_stage
from .factory_visual import (
    PlatformRendererUnavailable,
    expected_visual_inputs,
    require_platform_renderers,
)
from .native_contract import (
    agent_intent,
    agent_result,
    canonical,
    digest,
    plan_document,
)
from .native_sessions import NativeSession, NativeSessionError
from .native_validation import CandidateSource
from .native_workspace import artifact_file, save_artifact
from .platform_verification import (
    PLATFORM_VERIFICATION_VERSION,
    intake_platforms,
)
from .recovery import ReconciliationRequired
from .shared_dispatch import routed_fix
from .workspaces import git


class FactoryLifecycle:
    def __init__(self, host):
        self.host = host
        self.state = host.native.setdefault(
            "factory",
            {
                "schema_version": 1,
                "stage": "intake",
                "round": 1,
                "roles": {},
                "artifacts": {},
            },
        )

    @property
    def configuration(self):
        return self.host.snapshot["effective"]["factory"]

    def source(self):
        from .review_batches import (
            REVIEW_COVERAGE_VERSION,
            ReviewBatchError,
            review_checkout_identity,
        )

        checkout = self.host.workspace().checkout
        if (
            self.host.snapshot.get("factory_review_coverage_version")
            == REVIEW_COVERAGE_VERSION
        ):
            try:
                commit, tree = review_checkout_identity(checkout)
            except ReviewBatchError as exc:
                raise NativeSessionError(str(exc)) from None
            source = CandidateSource.from_git(checkout, commit)
            if source.tree_sha != tree:
                raise NativeSessionError(
                    "Factory role source differs from its inspected checkout tree."
                )
            return source
        return CandidateSource.from_git(checkout, git(["rev-parse", "HEAD"], checkout))

    def specification_payload(self):
        return self.state["artifacts"]["specification"]["document"]["payload"]

    def recovery(self):
        from .factory_recovery import FactoryRecovery

        return FactoryRecovery(self.host, self.state)

    def automatic_intake(self, source):
        context = self.host.native["context"]["document"]
        if source.digest != context["source_digest"]:
            raise ReconciliationRequired(
                "Automatic intake differs from the pinned source."
            )
        if self.host.followup:
            return self.host.automatic_followup_checks()
        if "retained_fix" in self.host.snapshot:
            return self.host.native["retained_requirements"]["automatic_checks"]
        if "automatic_baseline" in self.state:
            return self.state["automatic_baseline"]
        binding = cache_binding(
            context, source, project_id=self.host.snapshot.get("project_id")
        )
        if context.get("factory_generation"):
            previous = self.host.native["factory_generations"][-1]["factory"]
            proposal = previous["artifacts"]["intake"]["document"]["payload"][
                "automatic_checks"
            ]
            try:
                current = freeze_automatic_checks(proposal, source)
            except AutomaticChecksError as exc:
                raise AutomaticChecksError(
                    f"The refreshed base changed the Automatic inputs. {exc}", "waiting"
                ) from None
            if current != proposal:
                raise AutomaticChecksError(
                    "The refreshed base changed the frozen Automatic inputs.", "waiting"
                )
        else:
            proposal = load_baseline(self.host.journal.directory, binding, source)
            receipt = proposal.get("tool_resolution", {}) if proposal else {}
            if receipt.get("schema_version") == 2:
                from .native_automatic import matches_intake_tool_receipt

                boot = context["factory"]["profiles"]["intake"]["qualification"][
                    "worker_boot"
                ]
                if not matches_intake_tool_receipt(receipt, context, boot):
                    proposal = None
        self.state["automatic_baseline"] = proposal
        self.state["automatic_binding"] = binding
        self.host.save()
        return proposal

    @property
    def platform_verification(self):
        return (
            self.host.snapshot.get("factory_platform_verification_version")
            == PLATFORM_VERIFICATION_VERSION
        )

    def require_intake_renderer(self, intake):
        if self.platform_verification and intake["verdict"] == "accept":
            try:
                require_platform_renderers(intake_platforms(intake))
            except PlatformRendererUnavailable as exc:
                if automatic_project(self.host.snapshot):
                    raise AutomaticChecksError(str(exc), outcome="waiting") from None
                raise NativeSessionError(str(exc)) from None

    def setup_failure_status(self, failure, manifest, identity):
        operation = failure["operation_id"]
        resources = self.host.resources.load(self.host.run_id)
        if resources["operations"].get(operation) != {
            "kind": manifest["phase"],
            "manifest": manifest,
        } or operation not in resources.get("dispatched", {}):
            raise ReconciliationRequired(
                "Automatic setup correction lacks its original worker operation."
            )
        terminal = self.host.resources.verify_presence(
            resources, operation, self.host.executor
        )
        observed = self.host.executor.status(operation)
        if (
            terminal["state"] != "exited"
            or terminal.get("resources_terminated") is not True
            or terminal.get("receipt_digest") != failure["receipt_digest"]
            or observed.get("state") != "exited"
            or observed.get("descendants_terminated") is not True
            or observed.get("receipt_digest") != failure["receipt_digest"]
            or observed.get("execution_identity") != identity
        ):
            raise ReconciliationRequired(
                "Automatic setup correction lacks its terminal worker receipt."
            )
        return observed["result"]

    def attest_setup_correction(self, correction):
        failure = correction["failure"]
        proof = failure["proof"]
        expected = proof["result"]
        observed = self.setup_failure_status(
            failure, proof["manifest"], expected["execution_identity"]
        )
        if failure["reason"] == PROJECT_SETUP_FAILURE:
            from viberr_executor.contracts import Rejected

            from .project_setup import project_setup_failure_projection

            request = self.state["roles"]["intake"]["project_setup"]["binding"][
                "request"
            ]
            original = {
                **failure,
                "proof": {
                    "manifest": proof["manifest"],
                    "profile": proof["profile"],
                    "result": observed,
                },
            }
            try:
                if (
                    project_setup_failure_projection(original, request=request)
                    == failure
                ):
                    return
            except Rejected as exc:
                raise ReconciliationRequired(str(exc)) from None
        elif observed == expected:
            return
        raise ReconciliationRequired("The original Automatic setup failure changed.")

    def require_project_setup_model_admission(self, correction_deadline=None):
        if drain_requested(self.host.journal.directory) is not None:
            raise AutomaticChecksError(
                "Runner maintenance is draining before the next project setup model action.",
                "waiting",
            )
        if correction_deadline is not None:
            from .project_setup import require_project_setup_operation_capacity

            require_project_setup_operation_capacity(self.host, correction_deadline)

    def prepare_project_intake(
        self, data, source, intake, request, capabilities, correction
    ):
        from .project_setup import (
            ProjectSetupFailure,
            correction_diagnostic,
            prepare_project_setup,
            project_setup_deadline,
        )

        entry = data.setdefault("project_setup", {})
        deadline = entry.get("binding", {}).get("deadline")
        if deadline is None:
            deadline = (
                correction["failure"]["deadline"]
                if correction is not None
                else project_setup_deadline(self.host, data["request"]["deadline"])
            )
        try:
            return prepare_project_setup(
                self.host, entry, source, request, capabilities, deadline=deadline
            )
        except ProjectSetupFailure as exc:
            recovery = self.recovery()
            if (
                correction is not None
                or self.host.native.get("plan")
                or repairs_used(self.host.native) >= recovery.limit
                or recovery.budget.remaining("implementation") <= 0
                or self.host.run["run"].get("cancellation_requested_at")
                or not self.host.local_checkpoint()
                or datetime.fromisoformat(deadline) <= datetime.now(timezone.utc)
            ):
                raise
            self.require_project_setup_model_admission(deadline)
            failure = {"original_result_id": data["result_id"], **exc.failure}
            if len(canonical(failure)) > MAX_PROJECT_SETUP_CORRECTION_BYTES:
                raise AutomaticChecksError(
                    "Project setup correction evidence exceeds its reporting limit.",
                    "waiting",
                ) from None
            failure = validate_setup_correction(failure)
            diagnostic = correction_diagnostic(self.host.executor, failure, exc.result)
            self.host.native["intake_setup_correction"] = {
                "context_id": self.host.native["context"]["id"],
                "failure": failure,
                "deadline": deadline,
                "intake": deepcopy(intake),
                "diagnostic": diagnostic,
            }
            self.host.save()
            return None

    def prepare_automatic_intake(
        self, data, source, intake, proposal, requests, capabilities, correction
    ):
        from viberr_executor.build_plan import junit_tool_path
        from viberr_executor.tool_resolution import tool_resolution_context

        from .automatic_setup import prepare_intake_tools
        from .native_automatic import setup_failure_phase, setup_failure_policy

        entry = data.setdefault("tool_resolution", {})
        if correction is not None:
            entry.setdefault("deadline", correction["failure"]["deadline"])
        try:
            return prepare_intake_tools(
                self.host, entry, source, proposal, requests, capabilities
            )
        except AutomaticChecksError as exc:
            failure = getattr(exc, "setup_failure", None)
            if failure is None or correction is not None:
                raise
            recovery = self.recovery()
            if (
                self.host.followup
                or "retained_fix" in self.host.snapshot
                or self.host.native.get("plan")
                or repairs_used(self.host.native) >= recovery.limit
                or recovery.budget.remaining("implementation") <= 0
                or self.host.run["run"].get("cancellation_requested_at")
                or not self.host.local_checkpoint()
            ):
                raise
            deadline = min(
                datetime.fromisoformat(failure["deadline"]),
                datetime.fromisoformat(data["request"]["deadline"]),
            )
            if deadline <= datetime.now(timezone.utc):
                raise
            operation = failure["operation_id"]
            phase, profile = setup_failure_phase(failure["reason"])
            original = (
                entry if phase == "setup" else entry.get("environment_preparation", {})
            )
            manifest = original.get("manifest", {})
            if (
                manifest.get("operation_id") != operation
                or manifest.get("source_digest") != source.digest
                or manifest.get("profile_id") != profile
                or manifest.get("phase") != phase
            ):
                raise ReconciliationRequired(
                    "Automatic setup correction lacks its original worker operation."
                ) from None
            proof = {
                "manifest": manifest,
                "result": self.setup_failure_status(
                    failure, manifest, original["execution_identity"]
                ),
            }
            if phase == "setup":
                proof["resolution_context"] = tool_resolution_context(
                    requests,
                    original["execution_identity"]["binding_digest"],
                    junit_tools=sorted(
                        {
                            junit_tool_path(check["argv"][0])
                            for check in proposal["checks"]
                            if any(
                                output["kind"] == "junit"
                                for output in check["evidence"]
                            )
                        }
                    ),
                    proposal={
                        "policy_digest": self.host.policy.digest,
                        "proposal_digest": digest(proposal),
                    },
                )
            else:
                preparation = proof["result"]["environment_preparation"]["binding"]
                if (
                    preparation["proposal_digest"] != digest(proposal)
                    or preparation["request_digest"] != digest(requests)
                    or preparation["resolution_operation_id"]
                    != entry["manifest"]["operation_id"]
                ):
                    raise ReconciliationRequired(
                        "The failed launcher proof differs from original intake."
                    ) from None
            try:
                binding = validate_setup_correction(
                    {"original_result_id": data["result_id"], **failure, "proof": proof}
                )
            except FactoryContractError as invalid:
                raise ReconciliationRequired(str(invalid)) from None
            if setup_failure_policy(binding) != self.host.policy.digest:
                raise ReconciliationRequired(
                    "Automatic setup failure belongs to another policy."
                ) from None
            self.host.native["intake_setup_correction"] = {
                "context_id": self.host.native["context"]["id"],
                "failure": binding,
                "deadline": deadline.isoformat(),
                "intake": deepcopy(intake),
            }
            self.host.save()
            return None

    def step(self):
        if self.state.get("schema_version") != 1:
            raise ReconciliationRequired(
                "Unsupported factory journal; retain the original run."
            )
        stage = self.state["stage"]
        if stage == "intake":
            previous = self.state.get("previous_specification")
            payload = {"previous_specification": previous} if previous else None
            correction = self.host.native.get("intake_setup_correction")
            if (
                correction
                and correction["context_id"] != self.host.native["context"]["id"]
            ):
                correction = None
            artifact = self.run_role(
                "intake",
                key="intake:setup-correction" if correction else "intake",
                payload=payload,
                setup_correction=correction,
            )
            if artifact is None:
                return "running"
            result = artifact["document"]["payload"]
            if not self.host.issue_intake_required:
                validate_issue_intake(self.host.native["context"], result)
                if previous and result["verdict"] == "accept":
                    retain_criteria(previous["document"]["payload"], result)
            if result.get("questions_about") == "automatic_checks":
                self.state["stage"] = "finished"
                question = " ".join(result["questions"])
                return self.host.automatic_block(
                    AutomaticChecksError(f"{question}\n{result['rationale']}")
                )
            if result["verdict"] != "accept":
                outcome = (
                    "needs_info" if result["verdict"] == "needs_info" else "rejected"
                )
                failure = f"Factory {outcome}: {result['rationale']}"
                if self.host.issue_intake_required:
                    decision = (
                        "needs information"
                        if outcome == "needs_info"
                        else "rejected this task"
                    )
                    if (
                        outcome == "rejected"
                        and self.host.run["item"].get("source") == "github"
                    ):
                        decision = "rejected this issue"
                    failure = f"Intake {decision}. {result['rationale']}"
                self.host.native.update(outcome=outcome, failure=failure[:2000])
                self.state["stage"] = "finished"
                self.host.save()
                return self.host.finish_failure()
            if (
                self.host.followup
                and automatic_project(self.host.snapshot)
                and result.get("automatic_checks")
                != self.host.automatic_followup_checks()
            ):
                raise AutomaticChecksError(
                    "Follow-up intake changed the original verified Automatic checks. Queue it again.",
                    "waiting",
                )
            if self.host.factory_enabled:
                self.require_intake_renderer(result)
                self.state["stage"] = "specification"
            else:
                self.state["stage"] = "finished"
                self.host.native["phase"] = "ordinary_plan"
            self.host.save()
            return "continue"
        if stage == "specification":
            intake = self.state["artifacts"]["intake"]
            artifact = self.run_role(
                "specification", key="specification", payload={"intake": intake}
            )
            if artifact is None:
                return "running"
            result = artifact["document"]["payload"]
            retain_criteria(intake["document"]["payload"], result)
            self.save_plan(result)
            self.state["specification_payload"] = result
            self.state["stage"] = "build"
            self.host.native["phase"] = "factory"
            self.host.save()
            return "continue"
        from .factory_reviews import FactoryReviewLoop

        return FactoryReviewLoop(self).step()

    def save_plan(self, payload):
        context = self.host.native["context"]
        criteria = [
            (
                entry
                if isinstance(entry, str)
                else entry.get("description", entry.get("text"))
            )
            for entry in payload["criteria"]
        ]
        document = plan_document(
            context_id=context["id"],
            context_digest=context["digest"],
            problem=context["document"]["source"]["title"],
            approach=payload["scope"] + "\n\n" + "\n".join(payload["verification"]),
            acceptance_criteria=criteria,
            factory_specification=self.state["artifacts"]["specification"],
        )
        request = self.state.setdefault(
            "plan_request", {"operation_id": str(uuid4()), "document": document}
        )
        if request["document"] != document:
            raise ReconciliationRequired(
                "Frozen factory plan changed before acknowledgement."
            )
        self.host.save()
        saved = self.host.metadata_request(
            f"/api/v1/runner/runs/{self.host.run_id}/plans/",
            {
                "claim_token": self.host.token,
                **request,
                "reason": "Actual factory specification and acceptance criteria.",
            },
        )["plan"]
        if (
            saved.get("document") != request["document"]
            or saved.get("presentation_only")
            or saved.get("unavailable")
        ):
            raise ReconciliationRequired(
                "Saved factory specification plan differs from the original request."
            )
        self.host.native["plan"] = saved
        self.state["plan"] = saved
        self.host.save()
        return saved

    def save_artifact(self, role, payload, *, key, execution=None, source=None):
        source = source or self.source()
        context = self.host.native["context"]
        plan = self.host.native.get("plan")
        base_sha = context["document"]["repository"]["base_revision"]
        if role not in {"intake", "specification"}:
            base_sha = (
                self.host.native.get("candidate", {})
                .get("workspace", {})
                .get("base_revision", base_sha)
            )
        operation = self.state.setdefault("artifact_requests", {}).get(key)
        if operation is None:
            document = artifact_document(
                run_id=self.host.run_id,
                operation_id=str(uuid4()),
                role=role,
                round=self.state["round"],
                context_id=context["id"],
                context_digest=context["digest"],
                specification_id=plan["id"] if plan else None,
                specification_digest=plan["digest"] if plan else "",
                source_digest=source.digest,
                tree_sha=source.tree_sha,
                base_sha=base_sha,
                head_sha=(
                    "" if role in {"intake", "specification"} else source.commit_sha
                ),
                configuration_digest=digest(self.host.snapshot),
                payload=deepcopy(payload),
                **({"execution": execution} if execution is not None else {}),
            )
            operation = {
                "operation_id": document["operation_id"],
                "document": document,
                "reason": "Recorded factory " + role + " evidence.",
            }
            self.state["artifact_requests"][key] = operation
            self.host.save()
        elif (
            operation["document"]["payload"] != payload
            or operation["document"]["source_digest"] != source.digest
            or operation["document"]["context_id"] != context["id"]
        ):
            raise ReconciliationRequired(
                "Factory artifact changed before acknowledgement."
            )
        saved = self.host.metadata_request(
            f"/api/v1/runner/runs/{self.host.run_id}/factory/artifacts/",
            {"claim_token": self.host.token, **operation},
        )["artifact"]
        if saved.get("document") != operation["document"] or saved.get(
            "digest"
        ) != digest(operation["document"]):
            raise ReconciliationRequired(
                "Factory artifact acknowledgement differs from the frozen evidence."
            )
        self.state["artifacts"][key] = saved
        self.host.save()
        return saved

    def require_role_registration(self, role, capabilities):
        from .native_conformance import require_factory_capabilities

        selected = require_factory_capabilities(capabilities, [role])[role]
        frozen = self.host.native["context"]["document"]["factory"]["profiles"].get(
            role
        )
        if (
            frozen is None
            or {k: v for k, v in frozen.items() if k != "registration"} != selected
        ):
            raise ReconciliationRequired(
                "Factory role registration changed; reconcile the original worker boot."
            )

    def run_role(
        self,
        role,
        *,
        key,
        payload=None,
        source=None,
        next_stage=None,
        review_stage=None,
        before_dispatch=None,
        setup_correction=None,
    ):
        from .native_conformance import FactoryNativeAdapter
        from .review_batches import REVIEW_COVERAGE_VERSION

        source = source or self.source()
        retained = "retained_fix" in self.host.snapshot
        if retained:
            from .retained_candidate import require_restored_candidate

            require_restored_candidate(
                self.host.workspace(), self.host.retained_candidate, source=source
            )
        if review_stage is None:
            self.recovery()
        automatic = automatic_project(self.host.snapshot)
        project_setup = None
        capabilities = None
        handoff = None
        if self.host.snapshot.get("project_setup_version") is not None:
            from .project_setup import (
                project_setup_enabled,
                project_setup_prompt_capabilities,
            )

            project_setup_enabled(self.host.snapshot)
            context = self.host.native["context"]["document"]
            if role == "intake" and source.digest != context["source_digest"]:
                raise ReconciliationRequired(
                    "Project setup intake differs from the pinned source."
                )
            if role == "intake" and (
                retained or self.host.followup or context.get("factory_generation")
            ):
                raise AutomaticChecksError(
                    "Project setup requires the original intake before candidate verification.",
                    "waiting",
                )
            capabilities = self.host.executor.capabilities()
            project_setup = project_setup_prompt_capabilities(self.host, capabilities)
            if role == "build":
                prepared = self.state["artifacts"]["intake"]["document"]["payload"][
                    "project_setup"
                ]
                project_setup["request"] = prepared["request"]
                if (
                    prepared["source_digest"] == source.digest
                    and prepared["handoff"]["files"]
                ):
                    handoff = prepared["handoff"]
        artifact_key = role if setup_correction is not None else key
        previous = self.state["artifacts"].get(artifact_key)
        if previous is not None:
            context = self.host.native["context"]
            plan = (
                self.host.native.get("plan")
                if role not in {"intake", "specification"}
                else None
            )
            expected = {
                "role": role,
                "round": self.state["round"],
                "context_id": context["id"],
                "context_digest": context["digest"],
                "source_digest": source.digest,
                "specification_id": plan["id"] if plan else None,
                "specification_digest": plan["digest"] if plan else "",
            }
            if any(
                previous["document"].get(field) != value
                for field, value in expected.items()
            ):
                raise ReconciliationRequired(
                    "Saved factory role belongs to a different current binding."
                )
            return previous
        data = self.state["roles"].setdefault(key, {})
        setup_admission = None
        if project_setup is not None and role == "intake":
            setup_admission = partial(
                self.require_project_setup_model_admission,
                (
                    setup_correction["failure"]["deadline"]
                    if setup_correction is not None
                    else None
                ),
            )
            if not data.get("session"):
                setup_admission()
        urls = approved_urls(self.host) if role == "intake" else []
        references = (
            saved_references(self.host, self.state)
            if role in {"specification", "build"}
            else []
        )
        automatic_baseline = None
        if automatic and project_setup is None and role == "intake":
            automatic_baseline = self.automatic_intake(source)
        elif automatic and project_setup is None and role == "build":
            automatic_baseline = self.host.automatic_checks
        append_visual = (
            role == "intake"
            and automatic_baseline is not None
            and self.host.factory_enabled
            and self.host.snapshot.get("factory_review_evidence_version") == 2
            and not self.host.followup
            and not retained
            and not self.host.native["context"]["document"].get("factory_generation")
        )
        if setup_correction is not None and (
            not automatic
            or automatic_baseline is not None
            or retained
            or self.host.followup
        ):
            raise ReconciliationRequired(
                "Automatic setup correction requires the original unfrozen intake."
            )
        bind_review_inputs = review_stage is not None or before_dispatch is not None

        def make_prompt():
            return prompt(
                role,
                self.host.native["context"]["document"],
                self.configuration,
                payload,
                issue_fix=self.host.issue_intake_required
                and self.host.run["item"].get("source") == "github",
                pull_request_feedback=self.host.native.get("followup_feedback"),
                automatic_baseline=automatic_baseline,
                append_visual=append_visual,
                review_stage=review_stage,
                stable_inputs=bind_review_inputs,
                documentation_urls=urls,
                references=references,
                retained_replay=retained,
                platform_verification=self.platform_verification,
                setup_correction=setup_correction,
                project_setup=project_setup,
            )

        frozen_prompt = make_prompt() if bind_review_inputs else None
        if not data.get("request"):
            text, prompt_digest, input_digest = frozen_prompt or make_prompt()
            deadline = self.state.setdefault(
                "agent_deadline",
                self.host.stage_deadline("implementation_timeout_seconds"),
            )
            if setup_correction is not None:
                deadline = setup_correction["deadline"]
            data["request"] = {
                "operation_id": str(uuid4()),
                "deadline": deadline,
                "source_commit": source.commit_sha,
                **(
                    {"review_stage": deepcopy(review_stage)}
                    if review_stage is not None
                    else {}
                ),
                "prompt_digest": prompt_digest,
                "input_digest": input_digest,
                "source_digest": source.digest,
                "round": self.state["round"],
                "browser_capture": deepcopy((payload or {}).get("browser_capture")),
                "native_capture": deepcopy((payload or {}).get("native_capture")),
                **(
                    {"project_setup_handoff": deepcopy(handoff)}
                    if handoff is not None
                    else {}
                ),
                **(
                    {"publication_decision": True}
                    if role == "decision"
                    and "publication_specification" in (payload or {})
                    else {}
                ),
                "specification_id": self.host.native.get("plan", {}).get("id"),
                "specification_digest": self.host.native.get("plan", {}).get(
                    "digest", ""
                ),
            }
            if review_stage is None:
                freeze_prompt(
                    self.host.workspace(),
                    data["request"],
                    text,
                    private=bool(references),
                )
                save_artifact(
                    self.host.workspace(),
                    data["request"]["operation_id"],
                    "input.tar",
                    source.archive,
                )
            self.host.save()
        request = data["request"]
        if request.get("project_setup_handoff") != handoff:
            raise ReconciliationRequired(
                "The original builder project setup handoff changed."
            )
        visual = (payload or {}).get("visual")
        visual_digest = expected_visual_inputs(
            role, visual["document"]["payload"] if visual is not None else None
        )
        if request["source_digest"] != source.digest or (
            retained and request["source_commit"] != source.commit_sha
        ):
            raise ReconciliationRequired(
                "Factory role source changed while its original operation was pending."
            )
        if frozen_prompt is not None:
            text, prompt_digest, input_digest = frozen_prompt
            if any(
                request.get(field) != value
                for field, value in {
                    "source_commit": source.commit_sha,
                    "round": self.state["round"],
                    "prompt_digest": prompt_digest,
                    "input_digest": input_digest,
                    "review_stage": review_stage,
                    "specification_id": self.host.native["plan"]["id"],
                    "specification_digest": self.host.native["plan"]["digest"],
                }.items()
            ):
                raise ReconciliationRequired(
                    "Frozen review stage inputs changed; the original result cannot be reused."
                )
        if review_stage is not None:
            if data.get("successful"):
                return self.staged_review_result(data, role, review_stage)
            original = source.archive
        else:
            text = prepared_prompt(
                self.host.workspace(), request, private=bool(references)
            )
            if hashlib.sha256(text.encode()).hexdigest() != request["prompt_digest"]:
                raise ReconciliationRequired(
                    "Saved factory role prompt differs from its original digest."
                )
            original = artifact_file(
                self.host.workspace(), request["operation_id"], "input.tar"
            ).read_bytes()
        if hashlib.sha256(original).hexdigest() != request["source_digest"]:
            raise ReconciliationRequired(
                "Original factory role input is missing or changed."
            )
        capabilities = capabilities or self.host.executor.capabilities()
        self.require_role_registration(role, capabilities)
        if setup_correction is not None:
            self.attest_setup_correction(setup_correction)
        account = self.host.factory_role_account(role)
        underlying = self.host.registry.create(account["backend"], self.host.executor)
        adapter = FactoryNativeAdapter(underlying, role, capabilities)
        request["deadline"] = self.recovery().begin_role(
            role,
            request["operation_id"],
            request["deadline"],
            binding={
                **{
                    key: request[key]
                    for key in (
                        "source_digest",
                        "specification_id",
                        "specification_digest",
                    )
                },
                **({"account": account} if routed_fix(self.host.snapshot) else {}),
                **({"review_stage": review_stage} if review_stage is not None else {}),
                **(
                    {"setup_correction": setup_correction["failure"]}
                    if setup_correction is not None
                    else {}
                ),
            },
        )
        self.host.save()
        if not data.get("session"):
            self.host.require_human_dispatch()
            if (urls or references) and not check_reference_authority(self.host):
                return None
            grant = self.host.factory_role_grant(role)
            self.host.resources.reserve(self.host.run_id, request["operation_id"])
            options = (
                {"browser_capture": request["browser_capture"]}
                if request["browser_capture"] is not None
                else {}
            )
            if request.get("native_capture") is not None:
                options["native_capture"] = request["native_capture"]
            if visual_digest is not None:
                options["expected_visual_inputs_digest"] = visual_digest
            if isinstance(request.get("project_setup_handoff"), dict):
                options["project_setup_handoff"] = request["project_setup_handoff"]
            session = adapter.prepare(
                run_id=self.host.run_id,
                operation_id=request["operation_id"],
                source=original,
                prompt=text,
                model=account["model"],
                policy=self.host.policy.to_data(),
                deadline=request["deadline"],
                credential=grant,
                **options,
            )
            self.host.resources.operation(
                self.host.run_id, session.manifest, kind="agent"
            )
            data["session"] = session.to_data()
            request["native_input_digest"] = session.manifest["context_digest"]
            self.host.save()
        session = NativeSession.from_data(data["session"])
        if session.account != account:
            raise ReconciliationRequired(
                "Prepared factory session differs from the frozen role connection."
            )
        if request.get("native_input_digest") != session.manifest["context_digest"]:
            raise ReconciliationRequired("Frozen factory native input binding changed.")
        if session.manifest.get("visual_inputs_digest") != visual_digest:
            raise ReconciliationRequired(
                "Prepared visual review differs from the required capture inputs."
            )
        descriptor = {
            "role": role,
            "round": request["round"],
            "prompt_digest": request["prompt_digest"],
            "input_digest": request["native_input_digest"],
            "specification_id": request["specification_id"],
            "specification_digest": request["specification_digest"],
            **({"review_stage": review_stage} if review_stage is not None else {}),
            **(
                {"setup_correction": setup_correction["failure"]}
                if setup_correction is not None
                else {}
            ),
        }
        intent = agent_intent(
            **self.host.context_binding(),
            session=session,
            workspace_id=self.host.native.get("workspace_id"),
            factory=descriptor,
        )
        data["intent_id"] = self.host.intent(
            intent, "factory-intent:" + request["operation_id"]
        )
        self.host.save()
        observed = adapter.reconcile(session)
        self.recovery().observe_role(request["operation_id"], observed)
        if observed["state"] == "not-started":
            self.host.require_human_dispatch()

            def before_start():
                if not self.recovery().before_dispatch(
                    request["operation_id"],
                    start_issue_branch=role == "build" and not retained,
                    verify_admission=setup_admission,
                    verify_input=(
                        partial(self.attest_setup_correction, setup_correction)
                        if setup_correction is not None
                        else before_dispatch
                    ),
                ):
                    return False
                data["start_intent"] = True
                self.host.save()
                self.host.resources.dispatch(self.host.run_id, request["operation_id"])
                return True

            if adapter.start(session, before_start=before_start) is None:
                return None
            self.host.status(
                factory_progress_stage(role), factory_role=role, force=True
            )
            return None
        if observed["state"] == "running":
            events = (
                adapter.events(session)
                if project_setup is None
                and not (urls or references)
                and "followup" not in self.host.snapshot
                else []
            )
            self.host.status(
                factory_progress_stage(role),
                factory_role=role,
                detail=str(events[-1])[:2000] if events else "Factory role is running.",
            )
            return None
        if observed["state"] != "exited":
            raise ReconciliationRequired(
                "Factory role outcome is unknown; retain its operation fence."
            )
        outcome = adapter.outcome(session, original)
        if outcome.get("successful") is not True:
            raise NativeSessionError("Factory role did not finish successfully.")
        if (
            setup_correction is not None
            or self.host.snapshot.get("factory_review_coverage_version")
            == REVIEW_COVERAGE_VERSION
        ) and any(
            saved.get("acknowledged")
            and saved["kind"] == "native_agent"
            and saved["payload"]["session_id"] == outcome["session_id"]
            and saved["payload"]["receipt"]["operation_id"] != request["operation_id"]
            for saved in self.host.native.get("metadata", {}).values()
        ):
            raise NativeSessionError(
                "Factory role reused another native session identity."
            )
        payload = outcome["role_result"]
        if role == "intake" and "documentation" in payload:
            raise NativeSessionError("Only the runner records documentation receipts.")
        if (
            role == "decision"
            and "pending_verification" in payload
            and not request.get("publication_decision")
        ):
            raise NativeSessionError(
                "Decision was not dispatched with the publication verification criteria."
            )
        reject_reference_echo(payload, references, catalog=urls)
        try:
            if review_stage is not None:
                validate_review_report(payload, review_stage["kind"])
            else:
                validate_payload(role, payload)
        except FactoryContractError as exc:
            raise NativeSessionError(str(exc)) from None
        if retained and outcome["source"] != original:
            raise NativeSessionError(
                "Retained publication cannot change the restored candidate."
            )
        if role != "build" and outcome["source"] != original:
            raise NativeSessionError("Read-only factory role changed candidate source.")
        project_request = None
        if project_setup is not None and role == "intake":
            from .project_setup import corrected_project_setup, freeze_project_setup

            if "automatic_checks" in payload or (
                payload["verdict"] != "accept" and "project_setup" in payload
            ):
                raise NativeSessionError(
                    "Only accepted intake can propose a project setup request."
                )
            if setup_correction is not None:
                project_request = corrected_project_setup(
                    setup_correction["intake"], payload, source
                )
            elif payload["verdict"] == "accept":
                project_request = freeze_project_setup(
                    payload.get("project_setup"), source, allow_anticipated=True
                )
        result = agent_result(
            intent_id=data["intent_id"],
            session=session,
            outcome=outcome,
            observed=observed,
            project_setup_digest=(
                digest(project_request) if project_request is not None else None
            ),
            **(
                {"review_report": payload, "report_digest": digest(payload)}
                if review_stage is not None
                else {}
            ),
        )
        if retained and (
            result["receipt"]["source_digest"] != source.digest
            or result["receipt"]["export_digest"] != source.digest
        ):
            raise NativeSessionError(
                "Retained publication receipt differs from the restored candidate."
            )
        data["result_id"] = self.host.artifact(
            "native_agent", result, "factory-result:" + request["operation_id"]
        )
        if role == "intake":
            self.require_intake_renderer(payload)
            if "questions_about" in payload and not automatic:
                raise NativeSessionError(
                    "Automatic checks questions require the Automatic profile."
                )
            validate_issue_intake(
                self.host.native["context"],
                payload,
                intake_only=not self.host.factory_enabled,
            )
            previous = self.state.get("previous_specification")
            if previous and payload["verdict"] == "accept":
                retain_criteria(previous["document"]["payload"], payload)
            if project_setup is not None:
                if project_request is not None:
                    prepared = self.prepare_project_intake(
                        data,
                        source,
                        payload,
                        project_request,
                        capabilities,
                        setup_correction,
                    )
                    if prepared is None:
                        return None
                    data["prepared_project_setup"] = prepared
                    self.host.save()
                    raise AutomaticChecksError(
                        "Project setup is ready. The candidate verification route is unavailable.",
                        "waiting",
                    )
            elif "project_setup" in payload:
                raise NativeSessionError(
                    "The frozen run does not select the project setup contract."
                )
            elif automatic:
                requests = None
                if setup_correction is not None:
                    from .native_automatic import corrected_tool_requests

                    requests = corrected_tool_requests(
                        setup_correction["intake"], payload
                    )
                payload = dict(payload)
                proposed = payload.pop("automatic_checks", None)
                if (
                    isinstance(proposed, dict)
                    and "tool_resolution" in proposed
                    and (automatic_baseline is None or proposed != automatic_baseline)
                ):
                    raise NativeSessionError(
                        "Only the worker records tool resolution receipts."
                    )
                if payload["verdict"] == "accept":
                    if (
                        retained
                        and proposed is not None
                        and proposed != automatic_baseline
                    ):
                        raise NativeSessionError(
                            "Retained publication cannot change the original Automatic checks."
                        )
                    baseline = (
                        automatic_baseline
                        if automatic_baseline is not None
                        else proposed
                    )
                    if append_visual:
                        baseline = append_native_visual_check(
                            automatic_baseline, proposed
                        )
                    if requests is None:
                        requests = proposed_tool_requests(baseline)
                    if requests:
                        baseline = self.prepare_automatic_intake(
                            data,
                            source,
                            outcome["role_result"],
                            baseline,
                            requests,
                            capabilities,
                            setup_correction,
                        )
                        if baseline is None:
                            return None
                    elif automatic_baseline is None:
                        from .automatic_setup import prepare_intake_pins

                        baseline = prepare_intake_pins(
                            self.host,
                            data.setdefault("tool_resolution", {}),
                            source,
                            baseline,
                            capabilities,
                        )
                        if baseline is None:
                            return None
                    payload["automatic_checks"] = (
                        baseline
                        if self.host.followup or retained
                        else freeze_automatic_checks(baseline, source)
                    )
            payload = freeze_intake_references(self.host, data, payload, urls)
            if payload is None:
                return None
        if review_stage is None:
            save_artifact(
                self.host.workspace(),
                request["operation_id"],
                "output.tar",
                outcome["source"],
            )
            save_artifact(
                self.host.workspace(),
                request["operation_id"],
                "result.json",
                json.dumps(outcome["artifact"], sort_keys=True).encode(),
            )
            data["role_result"] = payload
        receipt = result["receipt"]
        data.update(
            successful=True,
            session_id=outcome["session_id"],
            agent_version=outcome["agent_version"],
            log_digest=outcome["log_digest"],
            export_digest=outcome["artifact"]["result_digest"],
        )
        data["execution"] = {
            "intent_id": data["intent_id"],
            "result_id": data["result_id"],
            "adapter": session.adapter,
            "model": session.account["model"],
            "agent_version": session.agent_version,
            "session_id": outcome["session_id"],
            "operation_id": request["operation_id"],
            "execution_identity": session.execution_identity,
            "input_source_digest": session.manifest["source_digest"],
            "input_digest": request["native_input_digest"],
            "prompt_digest": request["prompt_digest"],
            "started_at": receipt["started_at"],
            "ended_at": receipt["ended_at"],
        }
        self.host.save()
        if review_stage is not None:
            return self.staged_review_result(data, role, review_stage)
        if role == "build":
            return {"build_complete": True, "operation_id": request["operation_id"]}
        saved = self.save_artifact(
            role, payload, key=artifact_key, execution=data["execution"], source=source
        )
        if next_stage is not None:
            self.state["stage"] = next_stage
            self.host.save()
        return saved

    def staged_review_result(self, data, role, review_stage):
        operation = data["request"]["operation_id"]
        saved = self.host.native.get("metadata", {}).get(
            "factory-result:" + operation, {}
        )
        if not saved.get("acknowledged") or saved.get("operation_id") != data.get(
            "result_id"
        ):
            raise ReconciliationRequired(
                "Completed review stage lacks its original native receipt."
            )
        result = saved["payload"]
        intent = (
            self.host.native.get("intents", {})
            .get(data.get("intent_id"), {})
            .get("data", {})
        )
        descriptor = intent.get("factory", {})
        if (
            result.get("intent_id") != data.get("intent_id")
            or result.get("receipt", {}).get("operation_id") != operation
            or descriptor.get("role") != role
            or descriptor.get("review_stage") != review_stage
            or descriptor.get("prompt_digest") != data["request"]["prompt_digest"]
            or descriptor.get("input_digest") != data["request"]["native_input_digest"]
            or intent.get("session", {}).get("manifest", {}).get("source_digest")
            != data["request"]["source_digest"]
        ):
            raise ReconciliationRequired(
                "Completed review stage belongs to a different native operation."
            )
        validate_review_report(result.get("review_report"), review_stage["kind"])
        if result.get("report_digest") != digest(result["review_report"]):
            raise ReconciliationRequired(
                "Completed review stage report differs from its original receipt."
            )
        return {
            "payload": result["review_report"],
            "execution": data["execution"],
            "receipt": coverage_receipt(
                review_stage, data["intent_id"], data["result_id"], result
            ),
        }

    def reviews(self):
        self.state["stage"] = "review"
        self.host.native["phase"] = "factory"
        self.host.save()
        return "continue"

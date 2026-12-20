"""Supervise one read-only analysis and its optional offline validation."""

from datetime import datetime
from hashlib import sha256
import json
from uuid import UUID, uuid5

from .analysis_contract import (
    ANALYSIS_PROMPT,
    AnalysisContractError,
    analysis_files,
    analysis_source,
    probe_source,
    validate_analysis_identity,
    validate_analysis_report,
)
from .native_contract import validation_intent, validation_result
from .native_lifecycle import NativeFailure, utcnow
from .native_review import ReviewLifecycle
from .native_validation import CandidateSource
from .recovery import ReconciliationRequired


PROBE_INTENT_KEY = "analysis-probe-intent"
PROBE_RESULT_KEY = "analysis-probe-result"


class AnalysisLifecycle(ReviewLifecycle):
    workflow = "analysis"
    label = "Private analysis"
    active_detail = "Analyzing the pinned base branch."
    source_mode = "source"
    prompt = ANALYSIS_PROMPT
    outcome = "analyzed"
    intent_key = "analysis-intent"
    validate_report = staticmethod(validate_analysis_report)

    def recover_intent(self):
        super().recover_intent()
        self.restore_intent(PROBE_INTENT_KEY)

    def pack_source(self, bundle):
        pinned = validate_analysis_identity(self.host.snapshot["analysis"])
        if bundle["analysis"] != pinned:
            raise AnalysisContractError("Analysis source identity changed.")
        return analysis_source(bundle), analysis_files(bundle)

    def report_checkpoint(self):
        return (
            self.checkpoint("periodic", self.verify_authority)
            and self.host.local_checkpoint()
        )

    def probe_dispatch_decision(self, expires):
        if utcnow() >= expires:
            return "skip"
        if not self.host.local_checkpoint():
            return "wait"
        gates = self.host.state.get("gates", {})
        previous = gates.get("checkpoint")
        if self.host.host.checkpoint(
            checkpoint="model", verify_authority=self.verify_authority
        ):
            if utcnow() >= expires:
                return "skip"
            return "dispatch" if self.host.local_checkpoint() else "wait"
        current = self.host.state.get("gates", {}).get("checkpoint") or {}
        reasons = current.get("reasons", [])
        if (
            current is not previous
            and current.get("checkpoint") == "model"
            and current.get("run_id") == self.run_id
            and reasons
            and all(reason.startswith("usage_") for reason in reasons)
            and self.host.local_checkpoint()
            and not self.host.run["run"].get("cancellation_requested_at")
        ):
            return "skip"
        self.pause()
        self.host.report_control_wait()
        return "wait"

    def save_finish(self, report):
        self.prepare_finish(report)

    def pause(self):
        if self.data.get("probe", {}).get(
            "session"
        ) and "termination" not in self.host.native.get("metadata", {}):
            self.resources.controls(self.run_id, self.executor, pause=True)
            return
        super().pause()

    def finish(self):
        finding = self.data["finish"]["analysis_report"]["finding"]
        if finding and not finding["sensitive"] and finding["probe"] is not None:
            probe = self.data.setdefault("probe", {})
            if not probe.get("complete"):
                if not self.verify_probe(probe):
                    return "wait"
                probe["complete"] = True
                self.host.save()
        self.host.terminate()
        return super().finish()

    def prepare_probe(self, deadline):
        from vibearr_executor.artifacts import unpack
        from vibearr_executor.validation_profile import STDLIB_PROFILE_ID

        report = self.data["finish"]["analysis_report"]
        workspace = self.workspace()
        with workspace.locked():
            saved = self.source_archive(workspace, self.data["role_profile"])
            bundle = json.loads(unpack(saved)["analysis.json"][1])
            content = next(
                entry["content"]
                for entry in bundle["files"]
                if entry["path"] == report["finding"]["path"]
            )
            try:
                archive = probe_source(report, content)
            except AnalysisContractError:
                return None
        archive_digest = sha256(archive).hexdigest()
        response = self.source_request("probe", analysis_report=report)
        if response.get("source_digest") != archive_digest:
            raise NativeFailure(
                "The offline analysis check differs from its protected input."
            )
        if utcnow() >= datetime.fromisoformat(deadline):
            return None

        selected = self.host.selected_profile
        if (
            selected.profile_id != STDLIB_PROFILE_ID
            or selected.image != self.data["session"]["image_digest"]
        ):
            raise NativeFailure(
                "The offline analysis check requires the qualified Python 3.12 profile."
            )
        source = CandidateSource(
            self.host.snapshot["analysis"]["sha"], archive_digest, archive
        )
        attempt = uuid5(UUID(self.run_id), "analysis-probe")
        self.resources.bind(self.run_id, self.executor)
        for check_id in selected.check_ids:
            self.resources.reserve(self.run_id, str(uuid5(attempt, check_id)))
        session = self.host.validator.prepare(
            run_id=self.run_id,
            attempt_id=str(attempt),
            source=source,
            profile=selected,
            policy=self.host.policy,
            deadline=deadline,
        )
        for entry in session["operations"]:
            self.resources.operation(self.run_id, entry["manifest"], kind="validation")
        return session

    def verify_probe(self, probe):
        deadline = self.host.stage_deadline("validation_timeout_seconds")
        expires = datetime.fromisoformat(deadline)
        if "session" not in probe:
            decision = self.probe_dispatch_decision(expires)
            if decision != "dispatch":
                return decision == "skip"
            session = self.prepare_probe(deadline)
            if session is None:
                return True
            probe["session"] = session
            self.host.save()
        session = probe["session"]
        if utcnow() >= expires and PROBE_INTENT_KEY not in self.host.native.get(
            "metadata", {}
        ):
            return True
        intent_id = self.host.intent(
            validation_intent(
                context_id=self.run_id,
                context_digest=self.data["source_digest"],
                policy_digest=self.host.policy.digest,
                attempt=0,
                session=session,
                workspace_id=self.run_id,
            ),
            PROBE_INTENT_KEY,
        )
        resources = self.resources.load(self.run_id)
        for entry in session["operations"]:
            self.resources.verify_presence(
                resources, entry["manifest"]["operation_id"], self.executor
            )
        observed = self.host.validator.status(session)
        state = observed["state"]
        if state == "not-started":
            decision = self.probe_dispatch_decision(expires)
            if decision != "dispatch":
                return decision == "skip"
            operation_id = observed["operation"]["operation_id"]
            self.resources.dispatch(self.run_id, operation_id)
            if utcnow() >= expires:
                return True
            if not self.host.local_checkpoint():
                return False
            self.executor.start(operation_id)
        elif state == "running":
            if utcnow() >= expires:
                return True
            if not self.report_checkpoint():
                return False
            if observed["operation"].get("paused") is True and not self.resume():
                return False
        if state in {"not-started", "running"}:
            self.host.status(
                "validation",
                validation_status="running",
                detail="Checking the analysis finding offline.",
            )
            return False
        if state not in {"passed", "failed"}:
            raise ReconciliationRequired(
                "Offline analysis check outcome is unconfirmed."
            )
        if not self.report_checkpoint():
            return False
        reconciled = (
            self.host.validator.reconcile(session)
            if state == "passed"
            else self.host.validator.stop(session)
        )
        execution = self.data["session"]["execution_identity"]
        if reconciled.get("terminated") is not True or any(
            operation.get("execution_identity") != execution
            for operation in reconciled["operations"]
        ):
            raise ReconciliationRequired(
                "Offline analysis check termination or worker identity is unconfirmed."
            )
        self.host.artifact(
            "native_validation",
            validation_result(
                intent_id=intent_id,
                session=session,
                operations=reconciled["operations"],
                result=observed,
            ),
            PROBE_RESULT_KEY,
        )
        return True

"""Supervise one private assessment of the pinned GitHub issue."""

from viberr_executor.private_review_task import TRIAGE_PROVIDERS

from .native_contract import receipt_summary
from .native_lifecycle import NativeFailure
from .native_review import ReviewLifecycle
from .native_sessions import NativeSession
from .recovery import ReconciliationRequired
from .triage import TRIAGE_PROMPT, TriageError, triage_source, validate_triage


class TriageLifecycle(ReviewLifecycle):
    workflow = "triage"
    label = "Issue triage"
    active_detail = "Assessing the pinned issue."
    prompt = TRIAGE_PROMPT
    outcome = "triaged"
    intent_key = "triage-intent"
    validate_report = staticmethod(validate_triage)

    def adapter(self):
        if self.effective["implementation_backend"] not in TRIAGE_PROVIDERS:
            raise NativeFailure("Issue triage requires a qualified tool-free provider.")
        return super().adapter()

    def pack_source(self, bundle):
        if bundle["number"] != self.host.snapshot["triage"]["number"]:
            raise TriageError("The pinned issue number changed.")
        return triage_source(bundle), bundle

    def source_request(self, mode, **fields):
        response = super().source_request(mode, **fields)
        if (
            mode == "check"
            and response.get("source_digest") != self.data["source_digest"]
        ):
            raise NativeFailure(
                "Issue triage source changed while recording the assessment."
            )
        return response

    def report_checkpoint(self):
        return (
            self.checkpoint("periodic", self.verify_authority)
            and self.host.local_checkpoint()
        )

    def record_failed_agent(self, operations):
        metadata = self.host.native.get("metadata", {})
        key = f"{self.workflow}-agent"
        saved = metadata.get(key)
        if saved:
            if not saved["acknowledged"]:
                self.host.artifact("native_agent", saved["payload"], key)
            return
        intent = metadata.get(self.intent_key)
        if (
            not self.data.get("start_intent")
            or not intent
            or not intent["acknowledged"]
        ):
            return
        session = NativeSession.from_data(self.data["session"])
        matches = [
            operation
            for operation in operations
            if operation["operation_id"] == session.manifest["operation_id"]
        ]
        if len(matches) != 1:
            raise ReconciliationRequired(
                "Issue triage termination is missing or ambiguous."
            )
        observed = matches[0]
        receipt = receipt_summary(observed)
        if receipt["execution_identity"] != session.execution_identity:
            raise ReconciliationRequired(
                "Issue triage receipt belongs to another worker."
            )
        if receipt["started_at"] is None:
            return
        cli = self.host.registry.create(session.adapter, self.executor)
        usage = cli.failed_usage(session, receipt["log_digest"])
        self.host.artifact(
            "native_agent",
            {
                "schema_version": 1,
                "intent_id": intent["operation_id"],
                "receipt": receipt,
                "successful": False,
                "session_id": "",
                "agent_version": session.agent_version,
                "usage": [
                    {"name": name, "value": value, "unit": "tokens"}
                    for name, value in usage.items()
                ],
            },
            key,
        )

"""Protected reviewer and offline crash verification evidence."""

from uuid import uuid5

from django.core.exceptions import ValidationError
from django.views.decorators.debug import sensitive_variables

from credentials.redaction import redact_run_payload
from vibearr_executor.contracts import Manifest
from vibearr_executor.validation_profile import STDLIB_PROFILE_ID
from vibearr_runner import native_contract as contract
from vibearr_runner.analysis_contract import (
    ANALYSIS_PROMPT,
    AnalysisContractError,
    validate_analysis_report,
)
from work_queue.github import GitHubAPIError
from work_queue.models import QueueItem

from .analysis_authority import authorize_analysis
from .models import Run
from .native_services import (
    deadline_and_limits,
    native_policy,
    receipt_binding,
    require_unused_operations,
    saved,
    validate_agent_binding,
    validate_termination_binding,
)
from .review_evidence import bind_reviewer_session, complete_private_run
from .services import RunConflict, append_evidence, owned_run


def protected(run, kind):
    return run.evidence.filter(kind=kind, operation_id=uuid5(run.pk, kind)).first()


def analysis_input(run):
    entry = protected(run, "analysis_input")
    if entry is None:
        raise RunConflict("Collect the pinned base branch source before analysis.")
    return entry.payload


def successful_reviewer(run):
    return run.evidence.filter(kind="native_agent", payload__successful=True).first()


def validate_status(run, value):
    if (
        value["stage"] not in {"claimed", "review", "waiting", "validation"}
        or value["repair_count"]
    ):
        raise RunConflict("Private analysis permits only reviewer and probe stages.")
    state = value["validation_status"]
    if (
        value["stage"] == "validation" or state in {"running", "passed"}
    ) and not run.evidence.filter(
        kind="native_intent", payload__kind="validation"
    ).exists():
        raise RunConflict("Register the protected analysis probe before validation.")
    if (
        state == "passed"
        and not run.evidence.filter(
            kind="native_validation", payload__state="passed"
        ).exists()
    ):
        raise RunConflict("Passing analysis status requires a protected probe receipt.")


def bind_artifact(run, document, kind, value):
    if run.evidence.filter(kind="native_termination").exists():
        raise RunConflict(
            "The original analysis operations already have protected termination evidence."
        )
    if kind == "native_intent":
        authorize_analysis(run, document)
        bind_intent(run, value)
    elif kind == "native_agent":
        if value["successful"]:
            authorize_analysis(run, document)
        bind_agent(run, value)
    elif kind == "native_validation":
        if value["state"] == "passed":
            authorize_analysis(run, document)
        bind_validation(run, value)
    elif kind == "native_termination":
        bind_termination(run, value)
    else:
        raise RunConflict(
            "Private analysis accepts only reviewer and probe operation evidence."
        )


def bind_intent(run, value):
    source = analysis_input(run)
    policy = native_policy(run)
    kind = value["kind"]
    if (
        kind not in {"agent", "validation"}
        or value["context_id"] != str(run.pk)
        or value["context_digest"] != source["source_digest"]
        or value["policy_digest"] != policy.digest
        or value["attempt"] != 0
    ):
        raise RunConflict(
            "Analysis operation differs from its pinned input and execution policy."
        )
    if run.evidence.filter(kind="native_intent", payload__kind=kind).exists():
        raise RunConflict("Reconcile the original analysis operation.")
    if kind == "agent":
        data = value["data"]
        if set(data) != {"session", "workspace_id"} or data["workspace_id"] is not None:
            raise RunConflict(
                "Private analysis requires a read-only reviewer operation."
            )
        bind_reviewer_session(
            run, value, source, policy, ANALYSIS_PROMPT, analysis=True
        )
    else:
        bind_probe_intent(run, value["data"], policy)
    require_unused_operations(run, value)


def bind_probe_intent(run, data, policy):
    probe = protected(run, "analysis_probe")
    reviewer = successful_reviewer(run)
    if (
        probe is None
        or reviewer is None
        or probe.payload["report_digest"] != reviewer.payload.get("report_digest")
    ):
        raise RunConflict(
            "Register a probe for the protected analysis report before validation."
        )
    agent = saved(run, reviewer.payload["intent_id"], "native_intent").payload["data"][
        "session"
    ]
    profile = contract.profile_from_reference(data["profile"])
    if (
        data["run_id"] != str(run.pk)
        or data["workspace_id"] != str(run.pk)
        or data["attempt_id"] != str(uuid5(run.pk, "analysis-probe"))
        or data["provenance"] is not None
        or data["tree_sha"] != probe.payload["source_digest"]
        or data["source_digest"] != probe.payload["source_digest"]
        or profile.profile_id != STDLIB_PROFILE_ID
        or profile.profile_id != policy.validation_profile
        or profile.image != agent["image_digest"]
    ):
        raise RunConflict(
            "Analysis validation differs from its protected archive or installed recipe."
        )
    for operation, fixed in zip(data["operations"], profile.executor_profiles()):
        manifest = operation["manifest"]
        Manifest.parse(manifest, fixed)
        deadline_and_limits(run, manifest, fixed.data()["limits"], stage="validation")


def bind_agent(run, value):
    if run.evidence.filter(kind="native_agent").exists():
        raise RunConflict(
            "The original analysis reviewer already has a protected result."
        )
    validate_agent_binding(run, value)
    if value["successful"] and (
        "report_digest" not in value
        or value["receipt"]["source_digest"] != value["receipt"]["export_digest"]
    ):
        raise RunConflict(
            "Private analysis requires a report digest and unchanged reviewer source."
        )


def bind_validation(run, value):
    if run.evidence.filter(kind="native_validation").exists():
        raise RunConflict("The original analysis probe already has a protected result.")
    intent = saved(run, value["intent_id"], "native_intent").payload
    reviewer = successful_reviewer(run)
    validate_probe_result_binding(
        run, value, intent, reviewer.payload if reviewer else None
    )


def validate_probe_result_binding(run, value, intent, reviewer):
    if intent["kind"] != "validation":
        raise RunConflict(
            "Analysis validation result does not reference a probe intent."
        )
    data = intent["data"]
    if any(
        value[key] != data[key]
        for key in ("run_id", "tree_sha", "source_digest", "profile", "provenance")
    ) or len(value["checks"]) != len(data["operations"]):
        raise RunConflict(
            "Analysis validation result differs from its immutable probe intent."
        )
    if reviewer is None:
        raise RunConflict("Analysis validation requires a protected reviewer result.")
    worker = reviewer["receipt"]["execution_identity"]
    passed = value["state"] == "passed"
    for check, operation in zip(value["checks"], data["operations"]):
        receipt = check["receipt"]
        manifest = operation["manifest"]
        receipt_binding(run, receipt, manifest, passed=passed)
        if (
            check["id"] != operation["id"]
            or receipt["operation_id"] != manifest["operation_id"]
            or receipt["run_id"] != str(run.pk)
            or receipt["execution_identity"] != worker
        ):
            raise RunConflict(
                "Analysis validation receipt belongs to another operation or worker."
            )
        if passed and (
            receipt["source_digest"] != data["source_digest"]
            or receipt["export_digest"] != data["source_digest"]
        ):
            raise RunConflict(
                "Passing analysis validation requires the unchanged protected archive."
            )


def bind_termination(run, value):
    if value["local_processes"] or value["publications"] or value["builds"]:
        raise RunConflict("Private analysis owns only reviewer and probe operations.")
    validate_termination_binding(run, value)
    reviewer = run.evidence.filter(kind="native_intent", payload__kind="agent").first()
    if reviewer and any(
        entry["execution_identity"]
        != reviewer.payload["data"]["session"]["execution_identity"]
        for entry in value["operations"]
    ):
        raise RunConflict("Analysis termination belongs to another worker.")
    observations = {entry["operation_id"]: entry for entry in value["operations"]}
    for entry in run.evidence.filter(kind__in=("native_agent", "native_validation")):
        receipts = (
            [entry.payload["receipt"]]
            if entry.kind == "native_agent"
            else [check["receipt"] for check in entry.payload["checks"]]
        )
        if any(
            observations[receipt["operation_id"]] != receipt for receipt in receipts
        ):
            raise RunConflict("Analysis termination changed a protected receipt.")


@sensitive_variables()
def finish_analysis_run(runner, run, claim_token, result, report):
    status, outcome = result["status"], result["outcome"]
    if result["result_url"]:
        raise ValidationError(
            {"result_url": "Private analysis cannot record a publication URL."}
        )
    if status == QueueItem.Status.SUCCEEDED:
        if outcome != "analyzed" or report is None or result["error_summary"]:
            raise ValidationError(
                {
                    "analysis_report": "Supply a private analysis report for an analyzed outcome."
                }
            )
        result = {**result, "analysis_report": report}
        if run.state != Run.State.COMPLETED:
            from .analysis_source import verify_analysis_source

            try:
                verify_analysis_source(runner, run.pk, claim_token)
            except (RunConflict, GitHubAPIError):
                if owned_run(runner, run.pk).state != Run.State.COMPLETED:
                    raise
    elif status != QueueItem.Status.FAILED:
        raise ValidationError({"status": "Choose succeeded or failed."})
    elif report is not None or outcome not in {"", "failed", "canceled"}:
        raise ValidationError(
            {"outcome": "Failed analysis records only failure or cancellation."}
        )
    return complete_private_run(runner, run.pk, claim_token, result)


@sensitive_variables()
def save_report(run, report):
    reviewer = successful_reviewer(run)
    if reviewer is None:
        raise RunConflict(
            "A successful private analysis requires a protected reviewer result."
        )
    try:
        validated = validate_analysis_report(report, analysis_input(run)["files"])
    except AnalysisContractError:
        raise ValidationError(
            {
                "analysis_report": "Supply bounded analysis anchored to the pinned source."
            }
        ) from None
    if redact_run_payload(run, validated) != validated:
        raise ValidationError(
            {
                "analysis_report": "Analysis findings cannot contain selected credential material."
            }
        )
    report_digest = contract.digest(validated)
    if reviewer.payload.get("report_digest") != report_digest:
        raise RunConflict(
            "The analysis report differs from the protected reviewer result."
        )
    finding = validated["finding"]
    verified = False
    if (
        finding
        and finding["kind"] == "crash"
        and not finding["sensitive"]
        and finding["probe"] is not None
    ):
        probe = protected(run, "analysis_probe")
        verified = bool(
            probe
            and probe.payload["report_digest"] == report_digest
            and run.evidence.filter(
                kind="native_validation",
                payload__state="passed",
                payload__source_digest=probe.payload["source_digest"],
            ).exists()
        )
    append_evidence(
        run,
        uuid5(run.pk, "analysis_report"),
        "analysis_report",
        {"finding": finding, "verified": verified},
    )

"""Present worker-observed Automatic setup without exposing project inputs."""

from uuid import UUID

from django.views.decorators.debug import sensitive_variables

from system_logs.redaction import redact
from viberr_runner.finding_metadata import CREDENTIAL, SOURCE_CREDENTIAL, UNSAFE_DISPLAY
from viberr_runner.project_setup import validate_project_setup_observation

from .archived_validation import validate_saved_validation

AUTOMATIC_METRICS = (
    ("tests", "Tests"),
    ("skipped", "Skipped"),
    ("failures", "Failures"),
    ("errors", "Errors"),
    ("issues", "Issues"),
)
PROJECT_PURPOSES = {
    "builder": "Builder checks",
    "independent": "Independent verification",
}
AUTOMATIC_PRODUCT_OUTCOME_LABEL = "Needs product input"


@sensitive_variables()
def automatic_diagnostic(text):
    safe = redact(text, ())
    if any(
        pattern.search(safe)
        for pattern in (CREDENTIAL, SOURCE_CREDENTIAL, UNSAFE_DISPLAY)
    ):
        return "Diagnostic text withheld."
    return safe


@sensitive_variables()
def project_registrations(evidence, validations):
    identities = set()
    for validation in validations:
        if not isinstance(validation, dict) or "project_setup" not in validation:
            continue
        try:
            identities.add(UUID(validation.get("intent_id", "")))
        except (AttributeError, TypeError, ValueError):
            continue
    return {
        (run_id, str(operation_id)): payload
        for run_id, operation_id, payload in evidence.filter(
            kind="native_intent", operation_id__in=identities
        ).values_list("run_id", "operation_id", "payload")
    }


@sensitive_variables()
def project_evidence_status(run, validation, workspace, workspace_id, registrations):
    try:
        validate_saved_validation(run, validation, allow_expired_context=True)
    except (KeyError, TypeError, ValueError):
        return "unavailable"
    if validation["run_id"] != str(run.pk) or not workspace or not workspace_id:
        return "unavailable"
    candidate = workspace.get("workspace")
    if not isinstance(candidate, dict) or not workspace.get("context_digest"):
        return "unavailable"
    if (
        not run.context_reference
        or workspace.get("context_id") != run.context_reference
        or workspace.get("source_digest") != validation["source_digest"]
        or candidate.get("tree_sha") != validation["tree_sha"]
        or candidate.get("commit_sha") != validation["project_setup"]["commit_sha"]
    ):
        return "superseded"
    intent = registrations.get((run.pk, validation["intent_id"]))
    if not isinstance(intent, dict) or intent.get("kind") != "validation":
        return "unavailable"
    data = intent.get("data")
    if not isinstance(data, dict) or any(
        data.get(key) != validation[key]
        for key in ("run_id", "tree_sha", "source_digest", "purpose", "project_setup")
    ):
        return "unavailable"
    if (
        not data.get("workspace_id")
        or not intent.get("context_id")
        or not intent.get("context_digest")
        or type(intent.get("attempt")) is not int
    ):
        return "unavailable"
    if (
        data["workspace_id"] != workspace_id
        or intent["context_id"] != workspace["context_id"]
        or intent["context_digest"] != workspace["context_digest"]
        or intent["attempt"] != workspace.get("attempt")
    ):
        return "superseded"
    return "current"


@sensitive_variables()
def project_setup_observation(value):
    if value is None:
        return {}
    try:
        return validate_project_setup_observation(value)
    except (KeyError, TypeError, ValueError):
        return {}


@sensitive_variables()
def project_pass_details(validation, *, reason):
    report = validation.get("project_verification") or {}
    checks = [
        {
            "label": (
                "Behavioral check" if check["behavior"] is not None else "Project check"
            ),
            "exit_code": check["exit_code"],
            "counts": (
                [(label, check["counts"][key]) for key, label in AUTOMATIC_METRICS]
                if any(check["counts"].values())
                else []
            ),
            "output_count": check["evidence_count"],
            "cases": (
                [case["exit_code"] for case in check["behavior"]["cases"]]
                if check["behavior"] is not None
                else []
            ),
            "controls": len(check["controls"]),
        }
        for check in report.get("checks", ())
    ]
    return {
        "state": validation["state"],
        "purpose": validation["purpose"],
        "purpose_label": PROJECT_PURPOSES[validation["purpose"]],
        "checks": checks,
        "reason": reason,
        "observation": project_setup_observation(
            validation.get("project_setup_observation")
        ),
    }

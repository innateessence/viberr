"""Verify a completed private analysis and construct its bounded public issue."""

import json
import re
from unicodedata import normalize
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.views.decorators.debug import sensitive_variables

from credentials.models import Credential
from credentials.redaction import selected_credential_values
from vibearr_executor.validation_profile import STDLIB_PROFILE_ID
from vibearr_runner import native_contract as native
from vibearr_runner.analysis_contract import (
    MAX_ANALYSIS_BLOB,
    AnalysisContractError,
    validate_analysis_report,
)
from vibearr_runner.review_contract import CREDENTIAL, SOURCE_CREDENTIAL, git_sha
from work_queue.models import QueueItem

from .analysis_evidence import successful_reviewer, validate_probe_result_binding
from .native_services import saved, validate_agent_binding
from .publication_requests import POSSIBLY_PRIVATE, PUBLIC_PATH, protected, valid_digest
from .services import RunConflict, json_digest, redact_payload

SECURITY_CONTEXT = re.compile(
    r"\b(?:security flaw|denial of service|exfiltrat\w*|authentication|"
    r"privilege escalation|personally identifiable information)\b",
    re.IGNORECASE,
)


def _input_receipt(receipt, source):
    return isinstance(receipt, dict) and all(
        receipt.get(field) == source for field in ("source_digest", "export_digest")
    )


def _probe_passed(run, report_digest, reviewer, reviewer_image):
    probe = protected(run, "analysis_probe")
    if (
        probe is None
        or not isinstance(probe.payload, dict)
        or probe.payload.get("report_digest") != report_digest
        or not valid_digest(probe.payload.get("source_digest"))
    ):
        return False
    source = probe.payload["source_digest"]
    validation = run.evidence.filter(
        kind="native_validation", payload__state="passed"
    ).first()
    if validation is None:
        return False
    try:
        bound = native.validate_native_artifact("native_validation", validation.payload)
        intent = _intent(run, bound, reviewer["receipt"]["source_digest"])
        if intent["kind"] != "validation":
            return False
        prepared = intent["data"]
        if (
            bound["source_digest"] != source
            or bound["tree_sha"] != source
            or bound["profile"]["profile_id"] != STDLIB_PROFILE_ID
            or bound["profile"]["image"] != reviewer_image
            or bound["provenance"] is not None
            or prepared["workspace_id"] != str(run.pk)
            or prepared["attempt_id"] != str(uuid5(run.pk, "analysis-probe"))
        ):
            return False
        validate_probe_result_binding(run, bound, intent, reviewer)
    except (native.NativeContractError, RunConflict):
        return False
    return True


def _intent(run, artifact, source_digest):
    entry = saved(run, artifact["intent_id"], "native_intent")
    intent = native.validate_native_artifact("native_intent", entry.payload)
    if (
        intent["context_id"] != str(run.pk)
        or intent["context_digest"] != source_digest
        or intent["attempt"] != 0
        or intent["policy_digest"] != run.configuration_snapshot["policy_digest"]
    ):
        raise RunConflict(
            "Analysis operation differs from its pinned input and policy."
        )
    return intent


@sensitive_variables()
def _report(run):
    source = protected(run, "analysis_input")
    evidence = protected(run, "analysis_report")
    agent = successful_reviewer(run)
    if (
        source is None
        or not isinstance(source.payload, dict)
        or not valid_digest(source.payload.get("source_digest"))
        or not isinstance(source.payload.get("files"), dict)
        or evidence is None
        or not isinstance(evidence.payload, dict)
        or set(evidence.payload) != {"finding", "verified"}
        or type(evidence.payload["verified"]) is not bool
        or agent is None
        or not isinstance(agent.payload, dict)
        or not _input_receipt(
            agent.payload.get("receipt"), source.payload["source_digest"]
        )
    ):
        return "unavailable", None
    files = source.payload["files"]
    try:
        report = validate_analysis_report(
            {"finding": evidence.payload["finding"]}, files
        )
        result = native.validate_native_artifact("native_agent", agent.payload)
        intent = _intent(run, result, source.payload["source_digest"])
        validate_agent_binding(run, result)
    except (AnalysisContractError, native.NativeContractError, RunConflict):
        return "unavailable", None
    report_digest = native.digest(report)
    finished = {
        "status": QueueItem.Status.SUCCEEDED,
        "result_url": "",
        "error_summary": "",
        "outcome": "analyzed",
        "analysis_report": report,
    }
    if (
        result.get("report_digest") != report_digest
        or json_digest(finished) != run.finish_digest
    ):
        return "unavailable", None
    finding = report["finding"]
    if finding is None:
        return ("unavailable" if evidence.payload["verified"] else "clean"), None
    binding = files[finding["path"]]
    if not git_sha(binding.get("sha")) or binding["lines"] > MAX_ANALYSIS_BLOB:
        return "unavailable", None
    if finding["sensitive"]:
        return "sensitive", None
    return "", (
        report,
        report_digest,
        result,
        intent["data"]["session"]["image_digest"],
        evidence.payload["verified"],
    )


@sensitive_variables()
def public_finding(run, request_secrets):
    reason, evidence = _report(run)
    if reason:
        return reason, None, []
    report, report_digest, agent, reviewer_image, verified = evidence
    finding = report["finding"]
    fields = [
        finding[field] for field in ("kind", "path", "impact", "evidence", "expected")
    ]
    probe = finding["probe"]
    if probe:
        fields.extend([probe["function"], probe["error"]])
    fields = [normalize("NFKC", field) for field in fields]
    if any(
        pattern.search(value)
        for value in fields
        for pattern in (
            POSSIBLY_PRIVATE,
            SECURITY_CONTEXT,
            CREDENTIAL,
            SOURCE_CREDENTIAL,
        )
    ):
        return "sensitive", None, []
    # Saved reports may contain material from retired credentials or older versions.
    try:
        references = set(Credential.all_objects.values_list("pk", flat=True))
        values = selected_credential_values(references) + request_secrets
        encoded = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
        normalized = normalize("NFKC", encoded)
        secrets = [normalize("NFKC", value) for value in values]
        if redact_payload([*fields, normalized], secrets) != [*fields, normalized]:
            return "sensitive", None, []
    except ValidationError:
        return "unavailable", None, []
    if not verified or finding["kind"] != "crash" or not probe:
        return "unverified", None, []
    if not _probe_passed(run, report_digest, agent, reviewer_image):
        return "unavailable", None, []
    path = finding["path"]
    if not PUBLIC_PATH.fullmatch(path) or any(
        part.startswith(".") for part in path.split("/")
    ):
        return "sensitive", None, []
    return "", finding, values


@sensitive_variables()
def public_issue(analysis, finding, fingerprint):
    path, line = finding["path"], finding["line"]
    probe = finding["probe"]
    function, error = probe["function"], probe["error"]
    if len(probe["args"]) == 1:
        input_label = "empty input"
        control = "a non-empty numeric sequence"
        reproduction = "an empty numeric sequence"
    else:
        input_label = "a zero divisor"
        control = "a numeric numerator and a nonzero divisor"
        reproduction = "a numeric numerator and a zero divisor"
    return {
        "title": f"{function} raises {error} for {input_label}",
        "body": (
            f"At commit `{analysis['sha']}`, an offline check reproduced `{error}` in the "
            f"calculation from `{function}` (`{path}:{line}`).\n\n"
            "Callers receive an exception instead of a numeric result unless they handle this input.\n\n"
            f"**Control.** The calculation returned a numeric result with {control}.\n\n"
            f"**Reproduction.** The same calculation raised `{error}` twice with {reproduction}.\n\n"
            f"**Expected.** Handle or explicitly reject {input_label} according to the function's "
            "input contract before evaluating the expression.\n\n"
            f"<!-- vibearr-issue:{analysis['repository_id']}:{fingerprint} -->"
        ),
    }

import json
import re
from copy import copy
from datetime import timedelta
from shlex import join
from urllib.parse import quote
from uuid import uuid5

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.functional import cached_property
from django.views.decorators.debug import sensitive_variables

from credentials.models import APISettings, Credential
from credentials.redaction import (
    redact_run_payload,
    redact_selected_payload,
    retired_subscription_fingerprints,
    selected_credential_values,
)
from credentials.references import (
    configuration_credential_ids,
    snapshot_redaction_credential_ids,
)
from projects.models import Project
from projects.validators import normalize_repository_url
from viberr_executor.automatic_evidence import parse_report
from viberr_executor.contracts import Rejected
from viberr_runner.automatic import ENVIRONMENT_BLOCKED, MAX_INPUTS, MAX_PROPOSAL
from viberr_runner.analysis_contract import (
    MAX_ANALYSIS_BLOB,
    MAX_ANALYSIS_FILES,
    AnalysisContractError,
    validate_analysis_identity,
    validate_analysis_path,
    validate_analysis_report,
)
from viberr_runner.gates import DEFAULT_USAGE_MAX_AGE_SECONDS, SUBSCRIPTION_BACKENDS
from viberr_runner.native_contract import (
    NativeContractError,
    canonical,
    validate_factory_paths,
    validate_native_artifact,
)
from viberr_runner.native_evidence import EvidenceError, validate_native_evidence
from viberr_runner.policy import PolicyError
from viberr_runner.private_fix import OUTCOME as PRIVATE_FIX_OUTCOME
from viberr_runner.reference_docs import frozen_instruction_texts
from viberr_runner.review_contract import git_sha
from viberr_runner.token_budgets import subscription_limits, valid_policy
from work_queue.models import QueueItem
from work_queue.services import automatic_attempt, claimable_items

from .automatic_presentation import (
    AUTOMATIC_METRICS,
    AUTOMATIC_PRODUCT_OUTCOME_LABEL,
    automatic_diagnostic,
    project_evidence_status,
    project_pass_details,
    project_registrations,
    project_setup_observation,
)
from .automatic_recovery import project_setup_claim
from .configuration import (
    configuration_for_settings,
    shared_configuration,
    validate_machine_profile,
)
from .models import Run, RunEvidence, RunnerIdentity, RunnerSettings
from .task_routes import BUDGET_CONFLICT_WAIT
from .services import (
    ISSUE_FILING_DISPATCH,
    ISSUE_FILING_RESULT,
    REVIEW_FEEDBACK_DISPATCH,
    REVIEW_FEEDBACK_RESULT,
    is_triage_run,
    redact_payload,
)
from .factory_native import intake_only
from .factory_presentation import factory_summary, publication_summary
from .run_diagnostics import execution_diagnostics

REDACTION_UNAVAILABLE = (
    "Selected credential redaction is unavailable; saved content is hidden."
)
DOCUMENTATION_CATALOG_INVALID = (
    "Project documentation approval is invalid; review Advanced settings."
)
DOCUMENTATION_CATALOG_UNAVAILABLE = (
    "Project documentation approval is unavailable; review Advanced settings."
)
IMPLEMENTATION_INSTRUCTIONS_UNAVAILABLE = "Remove credential material from the implementation instructions before dispatching work."
INSTRUCTION_HTTPS_URL = re.compile(r"https://[^\s<>\"'`]+", re.I)
AUTOMATIC_OUTCOME_LABELS = {
    "waiting": "Waiting",
    ENVIRONMENT_BLOCKED: "Waiting for environment",
    "needs_input": "Needs input",
}
MIXED_RUNNER_WAITS = "Enabled runners report different waits."
NO_ENABLED_RUNNER = "Native work is waiting for an enabled runner."
CLAIM_TOKEN_TEXT = re.compile(
    r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
)
GATE_BUDGET_FIELDS = {
    "id",
    "name",
    "weekly_remaining_percent",
    "five_hour_remaining_percent",
}
GATE_DRAIN_FIELDS = {"drain_at_hours", "drain_remaining_percent"}
WEEKLY_ONLY_RESERVE_WAIT = (
    "Weekly-only coverage requires a 0% 5-hour reserve and no 5-hour drains."
)
GATE_WAIT_REASONS = (
    (("release_disabled",), "Execution is disabled pending release qualification."),
    (("paused",), "Processing is paused."),
    (("outside_window",), "Outside the processing schedule."),
    (("capacity",), "Waiting for runner capacity."),
    (
        ("usage_conflict",),
        BUDGET_CONFLICT_WAIT,
    ),
    (
        ("usage_unverified", "usage_disconnected"),
        "Open Connections to verify the selected subscription before processing resumes.",
    ),
    (
        ("usage_selection_changed",),
        "The selected subscription changed during this attempt. New prompts are on hold.",
    ),
    (
        ("reconciliation_required", "resume_owned_run_first"),
        "Runner recovery must complete before new work can start.",
    ),
    (
        ("ownership_unknown", "claim_accounting_unknown"),
        "Waiting for the runner to confirm task ownership and accounting.",
    ),
    (
        (
            "usage_missing_accounts",
            "usage_missing",
            "usage_unsupported",
            "usage_unavailable",
            "usage_invalid",
            "usage_stale",
        ),
        "New prompts are on hold until usage readings are available.",
    ),
    (("usage_reserve",), "Token reserve reached. New prompts are on hold."),
)


def review_queue_project_ids():
    if QueueItem.objects.filter(
        source=QueueItem.Source.PULL, status=QueueItem.Status.QUEUED
    ).exists():
        return queue_project_access()["review"]
    return set()


def analysis_queue_project_ids():
    if QueueItem.objects.filter(
        source=QueueItem.Source.ANALYSIS, status=QueueItem.Status.QUEUED
    ).exists():
        return queue_project_access()["analysis"]
    return set()


def queue_project_access(
    *, followup_configurations=None, documents=None
) -> dict[str, set[int]]:
    project_ids: dict[str, set[int]] = {
        "approved": set(),
        "native": set(),
        "review": set(),
        "analysis": set(),
        "triage": set(),
    }
    if documents is None:
        if not QueueItem.objects.filter(status=QueueItem.Status.QUEUED).exists():
            return project_ids
        documents = queue_profile_documents()
    for document in documents:
        if not document["global"]["enabled"]:
            continue
        for project in document["projects"]:
            project_id = project["project_id"]
            if project["access_approved"]:
                project_ids["approved"].add(project_id)
            if project["native_dispatch_available"] and not project["errors"]:
                project_ids["native"].add(project_id)
                if (
                    followup_configurations is not None
                    and project["publish_prs"]
                    and not document["global"]["paused"]
                ):
                    followup_configurations.setdefault(project_id, []).append(
                        {**project, "credential_references": document["credentials"]}
                    )
            if project["review_dispatch_available"]:
                project_ids["review"].add(project_id)
            if project["analysis_dispatch_available"]:
                project_ids["analysis"].add(project_id)
            if project["triage_dispatch_available"]:
                project_ids["triage"].add(project_id)
    return project_ids


def queue_profile_documents():
    profiles = RunnerSettings.objects.filter(
        enabled=True, identity__enabled=True
    ).select_related("identity", "schedule")
    for profile in profiles:
        try:
            validate_machine_profile(profile)
            yield configuration_for_settings(profile, read_only=True)
        except (PolicyError, ValidationError):
            continue


def eligible_queue_items(
    project_access=None,
    *,
    followup_configurations=None,
    item_ids=None,
    include_triage=False,
):
    if project_access is None:
        followup_configurations = {}
        project_access = queue_project_access(
            followup_configurations=followup_configurations
        )
    return claimable_items(
        native=True,
        project_ids=project_access["native"],
        review_project_ids=project_access["review"],
        analysis_project_ids=project_access["analysis"],
        triage_project_ids=project_access["triage"] if include_triage else None,
        include_triage=include_triage,
        followup_configurations=followup_configurations,
        item_ids=item_ids,
    )


def gate_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = parse_datetime(value)
    except (ValueError, OverflowError):
        return None
    return parsed if parsed is not None and timezone.is_aware(parsed) else None


def usage_observation_expired(observed, now, reset=None):
    return (
        observed is not None
        and now - observed >= timedelta(seconds=DEFAULT_USAGE_MAX_AGE_SECONDS)
    ) or (reset is not None and now >= reset)


def _current_gate_report(evidence, run_id=None):
    if evidence is None:
        return None
    report = evidence.report
    if (
        not isinstance(report, dict)
        or report.get("schema_version") not in (1, 2)
        or report.get("allowed") is not False
        or report.get("run_id") != run_id
    ):
        return None
    checkpoints = ("claim",) if run_id is None else ("stage", "model", "periodic")
    reasons = report.get("reasons")
    if report.get("checkpoint") not in checkpoints or not isinstance(reasons, list):
        return None
    checked = gate_timestamp(report.get("checked_at"))
    recheck = gate_timestamp(report.get("next_check_at"))
    if not checked or not recheck or checked != evidence.checked_at:
        return None
    if not checked <= timezone.now() < recheck:
        return None
    return report, checked, recheck


def _report_matches_profile(report, checked, recheck, profile):
    controls = profile["global"]
    return (
        controls["enabled"]
        and report.get("configuration_revision") == profile["revision"]
        and timezone.now()
        < min(
            recheck, checked + timedelta(seconds=controls["polling_interval_seconds"])
        )
    )


def gate_wait_reason(runner, *, run_id=None):
    evidence = getattr(runner, "gate_evidence", None)
    gate = _current_gate_report(evidence, run_id) if runner.enabled else None
    if gate is None:
        return ""
    report, checked, recheck = gate
    try:
        current = shared_configuration(runner, read_only=True)
    except PolicyError:
        return ""
    profiles = [entry for entry in current["profiles"] if entry["global"]["enabled"]]
    if run_id is not None:
        profile_id = (
            Run.objects.filter(pk=run_id, runner=runner)
            .values_list("configuration_snapshot__runner_configuration_id", flat=True)
            .first()
        )
        profiles = [
            entry
            for entry in profiles
            if entry["runner_configuration_id"] == profile_id
        ]
    if len(profiles) != 1:
        return ""
    if not _report_matches_profile(report, checked, recheck, profiles[0]):
        return ""
    return next(
        (
            label
            for codes, label in GATE_WAIT_REASONS
            if any(code in report["reasons"] for code in codes)
        ),
        "",
    )


def queued_profile_gate_reports(profile_ids):
    if not profile_ids:
        return {}
    runners = (
        RunnerIdentity.objects.filter(configuration__pk__in=profile_ids, enabled=True)
        .select_related("gate_evidence")
        .distinct()
    )
    reports = {}
    for runner in runners:
        gate = _current_gate_report(getattr(runner, "gate_evidence", None))
        if gate is None:
            continue
        report, checked, recheck = gate
        if not any(
            code in report["reasons"]
            for codes, _ in GATE_WAIT_REASONS
            for code in codes
        ):
            continue
        try:
            current = shared_configuration(runner, read_only=True)
        except PolicyError:
            continue
        for profile in current["profiles"]:
            profile_id = profile["runner_configuration_id"]
            if profile_id in profile_ids and _report_matches_profile(
                report, checked, recheck, profile
            ):
                reports[profile_id] = (report, profile["accounts"])
    return reports


def _reports_account_blocker(reading, profile_accounts):
    if reading.get("backend") not in SUBSCRIPTION_BACKENDS:
        return False
    account = next(
        (
            entry
            for entry in profile_accounts
            if gate_account_key(entry) == gate_account_key(reading)
        ),
        None,
    )
    if account is None:
        return False
    if reading.get("status") in ("conflict", "disconnected", "unverified"):
        return True
    configured_budget = account.get("token_budget")
    reported_budget = reading.get("token_budget")
    if valid_policy(configured_budget):
        return configured_budget == reported_budget
    return (
        isinstance(configured_budget, dict)
        and isinstance(reported_budget, dict)
        and configured_budget.get("id") is not None
        and configured_budget.get("id") == reported_budget.get("id")
    )


def weekly_only_reserve_conflict(reading):
    return (
        reading.get("backend") == "codex"
        and reading.get("status") == "conflict"
        and reading.get("window_capability") == "weekly_only"
    )


def queued_profile_account_wait(report, profile_accounts, workflow_accounts):
    legacy = report["schema_version"] == 1
    readings = report.get("readings") or []
    participating = [
        reading
        for reading in readings
        if isinstance(reading, dict)
        and gate_account_key(reading) in workflow_accounts
        and (legacy or _reports_account_blocker(reading, profile_accounts))
    ]
    for codes, label in GATE_WAIT_REASONS:
        matches = [code for code in codes if code in report["reasons"]]
        if not matches:
            continue
        if not matches[0].startswith("usage_"):
            return label
        if (
            not legacy
            and "usage_reserve" in matches
            and any(weekly_only_reserve_conflict(reading) for reading in participating)
        ):
            return WEEKLY_ONLY_RESERVE_WAIT
        statuses = [code.removeprefix("usage_") for code in matches]
        if any(
            reading.get("status") in statuses
            and (legacy or not weekly_only_reserve_conflict(reading))
            for reading in participating
        ):
            return label
        if (
            legacy
            and not readings
            and len(profile_accounts) == 1
            and gate_account_key(profile_accounts[0]) in workflow_accounts
        ):
            return label
    return ""


def queued_gate_wait_reason(*, no_runners=""):
    configured = Q(configuration__enabled=True)
    runners = (
        RunnerIdentity.objects.filter(configured, enabled=True)
        .select_related("gate_evidence")
        .only("enabled", "gate_evidence__report", "gate_evidence__checked_at")
        .order_by("pk")
        .distinct()
    )
    reasons = set()
    for runner in runners:
        reason = gate_wait_reason(runner)
        if not reason:
            return ""
        reasons.add(reason)
    if len(reasons) > 1:
        return MIXED_RUNNER_WAITS
    return next(iter(reasons), no_runners)


@transaction.atomic
def present_payload(run, payload, *, bearer="", preserve_secret_versions=False):
    secrets = [bearer]
    if run.item_id and run.item.claim_token:
        secrets.extend([str(run.item.claim_token), run.item.claim_token.hex])
    try:
        safe = redact_run_payload(
            run,
            payload,
            preserve_secret_versions=preserve_secret_versions,
        )
        safe = redact_payload(
            safe, secrets, preserve_secret_versions=preserve_secret_versions
        )
        return WorkspaceRedaction().redact_documentation_echoes(run, safe), ""
    except ValidationError:
        return None, REDACTION_UNAVAILABLE


@transaction.atomic
def present_configuration_payload(
    configuration,
    payload,
    *,
    run=None,
    runs=(),
    secrets=(),
    preserve_secret_versions=False,
    lock_credentials=True,
):
    references = configuration_credential_ids(configuration)
    selected_runs = [run] if run is not None else []
    secrets = [*secrets, *retired_subscription_fingerprints()]
    for selected in [*selected_runs, *runs]:
        references.update(
            snapshot_redaction_credential_ids(selected.configuration_snapshot)
        )
        if selected.item_id and selected.item.claim_token:
            secrets.extend(
                [str(selected.item.claim_token), selected.item.claim_token.hex]
            )
    try:
        safe = redact_selected_payload(
            references,
            payload,
            preserve_secret_versions=preserve_secret_versions,
            lock=lock_credentials,
        )
        return (
            redact_payload(
                safe, secrets, preserve_secret_versions=preserve_secret_versions
            ),
            "",
        )
    except ValidationError:
        return None, REDACTION_UNAVAILABLE


class WorkspaceRedaction:
    """Load redaction inputs once for the operator response that owns this instance."""

    @cached_property
    def references(self):
        return set(Credential.all_objects.values_list("pk", flat=True).order_by())

    @cached_property
    @sensitive_variables()
    def credential_secrets(self):
        try:
            return selected_credential_values(self.references, lock=False)
        except ValidationError:
            return None

    @cached_property
    @sensitive_variables()
    def retired_fingerprints(self):
        return retired_subscription_fingerprints()

    @cached_property
    @sensitive_variables()
    def active_claims(self):
        # Manual API claims may run alongside the single native attempt.
        active_tokens = (
            QueueItem.objects.filter(
                Q(status=QueueItem.Status.RUNNING)
                | Q(pk__in=Run.objects.filter(active_slot=1).values("item_id")),
                claim_token__isnull=False,
            )
            .order_by()
            .values_list("claim_token", flat=True)
            .iterator(chunk_size=128)
        )
        return [value for token in active_tokens for value in (str(token), token.hex)]

    @cached_property
    def documentation_patterns(self):
        return {}

    @cached_property
    def instruction_urls(self):
        return {}

    @sensitive_variables()
    def unsafe_instruction_urls(self, instructions):
        if not instructions:
            return ()
        if instructions not in self.instruction_urls:
            urls = set()
            for match in INSTRUCTION_HTTPS_URL.findall(instructions):
                url = "https://" + match[8:]
                target = url.partition(")")[0]
                for candidate in (url, target):
                    urls.update((candidate, candidate.rstrip(".,;:!?)]}")))
            self.instruction_urls[instructions] = tuple(
                url
                for url in sorted(urls)
                if not documentation_catalog_is_safe([url], redaction=self)
            )
        return self.instruction_urls[instructions]

    @sensitive_variables()
    def unsafe_frozen_instruction_urls(self, run):
        snapshot = run.configuration_snapshot
        if snapshot.get("execution_kind") != "native" or not (
            snapshot.get("documentation_urls")
            or snapshot.get("fix_intent") == "private"
            and run.item_id is not None
            and run.item.source in {QueueItem.Source.MANUAL, QueueItem.Source.GITHUB}
            and not snapshot.get("followup")
            and snapshot.get("workflow") != "triage"
            and not any(key in snapshot for key in ("review", "analysis"))
        ):
            return ()
        instructions = frozen_instruction_texts(snapshot)
        return tuple(
            dict.fromkeys(
                url
                for value in instructions
                for url in self.unsafe_instruction_urls(value)
            )
        )

    @sensitive_variables()
    def documentation_echo_pattern(self, run):
        urls = run.configuration_snapshot.get("documentation_urls") or ()
        return self.catalog_echo_pattern(
            [*urls, *self.unsafe_frozen_instruction_urls(run)]
        )

    @sensitive_variables()
    def catalog_echo_pattern(self, urls):
        if not urls:
            return None
        key = tuple(urls)
        if key not in self.documentation_patterns:
            pattern = None
            if not documentation_catalog_is_safe(urls, redaction=self):
                parts = [re.escape(url) for url in urls]
                app_secrets = documentation_app_secrets(urls)
                stored = [*(self.credential_secrets or ()), *self.retired_fingerprints]
                if any(CLAIM_TOKEN_TEXT.search(url) for url in urls):
                    stored.extend(self.active_claims)
                known = set(app_secrets) | {
                    secret
                    for secret in stored
                    if secret
                    and any(secret.casefold() in url.casefold() for url in urls)
                }
                for secret in sorted(known, key=len, reverse=True):
                    literal = re.escape(secret)
                    parts.append(
                        rf"(?<![a-z0-9]){literal}(?![a-z0-9])"
                        if len(secret) < 12
                        else literal
                    )
                pattern = re.compile("|".join(parts), re.I)
            self.documentation_patterns[key] = pattern
        return self.documentation_patterns[key]

    @sensitive_variables()
    def redact_documentation_echoes(self, run, payload):
        pattern = self.documentation_echo_pattern(run)
        return redact_documentation_values(payload, pattern) if pattern else payload

    @sensitive_variables()
    def redact_catalog_echoes(self, urls, payload):
        pattern = self.catalog_echo_pattern(urls)
        return redact_documentation_values(payload, pattern) if pattern else payload

    @sensitive_variables()
    def present(
        self,
        payload,
        *,
        secrets=(),
        run=None,
        configuration=None,
        preserve_secret_versions=False,
    ):
        references = (
            configuration_credential_ids(configuration)
            if configuration is not None
            else set()
        )
        if run is not None:
            references.update(
                snapshot_redaction_credential_ids(run.configuration_snapshot)
            )
        if not references.issubset(self.references) or self.credential_secrets is None:
            return None, REDACTION_UNAVAILABLE

        text = json.dumps(payload, ensure_ascii=False).lower()
        active_claims = (
            [value for value in self.active_claims if value in text]
            if CLAIM_TOKEN_TEXT.search(text)
            else []
        )
        secrets = [*secrets, *active_claims, *self.retired_fingerprints]
        if run is not None and run.item_id and run.item.claim_token:
            secrets.extend((str(run.item.claim_token), run.item.claim_token.hex))
        try:
            safe = redact_payload(
                payload,
                self.credential_secrets,
                preserve_secret_versions=preserve_secret_versions,
            )
            safe = redact_payload(
                safe, secrets, preserve_secret_versions=preserve_secret_versions
            )
            return (
                self.redact_documentation_echoes(run, safe) if run is not None else safe
            ), ""
        except ValidationError:
            return None, REDACTION_UNAVAILABLE


@sensitive_variables()
def present_workspace_payload(
    payload, *, secrets=(), run=None, configuration=None, preserve_secret_versions=False
):
    return WorkspaceRedaction().present(
        payload,
        secrets=secrets,
        run=run,
        configuration=configuration,
        preserve_secret_versions=preserve_secret_versions,
    )


@sensitive_variables()
def documentation_app_secrets(urls):
    app_secrets = (
        settings.VIBERR_API_TOKEN,
        settings.VIBERR_CREDENTIAL_KEY,
        settings.SECRET_KEY,
        *settings.SECRET_KEY_FALLBACKS,
        *(database.get("PASSWORD", "") for database in settings.DATABASES.values()),
    )
    values = [
        url.removeprefix("https://").casefold() for url in urls if isinstance(url, str)
    ]
    components = set()
    for value in values:
        host, _, path = value.partition("/")
        components.update(host.split("."))
        components.update(path.split("/"))
    # Match short values as complete labels or components. An incidental substring is common.
    return [
        secret
        for secret in app_secrets
        if secret
        and (
            secret.casefold() in components
            if len(secret) < 12
            else any(secret.casefold() in value for value in values)
        )
    ]


@sensitive_variables()
def documentation_catalog_is_safe(urls, *, secrets=(), redaction=None):
    if not urls:
        return True
    if documentation_app_secrets(urls):
        return False
    safe, _ = (redaction or WorkspaceRedaction()).present(urls, secrets=secrets)
    return safe == urls


@sensitive_variables()
def redact_documentation_values(payload, pattern):
    if isinstance(payload, str):
        return pattern.sub("[redacted]", payload)
    if isinstance(payload, list):
        return [redact_documentation_values(item, pattern) for item in payload]
    if isinstance(payload, dict):
        return {
            key: redact_documentation_values(item, pattern)
            for key, item in payload.items()
            if not pattern.search(key)
        }
    return payload


def visible_factory_documents(run, rows, *, redaction):
    if not redaction.documentation_echo_pattern(run):
        return rows
    return [
        (
            {**row, "document": None}
            if row["role"] == "intake"
            or redaction.redact_documentation_echoes(run, row["document"])
            != row["document"]
            else row
        )
        for row in rows
    ]


def project_presentation_configuration(configuration):
    references = set(
        Project.objects.exclude(credential_id=None).values_list(
            "credential_id", flat=True
        )
    )
    references.update(
        APISettings.objects.exclude(github_credential_id=None).values_list(
            "github_credential_id", flat=True
        )
    )
    for selected in RunnerSettings.objects.values_list(
        "implementation_credential_id",
        "review_credential_id",
        "analysis_credential_id",
        "issue_credential_id",
        "repository_credential_id",
    ):
        references.update(reference for reference in selected if reference is not None)
    return {
        **configuration,
        "credentials": [
            *configuration["credentials"],
            *({"id": reference} for reference in references),
        ],
    }


@transaction.atomic
def present_project_names(names, *, redaction=None):
    if not names:
        return {}
    if redaction is None:
        references = set(Credential.all_objects.values_list("pk", flat=True).order_by())
        try:
            safe = redact_selected_payload(references, list(names.values()))
            safe = redact_payload(safe, retired_subscription_fingerprints())
        except ValidationError:
            safe = None
    else:
        safe, _ = redaction.present(list(names.values()))
    if safe is None:
        return {pk: f"Project #{pk}" for pk in names}
    return dict(zip(names, safe))


def is_review_run(run):
    return bool(run.item_id and run.item.source == QueueItem.Source.PULL)


def is_analysis_run(run):
    return bool(run.item_id and run.item.source == QueueItem.Source.ANALYSIS)


def analysis_report_evidence():
    return Prefetch(
        "evidence",
        queryset=RunEvidence.objects.filter(
            kind__in=(
                "analysis_input",
                "analysis_report",
                ISSUE_FILING_DISPATCH,
                ISSUE_FILING_RESULT,
            ),
            run__state=Run.State.COMPLETED,
            run__result_status=QueueItem.Status.SUCCEEDED,
            run__native_outcome="analyzed",
            run__cancellation_requested_at__isnull=True,
        ),
        to_attr="analysis_evidence",
    )


def analysis_identity(run):
    snapshot = run.configuration_snapshot
    if not isinstance(snapshot, dict):
        return {}
    try:
        pinned = validate_analysis_identity(snapshot.get("analysis"))
    except AnalysisContractError:
        return {}
    policy = snapshot.get("source_policy")
    if (
        snapshot.get("execution_kind") != "native"
        or type(snapshot.get("project_id")) is not int
        or snapshot["project_id"] != run.item.project_id
        or run.source_snapshot != pinned
        or not isinstance(policy, dict)
        or any(
            type(policy.get(key)) is not int or policy[key] != pinned[key]
            for key in ("repository_id", "owner_id")
        )
    ):
        return {}
    try:
        repository = normalize_repository_url(
            snapshot.get("repository_url")
        ).removesuffix(".git")
    except ValidationError:
        repository = ""
    return {**pinned, "repository": repository}


@sensitive_variables()
def _protected_analysis_evidence(run, kinds):
    return {
        entry.kind: entry.payload
        for entry in getattr(run, "analysis_evidence", ())
        if entry.kind in kinds and entry.operation_id == uuid5(run.pk, entry.kind)
    }


@sensitive_variables()
def analysis_report(run):
    evidence = _protected_analysis_evidence(run, ("analysis_input", "analysis_report"))
    source = evidence.get("analysis_input")
    report = evidence.get("analysis_report")
    if (
        not isinstance(source, dict)
        or not isinstance(source.get("source_digest"), str)
        or re.fullmatch(r"[0-9a-f]{64}", source["source_digest"]) is None
        or not isinstance(source.get("files"), dict)
        or not isinstance(report, dict)
        or set(report) != {"finding", "verified"}
        or type(report["verified"]) is not bool
    ):
        return None
    files = source["files"]
    if not 1 <= len(files) <= MAX_ANALYSIS_FILES:
        return None
    try:
        for path, binding in files.items():
            validate_analysis_path(path)
            if (
                not isinstance(binding, dict)
                or set(binding) != {"sha", "lines"}
                or not git_sha(binding["sha"])
                or type(binding["lines"]) is not int
                or not 0 <= binding["lines"] <= MAX_ANALYSIS_BLOB
            ):
                return None
        finding = validate_analysis_report({"finding": report["finding"]}, files)[
            "finding"
        ]
    except AnalysisContractError:
        return None
    if report["verified"] and (
        finding is None
        or finding["kind"] != "crash"
        or finding["sensitive"]
        or finding["probe"] is None
    ):
        return None
    return {"finding": finding, "verified": report["verified"]}


ISSUE_FILING_REASONS = {
    "clean": "The scan found no candidate in its sample.",
    "unverified": "Filing requires a reproduced crash.",
    "sensitive": "The finding contains sensitive or potentially private content.",
    "dismissed": "The finding was dismissed.",
    "duplicate": "An existing issue, active pull request or earlier attempt may cover this finding.",
    "limit": "The upstream repository reached its issue filing limit for the last 24 hours.",
    "unavailable": "GitHub access or filing eligibility could not be verified.",
    "stale": "The base branch, repository or filing settings changed.",
    "permission": "The publication account needs push access on the upstream repository.",
    "paused": "Processing is paused or outside the schedule.",
    "rejected": "GitHub rejected the submission.",
}
ISSUE_FILING_UNKNOWN = {
    "label": "Issue delivery unconfirmed",
    "detail": "Check the upstream issues on GitHub. Viberr skips automatic retries.",
}


@sensitive_variables()
def analysis_filing(run, identity):
    snapshot = run.configuration_snapshot
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("filing"), dict):
        return None
    if run.state == Run.State.ACTIVE:
        return {"label": "GitHub issue filing enabled"}
    if (
        run.state != Run.State.COMPLETED
        or run.result_status != QueueItem.Status.SUCCEEDED
        or run.native_outcome != "analyzed"
        or run.cancellation_requested_at
    ):
        return {
            "label": "Issue withheld",
            "detail": "Filing requires a completed scan.",
        }

    details = _protected_analysis_evidence(
        run, (ISSUE_FILING_DISPATCH, ISSUE_FILING_RESULT)
    )
    dispatch = details.get(ISSUE_FILING_DISPATCH)
    result = details.get(ISSUE_FILING_RESULT)
    if isinstance(result, dict):
        outcome = result.get("outcome")
        if outcome == "posted":
            number = result.get("issue_number")
            if (
                set(result) == {"outcome", "issue_number"}
                and type(number) is int
                and 0 < number < 2**63
                and isinstance(dispatch, dict)
                and all(
                    key in identity
                    and type(dispatch.get(key)) is type(identity[key])
                    and dispatch[key] == identity[key]
                    for key in ("repository_id", "owner_id", "branch", "sha")
                )
            ):
                repository = identity["repository"]
                return {
                    "label": "Issue posted on GitHub",
                    "issue_number": number,
                    "issue_url": f"{repository}/issues/{number}" if repository else "",
                }
            return ISSUE_FILING_UNKNOWN
        if outcome == "unknown":
            return ISSUE_FILING_UNKNOWN
        if (
            set(result) == {"outcome"}
            and isinstance(outcome, str)
            and outcome in ISSUE_FILING_REASONS
            and (ISSUE_FILING_DISPATCH not in details or outcome == "rejected")
        ):
            return {"label": "Issue withheld", "detail": ISSUE_FILING_REASONS[outcome]}
    if ISSUE_FILING_DISPATCH in details:
        return ISSUE_FILING_UNKNOWN
    return {"label": "No issue filing outcome recorded"}


def safe_analysis_filing(filing, redacted):
    if not filing or not isinstance(redacted, dict):
        return None
    if redacted.get("issue_url") != filing.get("issue_url"):
        return {**redacted, "issue_url": ""}
    return redacted


@sensitive_variables()
def present_analysis_finding(finding, verified, identity):
    label = (
        "Unmeasured optimization"
        if finding["kind"] == "optimization"
        else "Unverified crash"
    )
    if verified:
        label = "Reproduced crash"
    status = {
        "status_label": label,
        "verified": verified,
        "sensitive": finding["sensitive"],
    }
    if finding["sensitive"]:
        return status
    path = finding["path"]
    line = finding["line"]
    repository = identity["repository"]
    sha = identity["sha"]
    return {
        **status,
        "path": path,
        "code_path": path,
        "line": line,
        "code_url": (
            f"{repository}/blob/{sha}/{quote(path)}#L{line}" if repository else ""
        ),
        "impact": finding["impact"],
        "evidence": finding["evidence"],
        "expected": finding["expected"],
        "function": finding["probe"]["function"] if verified else "",
        "exception": finding["probe"]["error"] if verified else "",
    }


def present_analysis_run(run, redaction):
    safe = copy(run)
    safe.item = copy(run.item)
    safe.item.title = "Project analysis"
    safe.runner = copy(run.runner)
    safe.result_url = ""
    identity = analysis_identity(run)
    report = analysis_report(run) if identity else None
    finding = report["finding"] if report else None
    shown = (
        present_analysis_finding(finding, report["verified"], identity)
        if finding
        else None
    )
    filing = analysis_filing(run, identity)
    snapshot = run.configuration_snapshot
    view, error = None, REDACTION_UNAVAILABLE
    if isinstance(snapshot, dict) and isinstance(snapshot.get("effective", {}), dict):
        view, error = redaction.present(
            {
                "branch": identity.get("branch", ""),
                "sha": identity.get("sha", ""),
                "day": identity.get("day", ""),
                "project_name": snapshot.get("project_name")
                or f"Project {run.item.project_id}",
                "runner_name": run.runner.name,
                "wait_reason": run.wait_reason,
                "error_summary": run.error_summary,
                "finding": shown,
                "filing": filing,
                "execution_diagnostics": execution_diagnostics(run),
            },
            run=run,
        )
    safe.analysis = view if view is not None else {}
    safe.analysis["private"] = True
    safe.execution_diagnostics = safe.analysis.get("execution_diagnostics", {})
    safe.analysis["filing"] = safe_analysis_filing(filing, safe.analysis.get("filing"))
    finding_view = safe.analysis.get("finding")
    safe.analysis["report_available"] = (
        view is not None
        and report is not None
        and (finding is None or bool(finding_view))
    )
    if finding_view and shown and not shown["sensitive"]:
        if any(finding_view.get(key) != shown[key] for key in ("path", "code_url")):
            finding_view["code_url"] = ""
    safe.runner.name = safe.analysis.get("runner_name", "Runner")
    safe.wait_reason = safe.analysis.get("wait_reason", error)
    safe.error_summary = safe.analysis.get("error_summary", "")
    return safe


def review_report_evidence():
    return Prefetch(
        "evidence",
        queryset=RunEvidence.objects.filter(
            kind="review_report",
            run__state=Run.State.COMPLETED,
            run__result_status=QueueItem.Status.SUCCEEDED,
            run__native_outcome="reviewed",
        ),
        to_attr="review_reports",
    )


def review_identity(run):
    snapshot = run.configuration_snapshot
    pinned = snapshot.get("review")
    source_policy = snapshot.get("source_policy")
    if not isinstance(pinned, dict) or not isinstance(source_policy, dict):
        return {"url": "", "base_sha": "", "head_sha": ""}
    base, head = pinned.get("base_sha"), pinned.get("head_sha")
    if not git_sha(base) or not git_sha(head):
        return {"url": "", "base_sha": "", "head_sha": ""}
    owner = pinned.get("repository_owner_id")
    identity = {"url": "", "base_sha": base, "head_sha": head}
    if (
        run.item.github_repository_id
        and pinned.get("repository_id")
        == source_policy.get("repository_id")
        == run.item.github_repository_id
        and type(owner) is int
        and owner > 0
        and owner == source_policy.get("owner_id")
        and type(pinned.get("number")) is int
        and pinned["number"] == run.item.pull_number
        and run.item.pull_number > 0
    ):
        try:
            url = normalize_repository_url(snapshot.get("repository_url"))
        except ValidationError:
            return identity
        identity["url"] = f"{url.removesuffix('.git')}/pull/{run.item.pull_number}"
    return identity


REVIEW_FEEDBACK_REASONS = {
    "clean": "The report contains no findings.",
    "duplicate": "The revision or its actionable findings were already reviewed or dismissed.",
    "limit": "The repository reached its GitHub review limit for the last 24 hours.",
    "paused": "Processing is paused.",
    "permission": "The publication account lacks the required GitHub access or authored this pull request.",
    "rejected": "GitHub rejected the submission.",
    "sensitive": "The report contains sensitive or potentially private content.",
    "stale": "The pull request or publication settings changed.",
    "unavailable": (
        "GitHub access or review eligibility could not be verified. "
        "Posting requires a supported check for every finding."
    ),
}
REVIEW_FEEDBACK_UNKNOWN = {
    "label": "Delivery could not be confirmed.",
    "detail": "Check the upstream pull request on GitHub. Viberr skips automatic retries.",
}


def review_feedback(run):
    snapshot = run.configuration_snapshot
    if (
        not isinstance(snapshot.get("feedback"), dict)
        or run.state != Run.State.COMPLETED
        or run.result_status != QueueItem.Status.SUCCEEDED
        or run.native_outcome != "reviewed"
    ):
        return None

    operations = {
        kind: uuid5(run.pk, kind)
        for kind in (REVIEW_FEEDBACK_DISPATCH, REVIEW_FEEDBACK_RESULT)
    }
    details = {
        entry.kind: entry.payload
        for entry in run.evidence.filter(
            kind__in=operations, operation_id__in=operations.values()
        )
        if entry.operation_id == operations[entry.kind]
    }
    result = details.get(REVIEW_FEEDBACK_RESULT)
    if isinstance(result, dict):
        outcome = result.get("outcome")
        if outcome == "posted":
            dispatch = details.get(REVIEW_FEEDBACK_DISPATCH)
            pinned = snapshot.get("review")
            review_id = result.get("review_id")
            if (
                set(result) == {"outcome", "review_id"}
                and type(review_id) is int
                and 0 < review_id < 2**63
                and isinstance(dispatch, dict)
                and isinstance(pinned, dict)
                and all(
                    key in pinned and dispatch.get(key) == pinned[key]
                    for key in ("repository_id", "number", "head_sha")
                )
            ):
                return {"label": "Posted on GitHub", "review_id": review_id}
            return REVIEW_FEEDBACK_UNKNOWN
        if outcome == "unknown":
            return REVIEW_FEEDBACK_UNKNOWN
        if (
            set(result) == {"outcome"}
            and isinstance(outcome, str)
            and outcome in REVIEW_FEEDBACK_REASONS
            and (REVIEW_FEEDBACK_DISPATCH not in details or outcome == "rejected")
        ):
            return {
                "label": "Feedback held",
                "detail": REVIEW_FEEDBACK_REASONS[outcome],
            }
    if REVIEW_FEEDBACK_DISPATCH in details:
        return REVIEW_FEEDBACK_UNKNOWN
    return {"label": "No GitHub posting outcome recorded."}


def present_review_run(run, redaction):
    safe = copy(run)
    safe.item = copy(run.item)
    safe.item.title = (
        f"Review PR #{run.item.pull_number}" if run.item.pull_number else "Review PR"
    )
    safe.runner = copy(run.runner)
    safe.result_url = ""
    identity = review_identity(run)
    reports = getattr(run, "review_reports", ())
    report = reports[0].payload if len(reports) == 1 else None
    if not isinstance(report, dict) or not isinstance(report.get("findings"), list):
        report = None
    view, error = redaction.present(
        {
            **identity,
            "project_name": run.configuration_snapshot.get("project_name")
            or f"Project {run.item.project_id}",
            "runner_name": run.runner.name,
            "wait_reason": run.wait_reason,
            "error_summary": run.error_summary,
            "report": report,
            "execution_diagnostics": execution_diagnostics(run),
        },
        run=run,
    )
    safe.review = view if view is not None else {}
    safe.review["private"] = True
    safe.execution_diagnostics = safe.review.get("execution_diagnostics", {})
    if safe.review.get("url") != identity["url"]:
        safe.review["url"] = ""
    safe.runner.name = safe.review.get("runner_name", "Runner")
    safe.wait_reason = safe.review.get("wait_reason", error)
    safe.error_summary = safe.review.get("error_summary", "")
    return safe


def run_stage_label(run):
    if run.stage == Run.Stage.REVIEW and is_triage_run(run):
        return "Issue assessment"
    return run.get_stage_display()


def present_run(run, *, redaction=None):
    if redaction is None:
        redaction = WorkspaceRedaction()
    if is_review_run(run):
        return present_review_run(run, redaction)
    if is_analysis_run(run):
        return present_analysis_run(run, redaction)
    safe = copy(run)
    safe._factory_documents = visible_factory_documents(
        run, getattr(run, "_factory_documents", []), redaction=redaction
    )
    safe.triage_run = is_triage_run(run)
    safe.stage_label = run_stage_label(run)
    safe.automatic_checks = not safe.triage_run and automatic_attempt(
        run.configuration_snapshot
    )
    safe.automatic_blocker = (
        AUTOMATIC_OUTCOME_LABELS.get(run.native_outcome, "")
        if safe.automatic_checks
        else ""
    )
    safe.automatic_outcome = (
        AUTOMATIC_PRODUCT_OUTCOME_LABEL
        if safe.automatic_checks and run.native_outcome == "needs_info"
        else safe.automatic_blocker
    )
    title = "Empty queue"
    if run.item_id:
        if (
            run.source_snapshot.get("purged") is True
            and run.item.source == QueueItem.Source.GITHUB
        ):
            number = run.source_snapshot.get("issue_number") or run.item.issue_number
            title = (
                f"Issue #{number}"
                if type(number) is int and number > 0
                else "GitHub issue"
            )
        else:
            title = run.source_snapshot.get("title") or run.item.title
    fields = (
        "wait_reason",
        "error_summary",
        "result_url",
        "cancellation_reason",
        "native_status",
        "native_outcome",
    )
    payload = [
        title,
        *[getattr(run, field) for field in fields],
        run.runner.name,
        safe._factory_documents,
        getattr(run, "_publication_observation", None),
        getattr(run, "_factory_authority", {}),
        execution_diagnostics(safe),
    ]
    if safe.automatic_outcome:
        for field in ("wait_reason", "error_summary"):
            index = fields.index(field) + 1
            payload[index] = automatic_diagnostic(payload[index])
    data, error = redaction.present(payload, run=run)
    safe.presentation_error = error
    safe.execution_diagnostics = data[-1] if data is not None else {}
    for index, field in enumerate(fields, 1):
        empty = {} if field == "native_status" else ""
        setattr(safe, field, data[index] if data is not None else empty)
    if data is not None and safe.automatic_checks:
        validation, workspace = automatic_evidence(run)
        versioned_automatic = project_setup_claim(run.configuration_snapshot)
        if (
            versioned_automatic
            and safe.native_status.get("validation_status") == "passed"
        ):
            safe.native_status["validation_status"] = "not_started"
        if isinstance(validation, dict) and "project_setup" in validation:
            safe._project_check_status = project_evidence_status(
                run,
                validation,
                workspace,
                getattr(run, "_automatic_workspace_id", ""),
                getattr(run, "_automatic_registrations", {}),
            )
            if safe._project_check_status == "current":
                if (
                    validation["purpose"] == "independent"
                    or validation["state"] != "passed"
                ):
                    safe.native_status["validation_status"] = validation["state"]
                elif safe.native_status.get("validation_status") == "passed":
                    safe.native_status["validation_status"] = "not_started"
            elif safe.native_status.get("validation_status") == "passed":
                safe.native_status["validation_status"] = "not_started"
        elif not versioned_automatic and independently_verified_candidate(
            run, validation, workspace
        ):
            safe.native_status["validation_status"] = "passed"
        elif current_missing_automatic_inputs(run, workspace):
            safe.native_status["validation_status"] = "failed"
    safe.private_fix_attempt = (
        run.configuration_snapshot.get("fix_intent") == "private"
        or run.native_outcome == PRIVATE_FIX_OUTCOME
    )
    safe.private_fix_completed = (
        run.configuration_snapshot.get("fix_intent") == "private"
        and run.native_outcome == PRIVATE_FIX_OUTCOME
        and run.state == Run.State.COMPLETED
        and run.result_status == QueueItem.Status.SUCCEEDED
        and not run.result_url
    )
    if (
        safe.private_fix_attempt
        or redaction.redact_documentation_echoes(run, run.result_url) != run.result_url
    ):
        safe.result_url = ""
    if error:
        safe.wait_reason = error
    if run.item_id:
        safe.item = copy(run.item)
        safe.item.title = data[0] if data is not None else "Saved content unavailable"
    safe.runner = copy(run.runner)
    safe.runner.name = data[len(fields) + 1] if data is not None else "Runner"
    required_intake = intake_only(run)
    safe.factory = (
        factory_summary(
            data[len(fields) + 2],
            data[len(fields) + 4],
            intake_context=run.context_reference if required_intake else None,
        )
        if data is not None
        else {
            "present": bool(getattr(run, "_factory_documents", [])),
            "intake_only": required_intake,
            "unavailable": True,
            "ready": False,
        }
    )
    observation = data[len(fields) + 3] if data is not None else None
    safe.publication = publication_summary(
        observation,
        safe.result_url,
        state=safe.state,
        outcome=safe.native_outcome,
        cursor=safe.native_status.get("publication_observation"),
    )
    return safe


@sensitive_variables()
def automatic_intake_plan(run, *, redaction):
    documents = visible_factory_documents(
        run, getattr(run, "_factory_documents", ()), redaction=redaction
    )
    for entry in reversed(documents):
        document = entry["document"]
        if (
            entry["role"] != "intake"
            or not document
            or document["context_id"] != run.context_reference
        ):
            continue
        intake = document["payload"]
        if intake["verdict"] == "accept" and "project_setup" in intake:
            baseline = intake["project_setup"]
            context = getattr(run, "_automatic_intake_context", None)
            if (
                context is None
                or context.run_id != run.pk
                or context.digest != document["context_digest"]
            ):
                return {"intake_unavailable": True}
            setup = baseline["setup"]
            inherited = (
                setup["manifest"]["run_id"] != str(run.pk)
                or "project_setup_baseline" in run.configuration_snapshot
                or "factory_generation" in context.document
            )
            return {
                "intake": {
                    "check_count": baseline["check_count"],
                    "inherited": inherited,
                    "observation": (
                        {}
                        if inherited
                        else project_setup_observation(
                            setup.get("project_setup_observation")
                        )
                    ),
                }
            }
        proposal = intake.get("automatic_checks")
        if intake["verdict"] != "accept" or proposal is None:
            return {}
        safe, _ = redaction.present(
            [
                [
                    [tool["name"], tool["version"]]
                    for tool in proposal.get("tools") or proposal["packages"]
                ],
                [[check["cwd"], check["argv"]] for check in proposal["checks"]],
            ],
            run=run,
        )
        if safe is None:
            return {}
        tools, checks = safe
        return {
            "planned": {
                "tools": tools,
                "checks": [{"cwd": cwd, "command": join(argv)} for cwd, argv in checks],
            }
        }
    return {}


@sensitive_variables()
def automatic_evidence(run):
    latest = getattr(run, "_automatic_evidence", None)
    if latest is None:
        latest = {
            kind: run.evidence.filter(kind=kind)
            .values_list("payload", flat=True)
            .last()
            for kind in ("native_validation", "native_workspace")
        }
    return tuple(latest.get(kind) for kind in ("native_validation", "native_workspace"))


def superseded_automatic_evidence(run, validation, workspace):
    automatic = validation.get("project_setup") or validation.get("automatic")
    return (
        workspace.get("source_digest") != validation.get("source_digest")
        or (
            run.context_reference
            and workspace.get("context_id")
            and workspace["context_id"] != run.context_reference
        )
        or (
            validation.get("purpose") in ("builder", "independent")
            and (
                not isinstance(automatic, dict)
                or not automatic.get("commit_sha")
                or automatic["commit_sha"]
                != workspace.get("workspace", {}).get("commit_sha")
            )
        )
    )


def independently_verified_candidate(run, validation, workspace):
    return (
        validation
        and workspace
        and validation.get("purpose") == "independent"
        and validation.get("state") == "passed"
        and validation.get("tree_sha")
        and validation["tree_sha"] == workspace.get("workspace", {}).get("tree_sha")
        and not superseded_automatic_evidence(run, validation, workspace)
    )


def current_missing_automatic_inputs(run, workspace):
    if (
        not workspace
        or not run.context_reference
        or workspace.get("context_id") != run.context_reference
        or run.result_status == QueueItem.Status.SUCCEEDED
        or run.native_outcome in ("delivered", PRIVATE_FIX_OUTCOME)
    ):
        return []
    repair = run.native_status.get("repair_count")
    attempt = workspace.get("attempt")
    if type(repair) is int and type(attempt) is int and repair > attempt:
        return []
    paths = workspace.get("missing_automatic_inputs")
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_INPUTS:
        return []
    try:
        validate_factory_paths(paths)
        return paths if len(canonical(paths)) <= MAX_PROPOSAL else []
    except NativeContractError:
        return []


@sensitive_variables()
def project_check_summary(run, payload, workspace, *, status, redaction):
    if status != "current":
        return {status: True}
    earlier = None
    if payload["purpose"] == "independent":
        earlier = (
            run.evidence.filter(
                kind="native_validation",
                payload__purpose="builder",
                payload__source_digest=payload["source_digest"],
                payload__tree_sha=payload["tree_sha"],
                payload__project_setup__commit_sha=payload["project_setup"][
                    "commit_sha"
                ],
            )
            .values_list("payload", flat=True)
            .last()
        )
    current = []
    if (
        earlier
        and project_evidence_status(
            run,
            earlier,
            workspace,
            run._automatic_workspace_id,
            project_registrations(run.evidence, [earlier]),
        )
        == "current"
    ):
        current.append(earlier)
    current.append(payload)
    safe, error = redaction.present(
        [
            payload["project_setup"]["commit_sha"],
            *[
                automatic_diagnostic(
                    validation.get("automatic_blocker")
                    or validation.get("project_diagnostic", "")
                )
                for validation in current
            ],
        ],
        run=run,
    )
    if safe is None:
        return {"unavailable": True, "reason": error}
    candidate, *reasons = safe
    return {
        "candidate": candidate,
        "passes": [
            project_pass_details(validation, reason=reason)
            for validation, reason in zip(current, reasons, strict=True)
        ],
        "independent_required": payload["purpose"] == "builder"
        and payload["state"] == "passed",
    }


@sensitive_variables()
def automatic_check_summary(run, safe_run, *, redaction):
    if not safe_run.automatic_checks:
        return {}
    if safe_run.presentation_error:
        return {"unavailable": True, "reason": safe_run.presentation_error}
    payload, latest_workspace = automatic_evidence(run)
    intake = automatic_intake_plan(run, redaction=redaction)
    if isinstance(payload, dict) and "project_setup" in payload:
        return {
            **intake,
            **project_check_summary(
                run,
                payload,
                latest_workspace,
                status=getattr(safe_run, "_project_check_status", "unavailable"),
                redaction=redaction,
            ),
        }
    missing = current_missing_automatic_inputs(run, latest_workspace)
    if missing and not independently_verified_candidate(run, payload, latest_workspace):
        paths, error = redaction.present(missing, run=run)
        return {
            **intake,
            "state": "failed",
            "purpose_label": "Verification pre-check",
            "reason": error or "The candidate is missing required verification inputs.",
            "missing_inputs": paths,
        }
    report, blocker = (None, None)
    if isinstance(payload, dict):
        report = payload.get("automatic_checks")
        blocker = payload.get("automatic_blocker")
    if report is None and blocker is None:
        return intake
    source_digest = payload.get("source_digest")
    automatic = payload.get("automatic")
    purpose = payload.get("purpose")
    if latest_workspace and superseded_automatic_evidence(
        run, payload, latest_workspace
    ):
        return {"superseded": True}
    label = ""
    if purpose == "builder":
        label = "Builder checks"
    elif purpose == "independent":
        label = "Independent verification"
    if report is None:
        state = payload.get("state")
        if (
            state in ("failed", "waiting")
            and isinstance(blocker, str)
            and 0 < len(blocker) <= 500
        ):
            reason, error = redaction.present(blocker, run=run)
            return {
                **intake,
                "state": state,
                "purpose_label": label,
                "reason": reason or error,
            }
        return {"unavailable": True}
    if not isinstance(automatic, dict):
        return {"unavailable": True}
    try:
        report = parse_report(
            report,
            source_digest=source_digest,
            plan_digest=automatic.get("plan_digest"),
        )
    except Rejected:
        return {"unavailable": True}
    safe, error = redaction.present(report, run=run)
    if safe is None:
        return {"unavailable": True, "reason": error}
    safe["purpose_label"] = label
    safe["independent_required"] = purpose == "builder" and report["state"] == "passed"
    for check in safe.get("checks", ()):
        check["command"] = join(check.get("argv", ()))
        for evidence in check.get("evidence", ()):
            evidence["counts"] = [
                (label, evidence[key])
                for key, label in AUTOMATIC_METRICS
                if key in evidence
            ]
            if "required_entries" in evidence:
                evidence["counts"].append(
                    ("Required entries", len(evidence["required_entries"]))
                )
    return safe


def present_evidence(entry, *, redaction):
    safe = copy(entry)
    payload = entry.payload
    dedicated_details = {
        "native_termination": {"project_setup_blocker"},
        "native_validation": {
            "automatic_checks",
            "automatic_blocker",
            "project_diagnostic",
        },
        "native_workspace": {"missing_automatic_inputs"},
    }.get(entry.kind)
    if dedicated_details and isinstance(payload, dict):
        payload = {
            key: value for key, value in payload.items() if key not in dedicated_details
        }
    if (
        entry.kind == "native_validation"
        and isinstance(payload, dict)
        and "project_setup" in payload
    ):
        payload = {
            key: value
            for key, value in payload.items()
            if key
            not in {
                "project_setup",
                "project_verification",
                "project_setup_observation",
            }
        }
        if isinstance(payload.get("checks"), list):
            checks = []
            for check in payload["checks"]:
                if isinstance(check, dict) and isinstance(check.get("receipt"), dict):
                    receipt = {
                        key: value
                        for key, value in check["receipt"].items()
                        if key != "project_failure_kind"
                    }
                    check = {**check, "receipt": receipt}
                checks.append(check)
            payload["checks"] = checks
    if (
        entry.kind == "native_intent"
        and isinstance(payload, dict)
        and isinstance(payload.get("data"), dict)
    ):
        data = payload["data"]
        factory = data.get("factory")
        if isinstance(factory, dict) and "setup_correction" in factory:
            data = {
                **data,
                "factory": {
                    key: value
                    for key, value in factory.items()
                    if key != "setup_correction"
                },
            }
        payload = {
            **payload,
            "data": {
                key: value
                for key, value in data.items()
                if key not in {"project_setup_certificate", "project_setup"}
            },
        }
    data, error = redaction.present([entry.kind, payload], run=entry.run)
    safe.kind = data[0] if data is not None else "Content unavailable"
    safe.payload = data[1] if data is not None else error
    return safe


@sensitive_variables()
def present_delivery_evidence(entry, *, redaction):
    safe = present_evidence(entry, redaction=redaction)
    safe.label = "Saved delivery evidence"
    safe.pull_request_url = ""
    if safe.kind != entry.kind:
        return safe
    try:
        if safe.kind == "verified_delivery":
            data = validate_native_evidence(safe.payload)
            if (
                data["run_id"] == str(entry.run_id)
                and data["runner_id"] == entry.run.runner_id
                and data["operation_id"] == str(entry.operation_id)
                and data["configuration_revision"] == entry.run.configuration_revision
            ):
                safe.pull_request_url = data["delivery"]["pull_request"]["url"]
        elif safe.kind == "native_delivery":
            data = validate_native_artifact("native_delivery", safe.payload)
            if data["pull_request"] is None:
                safe.label = "Branch push receipt"
            else:
                safe.pull_request_url = data["pull_request"]["url"]
    except (EvidenceError, NativeContractError):
        return safe
    if safe.pull_request_url:
        safe.label = "Pull request receipt"
    return safe


def present_global_record(entry, configuration, *, field="report", run=None):
    safe = copy(entry)
    data, error = present_workspace_payload(
        [entry.runner.name, getattr(entry, field)],
        run=run,
        configuration=configuration,
    )
    safe.runner = copy(entry.runner)
    safe.runner.name = data[0] if data is not None else "Runner"
    setattr(safe, field, data[1] if data is not None else {})
    safe.presentation_error = error
    return safe


def gate_budget_metadata(container):
    budget = container.get("token_budget")
    if not isinstance(budget, dict):
        return None
    if valid_policy(budget):
        return budget
    metadata = {
        key: budget[key]
        for key in GATE_BUDGET_FIELDS | GATE_DRAIN_FIELDS
        if type(budget.get(key)) is int
    }
    budget_id = metadata.get("id")
    metadata["name"] = f"Budget #{budget_id}" if budget_id else "Token budget"
    return metadata


def gate_budget_containers(report):
    return [
        report,
        *report.get("readings", []),
        *(entry["reading"] for entry in report.get("account_readings", [])),
    ]


def present_gate_payload(
    configuration, report, *, run=None, runner_name=None, lock_credentials=True
):
    # Generic redaction hides token_budget fields. Reinsert only bounded policy metadata.
    containers = gate_budget_containers(report)
    budgets = [gate_budget_metadata(container) for container in containers]
    names = (
        {
            str(entry["id"]): entry["name"]
            for entry in configuration.get("credentials", [])
        }
        if runner_name is not None
        else {}
    )
    profiles = gate_profile_labels(configuration) if runner_name is not None else {}
    payload = [runner_name, report, names, budgets, profiles]
    if lock_credentials:
        safe, error = present_configuration_payload(configuration, payload, run=run)
    else:
        safe, error = present_workspace_payload(
            payload, configuration=configuration, run=run
        )
    if safe is not None:
        for raw, visible, budget in zip(
            containers, gate_budget_containers(safe[1]), safe[3]
        ):
            if "token_budget" in raw:
                visible["token_budget"] = budget
    return safe, error


def report_run(evidence):
    run_id = evidence.report.get("run_id")
    if not run_id:
        return None
    try:
        return (
            Run.objects.select_related("item")
            .filter(pk=run_id, runner_id=evidence.runner_id)
            .first()
        )
    except (ValidationError, ValueError, TypeError):
        return None


def gate_account_key(reading):
    return reading.get("backend"), reading.get("credential_id")


def gate_profile_labels(configuration):
    return {
        profile["revision"]: {
            "id": profile["runner_configuration_id"],
            "name": profile.get("profile_name")
            or f"Code runner #{profile['runner_configuration_id']}",
        }
        for profile in configuration.get("profiles", [])
    }


def activity_usage_entries(report):
    cached = report.get("account_readings", [])
    retained = {
        (gate_account_key(entry["reading"]), entry["configuration_revision"])
        for entry in cached
    }
    return [
        *cached,
        *(
            {
                "reading": reading,
                "checked_at": report["checked_at"],
                "configuration_revision": report["configuration_revision"],
            }
            for reading in report.get("readings", [])
            if (gate_account_key(reading), report["configuration_revision"])
            not in retained
        ),
    ]


def usage_entry_current(entry, revisions, latest_checked, now):
    checked = gate_timestamp(entry.get("checked_at"))
    key = gate_account_key(entry["reading"])
    if (
        checked is None
        or checked > min(latest_checked, now)
        or entry.get("configuration_revision") not in revisions.get(key, ())
        or usage_observation_expired(checked, now)
    ):
        return False
    drain = entry["reading"].get("weekly_drain") or {}
    return not any(
        boundary is not None and checked < boundary <= now
        for boundary in (
            gate_timestamp(drain.get(field))
            for field in ("starts_at", "suppressed_until")
        )
    )


def incomplete_codex_ready(reading):
    if (
        reading["backend"] != "codex"
        or reading["status"] != "ready"
        or reading.get("token_budget") is None
        or reading.get("window_capability") == "weekly_only"
    ):
        return False
    windows = reading["windows"]
    return (
        len(windows) != 2
        or {row["window_id"] for row in windows} != {"weekly", "five_hour"}
        or any(
            row["status"] != "ready"
            or row["remaining_percent"] is None
            or row["reset_at"] is None
            for row in windows
        )
    )


def subscription_window_note(reading, now):
    if reading["backend"] != "codex":
        return ""
    windows = reading["windows"]
    if reading.get("window_capability") == "weekly_only":
        [weekly] = windows
        observed = gate_timestamp(weekly.get("observed_at"))
        reset = gate_timestamp(weekly.get("reset_at"))
        if (
            observed is None
            or observed > now
            or reset is None
            or usage_observation_expired(observed, now, reset)
        ):
            return ""
        if weekly_only_reserve_conflict(reading):
            return WEEKLY_ONLY_RESERVE_WAIT
        return "Weekly-only coverage confirmed."
    if (
        reading.get("token_budget")
        and reading["status"] == "missing"
        and not any(
            window["window_id"] == "five_hour"
            and window["status"] in {"ready", "reserve"}
            and window["remaining_percent"] is not None
            and window["reset_at"] is not None
            for window in windows
        )
    ):
        return "A 5-hour reading or Codex confirmation of weekly-only coverage is required."
    return ""


def latest_budget_observations(readings, now):
    latest = {}
    for reading in readings:
        if not valid_policy(reading.get("token_budget")):
            continue
        for window in reading.get("windows", []):
            observed = gate_timestamp(window.get("observed_at"))
            reset = gate_timestamp(window.get("reset_at"))
            if (
                window.get("status") not in {"ready", "reserve"}
                or observed is None
                or observed > now
                or reset is None
                or usage_observation_expired(observed, now, reset)
            ):
                continue
            key = (*gate_account_key(reading), window["window_id"])
            if key not in latest or latest[key] < observed:
                latest[key] = observed
    return latest


def budget_window_superseded(reading, window, latest):
    newest = latest.get((*gate_account_key(reading), window["window_id"]))
    observed = gate_timestamp(window.get("observed_at"))
    return newest is not None and (observed is None or observed < newest)


def budget_window_targets(reading, now, latest):
    policy = reading.get("token_budget")
    if not valid_policy(policy):
        return []
    windows = {window["window_id"]: window for window in reading.get("windows", [])}
    targets = []
    for key, label in (("weekly", "Weekly"), ("five_hour", "Five-hour")):
        window = windows.get(key)
        limit = reading.get("window_limits", {}).get(key)
        if not window or not limit or window.get("status") not in {"ready", "reserve"}:
            continue
        observed = gate_timestamp(window.get("observed_at"))
        reset = gate_timestamp(window.get("reset_at"))
        next_change = gate_timestamp(limit.get("next_change_at"))
        if (
            observed is None
            or observed > now
            or reset is None
            or next_change is None
            or next_change <= now
            or usage_observation_expired(observed, now, reset)
            or budget_window_superseded(reading, window, latest)
        ):
            continue
        suppressed_until = gate_timestamp(limit.get("suppressed_until"))
        next_target = (
            subscription_limits(policy, key, next_change, reset, suppressed_until)[
                "target_percent"
            ]
            if next_change < reset
            else policy[key]["reserve"] or 0
        )
        targets.append(
            {
                "window": key,
                "label": label,
                "remaining": window["remaining_percent"],
                "target": limit["target_percent"],
                "active": limit["drain_active"],
                "blocked": window["status"] == "reserve",
                "refill": suppressed_until is not None,
                "next_change": next_change,
                "next_target": next_target,
                "reset": next_change == reset,
            }
        )
    return targets


def budget_status_note(reading, targets, now):
    status = reading["status"]
    if note := subscription_window_note(reading, now):
        if status != "ready" or not targets:
            return note
    if status == "conflict":
        return BUDGET_CONFLICT_WAIT
    if status in {"unverified", "disconnected"}:
        return "Verify the subscription in Connections before processing resumes."
    if status in {"ready", "reserve"}:
        if len(targets) < len(reading.get("window_limits", {})) or not targets:
            return "Waiting for fresh usage readings."
        return ""
    if status == "stale":
        return "Waiting for fresh usage readings."
    return "Waiting for usable subscription readings."


def activity_usage_fresh(reading, checked, now):
    windows = {window["window_id"]: window for window in reading["windows"]}
    required = (
        {"weekly"}
        if reading.get("window_capability") == "weekly_only"
        else {"weekly", "five_hour"}
    )
    if set(windows) != required:
        return False
    for window in windows.values():
        observed = gate_timestamp(window.get("observed_at"))
        reset = gate_timestamp(window.get("reset_at"))
        if (
            observed is None
            or observed > now
            or reset is None
            or usage_observation_expired(observed, now, reset)
            or window.get("status") not in {"ready", "reserve"}
        ):
            return False
    drain = reading.get("weekly_drain") or {}
    start = gate_timestamp(drain.get("starts_at"))
    if start is None:
        return False
    if "suppressed_until" in drain:
        until = gate_timestamp(drain["suppressed_until"])
        return until is not None and now < until
    return start <= checked or now < start


def activity_gate_readings(report, revisions, latest_checked, now):
    readings = []
    for entry in activity_usage_entries(report):
        reading = entry["reading"]
        revision = entry["configuration_revision"]
        if valid_policy(reading.get("token_budget")):
            if usage_entry_current(entry, revisions, latest_checked, now):
                readings.append(
                    {
                        **reading,
                        "activity_checked_at": gate_timestamp(entry.get("checked_at")),
                        "budget_revision": revision,
                    }
                )
            continue
        if not (reading.get("token_budget") or {}).get("drain_at_hours"):
            continue
        checked = gate_timestamp(entry.get("checked_at"))
        if (
            checked is not None
            and usage_entry_current(entry, revisions, latest_checked, now)
            and activity_usage_fresh(reading, checked, now)
        ):
            readings.append({**reading, "activity_checked_at": checked})
    return readings


def gate_account_revisions(configuration):
    revisions = {}
    for document in [configuration, *configuration.get("profiles", [])]:
        for account in document.get("accounts", []):
            key = (account["backend"], account["credential_id"])
            revisions.setdefault(key, set()).add(document["revision"])
    return revisions


def present_gates(
    entries, configuration=None, *, for_activity=False, configurations=None
):
    result = []
    now = timezone.now()
    for entry in entries:
        try:
            current = (
                configuration
                or (configurations or {}).get(entry.runner_id)
                or shared_configuration(entry.runner, for_reports=True, read_only=True)
            )
        except PolicyError:
            continue
        data, error = present_gate_payload(
            current,
            entry.report,
            run=report_run(entry),
            runner_name=entry.runner.name,
            lock_credentials=False,
        )
        safe = copy(entry)
        safe.runner = copy(entry.runner)
        safe.runner.name = data[0] if data is not None else "Runner"
        safe.report = data[1] if data is not None else {}
        safe.presentation_error = error
        next_check = gate_timestamp(entry.report.get("next_check_at"))
        safe.stale = next_check is None or next_check <= now
        revisions = gate_account_revisions(current)
        safe.configuration_changed = entry.report["configuration_revision"] not in {
            current["revision"],
            *(profile["revision"] for profile in current.get("profiles", [])),
        }
        raw_readings = entry.report.get("readings", [])
        safe.activity_readings = safe.report.get("readings", [])
        if for_activity and entry.report.get("schema_version") == 2:
            usage_entries = activity_usage_entries(entry.report)
            raw_readings = [row["reading"] for row in usage_entries]
            matching = any(
                row["configuration_revision"]
                in revisions.get(gate_account_key(row["reading"]), ())
                and (
                    valid_policy(row["reading"].get("token_budget"))
                    or (row["reading"].get("token_budget") or {}).get("drain_at_hours")
                )
                for row in usage_entries
            )
            safe.activity_readings = activity_gate_readings(
                safe.report,
                revisions,
                entry.checked_at,
                now,
            )
            safe.stale = not safe.activity_readings
            safe.configuration_changed = not matching
        if entry.report.get("schema_version") == 2:
            safe.report["readings"] = [
                reading
                for reading in safe.report.get("readings", [])
                if entry.report["configuration_revision"]
                in revisions.get(gate_account_key(reading), ())
            ]
        safe.budget_configured = any(
            valid_policy(reading.get("token_budget"))
            or (
                reading.get("token_budget") or safe.report.get("token_budget") or {}
            ).get("drain_at_hours")
            for reading in raw_readings
        )
        readings = (
            safe.activity_readings if for_activity else safe.report.get("readings", [])
        )
        for reading in readings:
            if entry.report.get("schema_version") == 2 and incomplete_codex_ready(
                reading
            ):
                reading["status"] = "missing"
            if "token_budget" not in reading:
                reading["token_budget"] = safe.report.get("token_budget")
            reading["connection_name"] = data[2].get(
                str(reading.get("credential_id")), "Subscription connection"
            )
            if not safe.stale and not safe.configuration_changed:
                reading["window_note"] = subscription_window_note(reading, now)
                if valid_policy(reading.get("token_budget")):
                    revision = reading.get(
                        "budget_revision", entry.report["configuration_revision"]
                    )
                    reading["budget_profile"] = data[4].get(revision)
            drain = reading.get("weekly_drain")
            if drain:
                checked = reading.get("activity_checked_at", entry.checked_at)
                reading["weekly_drain_stale"] = not activity_usage_fresh(
                    reading, checked, now
                )
                reading["weekly_drain_start"] = gate_timestamp(drain.get("starts_at"))
        result.append(safe)
    eligible_readings = [
        reading
        for entry in result
        if not entry.stale and not entry.configuration_changed
        for reading in (
            entry.activity_readings
            if for_activity
            else entry.report.get("readings", [])
        )
        if valid_policy(reading.get("token_budget"))
    ]
    latest = latest_budget_observations(eligible_readings, now)
    for reading in eligible_readings:
        reading["window_targets"] = budget_window_targets(reading, now, latest)
        reading["budget_status_note"] = budget_status_note(
            reading, reading["window_targets"], now
        )
        reading["budget_superseded"] = any(
            budget_window_superseded(reading, window, latest)
            for window in reading.get("windows", [])
        )
    seen = set()
    for entry in sorted(
        result, key=lambda entry: entry.stale or entry.configuration_changed
    ):
        readings = (
            entry.activity_readings
            if for_activity
            else entry.report.get("readings", [])
        )
        unique = []
        for reading in readings:
            key = (gate_account_key(reading), reading.get("budget_revision"))
            if key not in seen:
                unique.append(reading)
                seen.add(key)
        if for_activity:
            entry.activity_readings = unique
        elif "readings" in entry.report:
            entry.report["readings"] = unique
    return result


def present_configuration(configuration):
    safe, error = present_configuration_payload(
        configuration, configuration, preserve_secret_versions=True
    )
    if safe is not None:
        return safe
    return {
        "execution_ready": False,
        "readiness_reason": error,
        "global": {},
        "projects": [],
    }


def form_presentation_error(form, configuration, *, lock_credentials=True):
    values = []
    for name, field in form.fields.items():
        bound = form[name]
        if isinstance(field, forms.JSONField):
            raw = bound.data if form.is_bound and not field.disabled else bound.initial
            try:
                values.append(field.to_python(raw))
            except ValidationError:
                return "Invalid JSON content is withheld; reload saved settings to correct the input."
        else:
            values.append(bound.value())
        if isinstance(field, forms.ModelChoiceField):
            values.extend(str(label) for _, label in field.choices)
    safe, error = present_configuration_payload(
        configuration,
        values,
        preserve_secret_versions=True,
        lock_credentials=lock_credentials,
    )
    if error:
        return error
    if safe != values:
        return "Selected credential content is withheld; remove it through the trusted administrator before editing these settings."
    return ""

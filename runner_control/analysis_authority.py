"""Current authority for the scan attached to an owned native claim."""

from vibearr_runner.analysis_contract import (
    AnalysisContractError,
    validate_analysis_identity,
)
from work_queue.models import QueueItem
from work_queue.services import analysis_wait_reason

from .configuration import analysis_configuration_snapshot
from .models import Run
from .services import RunConflict


class AnalysisPaused(RunConflict):
    code = "analysis_paused"

    def __init__(self):
        super().__init__("Native execution is paused.")


def authorize_analysis(run, document):
    """Check current authority after the controller, configuration and claim are locked."""
    snapshot = run.configuration_snapshot
    item = run.item
    if (
        run.state != Run.State.ACTIVE
        or run.cancellation_requested_at
        or item is None
        or item.source != QueueItem.Source.ANALYSIS
        or item.status != QueueItem.Status.RUNNING
        or snapshot.get("execution_kind") != "native"
    ):
        raise RunConflict("An active private analysis claim is required.")
    reason = analysis_wait_reason(item)
    if reason:
        raise RunConflict(reason)
    authorize_analysis_configuration(run, document)


def authorize_analysis_configuration(run, document):
    """Check the scan's pinned configuration and source within the caller's locks."""
    snapshot = run.configuration_snapshot
    item = run.item
    try:
        analysis = validate_analysis_identity(snapshot.get("analysis"))
    except AnalysisContractError:
        raise RunConflict(
            "The active scan has no pinned base branch revision."
        ) from None
    if any(
        analysis != pinned
        for pinned in (run.source_snapshot, item.source_snapshot, item.source_metadata)
    ):
        raise RunConflict("Analysis base branch revision changed.")
    if snapshot.get("runner_configuration_id") != document["runner_configuration_id"]:
        raise RunConflict("Runner configuration assignment changed.")
    controls = document["global"]
    if not controls["enabled"]:
        raise RunConflict("Native execution is disabled.")
    if any(
        controls[field] != snapshot["global"].get(field)
        for field in (
            "task_timeout_seconds",
            "implementation_timeout_seconds",
            "validation_timeout_seconds",
        )
    ):
        raise RunConflict("Analysis execution limits changed.")
    project = next(
        (
            entry
            for entry in document["projects"]
            if entry["project_id"] == item.project_id
        ),
        None,
    )
    if project is None or not project["analysis_dispatch_available"]:
        raise RunConflict("Private analysis configuration is unavailable.")
    current = analysis_configuration_snapshot(document, project)
    if (
        any(
            snapshot.get(key) != current[key]
            for key in (
                "project_id",
                "policy_digest",
                "source_policy",
                "repository_url",
            )
        )
        or snapshot["repository_url"] != item.project.repository_url
        or snapshot["source_policy"]
        != {key: analysis[key] for key in ("repository_id", "owner_id")}
        or analysis["branch"]
        != (project["base_branch"] or project["source_policy"]["default_branch"])
    ):
        raise RunConflict("Analysis repository or execution policy changed.")
    if snapshot.get("effective") != current["effective"]:
        raise RunConflict("Analysis account, model, or credential selection changed.")
    expected_versions = {
        entry["id"]: entry["secret_version"]
        for entry in snapshot["credential_references"]
    }
    versions = {
        entry["id"]: entry["secret_version"]
        for entry in current["credential_references"]
    }
    if expected_versions != versions:
        raise RunConflict("Analysis credential changed or was revoked.")
    if controls["paused"]:
        raise AnalysisPaused
    return project

"""Current authority for a reserved, read-only issue assessment."""

from work_queue.decisions import triage_identity, triage_wait_reason
from work_queue.github import GitHubAPIError

from .configuration import authorize_project_access, review_configuration_snapshot
from .models import Run
from .services import RunConflict, authorize_trial_claim, is_triage_run


class TriagePaused(RunConflict):
    code = "triage_paused"

    def __init__(self):
        super().__init__("Native execution is paused.")


class TriageSourceSuperseded(GitHubAPIError):
    code = "triage_source_superseded"

    def __init__(
        self, reason="A newer repository observation superseded this issue read."
    ):
        super().__init__(reason)


def require_triage_reconciliation(project):
    if project.sync_error:
        raise TriageSourceSuperseded("Waiting for successful GitHub reconciliation.")


def authorize_triage(run, document, *, check_reconciliation=True):
    """Compare the reserved issue and account with the caller's locked scope."""
    snapshot = run.configuration_snapshot
    item = run.item
    if (
        not is_triage_run(run)
        or run.state != Run.State.ACTIVE
        or run.cancellation_requested_at
        or item is None
        or snapshot.get("execution_kind") != "native"
    ):
        raise RunConflict("An active private triage reservation is required.")
    authorize_trial_claim(run)
    identity = triage_identity(item)
    if identity != snapshot.get("triage") or identity != run.source_snapshot:
        raise RunConflict("The issue revision or assessment version changed.")
    if run.evidence.filter(kind="triage_discard").exists():
        raise RunConflict("The reserved issue assessment was invalidated.")
    reason = triage_wait_reason(
        item, claim_token=item.claim_token, check_reconciliation=check_reconciliation
    )
    if reason:
        raise RunConflict(reason)
    controls = document["global"]
    if not controls["enabled"]:
        raise RunConflict("Native execution is disabled.")
    if any(
        controls[field] != snapshot["global"].get(field)
        for field in ("task_timeout_seconds", "implementation_timeout_seconds")
    ):
        raise RunConflict("Triage execution limits changed.")
    project = authorize_project_access(run, document, "triage")
    current = review_configuration_snapshot(document, project, stage="triage")
    current_policy = {
        "repository_id": identity["repository_id"],
        "owner_id": item.project.github_owner_id,
    }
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
        or snapshot["source_policy"] != current_policy
    ):
        raise RunConflict("Triage repository or execution policy changed.")
    if snapshot.get("effective") != current["effective"]:
        raise RunConflict("Triage account, model, or credential selection changed.")
    versions = {
        entry["id"]: entry["secret_version"]
        for entry in snapshot["credential_references"]
    }
    if versions != {
        entry["id"]: entry["secret_version"]
        for entry in current["credential_references"]
    }:
        raise RunConflict("Triage credential changed or was revoked.")
    if controls["paused"]:
        raise TriagePaused

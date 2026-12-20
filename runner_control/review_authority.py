"""Current authority for the private review attached to an owned native claim."""

from work_queue.models import QueueItem
from work_queue.services import review_wait_reason

from .configuration import review_configuration_snapshot
from .models import Run
from .services import RunConflict


def authorize_review(run, document):
    """Check current authority after the caller locks the controller and claim."""
    snapshot = run.configuration_snapshot
    item = run.item
    review = snapshot.get("review")
    if (
        run.state != Run.State.ACTIVE
        or run.cancellation_requested_at
        or item is None
        or item.source != QueueItem.Source.PULL
        or item.status != QueueItem.Status.RUNNING
        or not review
        or snapshot.get("execution_kind") != "native"
    ):
        raise RunConflict("An active private review claim is required.")
    reason = review_wait_reason(item)
    if reason:
        raise RunConflict(reason)
    if any(
        review != pinned
        for pinned in (run.source_snapshot, item.source_snapshot, item.source_metadata)
    ):
        raise RunConflict("Pull request revision changed.")
    authorize_review_configuration(run, document)


def authorize_review_configuration(run, document):
    """Check the review's pinned configuration against the locked current selection."""
    snapshot = run.configuration_snapshot
    item = run.item
    review = snapshot["review"]
    if snapshot.get("runner_configuration_id") != document["runner_configuration_id"]:
        raise RunConflict("Runner configuration assignment changed.")
    controls = document["global"]
    if not controls["enabled"] or controls["paused"]:
        raise RunConflict("Native execution is disabled or paused.")
    if any(
        controls[field] != snapshot["global"].get(field)
        for field in ("task_timeout_seconds", "implementation_timeout_seconds")
    ):
        raise RunConflict("Review execution limits changed.")
    project = next(
        (
            entry
            for entry in document["projects"]
            if entry["project_id"] == item.project_id
        ),
        None,
    )
    if project is None or not project["review_dispatch_available"]:
        raise RunConflict("Private review configuration is unavailable.")
    current = review_configuration_snapshot(document, project)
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
        != {
            "repository_id": review["repository_id"],
            "owner_id": review["repository_owner_id"],
        }
    ):
        raise RunConflict("Review repository or execution policy changed.")
    if snapshot.get("effective") != current["effective"]:
        raise RunConflict("Review account, model, or credential selection changed.")
    expected_versions = {
        entry["id"]: entry["secret_version"]
        for entry in snapshot["credential_references"]
    }
    versions = {
        entry["id"]: entry["secret_version"]
        for entry in current["credential_references"]
    }
    if expected_versions != versions:
        raise RunConflict("Review credential changed or was revoked.")
    return project

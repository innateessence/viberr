"""Read-only provider authorization and owned native publication lookups."""

from collections import defaultdict
from functools import wraps

from django.db.models import Exists, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, Lower
from django.views.decorators.debug import sensitive_variables

from credentials.models import Credential
from projects.models import Project
from vibearr_runner.delivery import DeliveryError
from vibearr_runner.merge_github import MergeGitHub, MergeRepair, MergeWait

from .models import RunEvidence
from .services import RunConflict


def publication_facts():
    return RunEvidence.objects.filter(
        Q(kind="native_delivery", payload__pull_request__number__isnull=False)
        | Q(
            kind="verified_delivery",
            payload__execution_kind="native",
            payload__delivery__mode="pull_request",
            payload__delivery__pull_request__number__isnull=False,
        ),
        Q(run__configuration_snapshot__fix_intent__isnull=True)
        | ~Q(run__configuration_snapshot__fix_intent="private"),
        run__configuration_snapshot__execution_kind="native",
    )


def canonical_publication_facts():
    facts = publication_facts().annotate(
        pull_number=Coalesce(
            "payload__pull_request__number", "payload__delivery__pull_request__number"
        )
    )
    newer = facts.filter(
        run__item_id=OuterRef("run__item_id"),
        payload__workspace__repository_id=OuterRef("payload__workspace__repository_id"),
        pull_number=OuterRef("pull_number"),
        run__configuration_snapshot__followup__run_id__isnull=False,
    ).filter(
        Q(run__created_at__gt=OuterRef("run__created_at"))
        | Q(run__created_at=OuterRef("run__created_at"), run_id__gt=OuterRef("run_id"))
    )
    return facts.filter(~Exists(newer))


def outstanding_pull_numbers(repository_ids, *, fresh_open_pulls=(), exempt_pull=None):
    outstanding = defaultdict(set)
    if not repository_ids:
        return outstanding
    observation = RunEvidence.objects.filter(
        run_id=OuterRef("run_id"), kind="publication_observation"
    ).order_by("-pk")
    facts = (
        canonical_publication_facts()
        .filter(payload__workspace__repository_id__in=repository_ids)
        .annotate(observation=Subquery(observation.values("payload")[:1]))
        .order_by()
        .values_list(
            "payload__workspace__repository_id",
            "payload__workspace__fork",
            "payload__pull_request__number",
            "payload__delivery__pull_request__number",
            "observation",
            "run__native_status__publication_observation__status",
        )
    )
    for (
        repository_id,
        fork,
        native_number,
        verified_number,
        observed,
        status,
    ) in facts.iterator():
        number = native_number or verified_number
        if (repository_id, number) == exempt_pull:
            continue
        if (
            isinstance(observed, dict)
            and observed.get("repository_id") == repository_id
            and observed.get("fork") == fork
            and observed.get("pull_number") == number
            and (
                observed.get("status") == "merged"
                or (
                    observed.get("status") == "closed_unmerged"
                    and status != "blocked"
                    and number not in fresh_open_pulls
                )
            )
        ):
            continue
        outstanding[repository_id].add(number)
    return outstanding


def outstanding_project_pulls(projects, *, fresh_open_pulls=(), exempt_pull=None):
    """Return protected outstanding numbers by project and repository identity."""
    projects = {project.pk: project for project in projects}
    unbound = {
        p.repository_url.lower()
        for p in projects.values()
        if p.github_repository_id is None
    }
    bound = defaultdict(set)
    if unbound:
        identities = (
            Project.all_objects.annotate(canonical_url=Lower("repository_url"))
            .filter(
                canonical_url__in=unbound,
                github_repository_id__isnull=False,
                github_owner_id__isnull=False,
            )
            .values_list("canonical_url", "github_repository_id")
        )
        for url, identity in identities:
            bound[url].add(identity)
    repositories = {
        project.pk: (
            {project.github_repository_id}
            if project.github_repository_id is not None
            else bound[project.repository_url.lower()]
        )
        for project in projects.values()
    }
    pulls = outstanding_pull_numbers(
        {identity for identities in repositories.values() for identity in identities},
        fresh_open_pulls=fresh_open_pulls,
        exempt_pull=exempt_pull,
    )
    return {
        project_id: {identity: pulls[identity] for identity in identities}
        for project_id, identities in repositories.items()
    }


def outstanding_project_counts(projects, *, fresh_open_pulls=(), exempt_pull=None):
    return {
        project_id: sum(map(len, repositories.values()))
        for project_id, repositories in outstanding_project_pulls(
            projects, fresh_open_pulls=fresh_open_pulls, exempt_pull=exempt_pull
        ).items()
    }


def capacity_wait_reason(project, outstanding=None, *, exempt_pull=None):
    if outstanding is None or exempt_pull is not None:
        outstanding = outstanding_project_counts([project], exempt_pull=exempt_pull)
    limit = project.max_open_prs
    if outstanding.get(project.pk, 0) >= limit:
        return (
            f"Waiting for space within the project's open pull request limit ({limit})."
        )
    return ""


def owned_pull_number(run, intent):
    followup = run.configuration_snapshot.get("followup")
    if followup:
        return followup["pull_number"]
    facts = run.evidence.filter(
        kind="native_delivery",
        payload__publication_id=intent["publication_id"],
        payload__workspace__repository_id=intent["workspace"]["repository_id"],
        payload__pull_request__number__isnull=False,
    ).order_by("-pk")
    fork = intent["workspace"].get("fork")
    fact = next(
        (entry for entry in facts if entry.payload["workspace"].get("fork") == fork),
        None,
    )
    return fact.payload["pull_request"]["number"] if fact else None


def enforce_publication_capacity(run, intent, *, fresh_open_pulls=()):
    followup = run.configuration_snapshot.get("followup")
    if followup and intent["stage"] != "push":
        raise RunConflict("Follow-up work can only update its original pull request.")
    if (
        not followup
        and intent["stage"] == "push"
        and owned_pull_number(run, intent) is not None
    ):
        return
    project = run.item.project
    outstanding = outstanding_project_counts(
        [project],
        fresh_open_pulls=fresh_open_pulls,
        exempt_pull=(
            (followup["workspace"]["repository_id"], followup["pull_number"])
            if followup
            else None
        ),
    )
    reason = capacity_wait_reason(project, outstanding)
    if reason:
        raise RunConflict(reason)


def provider_checked(operation):
    @wraps(operation)
    def call(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except (DeliveryError, MergeRepair, MergeWait) as exc:
            raise RunConflict(str(exc)) from None

    return call


def workspace_entry(run, operation_id):
    entry = run.evidence.filter(
        operation_id=operation_id, kind="native_workspace"
    ).first()
    if entry is None:
        raise RunConflict("Revision must reference an owned inspected workspace.")
    return entry


def latest_workspace(run):
    entry = run.evidence.filter(kind="native_workspace").last()
    if entry is None:
        raise RunConflict("Inspect a native workspace before publication.")
    return entry


@sensitive_variables()
def provider(run):
    from .configuration import configuration_document

    reference = run.configuration_snapshot["effective"]["repository_credential_id"]
    document = configuration_document(run.runner)
    current = next(
        (
            entry
            for entry in document["projects"]
            if entry["project_id"] == run.item.project_id
        ),
        None,
    )
    if current is None or current["effective"]["repository_credential_id"] != reference:
        raise RunConflict(
            "Selected repository credential changed; retain factual reconciliation ownership."
        )
    selected = Credential.objects.filter(
        pk=reference, provider="github", kind="token", revoked_at__isnull=True
    ).first()
    metadata = next(
        (
            entry
            for entry in run.configuration_snapshot["credential_references"]
            if entry["id"] == reference
        ),
        None,
    )
    if (
        selected is None
        or metadata is None
        or metadata["secret_version"] != selected.secret_version
    ):
        raise RunConflict("Selected repository credential is unavailable or changed.")
    return MergeGitHub(selected.get_secret()["secret"], read_only=True)

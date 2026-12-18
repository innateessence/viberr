"""Current read authorization observes human merges after delivery releases its claim."""

from datetime import datetime, timedelta, timezone as datetime_timezone
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid4, uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from credentials.models import Credential
from projects.models import Project
from vibearr_runner.delivery import DeliveryError, DeliveryReadUnavailable
from vibearr_runner.merge_github import (
    MergeGitHub,
    exact_pull,
    merged_observation,
    observed,
)
from vibearr_runner.native_contract import digest, validate_workspace
from work_queue.services import (
    ISSUE_CLOSED_CANCELLATION,
    record_verified_merge,
    repository_authority_state,
)

from .configuration import configuration_document
from .models import Run, RunnerIdentity
from .native_services import validate_claimed_fork
from .publication_services import publication_facts
from .services import RunConflict, append_evidence, lock_controller
from .settings_models import RunnerSettings


PROVIDER_CLOCK_SKEW = timedelta(seconds=5)


def delivered(run):
    return (
        run.state == Run.State.COMPLETED
        and run.result_status == "succeeded"
        and run.native_outcome == "delivered"
        and run.active_slot is None
        and run.configuration_snapshot.get("execution_kind") == "native"
    )


def observable(run):
    return (
        run.state in {Run.State.COMPLETED, Run.State.OBSOLETE}
        and run.active_slot is None
        and run.item_id is not None
        and run.configuration_snapshot.get("execution_kind") == "native"
    )


def reconciled_issue_closure(run, observation):
    item = run.item
    if (
        run.native_outcome != "canceled"
        or not run.cancellation_requested_at
        or run.cancellation_reason != ISSUE_CLOSED_CANCELLATION
        or item.issue_state != "closed"
        or not item.issue_synced_at
        or item.issue_synced_at < run.cancellation_requested_at
    ):
        return False
    fact = (
        publication_facts()
        .filter(
            run=run,
            kind="native_delivery",
            payload__pull_request__number=observation["pull_number"],
            payload__workspace__commit_sha=observation["head_sha"],
            payload__workspace__repository_id=observation["repository_id"],
        )
        .last()
    )
    if fact is None or fact.payload["workspace"].get("fork") != observation.get("fork"):
        return False
    merge_time = datetime.fromisoformat(observation["merged_at"])
    if merge_time > run.cancellation_requested_at + PROVIDER_CLOCK_SKEW:
        return False
    return run.evidence.filter(
        operation_id__in=fact.payload["intent_ids"],
        kind="native_intent",
        payload__kind="delivery",
        payload__data__stage="create_pr",
        payload__data__publication_id=fact.payload["publication_id"],
        payload__data__workspace_id=fact.payload["workspace_id"],
        created_at__lte=min(
            run.cancellation_requested_at,
            item.issue_synced_at,
            merge_time + PROVIDER_CLOCK_SKEW,
        ),
    ).exists()


def selected_credential(run, *, lock=False):
    if lock:
        lock_controller()
        RunnerIdentity.objects.select_for_update().get(pk=run.runner_id)
        RunnerSettings.objects.select_for_update().get(pk=1)
        run.runner.refresh_from_db()
    if not observable(run) or not run.runner.enabled:
        raise RunConflict("Publication observation requires terminal native work.")
    workspace, _ = publication(run)
    projects = Project.all_objects.filter(
        github_repository_id=workspace["repository_id"]
    ).order_by("pk")
    if lock:
        projects = projects.select_for_update()
    projects = list(projects)
    original = next(
        (project for project in projects if project.pk == run.item.project_id), None
    )
    if original is None:
        raise RunConflict("Original publication repository binding is unavailable.")
    frozen_owner = run.source_snapshot.get(
        "repository_owner_id"
    ) or run.configuration_snapshot.get("source_policy", {}).get("owner_id")
    owner = frozen_owner or original.github_owner_id
    if not owner or owner != original.github_owner_id:
        raise RunConflict("Publication repository owner changed.")
    configurations = {
        entry["project_id"]: entry
        for entry in configuration_document(run.runner)["projects"]
    }
    credentials = Credential.objects.select_for_update() if lock else Credential.objects
    for project in projects if original.deleted_at else [original]:
        configuration = configurations.get(project.pk)
        if (
            configuration is None
            or project.deleted_at
            or project.github_owner_id != owner
            or (
                frozen_owner is None
                and project.repository_url
                != f"https://github.com/{workspace['repository']}.git"
            )
        ):
            continue
        selected = credentials.filter(
            pk=configuration["effective"]["repository_credential_id"],
            provider="github",
            kind="token",
            revoked_at__isnull=True,
        ).first()
        if selected is not None:
            return selected, {
                **repository_authority_state(project),
                "project_id": project.pk,
                "credential_id": selected.pk,
                "credential_version": selected.secret_version,
            }
    raise RunConflict("Current project read authorization is unavailable.")


@sensitive_variables()
def provider(run):
    selected, authorization = selected_credential(run)
    return (
        MergeGitHub(selected.get_secret()["secret"], read_only=True, timeout=10),
        authorization,
    )


@observed
def ancestor(client, repository, base, head):
    value = client.request(
        "GET",
        f"/repos/{repository}/compare/{quote(base, safe='')}...{quote(head, safe='')}",
    )
    if (
        not isinstance(value, dict)
        or value.get("status") not in {"ahead", "identical"}
        or value.get("merge_base_commit", {}).get("sha") != base
        or value.get("base_commit", {}).get("sha") != base
    ):
        raise DeliveryError("Provider has not verified publication merge ancestry.")
    return {"base_sha": base, "head_sha": head, "status": value["status"]}


def publication(run):
    entry = publication_facts().filter(run=run).last()
    if entry is None:
        raise RunConflict("Delivered publication evidence is unavailable.")
    value = entry.payload
    pull = (
        value["delivery"]["pull_request"]
        if entry.kind == "verified_delivery"
        else value["pull_request"]
    )
    workspace = validate_workspace(value["workspace"])
    validate_claimed_fork(run, workspace.get("fork"))
    return workspace, pull


def verified_repository(client, authorization):
    identity, _ = client.repository(repository_id=authorization["github_repository_id"])
    if (
        identity["repository_id"] != authorization["github_repository_id"]
        or identity["repository_url"] != authorization["repository_url"]
        or identity["owner_id"] != authorization["github_owner_id"]
    ):
        raise DeliveryError(
            "Provider repository differs from the delivered publication."
        )
    return identity


def verify_observed_fork(client, workspace, upstream):
    fork = workspace.get("fork")
    if fork is not None and client.fork(fork, upstream) != fork:
        raise DeliveryError("Provider fork differs from the delivered publication.")


def observe_provider(run, client, authorization):
    workspace, pull = publication(run)
    identity = verified_repository(client, authorization)
    if identity["repository_id"] != workspace[
        "repository_id"
    ] or run.item.github_repository_id not in {None, identity["repository_id"]}:
        raise DeliveryError(
            "Provider repository differs from the delivered publication."
        )
    workspace = {**workspace, "repository": identity["repository"]}
    verify_observed_fork(client, workspace, identity)
    raw = client.pull(workspace["repository"], pull["number"])
    owner = identity["owner_id"]
    pull_binding = {"upstream_owner_id": owner} if "fork" in workspace else {}
    exact_pull(raw, workspace, pull["number"], **pull_binding)
    value = {
        "schema_version": 1,
        "status": "awaiting_review",
        "repository_id": workspace["repository_id"],
        "owner_id": owner,
        "pull_number": pull["number"],
        "head_sha": workspace["commit_sha"],
        "base_sha": workspace["base_revision"],
        "merge_sha": "",
        "merged_at": "",
        "merged_by": None,
    }
    if "fork" in workspace:
        value["fork"] = workspace["fork"]
    merged = merged_observation(raw, workspace, pull["number"], **pull_binding)
    if merged is None:
        if raw.get("state") not in {"open", "closed"} or raw.get("merged") is not False:
            raise DeliveryError("Provider pull request state is unavailable.")
        value["status"] = (
            "closed_unmerged" if raw["state"] == "closed" else "awaiting_review"
        )
        verify_observed_fork(
            client, workspace, verified_repository(client, authorization)
        )
        return value
    if (
        datetime.fromisoformat(merged["merged_at"])
        > timezone.now() + PROVIDER_CLOCK_SKEW
    ):
        raise DeliveryError("Provider merge timestamp is in the future.")
    actor = raw.get("merged_by")
    if (
        not isinstance(actor, dict)
        or type(actor.get("id")) is not int
        or actor["id"] < 1
        or actor.get("type") != "User"
        or not isinstance(actor.get("login"), str)
        or not actor["login"]
        or len(actor["login"]) > 100
    ):
        raise DeliveryError("Human merge requires a verified provider user identity.")
    base_sha = client.base_sha(workspace)
    ancestry = {
        "publication_base": ancestor(
            client,
            workspace["repository"],
            workspace["base_revision"],
            merged["commit_sha"],
        ),
        "current_base": ancestor(
            client, workspace["repository"], merged["commit_sha"], base_sha
        ),
    }
    confirm = client.pull(workspace["repository"], pull["number"])
    if (
        merged_observation(confirm, workspace, pull["number"], **pull_binding) != merged
        or confirm.get("merged_by") != actor
    ):
        raise DeliveryError("Provider merge changed during read-only reconciliation.")
    verify_observed_fork(client, workspace, verified_repository(client, authorization))
    value.update(
        status="merged",
        merge_sha=merged["commit_sha"],
        merged_at=merged["merged_at"],
        merged_by={"id": actor["id"], "login": actor["login"], "type": "User"},
        ancestry_proof=ancestry,
    )
    return value


@transaction.atomic
def claim_observation(run_id, now):
    run = (
        Run.objects.select_for_update(of=("self",))
        .select_related("runner", "item")
        .get(pk=run_id)
    )
    if not observable(run) or not publication_facts().filter(run=run).exists():
        return None
    cursor = run.native_status.get("publication_observation", {})
    if cursor.get("status") == "merged":
        return None
    for field in ("next_attempt_at", "lease_until"):
        if cursor.get(field) and cursor[field] > now.isoformat():
            return None
    token = str(uuid4())
    cursor.update(
        lease_token=token, lease_until=(now + timedelta(minutes=2)).isoformat()
    )
    run.native_status = {**run.native_status, "publication_observation": cursor}
    run.save(update_fields=["native_status", "updated_at"])
    return run, token


@transaction.atomic
def finish_observation(
    run_id, token, observation=None, authorization=None, *, retry_at=None
):
    current_authorization = None
    if observation is not None:
        current = Run.objects.select_related("runner", "item").get(pk=run_id)
        _, current_authorization = selected_credential(current, lock=True)
    run = (
        Run.objects.select_for_update(of=("self",))
        .select_related("runner", "item")
        .get(pk=run_id)
    )
    cursor = run.native_status.get("publication_observation", {})
    if not observable(run) or cursor.get("lease_token") != token:
        raise RunConflict("Publication observation no longer owns its read lease.")
    now = timezone.now()
    if observation is not None and (
        not cursor.get("lease_until") or cursor["lease_until"] <= now.isoformat()
    ):
        raise RunConflict("Publication observation read lease expired.")
    if observation is not None:
        if current_authorization != authorization:
            raise RunConflict(
                "Current project read authorization changed during observation."
            )
        workspace, pull = publication(run)
        expected = {
            "repository_id": workspace["repository_id"],
            "owner_id": current_authorization["github_owner_id"],
            "pull_number": pull["number"],
            "head_sha": workspace["commit_sha"],
            "base_sha": workspace["base_revision"],
            "fork": workspace.get("fork"),
        }
        if any(observation.get(key) != value for key, value in expected.items()):
            raise RunConflict("Observation differs from the original publication.")
        previous = run.evidence.filter(kind="publication_observation").last()
        prior = (
            None
            if previous is None
            else {
                key: value
                for key, value in previous.payload.items()
                if key != "observed_at"
            }
        )
        if prior != observation:
            operation = uuid5(
                NAMESPACE_URL,
                f"publication-observation:{run.pk}:{previous.pk if previous else 0}:{digest(observation)}",
            )
            append_evidence(
                run,
                operation,
                "publication_observation",
                {**observation, "observed_at": now.isoformat()},
            )
        if (
            observation["status"] == "merged"
            and run.item.source == "github"
            and (delivered(run) or reconciled_issue_closure(run, observation))
        ):
            source = run.source_snapshot
            if (
                source.get("repository_id") != observation["repository_id"]
                or source.get("issue_number") != run.item.issue_number
            ):
                raise RunConflict("Human merge differs from the frozen source issue.")
            record_verified_merge(
                repository_id=observation["repository_id"],
                issue_number=source["issue_number"],
                pull_number=observation["pull_number"],
                merge_sha=observation["merge_sha"],
                merged_at=datetime.fromisoformat(observation["merged_at"]),
                provenance="github:human-merge:v1",
                operation_id=f"human-merge:{run.pk}",
            )
    attempts = cursor.get("attempts", 0) + 1
    delay = min(3600, 60 * 2 ** min(attempts - 1, 6)) if observation is None else 60
    next_attempt = max(now + timedelta(seconds=delay), retry_at or now)
    cursor = {
        "status": observation["status"] if observation else "blocked",
        "observed_at": now.isoformat(),
        "next_attempt_at": next_attempt.isoformat(),
        "attempts": 0 if observation else attempts,
        "error": (
            ""
            if observation
            else "Current provider read authorization or publication verification is unavailable."
        ),
    }
    run.native_status = {**run.native_status, "publication_observation": cursor}
    run.save(update_fields=["native_status", "updated_at"])
    return cursor


def observe_run(run_id):
    claimed = claim_observation(run_id, timezone.now())
    if claimed is None:
        return None
    run, token = claimed
    try:
        client, authorization = provider(run)
        observed = observe_provider(run, client, authorization)
        return finish_observation(run.pk, token, observed, authorization)
    except (
        DeliveryError,
        RunConflict,
        ValidationError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        retry = None
        if isinstance(exc, DeliveryReadUnavailable) and exc.retry_at:
            retry = datetime.fromtimestamp(exc.retry_at, tz=datetime_timezone.utc)
        try:
            return finish_observation(run.pk, token, retry_at=retry)
        except RunConflict:
            return None


def observe_delivered_publications(*, limit=10):
    now = timezone.now().isoformat()
    due = Q(native_status__publication_observation__next_attempt_at__isnull=True) | Q(
        native_status__publication_observation__next_attempt_at__lte=now
    )
    unlocked = Q(native_status__publication_observation__lease_until__isnull=True) | Q(
        native_status__publication_observation__lease_until__lte=now
    )
    runs = (
        Run.objects.filter(
            state__in=[Run.State.COMPLETED, Run.State.OBSOLETE],
            active_slot__isnull=True,
            item__isnull=False,
            configuration_snapshot__execution_kind="native",
        )
        .filter(
            due, unlocked, Exists(publication_facts().filter(run_id=OuterRef("pk")))
        )
        .filter(
            Q(native_status__publication_observation__status__isnull=True)
            | ~Q(native_status__publication_observation__status="merged")
        )
        .order_by(
            F("native_status__publication_observation__next_attempt_at").asc(
                nulls_first=True
            ),
            "finished_at",
            "pk",
        )
    )
    return [
        observe_run(identity)
        for identity in runs.values_list("pk", flat=True)[: min(max(limit, 0), 100)]
    ]

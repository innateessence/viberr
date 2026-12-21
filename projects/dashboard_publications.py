"""Dashboard contributions derive from publication facts, not run completion."""

from collections import Counter
from dataclasses import dataclass
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.db.models import Exists, F, OuterRef, Subquery

from runner_control.models import Run, RunEvidence
from runner_control.services import (
    ISSUE_FILING_DISPATCH,
    ISSUE_FILING_RESULT,
    REVIEW_FEEDBACK_DISPATCH,
    REVIEW_FEEDBACK_RESULT,
)
from work_queue.models import QueueItem

from .validators import normalize_repository_url


@dataclass(frozen=True)
class Contribution:
    repository_id: int
    kind: str
    object_id: int
    number: int
    url: str
    evidence: RunEvidence


def _positive(value):
    return type(value) is int and value > 0


def _github_url(repository_url, path):
    try:
        repository = normalize_repository_url(repository_url).removesuffix(".git")
    except ValidationError:
        return ""
    return f"{repository}/{path}"


def _pulls(kind, prefix):
    # GitHub's PR number is stable within the immutable upstream repository ID.
    return (
        RunEvidence.objects.filter(
            kind=kind,
            run__configuration_snapshot__execution_kind="native",
            **{f"{prefix}__number__isnull": False},
        )
        .exclude(run__configuration_snapshot__followup__run_id__isnull=False)
        .exclude(
            run__item__source__in=(QueueItem.Source.PULL, QueueItem.Source.ANALYSIS)
        )
        .annotate(
            repository_id=F(f"{prefix}__repository_id"),
            object_id=F(f"{prefix}__number"),
        )
    )


PULL_IDENTITY = {
    "repository_id": OuterRef("repository_id"),
    "object_id": OuterRef("object_id"),
}


def _pull_entries(pulls, verified, start, now):
    return pulls.filter(
        created_at__range=(start, now),
    ).filter(
        ~Exists(pulls.filter(**PULL_IDENTITY, created_at__lt=start)),
        # An older final receipt can rule out a new opening, even if its own
        # confirmation fact is missing and we cannot date the original.
        ~Exists(
            verified.filter(**PULL_IDENTITY, created_at__lt=OuterRef("created_at"))
        ),
    )


def _posting_entries(kind, source, outcome, details_key, id_key, start, now):
    dispatch_kind = {
        REVIEW_FEEDBACK_RESULT: REVIEW_FEEDBACK_DISPATCH,
        ISSUE_FILING_RESULT: ISSUE_FILING_DISPATCH,
    }[kind]
    dispatches = RunEvidence.objects.filter(
        run_id=OuterRef("run_id"),
        kind=dispatch_kind,
        created_at__lte=OuterRef("created_at"),
    ).order_by("pk")
    entries = RunEvidence.objects.filter(
        kind=kind,
        payload__outcome="posted",
        run__state=Run.State.COMPLETED,
        run__result_status=QueueItem.Status.SUCCEEDED,
        run__native_outcome=outcome,
        run__item__source=source,
        run__configuration_snapshot__execution_kind="native",
        **{f"payload__{id_key}__isnull": False},
    ).annotate(
        repository_id=F(f"run__configuration_snapshot__{details_key}__repository_id"),
        object_id=F(f"payload__{id_key}"),
        dispatch=Subquery(dispatches.values("payload")[:1]),
        dispatch_id=Subquery(dispatches.values("operation_id")[:1]),
    )
    prior = entries.filter(
        repository_id=OuterRef("repository_id"),
        object_id=OuterRef("object_id"),
        created_at__lt=start,
    )
    return entries.filter(
        created_at__range=(start, now), dispatch_id__isnull=False
    ).filter(~Exists(prior.filter(dispatch_id__isnull=False)))


def _pull(entry):
    if not isinstance(entry.payload, dict):
        return None
    pull = entry.payload["pull_request"]
    workspace = entry.payload.get("workspace")
    if (
        not isinstance(pull, dict)
        or not isinstance(workspace, dict)
        or not isinstance(workspace.get("repository"), str)
        or not _positive(entry.repository_id)
        or not _positive(entry.object_id)
        or workspace.get("repository_id") != entry.repository_id
    ):
        return None
    url = _github_url(
        f"https://github.com/{workspace['repository']}", f"pull/{entry.object_id}"
    )
    if not url or pull.get("url") != url:
        return None
    return Contribution(
        entry.repository_id, "pr", entry.object_id, entry.object_id, url, entry
    )


def _posted(entry, kind, source_key, authority_key, dispatch_kind, identity_fields):
    snapshot = entry.run.configuration_snapshot
    identity = snapshot.get(source_key)
    dispatch = entry.dispatch
    if (
        not isinstance(identity, dict)
        or not snapshot.get(authority_key)
        or not isinstance(dispatch, dict)
        or entry.operation_id != uuid5(entry.run_id, entry.kind)
        or entry.dispatch_id != uuid5(entry.run_id, dispatch_kind)
        or not _positive(entry.repository_id)
        or not _positive(entry.object_id)
        or not all(
            field in identity and identity[field] == dispatch.get(field)
            for field in identity_fields
        )
    ):
        return None
    number = identity.get("number") if kind == "review" else entry.object_id
    if not _positive(number):
        return None
    path = (
        f"pull/{number}#pullrequestreview-{entry.object_id}"
        if kind == "review"
        else f"issues/{number}"
    )
    url = _github_url(snapshot.get("repository_url"), path)
    return Contribution(entry.repository_id, kind, entry.object_id, number, url, entry)


def _history_unavailable(pulls, verified, start, now):
    # A final verification alone can't date the opening. Ordinary log retention
    # preserves both types of evidence.
    return (
        verified.filter(created_at__range=(start, now))
        .filter(~Exists(pulls.filter(**PULL_IDENTITY, run_id=OuterRef("run_id"))))
        .exists()
    )


def contributions(start, now):
    pulls = _pulls("native_delivery", "payload__pull_request")
    verified = _pulls("verified_delivery", "payload__delivery__pull_request").filter(
        payload__delivery__mode="pull_request"
    )
    review_entries = _posting_entries(
        REVIEW_FEEDBACK_RESULT,
        QueueItem.Source.PULL,
        "reviewed",
        "review",
        "review_id",
        start,
        now,
    )
    issue_entries = _posting_entries(
        ISSUE_FILING_RESULT,
        QueueItem.Source.ANALYSIS,
        "analyzed",
        "analysis",
        "issue_number",
        start,
        now,
    )
    groups = (
        (_pull_entries(pulls, verified, start, now), _pull),
        (
            review_entries,
            lambda row: _posted(
                row,
                "review",
                "review",
                "feedback",
                REVIEW_FEEDBACK_DISPATCH,
                ("repository_id", "number", "head_sha"),
            ),
        ),
        (
            issue_entries,
            lambda row: _posted(
                row,
                "issue",
                "analysis",
                "filing",
                ISSUE_FILING_DISPATCH,
                ("repository_id", "owner_id", "branch", "sha"),
            ),
        ),
    )
    counts: Counter[str] = Counter()
    recent: list[Contribution] = []
    for entries, parse in groups:
        seen = set()
        kept = []
        for entry in (
            entries.select_related("run__item__project")
            .order_by("created_at", "pk")
            .iterator()
        ):
            contribution = parse(entry)
            if contribution is None:
                continue
            key = (contribution.repository_id, contribution.object_id)
            if key in seen:
                continue
            seen.add(key)
            counts[contribution.kind] += 1
            kept.append(contribution)
            kept = kept[-4:]
        recent.extend(kept)
    recent.sort(
        key=lambda record: (record.evidence.created_at, record.evidence.pk),
        reverse=True,
    )
    return counts, recent[:4], _history_unavailable(pulls, verified, start, now)

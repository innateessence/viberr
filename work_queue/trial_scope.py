"""Operator restriction for the two-issue trial."""

import re

from django.conf import settings

from .models import QueueItem


TRIAL_SCOPE_CONFLICT = (
    "This work no longer matches the operator's two-issue trial scope."
)
SCOPE_FORMAT = re.compile(r"([1-9][0-9]{0,18}):([1-9][0-9]{0,18}),([1-9][0-9]{0,18})")


def current_trial_scope() -> tuple[int, ...] | None:
    """Return None for ordinary operation and an empty tuple for invalid scope."""
    value = settings.VIBERR_TRIAL_SCOPE
    if value == "":
        return None
    if not isinstance(value, str):
        return ()
    match = SCOPE_FORMAT.fullmatch(value)
    if match is None:
        return ()
    repository_id, first, second = map(int, match.groups())
    if first == second or max(repository_id, first, second) >= 2**63:
        return ()
    return repository_id, min(first, second), max(first, second)


def restrict_trial_items(items, scope):
    if scope is None:
        return items
    if not scope:
        return items.none()
    repository_id, *issue_ids = scope
    return items.filter(
        source=QueueItem.Source.GITHUB,
        github_repository_id=repository_id,
        github_issue_id__in=issue_ids,
        project__github_repository_id=repository_id,
        project__github_owner_id__gt=0,
        followup={},
    )


def trial_item_allowed(item, scope):
    if scope is None:
        return True
    current = QueueItem.objects.filter(pk=item.pk, github_issue_id=item.github_issue_id)
    return restrict_trial_items(current, scope).exists()


def trial_claim_binding(item, scope):
    repository_id, *issue_ids = scope
    return {
        "repository_id": repository_id,
        "issue_ids": issue_ids,
        "selected_issue_id": item.github_issue_id,
    }


def trial_claim_allowed(item, binding):
    scope = current_trial_scope()
    if scope is None:
        return binding is None
    return bool(
        scope
        and item is not None
        and binding == trial_claim_binding(item, scope)
        and trial_item_allowed(item, scope)
    )

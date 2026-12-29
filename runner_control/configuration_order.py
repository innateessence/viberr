from django.core.exceptions import ValidationError
from django.db import transaction

from .models import RunnerIdentity
from .settings_models import RunnerSettings


def assign_runner_profile(saved):
    identities = list(
        RunnerIdentity.objects.filter(enabled=True).values_list("pk", flat=True)[:2]
    )
    enrolled = identities[0] if len(identities) == 1 else None
    if not saved.identity_id:
        saved.identity_id = enrolled
    if saved.enabled and (enrolled is None or saved.identity_id != enrolled):
        raise ValidationError(
            "Review the Docker runner enrollment before enabling this profile."
        )


@transaction.atomic
def update_runner_order(expected_ids, requested_ids):
    from .deletion import lock_configuration

    lock_configuration()
    profiles = list(RunnerSettings.objects.order_by("priority", "pk"))
    current = [profile.pk for profile in profiles]
    if expected_ids != current:
        raise ValidationError(
            "The profile order changed. Reload and try again.", code="stale"
        )
    if len(requested_ids) != len(current) or set(requested_ids) != set(current):
        raise ValidationError("Include every current profile exactly once.")
    if requested_ids == current:
        return
    priorities = {
        profile_id: priority for priority, profile_id in enumerate(requested_ids)
    }
    for profile in profiles:
        profile.priority = priorities[profile.pk]
    RunnerSettings.objects.bulk_update(profiles, ["priority"])
    RunnerIdentity.objects.update(ordinary_turn={}, drain_turn={})


def turn_order(profiles, cursor):
    order = list(profiles)
    if not cursor or not any(turn is not None for turn in profiles.values()):
        return order
    current = cursor.get("profile_id")
    if current not in profiles:
        return order
    index = order.index(current)
    limit = profiles[current]
    if limit is not None and cursor.get("claimed", 0) >= limit:
        index += 1
    return order[index:] + order[:index]


def claim_selection(runner, profiles, selected, candidate, *, drain, counts_turn=True):
    profile_id = selected["runner_configuration_id"]
    order = candidate["drain_profile_ids" if drain else "profile_ids"]
    priority = [profile["runner_configuration_id"] for profile in profiles]
    first_by_priority = next(profile for profile in priority if profile in order)
    cursor = runner.drain_turn if drain else runner.ordinary_turn
    limit = selected["global"]["tasks_per_turn"] if counts_turn else None
    consecutive = (
        cursor.get("claimed", 0) + 1 if cursor.get("profile_id") == profile_id else 1
    )
    return {
        "profile_name": selected["profile_name"],
        "priority_position": priority.index(profile_id) + 1,
        "candidate_position": order.index(profile_id) + 1,
        "turn_changed_order": order[0] != first_by_priority,
        "turn_claim": (
            consecutive if limit is not None and consecutive <= limit else None
        ),
        "continued_turn": limit is not None and consecutive > limit,
        "tasks_per_turn": limit,
    }


def advance_turn(runner, profile_id, *, drain):
    field = "drain_turn" if drain else "ordinary_turn"
    cursor = getattr(runner, field)
    count = cursor.get("claimed", 0) if cursor.get("profile_id") == profile_id else 0
    setattr(runner, field, {"profile_id": profile_id, "claimed": count + 1})
    runner.save(update_fields=[field])

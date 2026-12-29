from collections import defaultdict

import django.core.validators
from django.db import migrations, models


UNBUDGETED = (0, 0, 0, 0)


def policy_limits(budget):
    hours = budget.drain_at_hours
    target = budget.drain_remaining_percent if hours else 0
    weekly = budget.weekly_remaining_percent
    five_hour = budget.five_hour_remaining_percent
    if not (
        0 <= target <= weekly <= 100 and 0 <= five_hour <= 100 and 0 <= hours <= 167
    ):
        return None
    return weekly, five_hour, hours * 60, target


def create_entries(entries, policy, limits, names):
    weekly, five_hour, minutes, target = limits
    parts = [
        ("Weekly reserve", "weekly", "reserve", weekly, 0),
        ("5-hour reserve", "five_hour", "reserve", five_hour, 0),
    ]
    if minutes:
        parts.append(("Weekly drain", "weekly", "drain", target, minutes))
    saved = []
    for label, window, kind, percent, offset in parts:
        suffix = f" — {label}"
        name = f"{policy.name[:100 - len(suffix)]}{suffix}"
        number = 2
        while name in names:
            suffix = f" — {label} ({number})"
            name = f"{policy.name[:100 - len(suffix)]}{suffix}"
            number += 1
        names.add(name)
        saved.append(
            entries.create(
                name=name,
                window=window,
                kind=kind,
                remaining_percent=percent,
                before_reset_minutes=offset,
            ).pk
        )
    return saved


def effective_value(overrides, field, default):
    entry = overrides.get(field)
    if isinstance(entry, dict):
        if entry.get("mode") == "clear":
            return None
        if entry.get("mode") == "replace":
            return entry.get("value")
    return default


def approval_matches(profile, approval, backend, reference):
    if (
        profile.identity_id is None
        or approval.get("identity_id") != profile.identity_id
    ):
        return False
    if "routes" not in approval:
        return (
            approval.get("backend") == backend
            and approval.get("credential_id") == reference
        )
    routes = approval["routes"]
    if not isinstance(routes, dict):
        return False
    stages = ("implementation",) + tuple(
        stage
        for stage in ("review", "analysis")
        if getattr(profile, f"{stage}_mode") == "inherit"
    )
    return any(
        isinstance(pin := routes.get(stage), dict)
        and pin.get("backend") == backend
        and pin.get("credential_id") == reference
        for stage in stages
    )


def selected_subscriptions(profile, overrides, subscriptions):
    references = {
        getattr(profile, f"{stage}_credential_id")
        for stage in ("review", "analysis")
        if getattr(profile, f"{stage}_mode") == "explicit"
    } & subscriptions.keys()
    if profile.implementation_enabled:
        # Defaults may be selected later without retaining the old per-connection policy.
        routes = [({}, None), *overrides.get(str(profile.pk), [])]
        for override, approval in routes:
            reference = effective_value(
                override,
                "implementation_credential_id",
                profile.implementation_credential_id,
            )
            if type(reference) is not int or reference not in subscriptions:
                continue
            backend = effective_value(
                override, "implementation_backend", profile.implementation_backend
            )
            if subscriptions[reference].provider == backend and (
                approval is None
                or approval_matches(profile, approval, backend, reference)
            ):
                references.add(reference)
    return references


def routing_inputs(apps, db):
    profiles = apps.get_model("runner_control", "RunnerSettings").objects.using(db)
    credentials = apps.get_model("credentials", "Credential").all_objects.using(db)
    settings = apps.get_model("runner_control", "ProjectRunnerSettings").objects.using(
        db
    )
    subscriptions = credentials.filter(
        deleted_at__isnull=True,
        revoked_at__isnull=True,
        kind="login",
        provider__in=("codex", "claude"),
    )
    overrides = defaultdict(list)
    projects = settings.filter(project__deleted_at__isnull=True).values_list(
        "overrides", "project__runner_approvals"
    )
    for override, approvals in projects.iterator():
        if isinstance(override, dict) and isinstance(approvals, dict):
            for profile, approval in approvals.items():
                if isinstance(approval, dict):
                    overrides[profile].append((override, approval))
    return profiles, subscriptions, overrides


def migrate_budgets(apps, schema_editor):
    db = schema_editor.connection.alias
    entries = apps.get_model("runner_control", "TokenBudgetEntry").objects.using(db)
    budgets = apps.get_model("runner_control", "TokenBudget").objects.using(db)
    profiles, credentials, overrides = routing_inputs(apps, db)
    subscriptions = {
        credential.pk: credential
        for credential in credentials.only(
            "provider", "token_budget", "budget_conflict"
        )
    }
    names = set()
    converted = {None: UNBUDGETED}
    assignments = {}
    for budget in budgets.order_by("pk").iterator():
        limits = policy_limits(budget)
        converted[budget.pk] = limits
        if limits is not None:
            assignments[budget.pk] = create_entries(entries, budget, limits, names)

    for profile in profiles.iterator():
        references = selected_subscriptions(profile, overrides, subscriptions)
        selected = [subscriptions[reference] for reference in sorted(references)]
        policies = {credential.token_budget_id for credential in selected}
        limits = {converted.get(policy) for policy in policies}
        if (
            None in limits
            or len(limits) > 1
            or any(credential.budget_conflict for credential in selected)
        ):
            details = [
                {
                    "connection_id": credential.pk,
                    "limits": converted.get(credential.token_budget_id),
                    "prior_conflict": credential.budget_conflict,
                }
                for credential in selected
            ]
            profiles.filter(pk=profile.pk).update(
                budget_conflict=True, budget_conflict_details=details
            )
            continue
        # Equivalent named policies keep the entries from the lowest referenced policy ID.
        assigned = min(
            (policy for policy in policies if policy is not None), default=None
        )
        if assigned is not None:
            profile.token_budgets.add(*assignments[assigned])


def hold_downgraded_budgets(apps, schema_editor):
    db = schema_editor.connection.alias
    profiles, credentials, overrides = routing_inputs(apps, db)
    subscriptions = {
        credential.pk: credential for credential in credentials.only("provider")
    }
    affected = profiles.filter(
        models.Q(budget_conflict=True) | models.Q(token_budgets__isnull=False)
    ).distinct()
    references = set()
    for profile in affected.iterator():
        references.update(selected_subscriptions(profile, overrides, subscriptions))
    # Staged runner policies cannot be represented as connection policies by a schema downgrade.
    credentials.filter(pk__in=references).update(budget_conflict=True)


class Migration(migrations.Migration):
    dependencies = [
        ("projects", "0010_project_access"),
        ("runner_control", "0011_run_build_output"),
    ]

    operations = [
        migrations.CreateModel(
            name="TokenBudgetEntry",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("name", models.CharField(max_length=100, unique=True)),
                (
                    "window",
                    models.CharField(
                        choices=[("weekly", "Weekly"), ("five_hour", "5-hour")],
                        max_length=9,
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[("reserve", "Reserve"), ("drain", "Drain")],
                        max_length=7,
                    ),
                ),
                (
                    "remaining_percent",
                    models.PositiveSmallIntegerField(
                        validators=[django.core.validators.MaxValueValidator(100)]
                    ),
                ),
                (
                    "before_reset_minutes",
                    models.PositiveSmallIntegerField(
                        default=0,
                        validators=[django.core.validators.MaxValueValidator(10079)],
                    ),
                ),
            ],
            options={"ordering": ["name", "pk"]},
        ),
        migrations.AddField(
            model_name="runnersettings",
            name="budget_conflict",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AddField(
            model_name="runnersettings",
            name="budget_conflict_details",
            field=models.JSONField(blank=True, default=list, editable=False),
        ),
        migrations.AddField(
            model_name="runnersettings",
            name="token_budgets",
            field=models.ManyToManyField(
                blank=True, related_name="runners", to="runner_control.tokenbudgetentry"
            ),
        ),
        migrations.RunPython(migrate_budgets, hold_downgraded_budgets),
    ]

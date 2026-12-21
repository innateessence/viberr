from collections import defaultdict
import re

from django.db import migrations


def effective_value(overrides, field, default):
    entry = overrides.get(field, {})
    if entry.get("mode") == "replace":
        return entry.get("value")
    if entry.get("mode") == "clear":
        return None
    return default


def move_budgets(apps, schema_editor):
    db = schema_editor.connection.alias
    credentials = apps.get_model("credentials", "Credential").all_objects.using(db)
    logins = apps.get_model("credentials", "SubscriptionLogin").objects.using(db)
    budgets = apps.get_model("runner_control", "TokenBudget").objects.using(db)
    profiles = apps.get_model("runner_control", "RunnerSettings").objects.using(db)
    settings = apps.get_model("runner_control", "ProjectRunnerSettings").objects.using(
        db
    )
    subscriptions = dict(
        credentials.filter(
            deleted_at__isnull=True, kind="login", provider__in=("codex", "claude")
        ).values_list("pk", "provider")
    )
    live_subscriptions = set(
        credentials.filter(pk__in=subscriptions, revoked_at__isnull=True).values_list(
            "pk", flat=True
        )
    )
    memberships = defaultdict(list)
    for reference, provider, account in logins.filter(
        credential_id__in=live_subscriptions
    ).values_list("credential_id", "provider", "account"):
        if provider == subscriptions[reference] and re.fullmatch(
            r"[a-f0-9]{64}", account
        ):
            memberships[provider, account].append(reference)
    for references in memberships.values():
        if len(references) == 1:
            logins.filter(pk=references[0]).update(account_owner=True)
        else:
            logins.filter(pk__in=references).update(available=False)

    overrides = [{}] + list(
        settings.filter(project__deleted_at__isnull=True).values_list(
            "overrides", flat=True
        )
    )
    choices = defaultdict(set)
    for profile in profiles.iterator():
        selected = ("budget", profile.token_budget_id)
        if profile.reserve_enabled and not profile.token_budget_id:
            selected = ("legacy", profile.minimum_remaining_usage_percent)
        for override in overrides:
            backend = effective_value(
                override, "implementation_backend", profile.implementation_backend
            )
            reference = effective_value(
                override,
                "implementation_credential_id",
                profile.implementation_credential_id,
            )
            if reference in subscriptions and subscriptions[reference] == backend:
                choices[reference].add(selected)

    for references in memberships.values():
        if len(references) > 1:
            account_choices = set().union(
                *(choices[reference] for reference in references)
            )
            for reference in references:
                choices[reference] = account_choices

    legacy_budgets = {}
    for reference, selected in choices.items():
        if len(selected) > 1:
            credentials.filter(pk=reference).update(budget_conflict=True)
        elif selected:
            kind, value = next(iter(selected))
            if kind == "legacy":
                if value not in legacy_budgets:
                    prefix = f"Migrated usage reserve ({value}%)"
                    name = prefix
                    suffix = 2
                    while budgets.filter(name=name).exists():
                        name = f"{prefix} {suffix}"
                        suffix += 1
                    legacy_budgets[value] = budgets.create(
                        name=name,
                        weekly_remaining_percent=value,
                        five_hour_remaining_percent=value,
                        drain_at_hours=0,
                    ).pk
                value = legacy_budgets[value]
            credentials.filter(pk=reference).update(token_budget_id=value)


class Migration(migrations.Migration):
    dependencies = [
        ("credentials", "0005_subscription_budgets"),
        ("runner_control", "0005_runnersettings_task_models"),
    ]

    operations = [
        migrations.RunPython(move_budgets, migrations.RunPython.noop),
        migrations.RemoveField(model_name="runnersettings", name="reserve_enabled"),
        migrations.RemoveField(model_name="runnersettings", name="token_budget"),
        migrations.RemoveField(
            model_name="runnersettings", name="minimum_remaining_usage_percent"
        ),
    ]

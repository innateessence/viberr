from hashlib import sha256

from credentials.models import Credential, SubscriptionLogin
from projects.access import approved_recipients, runner_choices
from projects.models import ProjectMode

from .auth import token_digest
from .settings_models import RunnerSettings, TokenBudgetEntry, set_runner_token_budgets

CONTROLLER_SECRET = "a9d0366e84fb43c7b4f68ef31905a1b0d3b105e467b24979be0c10d5449e8aa3"


def provision_controller(test):
    test.runner.controller_digest = token_digest(CONTROLLER_SECRET)
    test.runner.save(update_fields=["controller_digest"])
    test.runner.controller_proven = True
    test.client.defaults["HTTP_X_VIBERR_CONTROLLER_SECRET"] = CONTROLLER_SECRET


def claim_hints(runner, *, manual_only=False, item_id=None):
    from .shared_selection import candidates

    selection = candidates(runner, manual_only=manual_only)
    for item in selection["items"]:
        if item["profile_ids"] and (item_id is None or item["item_id"] == item_id):
            return {
                "item_id": item["item_id"],
                "profile_id": item["profile_ids"][0],
                "configuration_revision": selection["configuration_revision"],
                "selection_revision": selection["selection_revision"],
                "manual_only": manual_only,
            }
    if item_id is not None:
        raise AssertionError(f"Queue item {item_id} was not offered to {runner}.")
    return {"settle_empty": True}


def verify_fixture_subscription(credential):
    return SubscriptionLogin.objects.create(
        credential_id=credential.pk,
        provider=credential.provider,
        account=sha256(f"fixture:{credential.pk}".encode()).hexdigest(),
        account_owner=True,
        available=True,
    )


def approve_test_project(
    project,
    profile,
    *,
    publish_prs=False,
    publish_reviews=False,
    file_issues=False,
    require_independent_review=False,
):
    project.mode = (
        ProjectMode.CONTRIBUTE
        if publish_prs or publish_reviews or file_issues
        else ProjectMode.PRIVATE
    )
    if publish_prs:
        project.fix_issues = True
    project.require_independent_review = require_independent_review
    project.publish_prs = publish_prs
    project.publish_reviews = publish_reviews
    project.file_issues = file_issues
    project.runner_approvals.update(
        approved_recipients(runner_choices(project), [profile.pk])
    )
    project.save()
    return project


def provision_test_profile(runner, *, writer=True, verified=True, account=None):
    def credential(label, provider, kind, value):
        entry = Credential(name=f"{runner.name} {label}", provider=provider, kind=kind)
        entry.set_secret(value)
        entry.save()
        return entry

    if account is None:
        account = credential("account", "codex", "login", "managed-subscription-login")
        if verified:
            verify_fixture_subscription(account)
    if writer is True:
        writer = credential(
            "write", "github", "token", f"runner-{runner.pk}-fixture-github-write"
        )
    return RunnerSettings.objects.create(
        name=f"{runner.name} profile",
        identity=runner,
        enabled=True,
        implementation_backend=account.provider,
        implementation_model=(
            "claude-sonnet-4-6" if account.provider == "claude" else "fixture-model"
        ),
        implementation_credential=account,
        issue_credential=credential(
            "read", "github", "token", f"runner-{runner.pk}-fixture-github-read"
        ),
        repository_credential=writer or None,
    )


def set_test_token_budgets(profile, *, weekly=40, five_hour=None, drains=()):
    entries = [
        TokenBudgetEntry.objects.create(
            name=f"Runner {profile.pk} {window} reserve {percent}%",
            window=window,
            kind=TokenBudgetEntry.Kind.RESERVE,
            remaining_percent=percent,
        )
        for window, percent in (("weekly", weekly), ("five_hour", five_hour))
        if percent is not None
    ]
    entries.extend(
        TokenBudgetEntry.objects.create(
            name=f"Runner {profile.pk} {window} drain {minutes}m",
            window=window,
            kind=TokenBudgetEntry.Kind.DRAIN,
            remaining_percent=percent,
            before_reset_minutes=minutes,
        )
        for window, minutes, percent in drains
    )
    set_runner_token_budgets(profile, entries)
    return entries

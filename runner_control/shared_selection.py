from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from credentials.models import RunnerPreflightGrant, SubscriptionLogin
from viberr_runner.automatic import automatic_project
from viberr_runner.token_budgets import valid_policy
from work_queue.models import QueueItem
from work_queue.services import automatic_environment_candidates, claimable_items
from work_queue.trial_scope import current_trial_scope

from .configuration import shared_configuration
from .configuration_order import turn_order
from .followup_services import followup_wait_reason
from .models import Run
from .retained_fixes import available_fix
from .retained_selection import (
    close_pending_requests,
    eligible_request,
    requested_fixes,
)
from .documentation_approvals import approved_documentation
from .plan_presentation import WorkspaceRedaction
from .services import RunConflict, json_digest, lock_controller
from .task_routes import route, workflow_stages

PAGE_SIZE = 32
WORKFLOWS = {QueueItem.Source.PULL: "review", QueueItem.Source.ANALYSIS: "analysis"}


def item_workflow(item):
    if getattr(item, "needs_triage", False):
        return "triage"
    return WORKFLOWS.get(item.source, "native")


class DocumentationCatalogChecks:
    def __init__(self):
        self.reasons: dict[int, str] = {}
        self.redaction = WorkspaceRedaction()

    def wait_reason(self, item, workflow):
        if (
            workflow != "native"
            or item.source != QueueItem.Source.GITHUB
            or item.followup
            or not (
                item.project.documentation_urls or item.project.documentation_scopes
            )
        ):
            return ""
        if item.project_id not in self.reasons:
            self.reasons[item.project_id] = self._check(item.project)
        return self.reasons[item.project_id]

    @sensitive_variables()
    def _check(self, project):
        try:
            approved_documentation(project, self.redaction)
        except RunConflict as exc:
            return str(exc)
        return ""


def eligible_account(account):
    return (
        account is not None
        and not account["budget_conflict"]
        and (
            account["backend"] not in {"codex", "claude"}
            or account["subscription_verified"]
        )
    )


def eligible_pairs(documents):
    choices = {workflow: {} for workflow in ("native", "review", "analysis", "triage")}
    for document in documents:
        controls = document["global"]
        if not controls["enabled"] or controls["paused"]:
            continue
        profile_id = document["runner_configuration_id"]
        preflight = set(document["preflight_credential_ids"])
        accounts = {
            (account["backend"], account["credential_id"]): account
            for account in document["accounts"]
        }
        for project in document["projects"]:
            for workflow, projects in choices.items():
                errors = "errors" if workflow == "native" else f"{workflow}_errors"
                if not project.get(f"{workflow}_dispatch_available") or project[errors]:
                    continue
                effective = project["effective"]
                required = []
                for stage in workflow_stages(effective, workflow):
                    backend, _, reference = route(effective, stage)
                    required.append(accounts.get((backend, reference)))
                if not all(eligible_account(account) for account in required):
                    continue
                if len(required) > 1 and any(
                    account["credential_id"] not in preflight for account in required
                ):
                    continue
                projects.setdefault(project["project_id"], {})[profile_id] = (
                    project,
                    required,
                )
    return choices


def can_drain(account):
    budget = account["token_budget"]
    if valid_policy(budget):
        return account["subscription_verified"] and any(
            target < 100 for window in budget.values() for _, target in window["drains"]
        )
    return bool(
        account["subscription_verified"]
        and budget
        and budget.get("drain_at_hours", 0) > 0
        and budget["drain_remaining_percent"] < 100
    )


def item_binding(item, *, retained_request_id=None):
    return json_digest(
        [
            item.pk,
            item.project_id,
            item.source,
            item.status,
            str(item.claim_token) if item.status == QueueItem.Status.FAILED else "",
            item.priority,
            item.issue_revision,
            item.assessment_version,
            item.github_repository_id,
            item.github_issue_id,
            item.repository_url,
            item.base_branch,
            item.requested_branch,
            item.branch_name,
            item.source_metadata,
            item.source_snapshot,
            item.followup,
            item.title,
            item.instructions,
            *([str(retained_request_id)] if retained_request_id else []),
        ]
    )


def selections(runner, configuration, *, manual_only):
    documents = {
        profile["runner_configuration_id"]: profile
        for profile in configuration["profiles"]
    }
    if (
        Run.objects.filter(state=Run.State.ACTIVE).exists()
        or SubscriptionLogin.objects.filter(expires_at__gt=timezone.now()).exists()
    ):
        return [], documents, False
    choices = eligible_pairs(documents.values())
    environment_retries = (
        {}
        if manual_only
        else automatic_environment_candidates(runner, choices["native"])
    )
    limits = {
        profile_id: profile["global"]["tasks_per_turn"]
        for profile_id, profile in documents.items()
    }
    ordinary_order = turn_order(limits, runner.ordinary_turn)
    drain_order = turn_order(limits, runner.drain_turn)
    followup_configurations = {
        project_id: {
            profile_id: {
                **project,
                "credential_references": documents[profile_id]["credentials"],
            }
            for profile_id, (project, _) in by_profile.items()
        }
        for project_id, by_profile in choices["native"].items()
    }
    items = claimable_items(
        native=True,
        project_ids=choices["native"],
        review_project_ids=choices["review"],
        analysis_project_ids=choices["analysis"],
        include_triage=True,
        include_retained=True,
        triage_project_ids=choices["triage"],
        environment_retry_ids=environment_retries,
        followup_configurations={
            project_id: configs.values()
            for project_id, configs in followup_configurations.items()
        },
    )
    result = []
    automatic_intake_blocked = False
    documentation = DocumentationCatalogChecks()
    retained = {
        fix.original.item_id: fix
        for fix in requested_fixes(without_followup=True)
        .filter(original__item__status=QueueItem.Status.QUEUED)
        .select_related("original")
        .defer("bundle")
    }
    for item in items.iterator():
        workflow = item_workflow(item)
        if documentation.wait_reason(item, workflow):
            continue
        eligible = choices[workflow][item.project_id]
        if item.status == QueueItem.Status.FAILED:
            retry_profile = environment_retries[item.pk]
            eligible = {retry_profile: eligible[retry_profile]}
        marker = retained.get(item.pk)
        if marker is not None:
            if manual_only or marker.replay_id is not None:
                continue
            fix = available_fix(marker.original)
            if fix is None:
                continue
            eligible = {
                profile_id: (project, accounts)
                for profile_id, (project, accounts) in eligible.items()
                if eligible_request(item, fix, project, documents[profile_id])
            }
        if item.followup:
            eligible = {
                profile_id: (project, account)
                for profile_id, (project, account) in eligible.items()
                if not followup_wait_reason(
                    item,
                    followup_configurations[item.project_id][profile_id],
                )
            }
        if manual_only and workflow == "native":
            available = {
                profile_id: (project, account)
                for profile_id, (project, account) in eligible.items()
                if not automatic_project(project)
            }
            manual = item.source == QueueItem.Source.MANUAL and item.followup == {}
            if len(available) < len(eligible) and (not manual or not available):
                automatic_intake_blocked = True
            if not manual:
                continue
            eligible = available
        if eligible:
            result.append(
                (
                    item,
                    {
                        "item_id": item.pk,
                        "project_id": item.project_id,
                        "workflow": workflow,
                        "profile_ids": [
                            profile_id
                            for profile_id in ordinary_order
                            if profile_id in eligible
                        ],
                        "drain_profile_ids": [
                            profile_id
                            for profile_id in drain_order
                            if profile_id in eligible
                            and any(
                                can_drain(account)
                                for account in eligible[profile_id][1]
                            )
                        ],
                    },
                    item_binding(
                        item, retained_request_id=marker.request_id if marker else None
                    ),
                )
            )
    return result, documents, automatic_intake_blocked


def selection_token(configuration, choices, manual_only):
    scope = current_trial_scope()
    return json_digest(
        [
            configuration["revision"],
            manual_only,
            [(row, binding) for _, row, binding in choices],
            *([scope] if scope is not None else []),
        ]
    )


def selected_item(
    runner,
    configuration,
    *,
    selection_revision,
    item_id,
    profile_id,
    manual_only=False,
    drain=False,
):
    choices, documents, _ = selections(runner, configuration, manual_only=manual_only)
    if selection_revision != selection_token(configuration, choices, manual_only):
        raise RunConflict("Candidate selection changed; fetch candidates again.")
    key = "drain_profile_ids" if drain else "profile_ids"
    for item, row, binding in choices:
        if item.pk == item_id and profile_id in row[key]:
            return item, binding, documents[profile_id], row
    raise RunConflict("This profile is not eligible for the selected work.")


@transaction.atomic
def candidates(runner, *, manual_only=False, after=None):
    runner = lock_controller(runner)
    configuration = shared_configuration(runner)
    close_pending_requests()
    choices, _, automatic_intake_blocked = selections(
        runner, configuration, manual_only=manual_only
    )
    revision = selection_token(configuration, choices, manual_only)
    start = 0
    if after is not None:
        for index, (item, _, _) in enumerate(choices, 1):
            if item.pk == after:
                start = index
                break
        else:
            raise RunConflict("Candidate cursor changed; fetch the first page again.")
    page = [row for _, row, _ in choices[start : start + PAGE_SIZE]]
    result = {
        "schema_version": 2,
        "configuration_revision": configuration["revision"],
        "selection_revision": revision,
        "items": page,
        "next_after": page[-1]["item_id"] if start + PAGE_SIZE < len(choices) else None,
    }
    if automatic_intake_blocked:
        result["automatic_intake_blocked"] = True
    if (
        not choices
        and current_trial_scope() != ()
        and not Run.objects.filter(state=Run.State.ACTIVE).exists()
        and not SubscriptionLogin.objects.filter(expires_at__gt=timezone.now()).exists()
    ):
        allowed = {
            account["credential_id"]
            for profile in configuration["profiles"]
            if profile["global"]["enabled"] and not profile["global"]["paused"]
            for account in profile["accounts"]
            if account["subscription_verified"] and not account["budget_conflict"]
        }
        if allowed:
            result["usage_credential_ids"] = list(
                RunnerPreflightGrant.objects.filter(
                    runner=runner, credential_id__in=allowed
                )
                .order_by("credential_id")
                .values_list("credential_id", flat=True)
            )
    return result

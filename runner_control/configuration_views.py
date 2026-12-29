from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from viberr_runner.policy import PolicyError
from credentials.connection_scopes import ollama_model_choices
from projects.models import ProjectMode

from .budget_forms import RunnerBudgetForm
from .configuration import configuration_for_settings, runner_settings
from .configuration_order import assign_runner_profile, update_runner_order
from .deletion import lock_configuration
from .plan_presentation import (
    form_presentation_error,
    present_configuration,
    present_workspace_payload,
)
from .settings_forms import RunnerSettingsForm
from .settings_models import RunnerSettings, set_runner_token_budgets
from .validators import validate_execution_policy


INVALID_EXECUTION_POLICY = (
    "A saved execution policy is invalid. Ask a trusted administrator to correct it."
)


def window_labels(saved):
    if saved.schedule_mode != "windows":
        return []
    weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    labels = []
    for window in saved.windows:
        days = ", ".join(weekdays[day] for day in window["days"])
        labels.append(f'{days} · {window["start"]}–{window["end"]}')
    return labels


def project_workflows(configuration):
    defaults = configuration["global"]
    workflows = (
        (
            "Fix issues",
            "native",
            "implementation",
            "errors",
            not defaults.get("implementation_enabled"),
        ),
        (
            "Review PRs",
            "review",
            "review",
            "review_errors",
            defaults.get("review_mode") == "disabled",
        ),
        (
            "Analyze project",
            "analysis",
            "analysis",
            "analysis_errors",
            defaults.get("analysis_mode") == "disabled",
        ),
    )
    for project in configuration["projects"]:
        rows = []
        for label, workflow, stage, error_key, disabled in workflows:
            errors = project[error_key]
            detail = []
            if disabled:
                status = "Disabled on this runner"
            elif errors:
                status = "Missing configuration"
                detail = list(dict.fromkeys(error["message"] for error in errors))
            elif project[f"{workflow}_dispatch_available"]:
                status = "Configured"
            else:
                status = "Unavailable"
                show_shared_reason = (
                    stage == "implementation"
                    or not project["access_approved"]
                    or project["mode"] == ProjectMode.OBSERVE
                )
                reason = project["access_wait_reason"] if show_shared_reason else ""
                if not reason and not project["route_approved"][stage]:
                    reason = "Confirm source access in Projects."
                if reason:
                    detail = [reason]
            rows.append({"label": label, "status": status, "detail": detail})
        yield {
            "id": project["project_id"],
            "name": project["project_name"],
            "workflows": rows,
        }


@never_cache
@require_GET
def index(request):
    return render_index(request)


def render_index(request, *, order_error="", status=200):
    runner_settings()
    profiles = list(
        RunnerSettings.objects.select_related("schedule").order_by("priority", "pk")
    )
    metadata, metadata_error = present_workspace_payload(
        [
            {
                "name": str(saved),
                "timezone": saved.schedule.timezone,
                "schedule": saved.schedule.name,
            }
            for saved in profiles
        ]
    )
    runners = []
    focus_id, _, focus_action = request.GET.get("focus", "").partition(":")
    for position, saved in enumerate(profiles):
        policy_error = ""
        try:
            validate_execution_policy(saved.execution_policy)
        except ValidationError:
            policy_error = INVALID_EXECUTION_POLICY
        safe = metadata[position] if metadata is not None and not policy_error else None
        runners.append(
            {
                "pk": saved.pk,
                "enabled": saved.enabled,
                "paused": saved.paused,
                "tasks_per_turn": saved.tasks_per_turn,
                "budget_conflict": saved.budget_conflict,
                "name": (safe or {}).get("name") or f"Code runner #{saved.pk}",
                "metadata": safe,
                "error": policy_error,
                "schedule_id": saved.schedule_id,
                "focus": (
                    focus_action
                    if not order_error and str(saved.pk) == focus_id
                    else ""
                ),
            }
        )
    response = render(
        request,
        "runner_control/configurations.html",
        {
            "runners": runners,
            "expected_order": ",".join(str(item["pk"]) for item in runners),
            "metadata_error": metadata_error,
            "order_error": order_error,
        },
        status=status,
    )
    response["Cache-Control"] = "no-store"
    return response


def profile_id(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise ValueError("Invalid profile ID")
    identifier = int(value)
    if not 0 < identifier <= 2**63 - 1:
        raise ValueError("Invalid profile ID")
    return identifier


def posted_order(post):
    expected = [profile_id(value) for value in post["expected_order"].split(",")]
    if len(set(expected)) != len(expected):
        raise ValueError("Duplicate profile")
    if "move" in post:
        if "order" in post:
            raise ValueError("Multiple reorder actions")
        selection, _, direction = post["move"].partition(":")
        moved_id = profile_id(selection)
        position = expected.index(moved_id)
        if direction not in ("up", "down"):
            raise ValueError("Invalid direction")
        next_position = position + (-1 if direction == "up" else 1)
        if not 0 <= next_position < len(expected):
            raise ValueError("Invalid destination")
        requested = expected.copy()
        requested[position], requested[next_position] = (
            requested[next_position],
            requested[position],
        )
        return expected, requested, moved_id, direction
    requested = [profile_id(value) for value in post["order"].split(",")]
    moved_id = profile_id(post["moved"])
    if moved_id not in expected:
        raise ValueError("Unknown profile")
    return expected, requested, moved_id, "name"


@never_cache
@require_POST
def reorder(request):
    try:
        expected, requested, moved_id, direction = posted_order(request.POST)
        update_runner_order(expected, requested)
    except (KeyError, ValueError):
        return render_index(
            request,
            order_error="Invalid priority order. Try moving a runner again.",
            status=400,
        )
    except ValidationError as exc:
        if exc.code == "stale":
            return render_index(
                request,
                order_error="The runner list changed while you were reordering it. Review the current order and try again.",
                status=409,
            )
        return render_index(
            request,
            order_error="Invalid priority order. Try moving a runner again.",
            status=400,
        )
    messages.success(
        request,
        f"Priority order saved. Runner is now {requested.index(moved_id) + 1} of {len(requested)}.",
    )
    query = urlencode({"focus": f"{moved_id}:{direction}"})
    return redirect(f"{reverse('coding_runner_list')}?{query}")


@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def edit(request, settings_id=None):
    if request.method == "POST":
        lock_configuration()
    else:
        runner_settings()
    saved = (
        get_object_or_404(RunnerSettings, pk=settings_id)
        if settings_id
        else RunnerSettings(name="")
    )
    data = request.POST if request.method == "POST" else None
    show_upgrade_notice = saved.pk is not None and not saved.enabled
    ollama_models, ollama_catalog_hidden = ollama_model_choices(request.session)
    form = RunnerSettingsForm(
        data, instance=saved, prefix="runner", ollama_models=ollama_models
    )
    budget_data = data if data is not None and "budgets_present" in data else None
    budgets = RunnerBudgetForm(budget_data, runner=saved, prefix="budgets")
    budgets_valid = not budgets.is_bound or budgets.is_valid()
    if request.method == "POST" and form.is_valid() and budgets_valid:
        try:
            with transaction.atomic():
                candidate = form.save(commit=False)
                assign_runner_profile(candidate)
                candidate.save()
                if budgets.is_bound:
                    set_runner_token_budgets(
                        candidate,
                        budgets.cleaned_data["entries"],
                        resolve_conflict=budgets.cleaned_data.get(
                            "resolve_conflict", False
                        ),
                    )
        except ValidationError as exc:
            form.add_error(None, exc)
            saved = (
                RunnerSettings.objects.get(pk=settings_id)
                if settings_id
                else RunnerSettings(name="")
            )
        else:
            messages.success(
                request,
                "Code runner settings saved.",
            )
            return redirect("coding_runner_edit", settings_id=candidate.pk)
    try:
        configuration = configuration_for_settings(saved)
    except PolicyError:
        return render(
            request,
            "runner_control/configuration_edit.html",
            {
                "settings_id": saved.pk,
                "runner_form_unavailable": INVALID_EXECUTION_POLICY,
            },
        )
    context = {
        "settings_id": saved.pk,
        "ollama_models": ollama_models,
        "ollama_catalog_hidden": ollama_catalog_hidden,
        "runner_form": form,
        "runner_form_unavailable": form_presentation_error(form, configuration)
        or form_presentation_error(budgets, configuration),
        "budget_form": budgets,
        "budget_windows": budgets.windows(),
        "budget_preview_options": {
            entry.pk: {
                "minutes": entry.before_reset_minutes,
                "target": entry.remaining_percent,
            }
            for entry in budgets.available
        },
        "project_workflows": list(
            project_workflows(present_configuration(configuration))
        ),
        "show_upgrade_notice": show_upgrade_notice,
    }
    response = render(request, "runner_control/configuration_edit.html", context)
    response["Cache-Control"] = "no-store"
    return response

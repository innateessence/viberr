from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from .budget_forms import TokenBudgetForm, budget_rule
from .deletion import lock_configuration
from .plan_presentation import present_workspace_payload
from .settings_models import TokenBudgetEntry


def assigned_runners(budget):
    return [{"pk": runner.pk, "name": runner.name} for runner in budget.runners.all()]


@never_cache
@require_GET
def index(request):
    budgets = list(TokenBudgetEntry.objects.prefetch_related("runners"))
    metadata, error = present_workspace_payload(
        [
            {
                "name": budget.name,
                "window": budget.get_window_display(),
                "kind": budget.get_kind_display(),
                "rule": budget_rule(budget),
                "runners": assigned_runners(budget),
            }
            for budget in budgets
        ]
    )
    rows = [
        {"pk": budget.pk, "metadata": row, "error": error}
        for budget, row in zip(budgets, metadata or [None] * len(budgets))
    ]
    return render(request, "runner_control/token_budgets.html", {"budgets": rows})


@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def edit(request, budget_id=None):
    if request.method == "POST":
        lock_configuration()
    saved = (
        get_object_or_404(TokenBudgetEntry, pk=budget_id)
        if budget_id
        else TokenBudgetEntry(
            window=TokenBudgetEntry.Window.WEEKLY, kind=TokenBudgetEntry.Kind.RESERVE
        )
    )
    form = TokenBudgetForm(
        request.POST if request.method == "POST" else None, instance=saved
    )
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(
                request,
                "Token budget saved. It applies to assigned runners at their next usage check.",
            )
            return redirect("token_budget_edit", budget_id=saved.pk)
    assigned, error = present_workspace_payload(
        assigned_runners(saved) if saved.pk else []
    )
    revision = (
        form.cleaned_data.get("revision", "")
        if form.is_bound
        else form.current_revision
    )
    form_values = [form["name"].value(), revision]
    safe_values, form_error = present_workspace_payload(form_values)
    if not form_error and form_values != safe_values:
        form_error = "Selected credential content is withheld. Ask a trusted administrator to rename this budget."
    return render(
        request,
        "runner_control/token_budget_edit.html",
        {
            "budget_id": saved.pk,
            "form": form,
            "revision": revision,
            "form_unavailable": form_error,
            "assigned_runners": assigned or [],
            "assigned_error": error,
        },
    )

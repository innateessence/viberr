from django.contrib import messages
from django.db import transaction
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from credentials.models import Credential

from .plan_presentation import present_workspace_payload
from .services import lock_controller
from .settings_forms import TokenBudgetForm
from .settings_models import TokenBudget


@never_cache
@require_GET
def index(request):
    budgets = list(
        TokenBudget.objects.prefetch_related(
            Prefetch(
                "subscriptions",
                queryset=Credential.objects.only(
                    "pk", "name", "revoked_at", "token_budget"
                ),
            )
        )
    )
    metadata, error = present_workspace_payload(
        [
            {
                "name": budget.name,
                "weekly": budget.weekly_remaining_percent,
                "five_hour": budget.five_hour_remaining_percent,
                "drain_at_hours": budget.drain_at_hours,
                "drain_remaining_percent": budget.drain_remaining_percent,
                "subscriptions": [
                    {
                        "pk": credential.pk,
                        "name": credential.name,
                        "revoked": bool(credential.revoked_at),
                    }
                    for credential in budget.subscriptions.all()
                ],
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
        lock_controller()
    saved = get_object_or_404(TokenBudget, pk=budget_id) if budget_id else TokenBudget()
    form = TokenBudgetForm(
        request.POST if request.method == "POST" else None, instance=saved
    )
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(
            request,
            "Token budget saved. It applies to assigned subscriptions at their next usage check.",
        )
        return redirect("token_budget_edit", budget_id=saved.pk)
    assigned, error = present_workspace_payload(
        (
            [
                {
                    "pk": credential.pk,
                    "name": credential.name,
                    "revoked": bool(credential.revoked_at),
                }
                for credential in saved.subscriptions.only("pk", "name", "revoked_at")
            ]
            if saved.pk
            else []
        ),
    )
    name = form["name"].value()
    safe_name, form_error = present_workspace_payload(name)
    if not form_error and name != safe_name:
        form_error = "Selected credential content is withheld. Ask a trusted administrator to rename this budget."
    return render(
        request,
        "runner_control/token_budget_edit.html",
        {
            "budget_id": saved.pk,
            "form": form,
            "form_unavailable": form_error,
            "assigned_subscriptions": assigned or [],
            "assigned_error": error,
        },
    )

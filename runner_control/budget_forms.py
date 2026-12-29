from django import forms
from django.core.exceptions import ValidationError
from django.utils.crypto import salted_hmac

from .settings_models import TokenBudgetEntry, validate_token_budget_entries


BUDGET_WINDOWS = (
    (TokenBudgetEntry.Window.WEEKLY, "Weekly"),
    (TokenBudgetEntry.Window.FIVE_HOUR, "Five-hour"),
)


def budget_revision(*values):
    return salted_hmac("runner-token-budgets", str(values)).hexdigest()


def entry_values(entry):
    return (
        entry.pk,
        entry.name,
        entry.window,
        entry.kind,
        entry.remaining_percent,
        entry.before_reset_minutes,
    )


class TokenBudgetForm(forms.ModelForm):
    revision = forms.CharField(widget=forms.HiddenInput, required=False, max_length=40)
    hours = forms.IntegerField(
        label="Hours before reset", min_value=0, max_value=167, required=False
    )
    minutes = forms.IntegerField(
        label="Minutes before reset", min_value=0, max_value=59, required=False
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        hours, minutes = divmod(self.instance.before_reset_minutes or 0, 60)
        self.initial.update(hours=hours, minutes=minutes)
        self.current_revision = (
            budget_revision(entry_values(self.instance)) if self.instance.pk else ""
        )
        self.initial["revision"] = self.current_revision
        if (
            self.is_bound
            and self.data.get(self.add_prefix("kind")) == TokenBudgetEntry.Kind.RESERVE
        ):
            self.fields["hours"].disabled = self.fields["minutes"].disabled = True

    def add_error(self, field, error):
        if (
            isinstance(error, ValidationError)
            and hasattr(error, "error_dict")
            and "before_reset_minutes" in error.error_dict
        ):
            super().add_error("hours", error.error_dict["before_reset_minutes"])
            error = ValidationError(
                {
                    name: errors
                    for name, errors in error.error_dict.items()
                    if name != "before_reset_minutes"
                }
            )
        super().add_error(field, error)

    def clean(self):
        data = super().clean()
        if data.get("revision") != self.current_revision:
            raise ValidationError("This token budget changed. Reload it before saving.")
        minutes = 0
        if data.get("kind") == TokenBudgetEntry.Kind.DRAIN:
            minutes = (data.get("hours") or 0) * 60 + (data.get("minutes") or 0)
        self.instance.before_reset_minutes = minutes
        return data

    class Meta:
        model = TokenBudgetEntry
        fields = ("name", "window", "kind", "remaining_percent")
        labels = {"remaining_percent": "Minimum remaining (%)"}
        help_texts = {
            "remaining_percent": "New prompts wait at or below this percentage."
        }


class BudgetEntryChoice(forms.ModelChoiceField):
    def label_from_instance(self, entry):
        return f"{entry.name} · {budget_rule(entry)}"


class BudgetDrainChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, entry):
        return f"{entry.name} · {budget_rule(entry)}"


def budget_rule(entry):
    percent = f"{entry.remaining_percent}%"
    if entry.kind == TokenBudgetEntry.Kind.RESERVE:
        return percent
    return f"{offset_label(entry.before_reset_minutes)} before reset · {percent} target"


def offset_label(offset):
    hours, minutes = divmod(offset, 60)
    return " ".join(
        part
        for part in (f"{hours}h" if hours else "", f"{minutes}m" if minutes else "")
        if part
    )


class RunnerBudgetForm(forms.Form):
    resolve_conflict = forms.BooleanField(
        label="Resolve this budget conflict using these assignments", required=False
    )
    revision = forms.CharField(widget=forms.HiddenInput, max_length=40)

    def __init__(self, *args, runner, **kwargs):
        super().__init__(*args, **kwargs)
        self.runner = runner
        self.entries = list(runner.token_budgets.all()) if runner.pk else []
        self.available = list(TokenBudgetEntry.objects.all())
        assignment_ids = sorted(entry.pk for entry in self.entries)
        self.current_revision = budget_revision(
            runner.pk,
            runner.budget_conflict,
            assignment_ids,
            [entry_values(entry) for entry in self.available],
        )
        self.initial["revision"] = self.current_revision
        if not runner.budget_conflict:
            del self.fields["resolve_conflict"]
        for window, label in BUDGET_WINDOWS:
            choices = TokenBudgetEntry.objects.filter(window=window)
            for kind, field_class in (
                (TokenBudgetEntry.Kind.RESERVE, BudgetEntryChoice),
                (TokenBudgetEntry.Kind.DRAIN, BudgetDrainChoices),
            ):
                name = f"{window}_{kind}"
                picked = [
                    entry.pk
                    for entry in self.entries
                    if entry.window == window and entry.kind == kind
                ]
                self.fields[name] = field_class(
                    queryset=choices.filter(kind=kind),
                    required=False,
                    label=f"{label} {'reserve' if kind == TokenBudgetEntry.Kind.RESERVE else 'drains'}",
                    **(
                        {"empty_label": "No reserve (0%)"}
                        if kind == TokenBudgetEntry.Kind.RESERVE
                        else {"widget": forms.CheckboxSelectMultiple}
                    ),
                )
                self.initial[name] = (
                    (picked[0] if picked else None)
                    if kind == TokenBudgetEntry.Kind.RESERVE
                    else picked
                )

    def clean(self):
        data = super().clean()
        if data.get("revision") != self.current_revision:
            raise ValidationError(
                "The available budgets or assignments changed. Reload this runner and review both windows before saving."
            )
        if self.errors:
            return data
        for window, label in BUDGET_WINDOWS:
            name = f"{window}_reserve"
            if (
                hasattr(self.data, "getlist")
                and len(self.data.getlist(self.add_prefix(name))) > 1
            ):
                self.add_error(name, f"Choose only one {label.lower()} reserve.")
        if self.errors:
            return data
        data["entries"] = self.selected_entries()
        validate_token_budget_entries(data["entries"])
        return data

    def selected_entries(self):
        if not self.is_bound:
            return self.entries
        return [
            entry
            for window, _ in BUDGET_WINDOWS
            for entry in (
                self.cleaned_data.get(f"{window}_reserve"),
                *self.cleaned_data.get(f"{window}_drain", ()),
            )
            if entry is not None
        ]

    def windows(self):
        windows = []
        entries = self.selected_entries()
        for window, label in BUDGET_WINDOWS:
            reserve = next(
                (
                    entry
                    for entry in entries
                    if entry.window == window and entry.kind == "reserve"
                ),
                None,
            )
            stages = sorted(
                (
                    entry
                    for entry in entries
                    if entry.window == window and entry.kind == "drain"
                ),
                key=lambda entry: entry.before_reset_minutes,
                reverse=True,
            )
            windows.append(
                {
                    "window": window,
                    "label": label,
                    "reserve": self[f"{window}_reserve"],
                    "drains": self[f"{window}_drain"],
                    "preview": budget_preview(reserve, stages),
                }
            )
        return windows

    def conflicts(self):
        details = []
        for item in self.runner.budget_conflict_details:
            row = {
                "connection_id": item["connection_id"],
                "prior_conflict": item["prior_conflict"],
            }
            if item["limits"] is not None:
                weekly, five_hour, offset, target = item["limits"]
                row.update(weekly=weekly, five_hour=five_hour)
                if offset:
                    row["drain"] = (
                        f"{offset_label(offset)} before reset · {target}% target"
                    )
            details.append(row)
        return details


def budget_preview(reserve, stages):
    usual = reserve.remaining_percent if reserve else 0
    if not stages:
        return [f"Usual reserve · {usual}% remaining"]
    lines = [
        f"Earlier than {offset_label(stages[0].before_reset_minutes)} before reset · {usual}% reserve"
    ]
    lines.extend(f"From {budget_rule(stage)}" for stage in stages)
    return [*lines, f"After reset with a fresh reading · {usual}% reserve"]

import json
from datetime import datetime
from functools import cached_property

from django import forms
from django.core.exceptions import ValidationError
from django.forms.models import ModelChoiceIterator, ModelChoiceIteratorValue

from credentials.models import Credential

from .settings_models import (
    ProjectRunnerSettings,
    RunnerSettings,
    RunnerSchedule,
    TokenBudget,
)
from .validators import (
    BACKENDS,
    MAX_SCHEDULE_WINDOWS,
    OVERRIDE_FIELDS,
    valid_window_days,
    valid_window_time,
)


SCHEDULE_MODE_LABELS = {
    "continuous": "Continuous",
    "windows": "Scheduled time ranges",
}


class ConfigurationJSONField(forms.JSONField):
    def prepare_value(self, value):
        prepared = super().prepare_value(value)
        return prepared.encode("utf-8", errors="backslashreplace").decode("utf-8")


class RouteConnectionSelect(forms.Select):
    def create_option(
        self, name, value, label, selected, index, subindex=None, attrs=None
    ):
        option = super().create_option(
            name, value, label, selected, index, subindex, attrs
        )
        if isinstance(value, ModelChoiceIteratorValue):
            option["attrs"]["data-provider"] = value.instance.provider
        return option


class RouteConnectionIterator(ModelChoiceIterator):
    def __iter__(self):
        yield "", self.field.empty_label
        yield self.field.disabled_choice, "Disabled"
        if self.field.can_inherit:
            yield "inherit", "Same as fixes"
        for credential in self.queryset.iterator():
            yield self.choice(credential)

    def __len__(self):
        return super().__len__() + 1 + self.field.can_inherit


class RouteConnectionField(forms.ModelChoiceField):
    iterator = RouteConnectionIterator
    widget = RouteConnectionSelect
    disabled_choice = "disabled"

    def __init__(self, *, can_inherit):
        self.can_inherit = can_inherit
        super().__init__(
            queryset=Credential.objects.filter(
                provider__in=BACKENDS, revoked_at__isnull=True
            ).defer("encrypted_payload"),
            required=False,
            empty_label="Choose a connection",
            label="Connection",
            widget=self.widget(attrs={"data-route-connection": ""}),
        )

    def to_python(self, value):
        if value == self.disabled_choice or (self.can_inherit and value == "inherit"):
            return value
        return super().to_python(value)

    def label_from_instance(self, obj):
        provider = (
            "Ollama"
            if obj.provider == Credential.Provider.OPENCODE
            else obj.get_provider_display()
        )
        return f"{provider} · {obj.name}"


class RunnerSettingsForm(forms.ModelForm):
    tasks_per_turn = forms.IntegerField(
        label="Tasks per turn",
        required=False,
        min_value=1,
        widget=forms.NumberInput(attrs={"placeholder": "Disabled", "step": 1}),
        help_text="Enter a positive whole number to yield after that many new tasks. "
        "Leave blank for unlimited work while eligible.",
        error_messages={
            "invalid": "Enter a positive whole number.",
            "min_value": "Enter a positive whole number.",
        },
    )

    def add_error(self, field, error):
        if (
            field is None
            and isinstance(error, ValidationError)
            and hasattr(error, "error_dict")
        ):
            # Model validation can report errors on settings outside this form.
            for name, errors in error.error_dict.items():
                if name in ("implementation_backend", "review_mode", "analysis_mode"):
                    name = name.split("_", 1)[0] + "_credential"
                super().add_error(name if name in self.fields else None, errors)
            return
        super().add_error(field, error)

    def clean_tasks_per_turn(self):
        value = self.cleaned_data["tasks_per_turn"]
        raw = str(self["tasks_per_turn"].data).strip()
        if value is not None and not (raw.isascii() and raw.isdecimal()):
            raise ValidationError("Enter a positive whole number.")
        return value

    def full_clean(self):
        super().full_clean()
        if "tasks_per_turn" in self.errors:
            turns = self["tasks_per_turn"]
            turns.field.widget.attrs.update(
                {
                    "aria-invalid": "true",
                    "aria-describedby": f"{turns.auto_id}_helptext {turns.auto_id}_errors",
                }
            )
        for name in self.fields:
            if name in (
                "issue_credential",
                "repository_credential",
            ) or not name.endswith(("_credential", "_model")):
                continue
            if name in self.errors:
                field = self[name]
                field.field.widget.attrs.update(
                    {
                        "aria-invalid": "true",
                        "aria-describedby": f"{field.auto_id}_errors",
                    }
                )

    def __init__(self, *args, ollama_models=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.ollama_models = {}
        for reference, model in ollama_models:
            self.ollama_models.setdefault(reference, set()).add(model)
        routes = ("implementation", "review", "analysis")
        self.submitted_connections = {
            route: self.data.get(self.add_prefix(f"{route}_credential"))
            for route in routes
        }
        if self.is_bound:
            # Preserve stored values for older submissions that omit the newer task fields.
            missing = {
                self.add_prefix(name): self.initial.get(
                    name, getattr(self.instance, name)
                )
                for name in (
                    "implementation_enabled",
                    "implementation_backend",
                    "implementation_credential",
                    "review_mode",
                    "review_credential",
                    "review_model",
                    "analysis_mode",
                    "analysis_credential",
                    "analysis_model",
                    "tasks_per_turn",
                )
                if self.add_prefix(name) not in self.data
            }
            if missing:
                self.data = self.data.copy()
                self.data.update(missing)
        self.fields["name"].required = True
        self.fields["tasks_per_turn"].widget.attrs[
            "aria-describedby"
        ] = f"{self['tasks_per_turn'].auto_id}_helptext"
        self.fields["schedule"].help_text = (
            "Choose a reusable schedule. Changes on the Schedules page apply to every assigned runner."
        )
        for route in routes:
            credential = f"{route}_credential"
            self.fields[credential] = RouteConnectionField(
                can_inherit=route != "implementation"
            )
            if route == "implementation":
                if not self.instance.implementation_enabled:
                    self.initial[credential] = "disabled"
            else:
                mode = getattr(self.instance, f"{route}_mode")
                if mode != "explicit":
                    self.initial[credential] = mode
            name = f"{route}_model"
            field = self.fields[name]
            field.strip = False
            field.widget.attrs["data-route-model"] = ""
        self.fields["implementation_credential"].widget.attrs[
            "data-saved-provider"
        ] = self.instance.implementation_backend

    def clean(self):
        data = super().clean()
        connection = data.get("implementation_credential")
        if connection == "disabled":
            data.update(
                implementation_enabled=False,
                implementation_backend="",
                implementation_credential=None,
                implementation_model="",
            )
        elif connection:
            data.update(
                implementation_enabled=True, implementation_backend=connection.provider
            )
        previous = self.instance
        if connection is None and previous.implementation_credential_id:
            self.add_error(
                "implementation_credential", "Choose a connection or select Disabled."
            )
        previous_fix = (
            previous.implementation_credential_id,
            previous.implementation_backend,
        )
        current_fix = (
            connection.pk if isinstance(connection, Credential) else None,
            data.get("implementation_backend"),
        )
        self.clear_stale_model(data, "implementation_model", previous_fix, current_fix)
        for route in ("review", "analysis"):
            credential = f"{route}_credential"
            mode = f"{route}_mode"
            model = f"{route}_model"
            selected = data.get(credential)
            if isinstance(selected, Credential):
                data[mode] = "explicit"
            elif selected in ("inherit", "disabled"):
                data[mode] = selected
                data[credential] = None
            elif self.submitted_connections[route] == "":
                self.add_error(
                    credential, "Choose a connection, Same as fixes or Disabled."
                )
            if data.get(mode) == "disabled":
                data[model] = ""
            old_account = (
                getattr(previous, credential)
                if getattr(previous, mode) == "explicit"
                else None
            )
            previous_route = (
                (old_account.pk, old_account.provider) if old_account else previous_fix
            )
            current_route = (
                (selected.pk, selected.provider)
                if isinstance(selected, Credential)
                else current_fix
            )
            self.clear_stale_model(data, model, previous_route, current_route)
        return data

    def clear_stale_model(self, data, field, previous, selected):
        model = data.get(field)
        if not model or model != getattr(self.instance, field) or previous == selected:
            return
        old_account, old_provider = previous
        account, provider = selected
        account_models = self.ollama_models.get(account, set())
        catalog_changed = (
            model in self.ollama_models.get(old_account, ())
            and model not in account_models
        )
        if model in account_models or not (old_provider != provider or catalog_changed):
            return
        self.data = self.data.copy()
        self.data[self.add_prefix(field)] = ""
        self.add_error(field, "Choose a model for this connection.")

    class Meta:
        model = RunnerSettings
        fields = [
            "name",
            "enabled",
            "paused",
            "schedule",
            "polling_interval_seconds",
            "tasks_per_turn",
            "implementation_enabled",
            "implementation_backend",
            "implementation_model",
            "review_mode",
            "review_credential",
            "review_model",
            "analysis_mode",
            "analysis_credential",
            "analysis_model",
            "implementation_credential",
            "implementation_instructions",
            "issue_credential",
            "repository_credential",
            "workspace_retention_days",
            "plan_retention_days",
            "log_retention_days",
        ]
        labels = {
            "polling_interval_seconds": "Queue polling interval (seconds)",
            "implementation_model": "Model",
            "review_model": "Model",
            "analysis_model": "Model",
            "issue_credential": "GitHub read credential",
        }
        help_texts = {
            "polling_interval_seconds": "The shared runner checks for queued work at the shortest interval "
            "from enabled, unpaused profiles. GitHub discovery uses its own interval in Settings.",
            "issue_credential": "Reads GitHub issues and private review source. Discovery uses the GitHub import credential in Settings.",
            "repository_credential": "Publishes changes, review feedback or verified issues when the project permits that write.",
            "workspace_retention_days": "Remove only acknowledged terminal workspaces; active, waiting, and uncertain reporting remain protected.",
            "plan_retention_days": "Expire context and plan contents after this many days. Reconciliation evidence remains protected; history keeps tombstones.",
            "log_retention_days": "Expire logs and uploaded artifacts for acknowledged terminal runs. Keep private review reports and execution summaries.",
            "enabled": "Enabling can start eligible work. Leave disabled until the worker, connection and model pass acceptance.",
            "paused": "Pause current work at the next safe checkpoint and prevent new claims.",
        }
        widgets = {
            "implementation_instructions": forms.Textarea(attrs={"rows": 4}),
        }


class TokenBudgetForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("drain_at_hours", "drain_remaining_percent"):
            self.fields[name].required = False

    def clean(self):
        data = super().clean()
        saved_hours = self.instance.drain_at_hours
        hours = data.get("drain_at_hours")
        target = data.get("drain_remaining_percent")
        if hours is None and "drain_at_hours" in data:
            if self.add_prefix("drain_at_hours") in self.data:
                self.add_error(
                    "drain_at_hours",
                    "Enter hours before reset or 0 to turn off weekly draining.",
                )
            else:
                data["drain_at_hours"] = saved_hours
        if target is None and "drain_remaining_percent" in data:
            if data.get("drain_at_hours") and (
                not saved_hours
                or self.add_prefix("drain_remaining_percent") in self.data
            ):
                self.add_error(
                    "drain_remaining_percent", "Enter a weekly drain target."
                )
            else:
                data["drain_remaining_percent"] = self.instance.drain_remaining_percent
        return data

    class Meta:
        model = TokenBudget
        fields = [
            "name",
            "weekly_remaining_percent",
            "five_hour_remaining_percent",
            "drain_at_hours",
            "drain_remaining_percent",
        ]
        labels = {
            "weekly_remaining_percent": "Weekly reserve (%)",
            "five_hour_remaining_percent": "5-hour reserve (%)",
            "drain_at_hours": "Drain tokens at",
            "drain_remaining_percent": "Drain target (%)",
        }
        help_texts = {
            "weekly_remaining_percent": "Weekly reserve outside the drain period.",
            "five_hour_remaining_percent": "Enter 0 to use the full 5-hour allowance.",
            "drain_at_hours": "Hours before the account’s weekly reset (1–167). Enter 0 to turn off weekly draining.",
            "drain_remaining_percent": "Weekly usage to keep during the drain. Enter 0 to use the full weekly allowance.",
        }


class RunnerScheduleForm(forms.ModelForm):
    weekdays = tuple(
        (index, day[:3], day)
        for index, day in enumerate(
            (
                "Monday",
                "Tuesday",
                "Wednesday",
                "Thursday",
                "Friday",
                "Saturday",
                "Sunday",
            )
        )
    )
    default_range = {"days": [0, 1, 2, 3, 4], "start": "", "end": ""}
    max_ranges = MAX_SCHEDULE_WINDOWS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._duplicate_range_rows = False
        self.fields["schedule_mode"].choices = list(SCHEDULE_MODE_LABELS.items())
        name = self.add_prefix("windows")
        if self.is_bound and f"{name}-editor" in self.data:
            windows = self._submitted_ranges(name)
            self.data = self.data.copy()
            # Use the same model validation and form redaction as legacy JSON submissions.
            self.data[name] = json.dumps(windows)
        elif not self.is_bound:
            self.initial["windows"] = self._recover_saved_ranges(
                self.initial.get("windows", self.instance.windows)
            )

    def clean(self):
        cleaned = super().clean()
        if self._duplicate_range_rows:
            raise ValidationError(
                "A time range was submitted more than once. Check the ranges and try again."
            )
        return cleaned

    def _submitted_values(self, name):
        if hasattr(self.data, "getlist"):
            return self.data.getlist(name)
        value = self.data.get(name, [])
        return value if isinstance(value, (list, tuple)) else [value]

    def _submitted_ranges(self, name):
        if self.data.get(self.add_prefix("schedule_mode")) == "continuous":
            return self._recover_saved_ranges(self.instance.windows)
        keys = [
            str(key)
            for key in self._submitted_values(f"{name}-row")[: self.max_ranges + 1]
        ]
        self._duplicate_range_rows = len(keys) != len(set(keys))
        weekdays = {str(day): day for day, _, _ in self.weekdays}
        rows = []
        for key in dict.fromkeys(keys):
            prefix = f"{name}-{key}"
            rows.append(
                {
                    "days": [
                        weekdays.get(day, day)
                        for day in self._submitted_values(f"{prefix}-days")
                    ],
                    "start": self.data.get(f"{prefix}-start", ""),
                    "end": self.data.get(f"{prefix}-end", ""),
                }
            )
        return rows

    @classmethod
    def _recover_saved_ranges(cls, windows):
        if not isinstance(windows, list):
            return windows
        recovered = []
        for window in windows:
            if isinstance(window, dict):
                window = window.copy()
                for key in ("start", "end"):
                    if key in window:
                        window[key] = cls._recover_saved_time(window[key])
            recovered.append(window)
        return recovered

    @staticmethod
    def _recover_saved_time(value):
        if not isinstance(value, str) or len(value) != 5 or valid_window_time(value):
            return value
        # The former validator accepted some non-ASCII times.
        try:
            return datetime.strptime(value, "%H:%M").strftime("%H:%M")
        except ValueError:
            return value

    @cached_property
    def _range_values(self):
        field = self["windows"]
        try:
            return field.field.to_python(field.data if self.is_bound else field.initial)
        except ValidationError:
            return None

    @cached_property
    def time_ranges(self):
        windows = self._range_values
        if not isinstance(windows, list) or not windows:
            return [self.default_range]
        show_errors = not self.is_bound or self["windows"].errors
        rows = []
        for window in windows[: self.max_ranges + 1]:
            if not isinstance(window, dict):
                window = {}
            days = window.get("days")
            start = window.get("start")
            end = window.get("end")
            valid_start = valid_window_time(start)
            valid_end = valid_window_time(end)
            errors = {}
            if show_errors:
                if not valid_window_days(days):
                    errors["days"] = "Select at least one day from Monday to Sunday."
                if not valid_start:
                    errors["start"] = (
                        "Enter a valid start time." if start else "Enter a start time."
                    )
                if not valid_end:
                    errors["end"] = (
                        "Enter a valid end time." if end else "Enter an end time."
                    )
                if valid_start and valid_end and start == end:
                    errors["end"] = "Choose an end time different from the start time."
            rows.append(
                {
                    "days": days if isinstance(days, list) else [],
                    "start": start if valid_start else "",
                    "end": end if valid_end else "",
                    "overnight": valid_start and valid_end and end < start,
                    "errors": errors,
                }
            )
        return rows or [self.default_range]

    @property
    def range_errors(self):
        errors = self["windows"].errors
        if not errors:
            return []
        windows = self._range_values
        if isinstance(windows, list) and len(windows) > self.max_ranges:
            return [f"Keep at most {self.max_ranges} time ranges."]
        if any(row.get("errors") for row in self.time_ranges):
            return []
        mode = self["schedule_mode"].value()
        if mode == "windows" and (windows is None or windows == []):
            return ["Add at least one time range."]
        return list(dict.fromkeys(errors))

    class Meta:
        model = RunnerSchedule
        fields = ["name", "schedule_mode", "timezone", "windows"]
        labels = {"schedule_mode": "Processing mode"}
        field_classes = {"windows": ConfigurationJSONField}
        help_texts = {
            "schedule_mode": "Continuous runs at any time and keeps previously saved time ranges for reuse.",
            "timezone": "IANA timezone, such as America/Los_Angeles. Daylight saving changes follow this timezone.",
        }


class ProjectRunnerSettingsForm(forms.Form):
    def __init__(self, *args, instance=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance = instance
        saved = instance.overrides if instance else {}
        for key in OVERRIDE_FIELDS:
            label = key.replace("_id", "").replace("_", " ").title()
            choices = [
                ("inherit", "Inherit runner settings"),
                ("replace", "Use project value"),
            ]
            if key != "factory":
                choices.append(("clear", "Clear value"))
            mode = forms.ChoiceField(
                label=f"{label}: source",
                choices=choices,
                required=False,
            )
            self.fields[f"{key}_mode"] = mode
            if key.endswith("credential_id"):
                value = forms.ModelChoiceField(
                    queryset=(
                        Credential.objects.filter(provider__in=BACKENDS).defer(
                            "encrypted_payload"
                        )
                        if key.startswith(("implementation",))
                        else Credential.objects.filter(
                            provider="github", kind="token"
                        ).defer("encrypted_payload")
                    ),
                    required=False,
                    label=label,
                )
            elif key.endswith("backend"):
                value = forms.ChoiceField(
                    choices=[("", "Choose backend")]
                    + [(backend, backend.title()) for backend in BACKENDS],
                    required=False,
                    label=label,
                )
            elif key.endswith("commands") or key in {
                "execution_policy",
                "factory",
            }:
                value = ConfigurationJSONField(
                    required=False,
                    label=label,
                    widget=forms.Textarea(attrs={"rows": 3}),
                )
            else:
                value = forms.CharField(
                    required=False,
                    label=label,
                    max_length=20000 if key.endswith("instructions") else 200,
                    widget=(
                        forms.Textarea(attrs={"rows": 3})
                        if key.endswith("instructions")
                        else forms.TextInput()
                    ),
                )
            if key.endswith("model"):
                value.help_text = "Use the configured backend model. Native adapters must qualify before execution."
                value.widget.attrs["list"] = "runner-claude-models"
            if key == "factory":
                value.help_text = (
                    "To disable factory execution for this project, choose Use project value "
                    'and enter {"enabled": false}. Require independent review still applies.'
                )
            self.fields[key] = value
            entry = saved.get(key, {})
            self.initial[f"{key}_mode"] = entry.get("mode", "inherit")
            self.initial[key] = entry.get("value")

    def clean(self):
        data = super().clean()
        overrides = {}
        for key in OVERRIDE_FIELDS:
            mode = data.get(f"{key}_mode") or "inherit"
            value = data.get(key)
            if mode == "replace" and value in (None, ""):
                message = "Enter a project value or choose Clear value."
                if key == "factory":
                    message = (
                        "Enter factory JSON or choose Inherit runner settings. "
                        'To disable factory execution, use {"enabled": false}. Require independent review still applies.'
                    )
                self.add_error(key, message)
                continue
            if key.endswith("credential_id") and value:
                value = value.pk
            overrides[key] = {"mode": mode}
            if mode == "replace":
                overrides[key]["value"] = value
        instance = ProjectRunnerSettings(overrides=overrides)
        try:
            instance.clean_fields(exclude=["project"])
        except ValidationError as exc:
            self.add_error(None, "; ".join(exc.messages))
        self.overrides = overrides
        return data

    def save(self, project):
        instance, _ = ProjectRunnerSettings.objects.get_or_create(project=project)
        instance.overrides = self.overrides
        instance.save()
        return instance

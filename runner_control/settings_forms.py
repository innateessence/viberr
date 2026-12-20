from django import forms
from django.core.exceptions import ValidationError

from credentials.models import Credential

from .settings_models import (
    ProjectRunnerSettings,
    RunnerSettings,
    RunnerSchedule,
    TokenBudget,
)
from .validators import BACKENDS, OVERRIDE_FIELDS


class ConfigurationJSONField(forms.JSONField):
    def prepare_value(self, value):
        prepared = super().prepare_value(value)
        return prepared.encode("utf-8", errors="backslashreplace").decode("utf-8")


class RunnerSettingsForm(forms.ModelForm):
    def add_error(self, field, error):
        if (
            field is None
            and isinstance(error, ValidationError)
            and hasattr(error, "error_dict")
        ):
            # Model validation can report errors on settings outside this form.
            for name, errors in error.error_dict.items():
                super().add_error(name if name in self.fields else None, errors)
            return
        super().add_error(field, error)

    def clean_identity(self):
        from .models import Run

        identity = self.cleaned_data.get("identity")
        if self.instance.identity_id == getattr(identity, "pk", None):
            return identity
        affected = [self.instance.identity_id, getattr(identity, "pk", None)]
        if Run.objects.filter(runner_id__in=affected, state=Run.State.ACTIVE).exists():
            raise ValidationError(
                "Finish or cancel active work before changing runner assignments."
            )
        return identity

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        optional_models = ("review_model", "analysis_model")
        if self.is_bound:
            # Older forms omit these fields. A submitted blank explicitly clears the override.
            missing = {
                self.add_prefix(name): getattr(self.instance, name)
                for name in optional_models
                if self.add_prefix(name) not in self.data
            }
            if missing:
                self.data = self.data.copy()
                self.data.update(missing)
        self.fields["name"].required = True
        self.fields["identity"].help_text = (
            "Assign a provisioned runner identity to use this configuration. "
            "Unassigned identities use the default runner configuration."
        )
        self.fields["schedule"].help_text = (
            "Choose a reusable schedule. Changes on the Schedules page apply to every assigned runner."
        )
        self.fields["token_budget"].help_text = (
            "Choose a shared token budget, checked before new tasks and prompts. "
            "An assigned budget replaces the legacy single usage reserve below."
        )
        self.fields["implementation_backend"].widget.attrs["data-model-backend"] = ""
        self.fields["implementation_credential"].queryset = Credential.objects.filter(
            provider__in=BACKENDS
        ).defer("encrypted_payload")
        for name in ("implementation_model", *optional_models):
            field = self.fields[name]
            field.strip = False
            field.widget.attrs.update(
                {
                    "list": "runner-claude-models",
                    "aria-describedby": f"{self[name].auto_id}_helptext",
                    "data-model-blank": (
                        "Choose a model"
                        if name == "implementation_model"
                        else "Use implementation model"
                    ),
                }
            )

    class Meta:
        model = RunnerSettings
        fields = [
            "name",
            "identity",
            "enabled",
            "paused",
            "schedule",
            "polling_interval_seconds",
            "tasks_per_window",
            "token_budget",
            "reserve_enabled",
            "minimum_remaining_usage_percent",
            "implementation_backend",
            "implementation_model",
            "review_model",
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
            "implementation_backend": "Provider",
            "implementation_credential": "Provider credential",
            "issue_credential": "GitHub read credential",
            "minimum_remaining_usage_percent": "Minimum remaining usage (%) (legacy)",
            "reserve_enabled": "Enable legacy single usage reserve",
        }
        help_texts = {
            "implementation_model": "Plans, changes and repairs.",
            "review_model": "Incoming pull request reviews. Also used by reviewers and the decision role when factory execution is enabled.",
            "analysis_model": "Scheduled repository scans.",
            "issue_credential": "Reads GitHub issues and private review source. Discovery uses the GitHub import credential in Settings.",
            "workspace_retention_days": "Remove only acknowledged terminal workspaces; active, waiting, and uncertain reporting remain protected.",
            "plan_retention_days": "Expire context and plan contents after this many days. Reconciliation evidence remains protected; history keeps tombstones.",
            "log_retention_days": "Expire logs and uploaded artifacts for acknowledged terminal runs. Keep private review reports and execution summaries.",
            "enabled": "Execution stays release-gated until live integration verification succeeds.",
            "paused": "Pause current work at the next safe checkpoint and prevent new claims.",
            "reserve_enabled": "Used when no token budget is assigned. Block all projects if any participating account lacks fresh allowance or is at/below the reserve.",
            "minimum_remaining_usage_percent": "40 permits work only while more than 40% remains. Zero still blocks exhausted accounts.",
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
        saved_hours = self.instance.drain_at_hours if self.instance.pk else 0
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
            "weekly_remaining_percent": "Weekly usage remaining (%)",
            "five_hour_remaining_percent": "5-hour usage remaining (%)",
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
    class Meta:
        model = RunnerSchedule
        fields = ["name", "schedule_mode", "timezone", "windows"]
        labels = {"schedule_mode": "Processing mode"}
        field_classes = {"windows": ConfigurationJSONField}
        widgets = {"windows": forms.Textarea(attrs={"rows": 4})}
        help_texts = {
            "timezone": "IANA timezone, such as America/Los_Angeles. Daylight saving changes follow this timezone.",
            "windows": 'JSON list: [{"days": [0,1,2,3,4], "start": "22:00", "end": "06:00"}]. Monday is 0; overnight windows belong to their starting day.',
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
                    'and enter {"enabled": false}.'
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
                        'To disable factory execution, use {"enabled": false}.'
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

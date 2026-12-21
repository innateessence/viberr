import json

from django import forms
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.views.decorators.debug import sensitive_variables

from runner_control.settings_models import TokenBudget

from .connection_presentation import present_connection_labels
from .models import APISettings, Credential


class APISettingsForm(forms.ModelForm):
    auto_sync_interval_seconds = forms.IntegerField(
        min_value=60,
        max_value=86400,
        label="Auto sync interval (seconds)",
        help_text=(
            f"New settings default to {APISettings.DEFAULT_SYNC_INTERVAL_SECONDS} seconds (15 minutes). "
            "Sync GitHub now queues an import without waiting for this interval."
        ),
    )

    class Meta:
        model = APISettings
        fields = [
            "github_credential",
            "auto_sync_interval_seconds",
        ]
        labels = {
            "github_credential": "GitHub API credential",
        }
        help_texts = {
            "github_credential": "Discovers GitHub issues and pull requests for enabled workflows on monitored projects.",
        }


class SecretTextarea(forms.Textarea):
    def get_context(self, name, value, attrs):
        return super().get_context(name, None, attrs)


class SecretOriginInput(forms.TextInput):
    def get_context(self, name, value, attrs):
        return super().get_context(name, None, attrs)


class SubscriptionBudgetForm(forms.Form):
    choose_budget = "choose-budget"
    token_budget = forms.ModelChoiceField(
        queryset=TokenBudget.objects.all(),
        required=False,
        label="Token budget",
        empty_label="No token budget",
        error_messages={
            "invalid_choice": "Choose an available token budget or select No token budget."
        },
    )

    def __init__(self, *args, conflict=False, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields["token_budget"]
        budgets = list(field.queryset)
        labels = present_connection_labels(
            [budget.name for budget in budgets],
            [f"Budget #{budget.pk}" for budget in budgets],
        )
        field.choices = [
            ("", field.empty_label),
            *((budget.pk, label) for budget, label in zip(budgets, labels)),
        ]
        if conflict:
            field.choices = [
                (self.choose_budget, "Choose a token budget"),
                *field.choices,
            ]
            self.initial["token_budget"] = self.choose_budget

    def clean_token_budget(self):
        if len(self.data.getlist("token_budget")) != 1:
            raise ValidationError("Choose one token budget or select No token budget.")
        return self.cleaned_data["token_budget"]


class CredentialForm(forms.ModelForm):
    secret = forms.CharField(
        required=False,
        strip=False,
        widget=SecretTextarea(
            attrs={"autocomplete": "off", "spellcheck": "false", "rows": 5}
        ),
        help_text="Paste the secret value. Leave blank when editing to keep the saved secret.",
    )
    connection_endpoint = forms.CharField(
        required=False,
        label="Ollama endpoint",
        widget=SecretOriginInput(
            attrs={
                "autocomplete": "off",
                "spellcheck": "false",
                "placeholder": "http://ollama.example:11434",
            }
        ),
        help_text="Your external Ollama HTTP(S) origin and port. Vibearr does not provide Ollama or download models.",
    )

    class Meta:
        model = Credential
        fields = ["name", "provider", "kind", "secret"]
        labels = {"kind": "Type"}
        widgets = {
            "name": forms.TextInput(
                attrs={"placeholder": "e.g. Work repository access"}
            )
        }

    def __init__(self, *args, fixed_type=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fixed_type = fixed_type
        for name, field in self.fields.items():
            field.widget.attrs["aria-describedby"] = (
                f"id_{name}_helptext" if field.help_text else ""
            )
        if self.instance.pk:
            if self.fixed_type:
                self.fields["provider"].disabled = True
                self.fields["kind"].disabled = True
            return
        self.fields["kind"].initial = Credential.Kind.TOKEN
        secret = self.fields["secret"]
        secret.required = False
        secret.error_messages["required"] = "Enter a secret value."
        secret.help_text = "For repository access, paste a GitHub token. For a subscription, leave this blank and choose Connect in Connections after saving. OpenCode uses the external Ollama fields."

    @sensitive_variables()
    def clean(self):
        data = super().clean()
        if self.fixed_type:
            for field in ("provider", "kind"):
                current = getattr(self.instance, field)
                if self.data.get(field, current) != current:
                    self.add_error(
                        field, "Create a new connection to change the provider or type."
                    )
            if self.errors:
                return data
        if data.get("kind") == "login":
            if data.get("provider") not in {"codex", "claude"}:
                self.add_error(
                    "kind", "Subscription login is available for Codex and Claude Code."
                )
                return data
            if data.get("secret"):
                self.add_error(
                    "secret",
                    "Leave the secret blank and choose Connect in Connections after saving.",
                )
                return data
            data["secret"] = "" if self.instance.pk else "managed-subscription-login"
        if {"connection_provider", "connection_api_key"}.intersection(self.data):
            self.add_error(
                None, "Use only the external Ollama endpoint or connection JSON."
            )
            return data
        endpoint = data.get("connection_endpoint")
        if endpoint:
            if data.get("provider") != "opencode" or data.get("kind") != "connection":
                self.add_error(
                    "connection_endpoint",
                    "Select OpenCode and connection type to use the Ollama endpoint.",
                )
                return data
            if data.get("secret"):
                self.add_error(
                    "connection_endpoint",
                    "Use either the Ollama endpoint or connection JSON.",
                )
                return data
            from vibearr_executor.ollama_relay import external_endpoint

            try:
                endpoint = external_endpoint(endpoint)
            except ValueError as exc:
                self.add_error("connection_endpoint", str(exc))
                return data
            data["secret"] = json.dumps({"provider": "ollama", "base_url": endpoint})
        secret = data.get("secret", "")
        if not secret:
            if not self.instance.pk:
                self.add_error("secret", "Enter a secret value.")
            return data
        kind = data.get("kind", self.instance.kind)
        if not kind:
            return data
        self.instance.kind = kind
        self.instance.provider = data.get("provider", self.instance.provider)
        try:
            self.instance.set_secret(secret)
        except ValidationError as exc:
            self.add_error(None, exc)
        except ImproperlyConfigured as exc:
            self.add_error(None, str(exc))
        return data

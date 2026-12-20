"""Open one selected connection in the app and return only curated diagnostics."""

import json
import subprocess
import sys

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.views.decorators.debug import sensitive_variables

from .connection_probe import CheckResult, UNAVAILABLE
from .models import Credential

PROBE_TIMEOUT = 4
USAGE_URLS = {
    Credential.Provider.CODEX: "https://chatgpt.com/codex/settings/usage",
    Credential.Provider.CLAUDE: "https://claude.ai/settings/usage",
}


@sensitive_variables()
def external_check(provider, secret, repository_path):
    # Killing and reaping the child bounds DNS, TLS and trickled HTTP headers as
    # well as body reads. The selected secret crosses only the private stdin pipe.
    process = subprocess.run(
        [sys.executable, "-m", "credentials.connection_probe"],
        input=json.dumps([provider, secret, repository_path]),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={"PYTHONDONTWRITEBYTECODE": "1"},
        text=True,
        timeout=PROBE_TIMEOUT,
        check=True,
    )
    return CheckResult(**json.loads(process.stdout))


@sensitive_variables()
def check_connection(credential, repository_path=None):
    try:
        credential.validate_provider_kind()
        secret = credential.get_secret()["secret"]
    except (ImproperlyConfigured, ValidationError):
        return CheckResult(
            UNAVAILABLE,
            (
                "The saved secret could not be opened. Check the encryption key and connection.",
            ),
        )
    if credential.provider in (
        Credential.Provider.GITHUB,
        Credential.Provider.OPENCODE,
    ):
        try:
            return external_check(credential.provider, secret, repository_path)
        except (OSError, subprocess.SubprocessError, ValueError):
            if credential.provider == Credential.Provider.OPENCODE:
                return CheckResult(
                    UNAVAILABLE,
                    (
                        "The external Ollama model list was unavailable. Check the saved origin and network access from the app.",
                    ),
                )
            return CheckResult(
                UNAVAILABLE,
                (
                    "The provider read check did not complete. Check connectivity and try again.",
                ),
            )
    if secret == "managed-subscription-login":
        return CheckResult(
            "Reference verified",
            (
                "The app can read this saved subscription reference.",
                "Runner login, account identity, usage and model readiness are unverified. Check the stored login from Docker or open the provider usage page.",
            ),
        )
    return CheckResult(UNAVAILABLE, ("Create a new subscription reference.",))

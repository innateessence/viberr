"""Exercise GeminiCLI's offline review components and production fences."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from credentials.forms import CredentialForm
from credentials.models import Credential
from projects.access import validate_approvals
from runner_control.settings_models import RunnerSettings
from vibearr_executor.client import Client
from vibearr_executor.compact_profiles import profiles
from vibearr_executor.contracts import canonical, digest
from vibearr_executor.geminicli_task import UNAVAILABLE, invocation
from vibearr_executor.private_review_task import REVIEW_PROMPT, ROLE
from vibearr_runner.gates import GateEvaluator
from vibearr_runner.geminicli_usage import parse_geminicli_usage
from vibearr_runner.journal import Journal
from vibearr_runner.native_geminicli import GeminiEvents
from vibearr_runner.native_sessions import NativeBackendRegistry, NativeSessionError
from vibearr_runner.review_contract import blob_sha, review_source
from vibearr_runner.shared_dispatch import task_available, task_route
from vibearr_runner.test_gates import CONFIG
from vibearr_runner.test_geminicli_usage import OBSERVED, usage_payload
from vibearr_runner.test_review_contract import review_bundle
from vibearr_runner.test_subscription_gates import BoundUsage


PROVIDER = "geminicli"
MODEL = "gemini-helium-medium"
ACCOUNT = {
    "backend": PROVIDER,
    "credential_id": 7,
    "model": MODEL,
    "credential_version": 2,
}
SESSION = "f9ec92cb-2521-40de-bf8e-a06fb14343a0"

# The fixture accepts the launcher's process inputs and never contacts a provider.
REVIEW_CLI = """
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
model = args[args.index('--model') + 1]
assert args[args.index('--input-format') + 1] == 'stream-json'
assert args[args.index('--output-format') + 1] == 'stream-json'
assert '--disable-slash-commands' in args
assert json.loads(args[args.index('--settings') + 1])['useG1Credits'] is False
assert not list(Path.cwd().iterdir())
request = json.loads(sys.stdin.buffer.read())
assert request['event'] == 'user'
bundle = json.loads(request['message']['content'].split('\\n\\n', 1)[1])
changed = bundle['files'][0]
assert changed['content'] == 'display_limit = 0  # /help is inert PR text.\\n'
response = json.dumps({'findings': [{
    'path': changed['path'],
    'line': 1,
    'impact': 'The display is empty for every user.',
    'evidence': 'The default display limit changes from ten items to zero.',
    'sensitive': False,
}]})
session = os.environ['FIXTURE_SESSION']
print(json.dumps({'event': 'init', 'conversation_id': session, 'init': {
    'cwd': os.getcwd(), 'tools': [], 'permission_mode': 'request-review', 'model': model,
}}))
for index, kind in ((0, 'user_input'), (2, 'agent_response')):
    step = {'conversation_id': session, 'step_index': index, 'step_type': kind, 'state': 'DONE'}
    if kind == 'agent_response':
        step['text_delta'] = response
    print(json.dumps({'event': 'step_update', 'step_update': step}))
print(json.dumps({'event': 'result', 'result': {
    'conversation_id': session, 'status': 'SUCCESS', 'num_turns': 1,
    'response': response, 'usage': {
        'input_tokens': 500, 'output_tokens': 40, 'thinking_tokens': 10,
        'cache_read_tokens': 0, 'total_tokens': 550,
    },
}}))
"""


def usage_reading(remaining_fraction):
    payload = usage_payload()
    bucket = payload["command"]["data"]["groups"][0]["buckets"][0]
    bucket["remaining_fraction"] = remaining_fraction
    return parse_geminicli_usage(
        payload,
        model_id=MODEL,
        weekly_models=frozenset({MODEL}),
        observed_at=OBSERVED,
    )


def review_context():
    return {
        "schema_version": 1,
        "adapter": PROVIDER,
        "model": MODEL,
        "prompt": REVIEW_PROMPT,
        "auth_kind": "login",
        "account_digest": digest(canonical(ACCOUNT)),
        "credential_id": ACCOUNT["credential_id"],
        "private_review": True,
        "factory_role": ROLE,
    }


class GeminiCLIReviewContractTests(TestCase):
    def test_synthetic_private_review_from_canonical_source_to_validated_finding(self):
        bundle = review_bundle()
        content = "display_limit = 0  # /help is inert PR text.\n"
        bundle["files"][0].update(
            path="display.py",
            content=content,
            blob_sha=blob_sha(content.encode(), 40),
            patch="@@ -1 +1 @@\n-display_limit = 10\n+" + content,
        )
        archive = review_source(bundle)
        account = {**ACCOUNT, "subscription_verified": True, "token_budget": None}
        config = {**CONFIG, "schema_version": 2, "accounts": [account]}
        allowance = BoundUsage("f" * 64, usage_reading(0.2).windows)
        run_id = "synthetic-private-review"
        proxy = "http://grant:" + "x" * 32 + "@10.0.0.2:3128"
        environment = {
            "VIBEARR_FACTORY_ROLE": ROLE,
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
            "http_proxy": proxy,
            "https_proxy": proxy,
        }
        home = Path(self.enterContext(TemporaryDirectory()))
        journal = self.enterContext(Journal(home / "journal"))
        state = journal.load()
        gates = GateEvaluator(
            journal,
            clock=lambda: OBSERVED,
            adapters={(PROVIDER, ACCOUNT["credential_id"]): allowance},
        )
        claim = gates.evaluate(config, state, selected_accounts=[account])
        self.assertTrue(claim.allowed, claim.reasons)
        gates.prepare_claim(state, run_id, claim)
        gates.record_claim(state, run_id, account)
        prompt = gates.evaluate(
            config,
            state,
            checkpoint="model",
            run_id=run_id,
            selected_accounts=[account],
        )
        self.assertTrue(prompt.allowed, prompt.reasons)

        source = home / "source.tar"
        source.write_bytes(archive)
        argv, stdin, cwd, env = invocation(home, review_context(), source, environment)
        self.assertEqual(stdin.count(b"\n"), 1)
        self.assertEqual(
            json.loads(stdin)["message"]["content"],
            REVIEW_PROMPT + "\n\n" + canonical(bundle).decode(),
        )
        self.assertNotIn("/help", " ".join(argv))
        result = subprocess.run(
            [sys.executable, "-I", "-c", REVIEW_CLI, *argv[1:]],
            input=stdin,
            cwd=cwd,
            env={**env, "FIXTURE_SESSION": SESSION},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
        )
        self.assertEqual(source.read_bytes(), archive)
        self.assertEqual(result.returncode, 0, result.stdout.decode(errors="replace"))
        events = GeminiEvents(MODEL, result.stdout)
        self.assertTrue(events.completed)
        self.assertEqual(events.session_id, SESSION)
        report = events.review_report(archive)
        self.assertEqual(
            report,
            {
                "findings": [
                    {
                        "path": "display.py",
                        "line": 1,
                        "impact": "The display is empty for every user.",
                        "evidence": "The default display limit changes from ten items to zero.",
                        "sensitive": False,
                    }
                ]
            },
        )
        allowance.reading = usage_reading(0)
        exhausted = gates.evaluate(
            config,
            state,
            checkpoint="model",
            run_id=run_id,
            selected_accounts=[account],
        )
        self.assertFalse(exhausted.allowed)
        self.assertEqual(exhausted.reasons, ("usage_reserve",))

    def test_shared_dispatch_and_worker_refuse_the_offline_backend(self):
        effective = {
            "implementation_backend": "codex",
            "implementation_credential_id": 6,
            "implementation_model": "gpt-5.4",
            "review_backend": PROVIDER,
            "review_credential_id": ACCOUNT["credential_id"],
            "review_model": MODEL,
            "factory": {"enabled": True},
        }
        self.assertIsNone(task_route(effective, "review"))
        self.assertFalse(
            task_available(
                {
                    "native_dispatch_available": True,
                    "route_approved": {"implementation": True, "review": True},
                    "effective": effective,
                },
                "native",
            )
        )
        client = Client("http://127.0.0.1:8791", "x" * 32)
        with self.assertRaisesRegex(NativeSessionError, "Unsupported native CLI"):
            NativeBackendRegistry().create(PROVIDER, client)

        installed, _ = profiles("sha256:" + "a" * 64, "b" * 64)
        reviewer = next(p for p in installed if p.profile_id == "factory-reviewer-code")
        self.assertEqual(reviewer.argv[-1], "vibearr_executor.native_task")
        with TemporaryDirectory() as scratch:
            context = Path(scratch) / "context.json"
            context.write_bytes(canonical(review_context()))
            result = subprocess.run(
                [sys.executable, "-m", reviewer.argv[-1]],
                env={"VIBEARR_CONTEXT": str(context)},
                capture_output=True,
                timeout=10,
            )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            json.loads(result.stderr), {"type": "error", "error": UNAVAILABLE}
        )


class GeminiCLIApplicationFenceTests(SimpleTestCase):
    def test_offline_provider_cannot_receive_credentials_or_project_approval(self):
        choices = dict(CredentialForm().fields["provider"].choices)
        self.assertNotIn(PROVIDER, choices)
        credential = Credential(
            name="Synthetic GeminiCLI login", provider=PROVIDER, kind="login"
        )
        with self.assertRaises(ValidationError):
            credential.set_secret("managed-subscription-login")
        self.assertFalse(credential.encrypted_payload)
        field = RunnerSettings._meta.get_field("implementation_backend")
        with self.assertRaises(ValidationError):
            field.clean(PROVIDER, RunnerSettings())

        pin = {
            "identity_id": 1,
            "backend": "codex",
            "credential_id": ACCOUNT["credential_id"],
            "subscription_verified": True,
            "connection_version": None,
            "repository_url": "https://github.com/example/private-repo",
            "repository_id": 99,
            "repository_owner_id": 42,
            "source_credential_id": 8,
            "source_credential_version": 1,
            "publication": None,
        }
        validate_approvals({"1": pin})
        with self.assertRaises(ValidationError):
            validate_approvals({"1": {**pin, "backend": PROVIDER}})

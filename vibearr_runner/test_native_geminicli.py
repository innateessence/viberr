"""Exercise the offline GeminiCLI transcript and protected outcome contracts."""

from copy import deepcopy
import importlib.util
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from .native_codex import AUTH_PROMPT, MAX_EVENTS, MAX_OUTPUT, auth_source
from .native_geminicli import GeminiEvents
from .native_sessions import NativeSession, NativeSessionError


SDK_AVAILABLE = importlib.util.find_spec("vibearr_executor") is not None
if SDK_AVAILABLE:
    from vibearr_executor.artifacts import result_manifest
    from vibearr_executor.contracts import canonical, digest
    from vibearr_executor.private_review_task import ANALYSIS_PROMPT, REVIEW_PROMPT

    from .native_cli import VERSIONS, NativeCLIAdapter
    from .native_conformance import FactoryNativeAdapter
    from .review_contract import review_source
    from .test_native_conformance import RecordedExecutor
    from .test_review_contract import review_bundle, review_finding


MODEL = "gemini-helium-high"
CONVERSATION = "9ec58bfd-4d67-4f5e-83a5-9d907e9c6b1f"
OTHER_CONVERSATION = "edb1c8c1-50ba-4f3f-87eb-412d0e9d47c3"
USAGE = dict(
    input_tokens=30384,
    output_tokens=4,
    thinking_tokens=0,
    cache_read_tokens=30214,
    total_tokens=30388,
)


def initialize(**changes):
    return {
        "event": "init",
        "conversation_id": CONVERSATION,
        "init": {
            "model": MODEL,
            "cwd": "/home/task/private-review",
            "permission_mode": "request-review",
            "tools": [],
            **changes,
        },
    }


def step(index, kind, **changes):
    return {
        "event": "step_update",
        "step_update": {
            "conversation_id": CONVERSATION,
            "step_index": index,
            "step_type": kind,
            "state": "DONE",
            **changes,
        },
    }


def terminal(response="Hello!\n", **changes):
    return {
        "event": "result",
        "result": {
            "conversation_id": CONVERSATION,
            "num_turns": 1,
            "status": "SUCCESS",
            "response": response,
            "usage": USAGE,
            **changes,
        },
    }


def stream(*events):
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


def response_stream(response):
    return stream(
        initialize(),
        step(0, "user_input"),
        step(2, "agent_response", text_delta=response),
        terminal(response),
    )


class GeminiEventsTests(unittest.TestCase):
    def test_single_turn_with_streamed_text_and_terminal_usage(self):
        parser = GeminiEvents(
            MODEL,
            stream(
                initialize(),
                step(0, "user_input"),
                step(2, "agent_response", state="ACTIVE", text_delta="Hel"),
                step(
                    2,
                    "agent_response",
                    text_delta="lo!\n",
                    usage=dict.fromkeys(USAGE, 2),
                ),
                step(4, "checkpoint", duration_seconds=0.53),
                terminal(duration_seconds=1.427806958),
            ),
        )
        self.assertEqual(parser.session_id, CONVERSATION)
        self.assertTrue(parser.completed)
        self.assertFalse(parser.failed)
        self.assertEqual(parser.usage, USAGE)
        self.assertEqual(parser.response, "Hello!\n")
        self.assertNotIn("Hello!", repr(parser.events))
        parser.validate_greeting()

    def test_wrong_model_session_permissions_or_tool_configuration_are_rejected(self):
        init_events = (
            initialize(model="gemini-helium-medium"),
            initialize(model=None),
            initialize(permission_mode="always-proceed"),
            initialize(tools=["run_command"]),
            initialize(agent="untrusted-agent"),
            {**initialize(), "conversation_id": "/home/task/sensitive"},
        )
        for event in init_events:
            with self.subTest(event=event), self.assertRaises(NativeSessionError):
                GeminiEvents(MODEL, stream(event))

    def test_activity_errors_and_implicit_success_are_rejected(self):
        started = step(0, "user_input")
        done = step(2, "agent_response", text_delta="Hello!\n")
        invalid = (
            (terminal(),),
            (initialize(), terminal()),
            (initialize(), started, terminal()),
            (initialize(), done, terminal()),
            (
                initialize(),
                started,
                step(2, "agent_response", state="ACTIVE", text_delta="Hello!\n"),
                terminal(),
            ),
            (initialize(), started, step(0, "user_input"), done, terminal()),
            (
                initialize(),
                started,
                step(2, "tool", tool_name="run_command"),
                done,
                terminal(),
            ),
            (
                initialize(),
                started,
                step(1, "checkpoint", subagent_info={}),
                done,
                terminal(),
            ),
            (
                initialize(),
                started,
                step(2, "agent_response", conversation_id=OTHER_CONVERSATION),
                terminal(),
            ),
            (initialize(), started, done, terminal(conversation_id=OTHER_CONVERSATION)),
            (initialize(), started, done, terminal(response="different")),
            (initialize(), started, done, terminal(error="soft denial")),
            (initialize(), started, done, terminal(num_turns=2)),
            (initialize(), started, done, terminal(), terminal()),
            (initialize(), initialize(), started, done, terminal()),
        )
        for events in invalid:
            with self.subTest(events=events), self.assertRaises(NativeSessionError):
                GeminiEvents(MODEL, stream(*events))

    def test_malformed_bytes_ambiguous_json_and_oversized_output_are_rejected(self):
        success = response_stream("Hello!\n")
        for content in (
            success[:-1],
            success + b"\n",
            success + b"Error: permission denied by the tool policy\n",
            b"private authentication diagnostic\n" + success,
            b'{"event":"init","event":"result"}\n',
            b'{"event":"result","result":{"conversation_id":"","num_turns":0,"status":"ERROR",'
            b'"usage":{"input_tokens":0,"input_tokens":1}}}\n',
            b"\xff\n",
            b"x" * (MAX_OUTPUT + 1),
            b"{}\n" * (MAX_EVENTS + 1),
        ):
            with self.assertRaises(NativeSessionError) as error:
                GeminiEvents(MODEL, content)
            self.assertNotIn("private authentication diagnostic", str(error.exception))
            self.assertNotIn(
                "permission denied by the tool policy", str(error.exception)
            )

    def test_invalid_usage_is_not_converted_to_zero(self):
        for usage in (
            None,
            {"input_tokens": 1},
            {**USAGE, "input_tokens": True},
            {**USAGE, "input_tokens": -1},
            {**USAGE, "input_tokens": float("nan")},
            {**USAGE, "input_tokens": 2**63},
            {**USAGE, "extra": 1},
        ):
            with self.subTest(usage=usage), self.assertRaises(NativeSessionError):
                GeminiEvents(
                    MODEL,
                    stream(
                        initialize(),
                        step(0, "user_input"),
                        step(2, "agent_response", text_delta="Hello!\n"),
                        terminal(usage=usage),
                    ),
                )

    def test_failed_result_and_incomplete_stream_never_succeed(self):
        for status, error, expected in (
            ("ERROR", "resource_exhausted private-credential-value", "allowance"),
            ("ERROR", "authentication required private-credential-value", "login"),
            ("CANCELED", "private-credential-value", "unsuccessful"),
            ("INTERRUPTED", "private-credential-value", "unsuccessful"),
        ):
            with self.subTest(status=status, error=error):
                parser = GeminiEvents(
                    MODEL,
                    stream(
                        terminal(
                            "",
                            status=status,
                            error=error,
                            conversation_id="",
                            num_turns=0,
                        )
                    ),
                )
                self.assertTrue(parser.failed)
                self.assertFalse(parser.completed)
                self.assertIn(expected, parser.failure_reason)
                self.assertNotIn("private-credential-value", repr(parser.events))
        incomplete = GeminiEvents(MODEL, stream(initialize(), step(0, "user_input")))
        self.assertFalse(incomplete.completed)

    def test_probe_rejects_a_greeting_with_extra_text(self):
        parser = GeminiEvents(
            MODEL, response_stream("Hello! Extra diagnostic payload.")
        )
        with self.assertRaisesRegex(NativeSessionError, "invalid greeting") as error:
            parser.validate_greeting()
        self.assertNotIn("Extra diagnostic payload", str(error.exception))


@unittest.skipUnless(SDK_AVAILABLE, "The native executor SDK is not installed.")
class GeminiOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.client = RecordedExecutor()
        self.source = review_source(review_bundle())
        self.client.source = self.client.exported = self.source
        versions = patch.dict(VERSIONS, {"geminicli": "1.6.3"})
        versions.start()
        self.addCleanup(versions.stop)
        self.adapter = NativeCLIAdapter(self.client, "geminicli")

    def prepared_session(self, *, prompt=None, role="reviewer-code"):
        profile = self.client.profiles["reviewer-code"]
        account = {
            "backend": "geminicli",
            "model": MODEL,
            "credential_id": 1,
            "credential_version": 1,
        }
        context = self.adapter.context(
            account, prompt or REVIEW_PROMPT, "login", factory_role=role
        )
        manifest = {
            "run_id": CONVERSATION,
            "operation_id": str(uuid4()),
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "source_digest": digest(self.source),
            "context_digest": digest(canonical(context)),
        }
        self.client.prepare(manifest)
        return NativeSession.from_data(
            {
                "adapter": "geminicli",
                "agent_version": "1.6.3",
                "auth_kind": "login",
                "account": account,
                "manifest": manifest,
                "image_digest": self.client.image,
                "runtime_binding_digest": self.client.binding,
                "execution_identity": self.client.identity(),
            }
        )

    def complete(self, session, response, **receipt_changes):
        self.client.content = response_stream(response)
        self.client.complete(session.manifest["operation_id"])
        self.client.receipt.update(
            log_bytes=len(self.client.content), **receipt_changes
        )

    def test_private_review_returns_validated_findings_with_protected_receipt(self):
        findings = {"findings": [review_finding()]}
        session = self.prepared_session()
        role = FactoryNativeAdapter(
            self.adapter, "reviewer-code", self.client.capabilities()
        )
        self.complete(session, json.dumps(findings))
        outcome = role.outcome(session, self.source)
        self.assertTrue(outcome["successful"])
        self.assertEqual(outcome["usage"], USAGE)
        self.assertEqual(outcome["role_result"], findings)
        self.assertEqual(outcome["source"], self.source)
        self.assertNotIn(findings["findings"][0]["evidence"], repr(outcome["events"]))

    def test_receipt_and_exit_flags_must_match_reported_success(self):
        session = self.prepared_session()
        for changes in (
            {"exit_code": 1},
            {"canceled": True},
            {"timed_out": True},
            {"log_truncated": True},
            {"export_error": "worker result unavailable"},
        ):
            with self.subTest(changes=changes):
                self.complete(session, '{"findings":[]}', **changes)
                self.assertFalse(
                    self.adapter.outcome(session, self.source)["successful"]
                )
        for changes in (
            {"terminated": False},
            {"log_digest": "0" * 64},
            {"log_bytes": 0},
        ):
            with self.subTest(changes=changes), self.assertRaises(NativeSessionError):
                self.complete(session, '{"findings":[]}')
                self.client.receipt.update(changes)
                self.adapter.outcome(session, self.source)

    def test_stale_worker_or_changed_source_cannot_publish_private_review(self):
        session = self.prepared_session()
        self.complete(session, '{"findings":[]}')
        receipt = deepcopy(self.client.receipt)
        self.client.receipt["execution_identity"]["worker_boot"] = CONVERSATION
        with self.assertRaisesRegex(NativeSessionError, "execution receipt"):
            self.adapter.outcome(session, self.source)
        self.client.receipt = receipt
        self.client.exported = self.source + b"\0" * 512
        self.client.receipt["artifact"] = result_manifest(
            self.source, self.client.exported
        )
        with self.assertRaisesRegex(NativeSessionError, "protected export"):
            self.adapter.outcome(session, self.source)

    def test_review_response_must_be_json_and_match_the_pinned_source(self):
        session = self.prepared_session()
        for response in (
            '{"findings":[],"findings":[]}',
            '```json\n{"findings":[]}\n```',
            json.dumps({"findings": [review_finding(line=8)]}),
            json.dumps(
                {
                    "findings": [
                        review_finding(
                            evidence="API key sk-ant-private-secret-placeholder"
                        )
                    ]
                }
            ),
        ):
            with (
                self.subTest(response=response),
                self.assertRaisesRegex(NativeSessionError, "invalid or unsafe"),
            ):
                self.complete(session, response)
                self.adapter.outcome(session, self.source)

    def test_only_fixed_probe_and_private_review_contexts_are_accepted(self):
        session = self.prepared_session(prompt=ANALYSIS_PROMPT)
        self.complete(session, '{"findings":[]}')
        with self.assertRaisesRegex(
            NativeSessionError, "fixed probe or private review context"
        ):
            self.adapter.outcome(session, self.source)
        self.source = self.client.source = self.client.exported = auth_source()
        session = self.prepared_session(prompt=AUTH_PROMPT, role=None)
        self.complete(session, "Hi there!\n")
        self.assertTrue(self.adapter.outcome(session, self.source)["successful"])
        self.complete(session, "Hi there! Extra diagnostic payload.")
        with self.assertRaisesRegex(NativeSessionError, "invalid greeting"):
            self.adapter.outcome(session, self.source)

import copy
import json
import unittest
from uuid import uuid4

from viberr_runner.factory_contract import (
    FactoryContractError,
    artifact_document,
    repair_limit,
    validate_artifact,
    validate_reference_receipts,
    validate_role_intent,
)
from viberr_runner.factory_roles import prompt


def artifact(role="intake"):
    payloads = {
        "intake": {
            "verdict": "accept",
            "scope": "Requested work",
            "criteria": ["Works"],
            "risk": "low",
            "surfaces": [],
            "rationale": "Clear request",
            "questions": [],
        },
        "specification": {
            "scope": "Requested work",
            "criteria": [{"id": "works", "description": "Works"}],
            "verification": ["Run a real check"],
            "exclusions": [],
        },
        "build": {
            "summary": "Changed requested behavior",
            "criteria": {"works": "Implemented"},
        },
        "routing": {
            "risk": "medium",
            "surfaces": ["ui"],
            "required_reviewers": ["reviewer-code", "reviewer-ui", "reviewer-ux"],
            "rule_digest": "a" * 64,
        },
        "checks": {"validation_id": str(uuid4()), "state": "failed"},
        "reviewer-code": {
            "verdict": "changes",
            "findings": [
                {
                    "id": "missing-case",
                    "summary": "Missing case",
                    "evidence": ["file.py:10"],
                    "criterion_ids": ["works"],
                }
            ],
            "coverage": ["works"],
        },
        "decision": {
            "verdict": "unresolved",
            "rationale": "Review needs changes",
            "artifact_ids": [str(uuid4())],
        },
    }
    value = {
        "run_id": str(uuid4()),
        "operation_id": str(uuid4()),
        "role": role,
        "round": 1,
        "context_id": str(uuid4()),
        "context_digest": "a" * 64,
        "specification_id": (
            None if role in {"intake", "specification"} else str(uuid4())
        ),
        "specification_digest": "" if role in {"intake", "specification"} else "a" * 64,
        "source_digest": "b" * 64,
        "tree_sha": "c" * 40,
        "base_sha": "d" * 40,
        "head_sha": "",
        "configuration_digest": "e" * 64,
        "payload": payloads[role],
    }
    if role not in {"checks", "routing"}:
        value["execution"] = {
            "intent_id": str(uuid4()),
            "result_id": str(uuid4()),
            "adapter": "codex",
            "model": "configured-model",
            "agent_version": "pinned-cli",
            "session_id": "session-1",
            "operation_id": str(uuid4()),
            "execution_identity": {
                "runtime": "compose-slot-v2",
                "protocol_version": 2,
                "instance_id": str(uuid4()),
                "worker_boot": str(uuid4()),
                "binding_digest": "a" * 64,
            },
            "input_source_digest": "b" * 64,
            "input_digest": "a" * 64,
            "prompt_digest": "f" * 64,
            "started_at": 1.0,
            "ended_at": 2.0,
        }
    return artifact_document(**value)


class FactoryContractTests(unittest.TestCase):
    def test_only_ready_decisions_accept_bounded_pending_verification(self):
        valid = artifact("decision")
        valid["payload"].update(verdict="ready", pending_verification=["device", "ci"])
        self.assertEqual(validate_artifact(valid), valid)
        for change in (
            {"pending_verification": ["@private-account"]},
            {"pending_verification": ["device", "device"]},
            {"pending_verification": None},
            {"verdict": "unresolved"},
            {"new_field": "unexpected"},
        ):
            value = copy.deepcopy(valid)
            value["payload"].update(change)
            with self.subTest(change=change), self.assertRaises(FactoryContractError):
                validate_artifact(value)

    def test_publication_scope_accepts_only_bounded_choices_from_accepted_intake(self):
        publication = {
            "action": "fix",
            "area": "protocol",
            "pending_verification": ["device"],
        }
        original = artifact()
        original["payload"]["publication"] = publication
        self.assertEqual(validate_artifact(original), original)
        for change in (
            {"action": "Fixes #99"},
            {"area": "@maintainers"},
            {"pending_verification": ["device", "device"]},
            {"pending_verification": ["https://example.invalid/private"]},
            {"title": "Opaque secret"},
        ):
            value = copy.deepcopy(original)
            value["payload"]["publication"].update(change)
            with self.subTest(change=change), self.assertRaises(FactoryContractError):
                validate_artifact(value)
        original["payload"]["verdict"] = "reject"
        with self.assertRaises(FactoryContractError):
            validate_artifact(original)

    def test_intake_reference_receipts_bind_ordered_approved_ids(self):
        urls = ["https://docs.example.net/device", "https://docs.example.net/layout"]
        first = {"url": urls[0], "sha256": "a" * 64, "text_sha256": "b" * 64}
        second = {"url": urls[1], "sha256": "c" * 64, "text_sha256": "d" * 64}
        accepted = {"verdict": "accept", "required_references": [2, 1]}
        validate_reference_receipts(
            urls, {**accepted, "documentation": [second, first]}
        )
        validate_reference_receipts([], {"verdict": "accept"})
        validate_reference_receipts(
            urls, {"verdict": "accept", "required_references": []}
        )
        for malformed in (
            accepted,
            {**accepted, "documentation": [first, second]},
            {**accepted, "documentation": [second]},
            {**accepted, "documentation": [second, {**first, "text": "Raw page text"}]},
            {**accepted, "documentation": [second, {**first, "sha256": "A" * 64}]},
            {
                **accepted,
                "required_references": [True, 1],
                "documentation": [first, first],
            },
            {
                **accepted,
                "required_references": [1, 1],
                "documentation": [first, first],
            },
            {**accepted, "verdict": "reject", "documentation": [second, first]},
        ):
            with (
                self.subTest(malformed=malformed),
                self.assertRaises(FactoryContractError),
            ):
                validate_reference_receipts(urls, malformed)

    def test_existing_issue_intake_reviews_triage_as_untrusted_context(self):
        assessment = {"recommendation": "suitable", "reason": "Clear issue scope."}
        context = {"source": {"assessment": assessment}}
        configuration = {"roles": {"intake": {}}}
        instructions, _, _ = prompt("intake", context, configuration, issue_fix=True)
        self.assertIn("Independently verify the requested scope", instructions)
        _, task_data = instructions.split("Quoted task data: ")
        self.assertEqual(
            json.loads(task_data)["context"]["source"]["assessment"], assessment
        )

    def test_role_payloads_preserve_actual_nonpassing_outcomes(self):
        for role in (
            "intake",
            "specification",
            "build",
            "routing",
            "checks",
            "reviewer-code",
            "decision",
        ):
            with self.subTest(role=role):
                value = artifact(role)
                self.assertEqual(validate_artifact(value), value)

    def test_validated_documents_are_copies(self):
        value = artifact()
        saved = validate_artifact(value)
        value["payload"]["scope"] = "Changed afterwards"
        self.assertEqual(saved["payload"]["scope"], "Requested work")

    def test_code_review_cannot_be_removed(self):
        value = artifact("routing")
        value["payload"]["required_reviewers"] = ["reviewer-ui"]
        with self.assertRaises(FactoryContractError):
            validate_artifact(value)

    def test_dispatch_role_and_round_are_bounded(self):
        value = {
            "role": "reviewer-code",
            "round": 1,
            "prompt_digest": "a" * 64,
            "input_digest": "b" * 64,
        }
        self.assertEqual(validate_role_intent(value), value)
        for change in (
            {"role": "checks"},
            {"round": True},
            {"prompt_digest": "unknown"},
            {"extra": True},
        ):
            with self.subTest(change=change), self.assertRaises(FactoryContractError):
                validate_role_intent({**value, **change})

    def test_native_execution_requires_original_worker_identity(self):
        value = artifact()
        value["execution"]["execution_identity"] = None
        with self.assertRaises(FactoryContractError):
            validate_artifact(value)

    def test_execution_timestamps_reject_huge_integers_without_overflow(self):
        for key in ("started_at", "ended_at"):
            value = artifact()
            value["execution"][key] = 10**1000
            with self.subTest(key=key), self.assertRaises(FactoryContractError):
                validate_artifact(value)

    def test_bound_dispatch_preserves_specification_identity(self):
        value = {
            "role": "build",
            "round": 1,
            "prompt_digest": "a" * 64,
            "input_digest": "b" * 64,
            "specification_id": str(uuid4()),
            "specification_digest": "c" * 64,
        }
        self.assertEqual(validate_role_intent(value), value)
        for change in (
            {"specification_id": "invalid"},
            {"specification_digest": "invalid"},
            {"specification_id": None},
        ):
            with self.subTest(change=change), self.assertRaises(FactoryContractError):
                validate_role_intent({**value, **change})
        value.pop("specification_id")
        with self.assertRaises(FactoryContractError):
            validate_role_intent(value)

    def test_bootstrap_dispatch_preserves_explicit_unbound_specification(self):
        value = {
            "role": "intake",
            "round": 1,
            "prompt_digest": "a" * 64,
            "input_digest": "b" * 64,
            "specification_id": None,
            "specification_digest": "",
        }
        self.assertEqual(validate_role_intent(value), value)

    def test_duplicate_criterion_ids_are_rejected(self):
        value = artifact("specification")
        value["payload"]["criteria"] *= 2
        with self.assertRaises(FactoryContractError):
            validate_artifact(value)

    def test_intake_needs_information_requires_a_question(self):
        value = artifact()
        value["payload"].update(verdict="needs_info", questions=[])
        with self.assertRaises(FactoryContractError):
            validate_artifact(value)

    def test_unknown_envelope_fields_and_nonfinite_numbers_are_rejected(self):
        original = artifact()
        for change in (
            {"arbitrary": True},
            {"round": float("nan")},
            {"round": float("inf")},
        ):
            with self.subTest(change=change), self.assertRaises(FactoryContractError):
                validate_artifact({**copy.deepcopy(original), **change})


class FactoryRepairLimitTests(unittest.TestCase):
    def test_frozen_factory_limit_caps_the_policy(self):
        for configured in (0, 1, 2):
            with self.subTest(configured=configured):
                snapshot = {
                    "effective": {
                        "factory": {"enabled": True, "max_repairs": configured}
                    }
                }
                self.assertEqual(repair_limit(snapshot, 2), configured)

    def test_policy_and_absolute_ceiling_still_apply(self):
        snapshot = {"effective": {"factory": {"enabled": True, "max_repairs": 10}}}
        self.assertEqual(repair_limit(snapshot, 1), 1)
        self.assertEqual(repair_limit(snapshot, 10), 2)

    def test_historical_snapshots_without_factory_limits_keep_policy(self):
        self.assertEqual(repair_limit({}, 1), 1)
        self.assertEqual(
            repair_limit({"effective": {"factory": {"enabled": True}}}, 2), 2
        )

    def test_invalid_frozen_limit_fails_closed(self):
        for configured in (True, -1, 11, "0", None):
            with self.subTest(configured=configured):
                snapshot = {
                    "effective": {
                        "factory": {"enabled": True, "max_repairs": configured}
                    }
                }
                with self.assertRaises(FactoryContractError):
                    repair_limit(snapshot, 2)

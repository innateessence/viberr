from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

from viberr_runner.delivery import DeliveryError
from viberr_runner.factory_delivery import factory_delivery_barrier
from viberr_runner.native_contract import digest
from viberr_runner.policy import ExecutionPolicy
from viberr_runner.test_factory_delivery import review_chain
from viberr_runner.test_runtime import ServerCase


class FactoryArtifactReadbackTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.records, binding = review_chain()
        snapshot = {"effective": {"factory": {"enabled": True}}}
        specification = {
            "role": "specification",
            "context_id": binding["context_id"],
            "payload": {"criteria": ["Criterion"]},
        }
        specification_id = str(uuid4())
        self.specification = {
            "id": specification_id,
            "document": specification,
            "digest": digest(specification),
        }
        plan = {
            "factory_specification_id": specification_id,
            "factory_specification_digest": digest(specification),
        }
        self.plan = {
            "id": binding["specification_id"],
            "document": plan,
            "digest": digest(plan),
        }
        binding.update(
            configuration_digest=digest(snapshot), specification_digest=digest(plan)
        )
        for entry in self.records:
            entry["document"].update(binding)
            entry.update(
                {
                    key: entry["document"][key]
                    for key in ("role", "round", "context_id", "specification_id")
                }
            )
            entry["digest"] = digest(entry["document"])
        self.summaries = [
            {key: value for key, value in entry.items() if key != "document"}
            for entry in self.records
        ]
        self.host = SimpleNamespace(
            run_id=binding["run_id"],
            policy=ExecutionPolicy(),
            snapshot=snapshot,
            native={
                "context": {
                    "id": binding["context_id"],
                    "digest": binding["context_digest"],
                },
                "candidate": {
                    "source_digest": binding["source_digest"],
                    "workspace": {
                        "tree_sha": binding["tree_sha"],
                        "base_revision": binding["base_sha"],
                        "commit_sha": binding["head_sha"],
                    },
                },
            },
            client=self.client,
        )
        self.run_path = f"/api/v1/runner/runs/{self.host.run_id}/"
        self.artifacts_path = self.run_path + "factory/artifacts/"

    def serve_readback(self):
        responses = self.server.responses
        responses[self.run_path] = (200, {"run": {"plan_reference": self.plan["id"]}})
        responses[f"{self.run_path}plans/{self.plan['id']}/"] = (
            200,
            {"plan": self.plan},
        )
        for entry in [self.specification, *self.records]:
            responses[f"{self.artifacts_path}{entry['id']}/"] = (
                200,
                {"artifact": entry},
            )
        after = 0
        for start in range(0, len(self.summaries), 10):
            page = self.summaries[start : start + 10]
            has_more = start + len(page) < len(self.summaries)
            responses[f"{self.artifacts_path}?after={after}"] = (
                200,
                {
                    "artifacts": page,
                    "has_more": has_more,
                    "next_after": page[-1]["sequence"] if has_more else None,
                },
            )
            after = page[-1]["sequence"]

    def check(self):
        self.serve_readback()
        return factory_delivery_barrier(self.host)

    def test_delivery_fetches_verified_details_instead_of_trusting_summaries(self):
        self.assertEqual(self.check()["decision_id"], self.records[-1]["id"])
        self.assertIn(("GET", self.artifacts_path + "?after=0"), self.server.calls)
        self.assertEqual(
            sum(
                path.startswith(self.artifacts_path) and "?" not in path
                for _, path in self.server.calls
            ),
            6,
        )

    def test_changed_document_digest_blocks_publication(self):
        self.records[-2]["document"]["payload"]["coverage"] = []
        with self.assertRaises(DeliveryError):
            self.check()

    def test_summary_digest_must_match_exact_detail(self):
        self.summaries[-2]["digest"] = "1" * 64
        with self.assertRaises(DeliveryError):
            self.check()

    def test_summary_role_cannot_hide_a_newer_build(self):
        self.summaries[-2]["role"] = "decision"
        with self.assertRaises(DeliveryError):
            self.check()

    def test_presentation_only_details_cannot_authorize_publication(self):
        self.records[-2]["presentation_only"] = True
        with self.assertRaises(DeliveryError):
            self.check()

    def test_changed_current_plan_digest_blocks_publication(self):
        self.plan["document"]["factory_specification_digest"] = "1" * 64
        with self.assertRaises(DeliveryError):
            self.check()

    def test_later_round_is_selected_across_multiple_pages(self):
        original = deepcopy(self.records)
        for number in (2, 3):
            mapping = {entry["id"]: str(uuid4()) for entry in original}
            for entry in deepcopy(original):
                entry.update(
                    id=mapping[entry["id"]],
                    sequence=len(self.records) + 1,
                    round=number,
                )
                entry["document"]["round"] = number
                if entry["role"] == "decision":
                    entry["document"]["payload"]["artifact_ids"] = [
                        mapping[value]
                        for value in entry["document"]["payload"]["artifact_ids"]
                    ]
                entry["digest"] = digest(entry["document"])
                self.records.append(entry)
        self.summaries = [
            {key: value for key, value in entry.items() if key != "document"}
            for entry in self.records
        ]
        self.assertEqual(self.check()["round"], 3)
        self.assertEqual(
            [
                call
                for call in self.server.calls
                if call[1].startswith(self.artifacts_path + "?")
            ],
            [
                ("GET", self.artifacts_path + "?after=0"),
                ("GET", self.artifacts_path + "?after=10"),
            ],
        )

    def test_repeated_cursor_cannot_truncate_newer_evidence(self):
        self.serve_readback()
        self.server.responses[self.artifacts_path + "?after=0"] = (
            200,
            {"artifacts": self.summaries, "has_more": True, "next_after": 0},
        )
        with self.assertRaises(DeliveryError):
            factory_delivery_barrier(self.host)

from uuid import uuid4

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from viberr_runner.automatic import ENVIRONMENT_BLOCKED
from viberr_runner.factory_contract import artifact_document
from viberr_runner.native_contract import digest
from work_queue.models import QueueItem

from .automatic_presentation import project_pass_details
from .factory_models import FactoryArtifact
from .models import ContextSnapshot, Run, RunEvidence, RunnerIdentity


class ProjectCheckPresentationTests(SimpleTestCase):
    def test_output_check_shows_observed_output_instead_of_zero_suite_counts(self):
        counts = {"tests": 0, "skipped": 0, "failures": 0, "errors": 0, "issues": 0}
        output_check = {
            "exit_code": 0,
            "evidence_count": 1,
            "counts": counts,
            "behavior": None,
            "controls": [],
        }
        lint_check = {**output_check, "exit_code": 1, "counts": {**counts, "issues": 2}}
        verification = project_pass_details(
            {
                "state": "failed",
                "purpose": "independent",
                "project_verification": {"checks": [output_check, lint_check]},
            },
            reason="",
        )
        response = render_to_string(
            "runner_control/_automatic_checks.html",
            {"automatic_check_summary": {"passes": [verification]}},
        )
        self.assertEqual(response.count("Observed outputs 1"), 1)
        self.assertNotIn(
            "Tests 0 · Skipped 0 · Failures 0 · Errors 0 · Issues 0", response
        )
        self.assertIn("Issues 2", response)
        self.assertIn("Exit 1", response)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class AutomaticChecksHistoryTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(
            name="Adaptive project",
            repository_url="https://github.com/example/adaptive",
            validation_profile=ValidationChecks.AUTOMATIC,
        )
        self.item = QueueItem.objects.create(
            project=self.project,
            title="Repair widget checks",
            status="failed",
            finished_at=timezone.now(),
        )
        runner = RunnerIdentity.objects.create(
            name="fixture-runner", enabled=False, token_digest="d" * 64
        )
        self.run = Run.objects.create(
            runner=runner,
            item=self.item,
            state=Run.State.COMPLETED,
            stage=Run.Stage.FINISHED,
            finished_at=timezone.now(),
            result_status="failed",
            native_status={"validation_status": "failed"},
            configuration_snapshot={
                "execution_kind": "native",
                "fix_intent": "private",
                "execution_policy": {"validation_profile": ValidationChecks.AUTOMATIC},
            },
        )
        self.detail_url = reverse("runner_plan_detail", args=[self.run.pk])

    def evidence(self, kind, **payload):
        return RunEvidence.objects.create(
            run=self.run,
            operation_id=uuid4(),
            kind=kind,
            payload=payload,
        )

    def validation(self, report, **extra):
        binding = extra.pop("automatic", {"plan_digest": "b" * 64})
        return self.evidence(
            "native_validation",
            automatic=binding,
            source_digest="a" * 64,
            automatic_checks=report,
            **extra,
        )

    def failed_report(self, arg="--watch", reason="Expected delay was 2 seconds."):
        return {
            "schema_version": 1,
            "source_digest": "a" * 64,
            "plan_digest": "b" * 64,
            "state": "failed",
            "reason": "A required check failed.",
            "tools": [{"name": "node", "version": "22.17.0", "sha256": "c" * 64}],
            "checks": [
                {
                    "cwd": "services/watch",
                    "argv": ["${TOOLS}/bin/node", "--test", arg],
                    "state": "failed",
                    "exit_code": 1,
                    "evidence": [],
                    "reason": reason,
                }
            ],
        }

    def test_history_shows_latest_automatic_report_with_redacted_escaped_arguments(
        self,
    ):
        credential = Credential(name="Fixture", kind="token")
        credential.set_secret("history-fixture-secret")
        credential.save()
        self.validation(self.failed_report(arg="--prior-attempt"))
        self.validation(self.failed_report(arg="<svg> history-fixture-secret"))

        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(history, self.detail_url + "#automatic-checks")
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Detected tools")
        self.assertContains(response, "22.17.0")
        self.assertContains(response, "services/watch")
        self.assertContains(response, "Failed · exit 1")
        self.assertContains(response, "Expected delay was 2 seconds.")
        self.assertContains(response, "&lt;svg&gt; [redacted]")
        self.assertNotContains(response, "<svg> history")
        self.assertNotContains(response, "history-fixture-secret")
        self.assertNotContains(response, "--prior-attempt")
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_invalid_or_superseded_report_cannot_be_displayed(self):
        report = self.failed_report(arg="--withheld-argument")
        self.validation({**report, "source_digest": "e" * 64})
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Saved check evidence is unavailable.")
        self.assertNotContains(response, "--withheld-argument")

        self.validation(report)
        self.evidence("native_workspace", source_digest="f" * 64)
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Waiting for checks on the current candidate.")
        self.assertNotContains(response, "--withheld-argument")

    def test_builder_pass_requires_independent_verification_in_history(self):
        report = self.failed_report()
        report.update(state="passed")
        report.pop("reason")
        report["checks"][0].update(
            state="passed",
            exit_code=0,
            evidence=[
                {
                    "kind": "junit",
                    "path": "scratch/watch.xml",
                    "sha256": "d" * 64,
                    "bytes": 150,
                    "tests": 1,
                    "skipped": 0,
                    "failures": 0,
                    "errors": 0,
                }
            ],
        )
        report["checks"][0].pop("reason")
        self.validation(report, purpose="builder")
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Builder checks")
        self.assertContains(response, "Independent verification is still required")

        self.validation(report, purpose="independent")
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Independent verification")
        self.assertNotContains(response, "Independent verification is still required")

    def test_same_source_at_a_different_commit_supersedes_builder_report(self):
        saved = self.validation(self.failed_report(), purpose="builder")
        saved.payload["automatic"]["commit_sha"] = "a" * 40
        saved.save(update_fields=["payload"])
        self.evidence(
            "native_workspace",
            source_digest=saved.payload["source_digest"],
            workspace={"commit_sha": "b" * 40},
        )
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Waiting for checks on the current candidate.")
        self.assertNotContains(response, "Builder checks")

    def test_current_independent_pass_survives_a_review_heartbeat(self):
        Run.objects.filter(pk=self.run.pk).update(
            native_status={"validation_status": "not_started"}
        )
        commit, tree = "d" * 40, "e" * 40
        workspace = {"commit_sha": commit, "tree_sha": tree}
        self.evidence("native_workspace", source_digest="a" * 64, workspace=workspace)
        self.validation(
            None,
            purpose="builder",
            state="passed",
            tree_sha=tree,
            automatic={"plan_digest": "b" * 64, "commit_sha": commit},
        )
        history = self.client.get(reverse("runner_plan_history"))
        self.assertEqual(
            history.context["runs"][0].native_status["validation_status"], "not_started"
        )
        self.validation(
            None,
            purpose="independent",
            state="passed",
            tree_sha=tree,
            automatic={"plan_digest": "b" * 64, "commit_sha": commit},
        )
        history = self.client.get(reverse("runner_plan_history"))
        self.assertEqual(
            history.context["runs"][0].native_status["validation_status"], "passed"
        )
        self.evidence(
            "native_workspace",
            source_digest="a" * 64,
            workspace={**workspace, "commit_sha": "f" * 40},
        )
        history = self.client.get(reverse("runner_plan_history"))
        self.assertEqual(
            history.context["runs"][0].native_status["validation_status"], "not_started"
        )

    def test_saved_setup_blocker_is_visible_before_checks_run(self):
        blocker = "The required package origin is unavailable."
        for state, label in (("waiting", "Waiting"), ("failed", "Failed")):
            with self.subTest(state=state):
                self.validation(None, state=state, automatic_blocker=blocker)
                response = self.client.get(self.detail_url)
                self.assertEqual(
                    response.context["automatic_check_summary"]["state"], state
                )
                self.assertContains(response, blocker)
                self.assertContains(response, f">{label}</span>")
                self.assertNotContains(response, "Verification commands")

        self.validation(None, state="passed", automatic_blocker=blocker)
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Saved check evidence is unavailable.")
        self.assertNotContains(response, blocker)

    def save_automatic_intake_plan(self):
        context = ContextSnapshot.objects.create(
            run=self.run,
            operation_id=uuid4(),
            sequence=1,
            digest="a" * 64,
            document={"execution_kind": "native"},
            inspected_base_commit="b" * 40,
            resolved_base_branch="main",
            discussion_digest="c" * 64,
        )
        operation_id = uuid4()
        document = artifact_document(
            run_id=str(self.run.pk),
            operation_id=str(operation_id),
            role="intake",
            round=1,
            context_id=str(context.pk),
            context_digest=context.digest,
            specification_id=None,
            specification_digest="",
            source_digest="d" * 64,
            tree_sha="e" * 40,
            base_sha="b" * 40,
            head_sha="",
            configuration_digest=digest(self.run.configuration_snapshot),
            execution={
                "intent_id": str(uuid4()),
                "result_id": str(uuid4()),
                "adapter": "codex",
                "model": "fixture-model",
                "agent_version": "fixture-cli",
                "session_id": str(uuid4()),
                "operation_id": str(uuid4()),
                "execution_identity": {
                    "runtime": "compose-slot-v2",
                    "protocol_version": 2,
                    "instance_id": str(uuid4()),
                    "worker_boot": str(uuid4()),
                    "binding_digest": "6" * 64,
                },
                "input_source_digest": "7" * 64,
                "input_digest": "8" * 64,
                "prompt_digest": "9" * 64,
                "started_at": 10.0,
                "ended_at": 12.5,
            },
            payload={
                "verdict": "accept",
                "scope": "Exercise widget tests",
                "criteria": ["Required tests run offline"],
                "rationale": "The existing suite covers the change.",
                "risk": "low",
                "surfaces": ["security"],
                "questions": [],
                "automatic_checks": {
                    "schema_version": 1,
                    "inputs": [{"path": "package.json", "sha256": ""}],
                    "packages": [],
                    "tools": [{"name": "node", "version": "22.17.0"}],
                    "checks": [
                        {
                            "cwd": "services/watch",
                            "argv": [
                                "${TOOLS}/bin/node",
                                "--test",
                                "<svg> history-fixture-secret",
                            ],
                            "evidence": [
                                {"kind": "junit", "path": "scratch/tests.xml"}
                            ],
                        }
                    ],
                },
            },
        )
        FactoryArtifact.objects.create(
            run=self.run,
            context=context,
            operation_id=operation_id,
            sequence=1,
            role="intake",
            round=1,
            document=document,
            digest=digest(document),
            reason="Automatic browser history fixture",
        )
        Run.objects.filter(pk=self.run.pk).update(context_reference=str(context.pk))
        return context

    def test_history_shows_only_the_current_accepted_plan_before_verification(self):
        credential = Credential(name="Fixture", kind="token")
        credential.set_secret("history-fixture-secret")
        credential.save()
        self.save_automatic_intake_plan()

        response = self.client.get(self.detail_url)
        self.assertContains(response, "Planned tools")
        self.assertContains(response, "22.17.0")
        self.assertContains(response, "Planned verification commands")
        self.assertContains(response, "No command results were recorded.")
        self.assertContains(response, "&lt;svg&gt; [redacted]")
        self.assertNotContains(response, "history-fixture-secret")

        self.validation(None, state="failed", automatic_blocker="No worker receipt.")
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Planned verification commands")
        self.assertContains(response, "No worker receipt.")

        Run.objects.filter(pk=self.run.pk).update(context_reference=str(uuid4()))
        response = self.client.get(self.detail_url)
        self.assertNotContains(response, "Planned verification commands")

    def test_missing_inputs_with_zero_repairs_show_a_redacted_failure_and_plan(self):
        credential = Credential(name="Fixture", kind="token")
        credential.set_secret("history-fixture-secret")
        credential.save()
        context = self.save_automatic_intake_plan()
        snapshot = self.run.configuration_snapshot
        snapshot["execution_policy"]["repair_limit"] = 0
        Run.objects.filter(pk=self.run.pk).update(
            configuration_snapshot=snapshot,
            native_status={"validation_status": "not_started", "repair_count": 0},
        )
        self.validation(self.failed_report(arg="--older-candidate"))
        self.evidence(
            "native_workspace",
            context_id=str(context.pk),
            attempt=0,
            source_digest="e" * 64,
            workspace={"commit_sha": "c" * 40},
            missing_automatic_inputs=["services/<svg>-history-fixture-secret.sh"],
        )
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Verification pre-check")
        self.assertContains(response, ">Failed</span>")
        self.assertContains(response, "services/&lt;svg&gt;-[redacted].sh", count=1)
        self.assertContains(response, "Planned verification commands")
        self.assertContains(response, "No command results were recorded.")
        self.assertNotContains(response, "history-fixture-secret")
        self.assertNotContains(response, "--older-candidate")
        history = self.client.get(reverse("runner_plan_history"))
        self.assertEqual(
            history.context["runs"][0].native_status["validation_status"], "failed"
        )

    def test_missing_inputs_are_shown_only_for_the_current_unapproved_candidate(self):
        context_id = str(self.save_automatic_intake_plan().pk)
        self.evidence(
            "native_workspace",
            context_id=context_id,
            attempt=0,
            source_digest="a" * 64,
            workspace={"commit_sha": "b" * 40},
            missing_automatic_inputs=["old-verify.sh"],
        )
        self.assertContains(self.client.get(self.detail_url), "old-verify.sh")
        defaults = {
            "context_reference": context_id,
            "native_status": {"repair_count": 0},
            "result_status": QueueItem.Status.FAILED,
        }
        for update in (
            {"context_reference": str(uuid4())},
            {"native_status": {"repair_count": 1}},
            {"result_status": QueueItem.Status.SUCCEEDED},
        ):
            with self.subTest(update=update):
                Run.objects.filter(pk=self.run.pk).update(**{**defaults, **update})
                self.assertNotContains(
                    self.client.get(self.detail_url), "old-verify.sh"
                )
        Run.objects.filter(pk=self.run.pk).update(**defaults)
        self.evidence(
            "native_workspace",
            context_id=context_id,
            attempt=1,
            source_digest="c" * 64,
            workspace={"commit_sha": "d" * 40},
        )
        response = self.client.get(self.detail_url)
        self.assertNotContains(response, "old-verify.sh")
        self.assertNotContains(response, "Verification pre-check")
        self.assertContains(response, "Planned verification commands")

    def test_automatic_waiting_and_needs_input_are_visible_across_operator_views(self):
        for outcome, label in (
            ("waiting", "Waiting"),
            (ENVIRONMENT_BLOCKED, "Waiting for environment"),
            ("needs_input", "Needs input"),
        ):
            with self.subTest(outcome=outcome):
                Run.objects.filter(pk=self.run.pk).update(
                    native_outcome=outcome,
                    error_summary="The project needs a pinned test command.",
                )
                history = self.client.get(reverse("runner_plan_history"))
                self.assertContains(
                    history,
                    f'<span class="status-pill status-blocked">{label}</span>',
                    html=True,
                )
                detail = self.client.get(self.detail_url)
                self.assertContains(detail, "The project needs a pinned test command.")
                projects = self.client.get(reverse("project_list"))
                self.assertContains(projects, f"Manual work {label.lower()}")
                self.assertNotContains(projects, "A work item failed. See Queue.")
                queue = self.client.get(reverse("index"), {"status": "failed"})
                self.assertContains(queue, f'#automatic-checks">{label}</a>')

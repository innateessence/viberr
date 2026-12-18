from datetime import UTC
from uuid import uuid4, uuid5

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from work_queue.models import QueueItem
from work_queue.test_review_queue import review_project

from .findings import active_findings, analysis_fingerprint, dismiss_finding
from .models import Run, RunnerIdentity, RunnerSettings
from .test_review_claims import ReviewClaimFixture


PATH = "src/stats.py"


def crash(**changes):
    return {
        "kind": "crash",
        "path": PATH,
        "line": 2,
        "impact": "A summary request with no readings can fail.",
        "evidence": "The average divides the sum by the number of readings.",
        "expected": "Return an empty summary.",
        "sensitive": False,
        "probe": {
            "function": "average",
            "control": [[1, 2]],
            "args": [[]],
            "error": "ZeroDivisionError",
        },
        **changes,
    }


class AnalysisViewsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = review_project(
            name="Weather station",
            base_branch="main",
            fix_issues=False,
            review_prs=False,
            analyze_project=True,
            validation_profile=ValidationChecks.STDLIB,
        )
        cls.runner = RunnerIdentity.objects.create(name="analysis-runner")
        cls.revision = {
            "repository_id": cls.project.github_repository_id,
            "owner_id": cls.project.github_owner_id,
            "branch": cls.project.base_branch,
            "sha": "b" * 40,
            "day": "2026-01-02",
        }
        cls.item = QueueItem.objects.create(
            project=cls.project,
            source=QueueItem.Source.ANALYSIS,
            title="Project analysis",
            priority=QueueItem.Priority.LOW,
            github_repository_id=cls.project.github_repository_id,
            source_metadata=cls.revision,
            source_snapshot=cls.revision,
            status=QueueItem.Status.SUCCEEDED,
        )

    def complete(self, finding, *, verified=False, revision=None, sampled_path=PATH):
        revision = revision or self.revision
        QueueItem.objects.filter(pk=self.item.pk).update(
            source_metadata=revision,
            source_snapshot=revision,
            status=QueueItem.Status.SUCCEEDED,
        )
        run = Run.objects.create(
            runner=self.runner,
            item=self.item,
            state=Run.State.COMPLETED,
            stage=Run.Stage.FINISHED,
            result_status=QueueItem.Status.SUCCEEDED,
            native_outcome="analyzed",
            result_url="https://untrusted.invalid/result",
            native_status={"detail": "Raw provider output is private."},
            finished_at=timezone.now(),
            source_snapshot=revision,
            configuration_snapshot={
                "execution_kind": "native",
                "project_name": self.project.name,
                "project_id": self.project.pk,
                "repository_url": self.project.repository_url,
                "source_policy": {
                    "repository_id": self.project.github_repository_id,
                    "owner_id": self.project.github_owner_id,
                },
                "analysis": revision,
            },
        )
        for kind, payload in (
            (
                "analysis_input",
                {
                    "source_digest": "f" * 64,
                    "files": {sampled_path: {"sha": "d" * 40, "lines": 12}},
                },
            ),
            ("analysis_report", {"finding": finding, "verified": verified}),
        ):
            run.evidence.create(
                kind=kind, operation_id=uuid5(run.pk, kind), payload=payload
            )
        return run

    def detail(self, run):
        return self.client.get(reverse("runner_plan_detail", args=[run.pk]))

    def test_history_and_findings_use_pinned_code_links_and_reproduction_status(self):
        path = "src/summary #é.py"
        run = self.complete(crash(path=path), verified=True, sampled_path=path)
        href = f'https://github.com/example/project/blob/{self.revision["sha"]}/src/summary%20%23%C3%A9.py#L2'
        for response in (self.detail(run), self.client.get(reverse("findings"))):
            self.assertContains(response, f'href="{href}"')
            self.assertContains(response, "Reproduced crash")
            self.assertContains(response, "ZeroDivisionError")
            self.assertContains(response, "Reported evidence")
            self.assertContains(response, "Return an empty summary.")
            self.assertNotContains(response, "Raw provider output")
            self.assertNotContains(response, "untrusted.invalid")
            self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(
            self.client.get(reverse("runner_plan_history")), "Private analysis"
        )
        response = self.client.get(reverse("home"))
        self.assertContains(response, "1 active finding for Weather station")
        self.assertNotContains(response, 'name="analyze_project"')
        response = self.client.get(reverse("edit_project", args=[self.project.pk]))
        self.assertNotContains(response, 'name="analyze_project"')

    def test_rotating_sample_retains_distinct_crashes_and_deduplicates_by_fingerprint(
        self,
    ):
        original = crash()
        first = self.complete(original, verified=True)
        second_finding = crash(
            probe={**original["probe"], "function": "average_by_day"}
        )
        second = self.complete(second_finding, verified=True)
        new_text = crash(line=4, impact="An empty batch prevents the report.")
        newer = self.complete(
            new_text, verified=True, revision={**self.revision, "day": "2026-01-03"}
        )
        clean = self.complete(
            None,
            sampled_path="src/unrelated.py",
            revision={**self.revision, "day": "2026-01-04"},
        )
        QueueItem.objects.filter(pk=self.item.pk).update(status=QueueItem.Status.QUEUED)
        self.assertEqual(analysis_fingerprint(original), analysis_fingerprint(new_text))
        self.assertContains(self.detail(clean), "No finding in sample")
        self.assertEqual(
            [group["run_id"] for group in active_findings()], [newer.pk, second.pk]
        )
        self.assertFalse(dismiss_finding(first.pk, analysis_fingerprint(original)))

        url = reverse(
            "dismiss_finding", args=[newer.pk, analysis_fingerprint(new_text)]
        )
        response = self.client.post(url, {"project": self.project.pk}, follow=True)
        self.assertContains(response, "Finding dismissed.")
        self.assertEqual([group["run_id"] for group in active_findings()], [second.pk])

        revised = {**self.revision, "sha": "c" * 40, "day": "2026-01-05"}
        self.complete(new_text, verified=True, revision=revised)
        self.assertEqual(active_findings(), [])
        self.assertContains(self.detail(newer), "An empty batch prevents the report.")
        self.assertContains(self.detail(first), self.revision["sha"])

    def test_unverified_and_sensitive_statuses_are_kept_separate(self):
        unverified = self.complete(crash())
        optimization = self.complete(crash(kind="optimization", probe=None))
        sensitive = self.complete(
            crash(
                sensitive=True,
                probe=None,
                evidence="Sensitive details should be withheld.",
            )
        )
        self.assertContains(self.detail(unverified), "Unverified crash")
        self.assertContains(self.detail(optimization), "Unmeasured optimization")
        for response in (self.detail(sensitive), self.client.get(reverse("findings"))):
            self.assertContains(response, "Sensitive finding. Details are withheld.")
            self.assertNotContains(response, "Sensitive details should be withheld.")
            self.assertNotContains(response, "Reproduced crash")

    def test_dismissed_crash_stays_hidden_when_it_gains_a_probe(self):
        text_only = crash(probe=None)
        original = self.complete(text_only)
        self.assertTrue(dismiss_finding(original.pk, analysis_fingerprint(text_only)))

        self.complete(
            crash(impact="A SUMMARY request with  no readings can fail.", line=3),
            verified=True,
            revision={**self.revision, "sha": "c" * 40},
        )
        self.assertEqual(active_findings(), [])

    def test_named_dismissal_hides_probe_less_repeat_but_keeps_other_calculations(self):
        finding = crash()
        original = self.complete(finding, verified=True)
        other_finding = crash(probe={**finding["probe"], "function": "second_average"})
        other = self.complete(other_finding, verified=True)
        self.complete(crash(probe=None, line=4))
        self.assertEqual(
            [group["run_id"] for group in active_findings()], [other.pk, original.pk]
        )

        self.assertTrue(dismiss_finding(original.pk, analysis_fingerprint(finding)))
        self.assertEqual([group["run_id"] for group in active_findings()], [other.pk])

        self.complete(crash(probe=None), revision={**self.revision, "sha": "c" * 40})
        self.assertEqual(active_findings(), [])

    def test_named_dismissal_hides_probe_less_repeat_of_earlier_wording(self):
        first = crash()
        self.complete(first, verified=True)
        self.complete(crash(probe=None))
        reworded = crash(impact="The report fails on an empty data set.")
        latest = self.complete(reworded, verified=True)
        other = self.complete(
            crash(
                impact="The weekly summary halts when no readings arrive.",
                probe={**first["probe"], "function": "second_average"},
            ),
            verified=True,
        )
        self.assertEqual(
            [group["run_id"] for group in active_findings()], [other.pk, latest.pk]
        )

        self.assertTrue(dismiss_finding(latest.pk, analysis_fingerprint(reworded)))
        self.assertEqual([group["run_id"] for group in active_findings()], [other.pk])

    def test_stale_or_unprotected_reports_are_hidden(self):
        run = self.complete(crash(), verified=True)
        Project.objects.filter(pk=self.project.pk).update(base_branch="release")
        self.assertEqual(active_findings(), [])
        self.assertContains(self.detail(run), "Reproduced crash")
        Project.objects.filter(pk=self.project.pk).update(base_branch="main")
        run.evidence.filter(kind="analysis_report").update(operation_id=uuid4())
        self.assertEqual(active_findings(), [])
        self.assertContains(self.detail(run), "Report unavailable")

    def test_current_reports_are_bounded_and_prioritize_verified_findings(self):
        first = self.complete(crash(), verified=True)
        candidates = [
            self.complete(
                crash(
                    kind="optimization",
                    probe=None,
                    evidence=f"Observed extra work in case {number}.",
                )
            )
            for number in range(11)
        ]
        self.complete(None, sampled_path="src/unrelated.py")
        self.assertEqual(
            [group["run_id"] for group in active_findings()],
            [first.pk, *[run.pk for run in reversed(candidates[-9:])]],
        )

    def test_unsupported_queue_item_explains_wait_without_manual_controls(self):
        Project.objects.filter(pk=self.project.pk).update(
            validation_profile=ValidationChecks.UNSUPPORTED, sync_analysis_failed=True
        )
        QueueItem.objects.filter(pk=self.item.pk).update(status=QueueItem.Status.QUEUED)
        response = self.client.get(reverse("index"))
        self.assertContains(response, "Scheduled private analysis")
        self.assertContains(
            response, "Project analysis requires the Python 3.12 unittest checks."
        )
        self.assertNotContains(response, reverse("delete_item", args=[self.item.pk]))
        summary = self.client.get(reverse("home"))
        self.assertContains(
            summary, "Select Python 3.12 unittest checks for private analysis."
        )
        self.assertNotContains(
            summary, "Waiting for a successful scheduled base branch sync."
        )

    def test_projects_shows_scheduled_sync_wait_when_monitoring_resumes(self):
        project = Project.objects.get(pk=self.project.pk)
        project.monitored = False
        project.save(update_fields=["monitored"])
        home = reverse("home")
        paused = self.client.get(home)
        message = "Waiting for a successful scheduled base branch sync."
        self.assertNotContains(paused, message)

        self.assertRedirects(
            self.client.post(
                reverse("set_monitoring", args=[project.pk]),
                {
                    "edit_version": paused.context["projects"][0].edit_version,
                    "monitored": "on",
                },
            ),
            home,
        )
        project.refresh_from_db()
        self.assertTrue(project.sync_analysis_failed)
        self.assertContains(self.client.get(home), message)
        Project.objects.filter(pk=project.pk).update(sync_analysis_failed=False)
        self.assertNotContains(self.client.get(home), message)

    def test_analysis_configuration_wait_uses_compact_queue_note(self):
        today = timezone.now().astimezone(UTC).date().isoformat()
        QueueItem.objects.filter(pk=self.item.pk).update(
            source_metadata={**self.revision, "day": today},
            status=QueueItem.Status.QUEUED,
        )
        response = self.client.get(reverse("index"))
        self.assertContains(
            response,
            '<span class="cell-note warning-text analysis-wait">Check the model and GitHub read access in Coding Runners.</span>',
            html=True,
        )

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_history_and_findings_escape_prose_and_redact_selected_credentials(self):
        secret = "retained-analysis-material"
        credential = ReviewClaimFixture.review_credential(
            "Read account", "github", "token", secret
        )
        run = self.complete(
            crash(evidence=f"<em>Observed input</em> {secret}."), verified=True
        )
        run.configuration_snapshot["effective"] = {"issue_credential_id": credential.pk}
        run.save(update_fields=["configuration_snapshot"])
        for response in (self.detail(run), self.client.get(reverse("findings"))):
            self.assertContains(
                response, "&lt;em&gt;Observed input&lt;/em&gt; [redacted]."
            )
            self.assertNotContains(response, "<em>Observed input</em>")
            self.assertNotContains(response, secret)

    def setUp(self):
        RunnerSettings.objects.get_or_create(pk=1)

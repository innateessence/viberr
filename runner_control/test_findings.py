from uuid import uuid4, uuid5

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from credentials.models import APISettings
from credentials.test_models import TEST_KEY
from projects.models import Project
from work_queue.models import QueueItem
from work_queue.services import delete_queue_item, enqueue_item
from work_queue.test_review_queue import pull, reconcile, review_project

from .findings import active_findings, dismiss_finding
from .models import FindingDismissal, Run, RunEvidence, RunnerIdentity, RunnerSettings
from .test_review_claims import ReviewClaimFixture


def finding(**changes):
    return {
        "path": "src/example.py",
        "line": 12,
        "impact": "Empty input triggers a crash.",
        "evidence": "An empty list reaches the first item lookup.",
        "sensitive": False,
        **changes,
    }


def completed_review(
    project, runner, revision, findings, *, lines=None, preimage_links=None
):
    item, _ = QueueItem.objects.update_or_create(
        project=project,
        source=QueueItem.Source.PULL,
        github_repository_id=revision["repository_id"],
        pull_number=revision["number"],
        defaults={
            "title": f"Review PR #{revision['number']}",
            "source_metadata": revision,
            "source_snapshot": revision,
            "status": QueueItem.Status.SUCCEEDED,
            "selection_error": "",
        },
    )
    run = Run.objects.create(
        runner=runner,
        item=item,
        state=Run.State.COMPLETED,
        stage=Run.Stage.FINISHED,
        finished_at=timezone.now(),
        result_status=QueueItem.Status.SUCCEEDED,
        native_outcome="reviewed",
        source_snapshot=revision,
        configuration_snapshot={
            "execution_kind": "native",
            "project_id": project.pk,
            "project_name": project.name,
            "repository_url": project.repository_url,
            "effective": {},
            "source_policy": {
                "repository_id": project.github_repository_id,
                "owner_id": project.github_owner_id,
            },
            "review": revision,
        },
    )
    RunEvidence.objects.create(
        run=run,
        operation_id=uuid5(run.pk, "review_input"),
        kind="review_input",
        payload={
            "source_digest": "f" * 64,
            "lines": (
                {"src/example.py": {"side": "right", "ranges": [[10, 20]]}}
                if lines is None
                else lines
            ),
            **(
                {"preimage_links": preimage_links} if preimage_links is not None else {}
            ),
        },
    )
    RunEvidence.objects.create(
        run=run,
        operation_id=uuid4(),
        kind="review_report",
        payload={"findings": findings},
    )
    return run


class ActiveFindingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = review_project()
        cls.runner = RunnerIdentity.objects.create(name="findings-runner")
        cls.revision = pull(17)

    def complete(self, *findings, revision=None, **kwargs):
        return completed_review(
            self.project,
            self.runner,
            revision or self.revision,
            list(findings),
            **kwargs,
        )

    def test_current_review_uses_protected_paths_and_survives_queue_snapshot_reset(
        self,
    ):
        renamed = finding(path="src/new name#é?.py", line=7, sensitive=True)
        removed = finding(path="old.py", line=3)
        left_rename = finding(path="empty.py", line=5)
        merge_base = "d" * 40
        run = self.complete(
            renamed,
            removed,
            left_rename,
            lines={
                renamed["path"]: {"side": "right", "ranges": [[7, 7]]},
                removed["path"]: {"side": "left", "ranges": [[1, 3]]},
                left_rename["path"]: {"side": "left", "ranges": [[4, 5]]},
            },
            preimage_links={
                "merge_base_sha": merge_base,
                "paths": {"old.py": "old.py", "empty.py": "prior name#é?.py"},
            },
        )
        QueueItem.objects.filter(pk=run.item_id).update(source_snapshot={})
        head = self.revision["head_sha"]
        [group] = active_findings()
        self.assertEqual(
            {key: value for key, value in group.items() if key != "findings"},
            {
                "project_id": self.project.pk,
                "project_name": self.project.name,
                "run_id": run.pk,
                "number": 17,
                "url": "https://github.com/example/project/pull/17",
                "head_sha": head,
            },
        )
        right, left, renamed_left = group["findings"]
        self.assertTrue(right["sensitive"])
        self.assertEqual(right["code_path"], renamed["path"])
        self.assertEqual(left["code_path"], removed["path"])
        self.assertEqual(renamed_left["code_path"], "prior name#é?.py")
        self.assertEqual(
            right["code_url"],
            f"https://github.com/example/project/blob/{head}/src/new%20name%23%C3%A9%3F.py#L7",
        )
        self.assertEqual(
            left["code_url"],
            f"https://github.com/example/project/blob/{merge_base}/old.py#L3",
        )
        self.assertEqual(
            renamed_left["code_url"],
            f"https://github.com/example/project/blob/{merge_base}/prior%20name%23%C3%A9%3F.py#L5",
        )

    def test_left_findings_require_safe_preimages_and_keep_right_siblings(self):
        right = finding()
        left = finding(path="old.py", line=3)
        run = self.complete(
            right,
            left,
            lines={
                right["path"]: {"side": "right", "ranges": [[12, 12]]},
                left["path"]: {"side": "left", "ranges": [[3, 3]]},
            },
        )
        source = run.evidence.filter(kind="review_input")
        original = source.get().payload
        for links in (
            None,
            [],
            {
                "merge_base_sha": "https://invalid.example",
                "paths": {"old.py": "old.py"},
            },
            {"merge_base_sha": "d" * 40, "paths": {"another.py": "old.py"}},
            {"merge_base_sha": "d" * 40, "paths": {"old.py": "../outside.py"}},
        ):
            with self.subTest(links=links):
                payload = (
                    original if links is None else {**original, "preimage_links": links}
                )
                source.update(payload=payload)
                [group] = active_findings()
                self.assertEqual(
                    [entry["path"] for entry in group["findings"]], [right["path"]]
                )

    def test_clean_latest_completion_hides_older_findings(self):
        self.assertEqual(active_findings(), [])
        self.complete(finding())
        self.assertEqual(len(active_findings()), 1)
        self.complete()
        self.assertEqual(active_findings(), [])

    def test_older_reviews_do_not_add_queries_to_the_current_list(self):
        self.complete(finding())
        with CaptureQueriesContext(connection) as initial:
            self.assertEqual(len(active_findings()), 1)
        for _ in range(3):
            latest = self.complete(finding())
        with CaptureQueriesContext(connection) as repeated:
            self.assertEqual(
                [group["run_id"] for group in active_findings()], [latest.pk]
            )
        self.assertEqual(len(repeated), len(initial))

    def test_superseded_source_or_wrong_claim_context_is_hidden(self):
        run = self.complete(finding())
        for revision in (
            pull(17, base_sha="c" * 40),
            pull(17, head_sha="d" * 40),
            pull(17, head_ref="another-branch"),
            pull(17, pull_id=999),
            pull(17, head_repository_id=999),
        ):
            with self.subTest(revision=revision):
                QueueItem.objects.filter(pk=run.item_id).update(
                    source_metadata=revision
                )
                self.assertEqual(active_findings(), [])
        QueueItem.objects.filter(pk=run.item_id).update(source_metadata=self.revision)
        for changed in (
            {"project_id": self.project.pk + 1},
            {"source_policy": {"repository_id": 1000, "owner_id": 42}},
            {"repository_url": "https://github.com/another/repository"},
            {"repository_url": "https://example.invalid/example/project"},
            {"effective": "malformed"},
        ):
            with self.subTest(changed=changed):
                Run.objects.filter(pk=run.pk).update(
                    configuration_snapshot={**run.configuration_snapshot, **changed}
                )
                self.assertEqual(active_findings(), [])
        Run.objects.filter(pk=run.pk).update(
            configuration_snapshot=run.configuration_snapshot, source_snapshot={}
        )
        self.assertEqual(active_findings(), [])

    def test_ineligible_items_never_show_findings(self):
        run = self.complete(finding())
        reconcile(self.project.pk, pull(17, draft=True))
        self.assertEqual(active_findings(), [])
        reconcile(self.project.pk, self.revision)
        self.assertEqual(len(active_findings()), 1)
        reconcile(self.project.pk)
        self.assertEqual(active_findings(), [])
        reconcile(self.project.pk, self.revision)
        Project.objects.filter(pk=self.project.pk).update(sync_review_failed=True)
        self.assertEqual(active_findings(), [])
        Project.objects.filter(pk=self.project.pk).update(sync_review_failed=False)
        delete_queue_item(run.item)
        self.assertEqual(active_findings(), [])
        self.complete(finding(), revision=pull(21))
        Project.objects.filter(pk=self.project.pk).update(deleted_at=timezone.now())
        self.assertEqual(active_findings(), [])

    def test_owned_pull_is_hidden_even_before_reconciliation(self):
        self.complete(finding())
        coding_run = Run.objects.create(
            runner=self.runner,
            item=enqueue_item(project=self.project, title="Delivered issue"),
            state=Run.State.COMPLETED,
            configuration_snapshot={"execution_kind": "native"},
        )
        coding_run.evidence.create(
            operation_id=uuid4(),
            kind="native_delivery",
            payload={
                "workspace": {"repository_id": self.revision["repository_id"]},
                "pull_request": {"number": self.revision["number"]},
            },
        )
        self.assertEqual(active_findings(), [])

    def test_malformed_report_or_anchors_never_escape_validation(self):
        run = self.complete(finding())
        report = run.evidence.filter(kind="review_report")
        for content in (
            {"findings": [finding(line=21)]},
            {"findings": [finding(path="../outside")]},
            {"findings": [finding(sensitive="true")]},
            {"findings": [finding(code_url="https://example.invalid")]},
            {"findings": [None]},
        ):
            with self.subTest(content=content):
                report.update(payload=content)
                self.assertEqual(active_findings(), [])
        report.update(payload={"findings": [finding()]})
        source = run.evidence.filter(kind="review_input")
        original = source.get().payload
        for binding in (
            {"side": "unknown", "ranges": [[10, 20]]},
            {"side": "right", "ranges": [[20, 10]]},
            {"side": "right", "ranges": [None]},
            {"side": "right", "ranges": [[True, 20]]},
        ):
            with self.subTest(binding=binding):
                source.update(
                    payload={**original, "lines": {"src/example.py": binding}}
                )
                self.assertEqual(active_findings(), [])
        source.update(payload=original, operation_id=uuid4())
        self.assertEqual(active_findings(), [])

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_findings_use_history_redaction_and_hide_unavailable_reports(self):
        secret = "retained-review-secret"
        credential = ReviewClaimFixture.review_credential(
            "Read account", "github", "token", secret
        )
        run = self.complete(finding(evidence=f"Observed value {secret}"))
        run.configuration_snapshot["effective"] = {"issue_credential_id": credential.pk}
        run.save(update_fields=["configuration_snapshot"])
        original = run.evidence.get(kind="review_report").payload
        [group] = active_findings()
        self.assertEqual(group["findings"][0]["evidence"], "Observed value [redacted]")
        with self.settings(VIBEARR_CREDENTIAL_KEY=""):
            self.assertEqual(active_findings(), [])
        self.assertEqual(run.evidence.get(kind="review_report").payload, original)

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_uri_encoded_credential_in_old_path_withholds_its_citation(self):
        secret = "retained#opaque?marker%"
        credential = ReviewClaimFixture.review_credential(
            "Read account", "github", "token", secret
        )
        right = finding()
        left = finding(path="src/empty.py", line=4)
        run = self.complete(
            right,
            left,
            lines={
                right["path"]: {"side": "right", "ranges": [[12, 12]]},
                left["path"]: {"side": "left", "ranges": [[4, 4]]},
            },
            preimage_links={
                "merge_base_sha": "d" * 40,
                "paths": {left["path"]: f"src/archive-{secret}.py"},
            },
        )
        run.configuration_snapshot["effective"] = {"issue_credential_id": credential.pk}
        run.save(update_fields=["configuration_snapshot"])

        [group] = active_findings()
        self.assertEqual(
            [entry["code_path"] for entry in group["findings"]], [right["path"]]
        )

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_current_import_and_runner_credentials_are_redacted_from_project_name(self):
        secret = "current-review-import-material"
        runner_secret = "current-runner-read-material"
        credential = ReviewClaimFixture.review_credential(
            "Import account", "github", "token", secret
        )
        runner_credential = ReviewClaimFixture.review_credential(
            "Runner read account", "github", "token", runner_secret
        )
        run = self.complete(finding())
        APISettings.objects.create(pk=1, github_credential=credential)
        RunnerSettings.objects.create(
            identity=self.runner,
            name="Review runner settings",
            issue_credential=runner_credential,
        )
        Project.objects.filter(pk=self.project.pk).update(
            name=f"Project {secret} {runner_secret}"
        )

        [group] = active_findings()
        self.assertEqual(group["run_id"], run.pk)
        self.assertEqual(group["project_name"], "Project [redacted] [redacted]")

    def test_unavailable_historical_credential_does_not_hide_unrelated_findings(self):
        run = self.complete(finding())
        run.configuration_snapshot["effective"] = {"issue_credential_id": 2**31 - 1}
        run.save(update_fields=["configuration_snapshot"])
        another = review_project(
            name="Another project",
            repository_url="https://github.com/example/another",
            github_repository_id=200,
        )
        visible = completed_review(
            another, self.runner, pull(17, repository_id=200), [finding()]
        )
        self.assertEqual([group["run_id"] for group in active_findings()], [visible.pk])

    def test_dismissal_persists_across_commits_and_duplicate_sensitivity_is_preserved(
        self,
    ):
        original = finding()
        duplicate = finding(
            line=13,
            impact="empty  INPUT triggers a crash.",
            evidence="an EMPTY list reaches\nthe first item lookup.",
            sensitive=True,
        )
        changed = finding(evidence="The summary view divides by the item count.")
        run = self.complete(original, duplicate, changed)
        [group] = active_findings()
        entry, other_entry = group["findings"]
        self.assertTrue(entry["sensitive"])
        fingerprint = entry["fingerprint"]
        self.assertNotEqual(fingerprint, other_entry["fingerprint"])

        next_revision = pull(17, head_sha="c" * 40)
        newer = self.complete(duplicate, changed, revision=next_revision)
        self.assertFalse(dismiss_finding(run.pk, fingerprint))
        self.assertFalse(dismiss_finding(newer.pk, "0" * 64))
        self.assertTrue(dismiss_finding(newer.pk, fingerprint))
        self.assertFalse(dismiss_finding(newer.pk, fingerprint))
        self.assertEqual(FindingDismissal.objects.count(), 1)
        [group] = active_findings()
        self.assertEqual(
            [entry["evidence"] for entry in group["findings"]], [changed["evidence"]]
        )

        later_revision = pull(17, head_sha="d" * 40)
        later = self.complete(original, changed, revision=later_revision)
        self.complete(original, revision=pull(18))
        by_number = {group["number"]: group for group in active_findings()}
        self.assertEqual(by_number[17]["run_id"], later.pk)
        self.assertEqual(
            [entry["evidence"] for entry in by_number[17]["findings"]],
            [changed["evidence"]],
        )
        self.assertEqual(by_number[18]["findings"][0]["fingerprint"], fingerprint)
        later.item.refresh_from_db()
        self.assertEqual(later.item.status, QueueItem.Status.SUCCEEDED)
        self.assertEqual(later.item.source_metadata, later_revision)
        self.assertEqual(
            run.evidence.get(kind="review_report").payload,
            {"findings": [original, duplicate, changed]},
        )

    def test_project_filter_is_applied_to_current_pr_groups(self):
        first = self.complete(finding())
        another = review_project(
            name="Another project",
            repository_url="https://github.com/example/another",
            github_repository_id=200,
        )
        second = completed_review(
            another, self.runner, pull(17, repository_id=200), [finding()]
        )
        self.assertCountEqual(
            [group["run_id"] for group in active_findings()], [first.pk, second.pk]
        )
        self.assertEqual(
            [group["run_id"] for group in active_findings(project_id=another.pk)],
            [second.pk],
        )
        self.assertEqual(active_findings(project_id=0), [])

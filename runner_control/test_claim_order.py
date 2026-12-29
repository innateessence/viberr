from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from work_queue.models import QueueItem
from work_queue.services import (
    claim_item,
    claim_next,
    enqueue_item,
    import_issue,
    requeue_items,
)
from work_queue.test_fixtures import assess_issue
from work_queue.test_selection import selected_project, source_issue

from .auth import token_digest
from .models import Run, RunnerController, RunnerIdentity
from .shared_selection import PAGE_SIZE, candidates
from .services import RunConflict, claim_run, finish_run, recover_claim
from .settings_models import RunnerSettings
from .test_settings import ConfiguredProjectMixin
from .test_support import claim_hints, approve_test_project


class ClaimOrderMixin(ConfiguredProjectMixin):
    def setUp(self):
        super().setUp()
        for credential, material in (
            (self.github, "test-repository-credential"),
            (self.source_read, "test-source-credential"),
            (self.backend, "managed-subscription-login"),
        ):
            credential.set_secret(material)
            type(credential).objects.filter(pk=credential.pk).update(
                encrypted_payload=credential.encrypted_payload
            )
        self.runner = RunnerIdentity.objects.create(
            name="ordering", token_digest=token_digest("ordering-credential")
        )
        self.profile = RunnerSettings.objects.get(pk=1)
        self.profile.enabled = True
        self.profile.identity = self.runner
        self.profile.save()
        self.other_profile = None
        self.approve(self.project)

    def approve(self, project):
        approve_test_project(project, self.profile, publish_prs=True)
        if self.other_profile is not None:
            approve_test_project(project, self.other_profile, publish_prs=True)
        return project

    def another_project(self, name):
        return self.approve(
            Project.objects.create(
                name=name, repository_url=f"https://github.com/example/{name.lower()}"
            )
        )

    def another_runner(self):
        runner = RunnerIdentity.objects.create(
            name="another-ordering-runner",
            token_digest=token_digest("another-credential"),
        )
        self.other_profile = RunnerSettings.objects.create(
            name="Other profile",
            identity=runner,
            enabled=True,
            implementation_backend="codex",
            implementation_model=self.profile.implementation_model,
            implementation_credential=self.backend,
            issue_credential=self.source_read,
            repository_credential=self.github,
        )
        for project in Project.objects.all():
            self.approve(project)
        return runner

    def claim(self, *, runner=None, manual_only=False, **fields):
        runner = runner or self.runner
        data = {
            "run_id": uuid4(),
            **(
                claim_hints(runner, manual_only=manual_only)
                if "run_id" not in fields and not fields.get("settle_empty")
                else {}
            ),
            **fields,
        }
        return claim_run(runner=runner, **data)

    def finish_failed(self, run):
        return finish_run(
            runner=run.runner,
            run_id=run.pk,
            claim_token=run.item.claim_token,
            status=QueueItem.Status.FAILED,
            error_summary="Attempt finished without delivery.",
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ClaimOrderTests(ClaimOrderMixin, TestCase):
    def test_three_projects_rotate_despite_one_large_fifo_backlog(self):
        project_b, project_c = self.another_project("B"), self.another_project("C")
        backlog_a = [
            enqueue_item(project=self.project, title=f"A{n}") for n in range(15)
        ]
        work_b = [enqueue_item(project=project_b, title=f"B{n}") for n in range(2)]
        work_c = [enqueue_item(project=project_c, title=f"C{n}") for n in range(2)]
        for expected in (
            backlog_a[0],
            work_b[0],
            work_c[0],
            backlog_a[1],
            work_b[1],
            work_c[1],
            backlog_a[2],
        ):
            with self.subTest(task=expected.title):
                self.assertEqual(
                    candidates(self.runner)["items"][0]["project_id"],
                    expected.project_id,
                )
                run = self.claim()
                self.assertEqual(run.item_id, expected.pk)
                self.finish_failed(run)

    def test_priority_precedes_turn_and_generic_manual_keeps_fifo(self):
        project_b = self.another_project("B")
        self.finish_failed(self.claim_after_enqueue(self.project, "Earlier attempt"))
        low = enqueue_item(project=project_b, title="Oldest, low", priority="low")
        older_normal = enqueue_item(project=self.project, title="Older normal")
        newer_normal = enqueue_item(project=project_b, title="Newer normal")
        high = enqueue_item(project=self.project, title="Newest, high", priority="high")

        run = self.claim()
        self.assertEqual(run.item_id, high.pk)
        self.finish_failed(run)
        self.assertEqual(
            [row["item_id"] for row in candidates(self.runner)["items"]],
            [newer_normal.pk, older_normal.pk, low.pk],
        )
        manual = claim_next(source=QueueItem.Source.MANUAL)
        self.assertEqual(manual.pk, older_normal.pk)
        for expected in (newer_normal, low):
            run = self.claim(manual_only=True)
            self.assertEqual(run.item_id, expected.pk)
            self.finish_failed(run)

    def claim_after_enqueue(self, project, title):
        enqueue_item(project=project, title=title)
        return self.claim()

    def test_recovery_replay_and_empty_claims_leave_turn_with_other_runner(self):
        project_b = self.another_project("B")
        item_a = enqueue_item(project=self.project, title="A")
        item_b = enqueue_item(project=project_b, title="B")
        first = self.claim()
        token = first.item.claim_token
        self.assertEqual(first.item_id, item_a.pk)
        recovered = recover_claim(runner=self.runner, run_id=first.pk)
        self.assertEqual(recovered.item.claim_token, token)
        self.assertEqual(self.claim(run_id=first.pk).pk, first.pk)

        self.assertEqual(requeue_items(QueueItem.objects.filter(pk=item_a.pk)), 1)
        obsolete = self.claim(run_id=first.pk)
        self.assertEqual(obsolete.state, Run.State.OBSOLETE)
        self.assertEqual(obsolete.created_at, first.created_at)
        empty = self.claim(settle_empty=True)
        self.assertEqual(empty.state, Run.State.EMPTY)
        self.assertEqual(
            self.claim(run_id=empty.pk, project_ids=[project_b.pk]).state,
            Run.State.EMPTY,
        )
        item_b.refresh_from_db()
        self.assertEqual(item_b.status, QueueItem.Status.QUEUED)
        with self.assertRaisesMessage(ValidationError, "Configuration changed"):
            self.claim(configuration_revision="stale")

        other = self.another_runner()
        for _ in range(2):
            self.assertEqual(
                [row["project_id"] for row in candidates(other)["items"]],
                [project_b.pk, self.project.pk],
            )
        self.assertEqual(Run.objects.filter(item__isnull=False).count(), 1)
        second = self.claim(runner=other)
        self.assertEqual(second.item_id, item_b.pk)
        self.finish_failed(second)
        retry = self.claim()
        self.assertEqual(retry.item_id, item_a.pk)
        self.assertNotEqual(retry.item.claim_token, token)

    def test_ties_use_item_creation_time_then_queue_id(self):
        project_b = self.another_project("B")
        first = self.claim_after_enqueue(self.project, "First project attempt")
        self.finish_failed(first)
        second = self.claim_after_enqueue(project_b, "Second project attempt")
        self.finish_failed(second)
        Run.objects.filter(pk=second.pk).update(created_at=first.created_at)
        newest = enqueue_item(project=self.project, title="Smallest ID, later time")
        older = enqueue_item(project=project_b, title="Older, smaller ID")
        same_time = enqueue_item(project=self.project, title="Older, larger ID")
        QueueItem.objects.filter(pk=same_time.pk).update(created_at=older.created_at)
        QueueItem.objects.filter(pk=newest.pk).update(created_at=timezone.now())

        self.assertEqual(
            [row["item_id"] for row in candidates(self.runner)["items"]],
            [older.pk, same_time.pk, newest.pk],
        )
        run = self.claim()
        self.assertEqual(run.item_id, older.pk)
        self.finish_failed(run)
        self.assertEqual(self.claim().item_id, same_time.pk)

    def test_valid_only_manual_only_and_preflight_scope(self):
        unsupported = self.another_project("Unsupported")
        unsupported.validation_profile = ValidationChecks.UNSUPPORTED
        unsupported.save(update_fields=["validation_profile"])
        monitored = selected_project()
        self.approve(monitored)
        import_issue(project=monitored, **source_issue(labels=["viberr:priority-high"]))
        queued_issue = assess_issue(QueueItem.objects.get(project=monitored))
        unavailable = enqueue_item(
            project=unsupported, title="No recipe", priority="high"
        )
        eligible = enqueue_item(
            project=self.project, title="Qualified manual", priority="low"
        )

        self.assertEqual(
            [row["project_id"] for row in candidates(self.runner)["items"]],
            [monitored.pk, self.project.pk],
        )
        self.assertEqual(
            [
                row["project_id"]
                for row in candidates(self.runner, manual_only=True)["items"]
            ],
            [self.project.pk],
        )
        for skipped in (queued_issue, unavailable):
            with self.assertRaisesMessage(RunConflict, "not eligible"):
                self.claim(manual_only=True, item_id=skipped.pk)
        self.assertEqual(self.claim(manual_only=True).item_id, eligible.pk)
        for item in (unavailable, queued_issue):
            item.refresh_from_db()
            self.assertEqual(item.status, QueueItem.Status.QUEUED)

    def test_held_blocked_and_unmonitored_issues_do_not_take_turns(self):
        monitored = selected_project()
        paused = selected_project(
            name="Paused",
            repository_url="https://github.com/example/paused",
            github_repository_id=100,
            monitored=False,
        )
        self.approve(monitored)
        self.approve(paused)
        high = ["viberr:priority-high"]
        import_issue(
            project=monitored, **source_issue(1, labels=[*high, "viberr:hold"])
        )
        import_issue(
            project=monitored, **source_issue(2, labels=high, body="Depends on: #123")
        )
        assess_issue(QueueItem.objects.get(project=monitored, issue_number=2))
        import_issue(project=paused, **source_issue(3, labels=high))
        eligible = enqueue_item(project=self.project, title="Unblocked", priority="low")

        self.assertEqual(
            [row["project_id"] for row in candidates(self.runner)["items"]],
            [self.project.pk],
        )
        self.assertEqual(self.claim().item_id, eligible.pk)
        self.assertEqual(
            Run.objects.filter(item__project__in=(monitored, paused)).count(), 0
        )

    def test_item_that_changes_under_claim_lock_does_not_advance_rotation(self):
        project_b = self.another_project("B")
        first = enqueue_item(project=self.project, title="First")
        second = enqueue_item(project=project_b, title="Second")

        def lock_and_claim(candidate, **kwargs):
            if candidate.pk == first.pk:
                QueueItem.objects.filter(pk=first.pk).update(requested_branch="HEAD")
            return claim_item(candidate, **kwargs)

        with patch("runner_control.services.claim_item", side_effect=lock_and_claim):
            with self.assertRaisesMessage(RunConflict, "Candidate work changed"):
                self.claim()
        QueueItem.objects.filter(pk=first.pk).update(requested_branch="HEAD")
        run = self.claim()
        self.assertEqual(run.item_id, second.pk)
        self.assertFalse(Run.objects.filter(item=first).exists())
        self.finish_failed(run)
        QueueItem.objects.filter(pk=first.pk).update(requested_branch="")
        enqueue_item(project=project_b, title="More work")
        self.assertEqual(self.claim().item_id, first.pk)

    def test_candidate_limit_applies_after_fair_order(self):
        self.finish_failed(
            self.claim_after_enqueue(self.project, "Early project attempt")
        )
        enqueue_item(project=self.project, title="Older backlog")
        key = str(self.profile.pk)
        pin = self.project.runner_approvals[key]
        rows = []
        for index in range(PAGE_SIZE + 1):
            url = f"https://github.com/example/p{index}.git"
            rows.append(
                Project(
                    name=f"Project {index}",
                    repository_url=url,
                    mode="contribute",
                    fix_issues=True,
                    require_independent_review=False,
                    publish_prs=True,
                    runner_approvals={key: {**pin, "repository_url": url}},
                )
            )
        projects = Project.objects.bulk_create(rows)
        QueueItem.objects.bulk_create(
            [QueueItem(project=project, title="New work") for project in projects]
        )

        result = candidates(self.runner)
        self.assertEqual(
            [row["project_id"] for row in result["items"]],
            [project.pk for project in projects[:PAGE_SIZE]],
        )
        second = candidates(self.runner, after=result["next_after"])
        self.assertEqual(second["items"][0]["project_id"], projects[PAGE_SIZE].pk)
        self.assertEqual(second["selection_revision"], result["selection_revision"])
        run = self.claim()
        self.assertEqual(run.item.project_id, projects[0].pk)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ConcurrentClaimOrderTests(ClaimOrderMixin, TransactionTestCase):
    def test_two_runner_identities_share_one_claim_and_one_turn(self):
        RunnerController.objects.get_or_create(pk=1)
        other = self.another_runner()
        project_b = self.another_project("B")
        item_a = enqueue_item(project=self.project, title="A")
        enqueue_item(project=self.project, title="More A")
        item_b = enqueue_item(project=project_b, title="B")
        hints = {runner.pk: claim_hints(runner) for runner in (self.runner, other)}
        barrier = Barrier(2)

        def compete(runner):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '5s'")
                barrier.wait(timeout=5)
                return claim_run(
                    runner=runner,
                    run_id=uuid4(),
                    **hints[runner.pk],
                )
            except RunConflict as exc:
                self.assertIn("An active run already owns the controller", str(exc))
                return None
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, (self.runner, other)))
        owned = [run for run in results if run is not None]
        self.assertEqual(len(owned), 1)
        self.assertEqual(owned[0].item_id, item_a.pk)
        self.assertEqual(Run.objects.count(), 1)
        self.assertEqual(
            QueueItem.objects.filter(status=QueueItem.Status.RUNNING).count(), 1
        )
        self.finish_failed(owned[0])
        next_runner = other if owned[0].runner_id == self.runner.pk else self.runner
        self.assertEqual(self.claim(runner=next_runner).item_id, item_b.pk)

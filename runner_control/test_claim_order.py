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
from work_queue.test_selection import selected_project, source_issue

from .auth import token_digest
from .configuration import configuration_document
from .models import Run, RunnerController, RunnerIdentity
from .native_services import candidates
from .services import RunConflict, claim_run, finish_run, recover_claim
from .settings_models import RunnerSettings
from .test_settings import ConfiguredProjectMixin


class ClaimOrderMixin(ConfiguredProjectMixin):
    def setUp(self):
        super().setUp()
        for credential, material in (
            (self.github, "test-repository-credential"),
            (self.backend, "managed-subscription-login"),
        ):
            credential.set_secret(material)
            type(credential).objects.filter(pk=credential.pk).update(
                encrypted_payload=credential.encrypted_payload
            )
        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        self.runner = RunnerIdentity.objects.create(
            name="ordering", token_digest=token_digest("ordering-credential")
        )

    def another_project(self, name):
        return Project.objects.create(
            name=name, repository_url=f"https://github.com/example/{name.lower()}"
        )

    def another_runner(self):
        return RunnerIdentity.objects.create(
            name="another-ordering-runner",
            token_digest=token_digest("another-credential"),
        )

    def claim(self, *, runner=None, **fields):
        runner = runner or self.runner
        data = {
            "run_id": uuid4(),
            "configuration_revision": configuration_document(runner)["revision"],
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


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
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
                    candidates(self.runner)["project_ids"][0], expected.project_id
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
            candidates(self.runner)["project_ids"], [project_b.pk, self.project.pk]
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
        empty = self.claim(
            project_ids=[], review_project_ids=[], analysis_project_ids=[]
        )
        self.assertEqual(empty.state, Run.State.EMPTY)
        self.assertEqual(
            self.claim(run_id=empty.pk, project_ids=[project_b.pk]).state,
            Run.State.EMPTY,
        )
        item_b.refresh_from_db()
        self.assertEqual(item_b.status, QueueItem.Status.QUEUED)
        with self.assertRaisesMessage(ValidationError, "Configuration changed"):
            self.claim(configuration_revision="stale", project_ids=[project_b.pk])

        other = self.another_runner()
        for _ in range(2):
            self.assertEqual(
                candidates(other)["project_ids"], [project_b.pk, self.project.pk]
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
            candidates(self.runner)["project_ids"], [project_b.pk, self.project.pk]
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
        import_issue(
            project=monitored, **source_issue(labels=["vibearr:priority-high"])
        )
        queued_issue = QueueItem.objects.get(project=monitored)
        unavailable = enqueue_item(
            project=unsupported, title="No recipe", priority="high"
        )
        eligible = enqueue_item(
            project=self.project, title="Qualified manual", priority="low"
        )

        self.assertEqual(
            candidates(self.runner)["project_ids"], [monitored.pk, self.project.pk]
        )
        self.assertEqual(
            candidates(self.runner, manual_only=True)["project_ids"], [self.project.pk]
        )
        self.assertEqual(
            self.claim(manual_only=True, project_ids=[monitored.pk]).state,
            Run.State.EMPTY,
        )
        self.assertEqual(
            self.claim(project_ids=[unsupported.pk]).state, Run.State.EMPTY
        )
        self.assertEqual(self.claim(project_ids=[self.project.pk]).item_id, eligible.pk)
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
        high = ["vibearr:priority-high"]
        import_issue(
            project=monitored, **source_issue(1, labels=[*high, "vibearr:hold"])
        )
        import_issue(
            project=monitored, **source_issue(2, labels=high, body="Depends on: #123")
        )
        import_issue(project=paused, **source_issue(3, labels=high))
        eligible = enqueue_item(project=self.project, title="Unblocked", priority="low")

        self.assertEqual(candidates(self.runner)["project_ids"], [self.project.pk])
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
        projects = Project.objects.bulk_create(
            [
                Project(
                    name=f"Project {index}",
                    repository_url=f"https://github.com/example/p{index}.git",
                )
                for index in range(1000)
            ]
        )
        QueueItem.objects.bulk_create(
            [QueueItem(project=project, title="New work") for project in projects]
        )

        result = candidates(self.runner)
        self.assertEqual(result["project_ids"], [project.pk for project in projects])
        run = self.claim(
            project_ids=result["project_ids"],
            configuration_revision=result["configuration_revision"],
        )
        self.assertEqual(run.item.project_id, projects[0].pk)


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class ConcurrentClaimOrderTests(ClaimOrderMixin, TransactionTestCase):
    def test_two_runner_identities_share_one_claim_and_one_turn(self):
        RunnerController.objects.get_or_create(pk=1)
        other = self.another_runner()
        project_b = self.another_project("B")
        item_a = enqueue_item(project=self.project, title="A")
        enqueue_item(project=self.project, title="More A")
        item_b = enqueue_item(project=project_b, title="B")
        revision = configuration_document(self.runner)["revision"]
        barrier = Barrier(2)

        def compete(runner):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '5s'")
                barrier.wait(timeout=5)
                return claim_run(
                    runner=runner, run_id=uuid4(), configuration_revision=revision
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

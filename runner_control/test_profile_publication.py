from datetime import timedelta
from io import StringIO
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from vibearr_runner.native_contract import PUBLICATION_WINDOW

from .deletion import delete_runner
from .models import Run, RunRetention, RunnerIdentity
from .services import (
    ISSUE_FILING_DISPATCH,
    ISSUE_FILING_RESULT,
    REVIEW_FEEDBACK_DISPATCH,
    REVIEW_FEEDBACK_RESULT,
)
from .settings_models import RunnerSettings


class ProfilePublicationTests(TestCase):
    kinds = (
        (ISSUE_FILING_DISPATCH, ISSUE_FILING_RESULT),
        (REVIEW_FEEDBACK_DISPATCH, REVIEW_FEEDBACK_RESULT),
    )

    def setUp(self):
        self.original = RunnerIdentity.objects.create(
            name="original", enabled=False, token_digest="a" * 64
        )
        self.enrolled = RunnerIdentity.objects.create(
            name="replacement", controller_digest="b" * 64, token_digest="c" * 64
        )

    def publication(self, dispatch, result, state):
        profile = RunnerSettings.objects.create(
            name="Disabled profile", identity=self.original
        )
        now = timezone.now()
        finished_at = (
            now - PUBLICATION_WINDOW - timedelta(seconds=1)
            if state == "expired"
            else now
        )
        run = Run.objects.create(
            runner=self.original,
            state=Run.State.COMPLETED,
            stage=Run.Stage.FINISHED,
            finished_at=finished_at,
            configuration_snapshot={
                "runner_configuration_id": profile.pk,
                "execution_kind": "native",
            },
        )
        run.evidence.create(
            kind=dispatch,
            operation_id=uuid5(run.pk, dispatch),
            payload={"repository_id": 42},
        )
        if state == "unknown":
            run.evidence.create(
                kind=result,
                operation_id=uuid5(run.pk, result),
                payload={"outcome": "unknown"},
            )
        if state == "acknowledged":
            RunRetention.objects.create(run=run, reporting_acknowledged_at=now)
        return profile, run

    def reassign(self, profile):
        call_command(
            "provision_runner",
            self.enrolled.name,
            assign_profile=profile.pk,
            stdout=StringIO(),
        )

    def receipts(self, run):
        return list(run.evidence.values_list("kind", "operation_id", "payload"))

    def test_closed_optional_publication_allows_profile_deletion(self):
        for dispatch, result in self.kinds:
            for state in ("unknown", "expired", "acknowledged"):
                with self.subTest(dispatch=dispatch, state=state):
                    profile, run = self.publication(dispatch, result, state)
                    receipts = self.receipts(run)
                    profile_id = profile.pk
                    delete_runner(profile_id)
                    self.assertFalse(
                        RunnerSettings.objects.filter(pk=profile_id).exists()
                    )
                    self.assertEqual(self.receipts(run), receipts)

    def test_closed_optional_publication_allows_profile_reassignment(self):
        for dispatch, result in self.kinds:
            for state in ("unknown", "expired", "acknowledged"):
                with self.subTest(dispatch=dispatch, state=state):
                    profile, run = self.publication(dispatch, result, state)
                    receipts = self.receipts(run)
                    self.reassign(profile)
                    profile.refresh_from_db()
                    run.refresh_from_db()
                    self.assertEqual(profile.identity_id, self.enrolled.pk)
                    self.assertFalse(profile.enabled)
                    self.assertEqual(run.runner_id, self.original.pk)
                    self.assertEqual(self.receipts(run), receipts)

    def test_open_optional_publication_blocks_profile_changes(self):
        for dispatch, result in self.kinds:
            with self.subTest(dispatch=dispatch):
                profile, run = self.publication(dispatch, result, "open")
                receipts = self.receipts(run)
                with self.assertRaisesMessage(ValidationError, "pending publication"):
                    delete_runner(profile.pk)
                with self.assertRaisesMessage(CommandError, "pending publication"):
                    self.reassign(profile)
                profile.refresh_from_db()
                self.assertEqual(profile.identity_id, self.original.pk)
                self.assertEqual(self.receipts(run), receipts)

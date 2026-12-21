from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings

from credentials.models import Credential, RunnerPreflightGrant
from credentials.test_models import TEST_KEY
from projects.models import Project

from .auth import token_digest
from .models import RunnerIdentity
from .secrets import secret_document
from .test_support import approve_test_project, provision_test_profile


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class SelectedSecretConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.runner = RunnerIdentity.objects.create(
            name="owner", token_digest=token_digest("concurrency-owner")
        )
        self.credential = Credential(name="Backend", provider="github", kind="token")
        self.credential.set_secret("original-private-secret")
        self.credential.save()
        self.profile = provision_test_profile(self.runner, writer=False)
        self.profile.repository_credential = self.credential
        self.profile.save()
        RunnerPreflightGrant.objects.create(
            runner=self.runner, credential=self.credential
        )
        self.project = Project.objects.create(
            name="Concurrency", repository_url="https://github.com/example/concurrency"
        )
        approve_test_project(self.project, self.profile, publish_prs=True)
        self.data = {
            "scope": "preflight",
            "backend": "github",
            "credential_id": self.credential.pk,
            "project_id": self.project.pk,
        }

    def action(self, function, barrier):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout = '5s'")
            barrier.wait(timeout=5)
            return function()
        finally:
            connections.close_all()

    def retrieve(self):
        try:
            return secret_document(self.data, self.runner)
        except ValidationError:
            return None

    def rotate(self):
        credential = Credential.objects.get(pk=self.credential.pk)
        credential.set_secret("rotated-private-secret")
        credential.save()

    def revoke(self):
        Credential.objects.get(pk=self.credential.pk).revoke()

    def test_rotation_racing_delivery_keeps_material_and_version_consistent(self):
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            delivery = pool.submit(self.action, self.retrieve, barrier)
            rotation = pool.submit(self.action, self.rotate, barrier)
            response = delivery.result(timeout=10)
            rotation.result(timeout=10)
        if response is not None:
            pair = response["credential"]["version"], response["material"]["secret"]
            self.assertEqual(pair, (1, "original-private-secret"))
        self.assertIsNone(self.retrieve())
        approve_test_project(self.project, self.profile, publish_prs=True)
        current = self.retrieve()
        self.assertEqual(current["credential"]["version"], 2)
        self.assertEqual(current["material"]["secret"], "rotated-private-secret")

    def test_revocation_racing_delivery_blocks_subsequent_delivery(self):
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            delivery = pool.submit(self.action, self.retrieve, barrier)
            revocation = pool.submit(self.action, self.revoke, barrier)
            response = delivery.result(timeout=10)
            revocation.result(timeout=10)
        if response is not None:
            self.assertEqual(response["material"]["secret"], "original-private-secret")
        self.assertIsNone(self.retrieve())

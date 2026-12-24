import base64
import json
import unittest

from .secret_material import contains_secret, protection_material, redact


class StructuredSecretTests(unittest.TestCase):
    def setUp(self):
        self.access = b"access-token-0123456789"
        self.refresh = b"refresh-token-9876543210"
        self.secret = json.dumps(
            {
                "tokens": {
                    "access_token": self.access.decode(),
                    "refresh_token": self.refresh.decode(),
                }
            }
        ).encode()

    def test_individual_structured_tokens_are_redacted(self):
        self.assertEqual(
            redact(self.access + b" " + self.refresh, self.secret),
            b"[REDACTED] [REDACTED]",
        )

    def test_partial_token_is_withheld_from_stream(self):
        self.assertEqual(
            redact(b"value:" + self.access[:12], self.secret, incomplete=True),
            b"value:",
        )

    def test_individual_token_in_export_is_detected(self):
        self.assertTrue(contains_secret(b"file content " + self.access, self.secret))

    def test_selected_subscription_account_identifiers_are_protected(self):
        selected = json.dumps(
            {
                ".codex/auth.json": {"tokens": {"account_id": "id-17"}},
                ".claude.json": {
                    "oauthAccount": {
                        "accountUuid": "private-account-uuid",
                        "organizationUuid": "private-organization-uuid",
                    }
                },
            }
        ).encode()
        output = b"id-17 private-account-uuid private-organization-uuid"
        self.assertEqual(redact(output, selected), b"[REDACTED] [REDACTED] [REDACTED]")
        for identifier in output.split():
            self.assertTrue(contains_secret(identifier, selected))
        self.assertEqual(
            redact(b"identity:private-organ", selected, incomplete=True), b"identity:"
        )

    def test_codex_user_identity_is_redacted_when_emitted_separately_from_token(self):
        user = "private-codex-user-id"
        for claims in (
            {"sub": user},
            {
                "sub": "alternate-subject",
                "https://api.openai.com/auth": {"chatgpt_user_id": user},
            },
        ):
            payload = (
                base64.urlsafe_b64encode(json.dumps(claims).encode())
                .decode()
                .rstrip("=")
            )
            selected = json.dumps(
                {"tokens": {"id_token": f"fixture.{payload}.signature"}}
            ).encode()
            self.assertEqual(
                redact(f"User {user}".encode(), selected), b"User [REDACTED]"
            )
            self.assertTrue(contains_secret(user.encode(), selected))
        opaque = b'{"tokens":{"id_token":"opaque-fixture-token"}}'
        self.assertEqual(redact(b"opaque-fixture-token", opaque), b"[REDACTED]")
        self.assertEqual(redact(user.encode(), opaque), user.encode())

    def test_invalid_json_still_redacts_full_selected_secret(self):
        self.assertEqual(
            redact(b"prefix:key-not-json-123456789", b"key-not-json-123456789"),
            b"prefix:[REDACTED]",
        )

    def test_no_secret_preserves_output(self):
        self.assertEqual(redact(b"unchanged", b""), b"unchanged")

    def test_nonsecret_auth_metadata_does_not_reject_repository_source(self):
        selected = json.dumps(
            {
                "auth_mode": "chatgptAuthTokens",
                "last_refresh": "1970-01-01T00:00:00Z",
                "tokens": {"access_token": self.access.decode()},
            }
        ).encode()
        source = (
            b'auth_mode = "chatgptAuthTokens"\nlast_refresh = "1970-01-01T00:00:00Z"\n'
        )
        self.assertFalse(contains_secret(source, selected))
        self.assertEqual(redact(source, selected), source)

    def test_disposable_database_url_and_password_are_redacted_with_backend_tokens(
        self,
    ):
        password = "a" * 48
        url = f"postgresql://task:{password}@172.20.0.2:5432/task"
        protected = protection_material(self.secret, url)
        output = self.access + b" " + password.encode() + b" " + url.encode()
        self.assertEqual(redact(output, protected), b"[REDACTED] [REDACTED] [REDACTED]")

    def test_disposable_database_password_in_export_is_rejected_without_model_secret(
        self,
    ):
        password = "a" * 48
        protected = protection_material(
            b"", f"postgresql://task:{password}@172.20.0.2:5432/task"
        )
        self.assertTrue(
            contains_secret(b"connection_password=" + password.encode(), protected)
        )

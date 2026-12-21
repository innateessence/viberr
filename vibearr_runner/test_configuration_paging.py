import json
from base64 import b64encode
from hashlib import sha256
from unittest.mock import patch

from vibearr_runner.client import InvalidResponse, UnavailableError
from vibearr_runner.test_runtime import ServerCase


class ConfigurationPageClientTests(ServerCase):
    configuration_path = "/api/v1/runner/configuration/"

    def setUp(self):
        super().setUp()
        content = json.dumps({"profiles": [], "schema_version": 4}).encode()
        revision = sha256(content).hexdigest()
        self.first_page = {
            "revision": revision,
            "size": len(content),
            "offset": 0,
            "chunk": b64encode(content[:8]).decode("ascii"),
        }
        self.last_page = {
            **self.first_page,
            "offset": 8,
            "chunk": b64encode(content[8:]).decode("ascii"),
        }
        self.next_path = f"{self.configuration_path}?revision={revision}&offset=8"

    def test_invalid_continuations_are_rejected(self):
        self.server.responses[self.configuration_path] = (200, self.first_page)
        for bad_fields in (
            {"offset": 0},
            {"offset": 9},
            {"size": self.last_page["size"] + 1},
            {"revision": "a" * 64},
            {"chunk": ""},
            {"chunk": "?!"},
            {"chunk": "a" * 64},
            {"chunk": b64encode(b"X" * (self.last_page["size"] - 8)).decode("ascii")},
        ):
            with self.subTest(fields=bad_fields):
                self.server.responses[self.next_path] = (
                    200,
                    {**self.last_page, **bad_fields},
                )
                with self.assertRaises(InvalidResponse):
                    self.client.configuration()

    def test_oversized_assembly_is_rejected_before_fetching_continuations(self):
        self.server.responses[self.configuration_path] = (
            200,
            {**self.first_page, "size": 16 * 1048576 + 1},
        )
        with self.assertRaises(InvalidResponse):
            self.client.configuration()
        self.assertEqual(self.server.calls, [("GET", self.configuration_path)])

    def test_continuation_and_assembly_share_one_deadline(self):
        self.client.timeout = 5
        with (
            patch(
                "vibearr_runner.client.time.monotonic", side_effect=[50, 50, 50.8, 51]
            ),
            patch.object(
                self.client, "request", side_effect=[self.first_page, self.last_page]
            ) as request,
            self.assertRaises(UnavailableError),
        ):
            self.client.configuration(timeout=1)
        self.assertEqual(request.call_count, 2)
        first, second = request.call_args_list
        self.assertEqual(first.kwargs["timeout"], 1)
        self.assertAlmostEqual(second.kwargs["timeout"], 0.2)

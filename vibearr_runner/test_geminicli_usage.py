from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest import TestCase

from .gates import UsageReading, UsageWindow
from .geminicli_usage import parse_geminicli_usage


OBSERVED = datetime(2026, 12, 23, 12, tzinfo=UTC)
RESET = OBSERVED + timedelta(days=2)
MODEL = "fixture-gemini-model"


def usage_payload():
    return {
        "status": "SUCCESS",
        "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.7345,
                                "reset_time": RESET.isoformat().replace("+00:00", "Z"),
                            }
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.1,
                            }
                        ],
                    },
                ]
            },
        },
    }


class GeminiCLIUsageTests(TestCase):
    def parse(self, payload, **overrides):
        arguments = {
            "model_id": MODEL,
            "weekly_models": frozenset({MODEL}),
            "observed_at": OBSERVED,
            **overrides,
        }
        return parse_geminicli_usage(payload, **arguments)

    def test_cli_fraction_becomes_one_weekly_percent_window(self):
        payload = usage_payload()
        original = deepcopy(payload)
        reading = self.parse(payload)
        self.assertEqual(
            reading,
            UsageReading(True, (UsageWindow("weekly", 73.45, OBSERVED, RESET),)),
        )
        self.assertEqual(payload, original)

    def test_exhausted_allowance_keeps_reported_reset(self):
        payload = usage_payload()
        group, _ = payload["command"]["data"]["groups"]
        group["buckets"][0]["remaining_fraction"] = 0
        payload["command"]["data"]["groups"] = [group]
        reading = self.parse(payload)
        self.assertEqual(reading.windows, (UsageWindow("weekly", 0, OBSERVED, RESET),))

    def test_exact_percentage_is_preserved_at_integer_reserve(self):
        payload = usage_payload()
        gemini = payload["command"]["data"]["groups"][0]
        gemini["buckets"][0]["remaining_fraction"] = 0.07
        self.assertEqual(self.parse(payload).windows[0].remaining_percent, 7)

    def test_exact_model_mapping_must_be_verified_by_the_caller(self):
        for model_ids in (frozenset(), frozenset({MODEL + "-different"})):
            with (
                self.subTest(model_ids=model_ids),
                self.assertRaisesRegex(ValueError, "selected model"),
            ):
                self.parse(usage_payload(), weekly_models=model_ids)

    def test_requires_successful_usage_command_without_model_turns(self):
        for change in (
            {"status": "ERROR", "error": "private provider message"},
            {"num_turns": 1},
            {"num_turns": False},
            {"conversation_id": "unexpected-conversation"},
            {"usage": {"input_tokens": 3, "output_tokens": 0, "total_tokens": 3}},
            {"command": {"name": "models"}},
        ):
            with self.subTest(change=change):
                with self.assertRaises(ValueError) as failure:
                    self.parse({**usage_payload(), **change})
                self.assertNotIn("private provider message", str(failure.exception))

    def test_unknown_duplicate_or_short_windows_fail_closed(self):
        payload = usage_payload()
        gemini, third_party = payload["command"]["data"]["groups"]
        bucket = gemini["buckets"][0]
        short = {"id": "gemini-5h", "window": "5h"}
        for groups in (
            [],
            [third_party],
            [gemini, gemini],
            [{**gemini, "name": "Other Gemini models"}],
            [{**gemini, "buckets": [bucket, short]}],
            [{**gemini, "buckets": [{**bucket, "id": "gemini-other-weekly"}]}],
        ):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                payload["command"]["data"]["groups"] = groups
                self.parse(payload)

    def test_required_fraction_and_future_aware_reset_remain_strict(self):
        payload = usage_payload()
        gemini = payload["command"]["data"]["groups"][0]
        bucket = gemini["buckets"][0]
        for change in (
            {"remaining_fraction": None, "remaining_count": 73},
            {"remaining_count": 73, "total_count": 100},
            {"remaining_fraction": True},
            {"remaining_fraction": "0.9"},
            {"remaining_fraction": 1.01},
            {"remaining_fraction": float("nan")},
            {"reset_time": None},
            {"reset_time": "private provider message"},
            {"reset_time": "1970-01-01T00:00:00Z"},
            {"reset_time": RESET.replace(tzinfo=None).isoformat()},
            {"reset_time": OBSERVED.isoformat()},
            {"disabled": True},
        ):
            with self.subTest(change=change):
                gemini["buckets"] = [{**bucket, **change}]
                with self.assertRaises(ValueError) as failure:
                    self.parse(payload)
                self.assertNotIn("private provider message", str(failure.exception))

"""Run via manage.py shell on an empty, disposable PostgreSQL database."""

import json
import logging
from statistics import median, quantiles
from time import perf_counter_ns
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from credentials.models import Credential, CredentialSecretVersion

from system_logs.models import SystemLog

try:
    from system_logs.events import Event, log_event
except ModuleNotFoundError as error:
    if error.name != "system_logs.events":
        raise

    def emit_sync_event():
        logging.getLogger("work_queue.tasks").info(
            "GitHub sync finished. Projects synced: %s. New items: %s. Failed projects: %s.",
            4,
            3,
            2,
        )

else:

    def emit_sync_event():
        log_event(Event.SYNC_FINISHED, 4, 3, 2)


def measure(credential, history_size, existing_logs):
    history = []
    for version in range(1, history_size + 1):
        archived = Credential(provider="github", kind="token")
        archived.set_secret(f"benchmark-token-for-version-{version:06d}")
        history.append(
            CredentialSecretVersion(
                credential=credential,
                version=version,
                provider=archived.provider,
                kind=archived.kind,
                encrypted_payload=archived.encrypted_payload,
            )
        )
    CredentialSecretVersion.objects.bulk_create(history)
    SystemLog.objects.bulk_create(
        [
            SystemLog(level="info", source="benchmark", message="Existing fixture")
            for _ in range(existing_logs)
        ]
    )

    for _ in range(10):
        emit_sync_event()

    decryptions = 0
    original_get_secret = Credential.get_secret

    def count_decryption(instance):
        nonlocal decryptions
        decryptions += 1
        return original_get_secret(instance)

    with (
        patch.object(Credential, "get_secret", count_decryption),
        CaptureQueriesContext(connection) as queries,
    ):
        emit_sync_event()

    samples = []
    for _ in range(100):
        start = perf_counter_ns()
        emit_sync_event()
        samples.append((perf_counter_ns() - start) / 1_000_000)

    latest = SystemLog.objects.order_by("-pk").first()
    if (
        latest is None
        or latest.message
        != "GitHub sync finished. Projects synced: 4. New items: 3. Failed projects: 2."
        or SystemLog.objects.count() != min(existing_logs + 111, 10_000)
    ):
        raise RuntimeError("Benchmark event was not stored as expected.")

    return {
        "current_credentials": 1,
        "retained_versions": history_size,
        "starting_log_entries": existing_logs,
        "queries_per_event": len(queries),
        "decryptions_per_event": decryptions,
        "median_ms": round(median(samples), 3),
        "p95_ms": round(quantiles(samples, n=20)[18], 3),
    }


def main():
    if (
        connection.settings_dict["NAME"] != "viberr_check_i07"
        or Credential.all_objects.exists()
        or SystemLog.objects.exists()
    ):
        raise RuntimeError("Use an empty, disposable viberr_check_i07 database.")

    # Deliberately keep fixture creation and teardown outside the measured interval.
    credential = Credential(name="Benchmark fixture", provider="github", kind="token")
    credential.set_secret("benchmark-current-token")
    Credential.objects.bulk_create([credential])
    try:
        for history_size, existing_logs in (
            (1, 0),
            (500, 0),
            (1, 10_000),
            (500, 10_000),
        ):
            try:
                print(json.dumps(measure(credential, history_size, existing_logs)))
            finally:
                CredentialSecretVersion.objects.filter(credential=credential).delete()
                SystemLog.objects.all().delete()
    finally:
        Credential.all_objects.filter(pk=credential.pk).delete()


main()

"""Bound safe transport reads across supervisor restarts."""

import hashlib
import time

from .delivery import DeliveryError, DeliveryReadUnavailable, DeliveryRejected
from .processes import current_read_attempt


class NativeReadWait(Exception):
    pass


class NativeReadExhausted(Exception):
    pass


class ReadAttempt:
    def __init__(self):
        self.was_started = False
        self.no_launch_confirmed = False

    def launched(self):
        self.was_started = True
        self.no_launch_confirmed = False

    def rejected(self):
        self.no_launch_confirmed = not self.was_started


def read(host, key, operation, *, cooldown=0):
    identity = hashlib.sha256(key.encode()).hexdigest()
    records = host.native.setdefault("transport_reads", {})
    record = records.setdefault(identity, {"attempts": 0, "retry_at": 0})
    if record["attempts"] >= 3 and not cooldown:
        raise NativeReadExhausted("Remote read failed after three bounded attempts.")
    now = time.time()
    if now < record["retry_at"]:
        raise NativeReadWait("Waiting for remote read backoff or GitHub rate limit.")
    if record["attempts"] >= 3:
        record.update(attempts=0, retry_at=0)
    previous_attempts = record["attempts"]
    previous_retry_at = record["retry_at"]
    record["attempts"] += 1
    if cooldown and record["attempts"] >= 3:
        # Persist the cooldown before an interrupted read can leave its third attempt unresolved.
        record["retry_at"] = now + cooldown
    host.save()
    attempt = ReadAttempt()
    token = current_read_attempt.set(attempt)
    try:
        result = operation()
    except DeliveryRejected:
        del records[identity]
        host.save()
        raise
    except DeliveryReadUnavailable as exc:
        if attempt.no_launch_confirmed:
            raise DeliveryError(
                "Git read could not launch; inspect the runner transport."
            ) from None
        exhausted = record["attempts"] >= 3
        delay = cooldown if exhausted and cooldown else 2 ** (record["attempts"] - 1)
        record["retry_at"] = max(record["retry_at"], time.time() + delay, exc.retry_at)
        host.save()
        if exhausted and not cooldown:
            raise NativeReadExhausted(
                "Remote read failed after three bounded attempts."
            ) from None
        raise NativeReadWait(
            "Temporary remote read failure; waiting before retry."
        ) from None
    finally:
        current_read_attempt.reset(token)
        if attempt.no_launch_confirmed:
            record.update(attempts=previous_attempts, retry_at=previous_retry_at)
            host.save()
    del records[identity]
    host.save()
    return result

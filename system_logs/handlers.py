import logging
import threading
import traceback
from datetime import timedelta
from functools import partial

from django.db import connection, transaction
from django.db.models import Q, Subquery
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .events import Event, structured_record

RETENTION_DAYS = 7
MAX_ENTRIES = 10000
# Uses PostgreSQL's two-int advisory lock namespace, independent of other locks.
_RETENTION_LOCK = (0x56494245, 0x4C4F4753)
_state = threading.local()


def retention_cutoff():
    return timezone.now() - timedelta(days=RETENTION_DAYS)


@sensitive_variables()
def safe_record(record):
    from .redaction import redact, secret_values

    try:
        if type(record.msg) is Event:
            return structured_record(record)
        source = record.name
        message = record.getMessage()
        if record.name.startswith(("django.request", "django.security")):
            request = getattr(record, "request", None)
            match = getattr(request, "resolver_match", None)
            route = getattr(match, "route", None) or "unmatched route"
            message = f"HTTP {getattr(record, 'status_code', 'error')} · {route}"
        details = ""
        if record.exc_info and record.exc_info[0]:
            frames = traceback.extract_tb(record.exc_info[2])
            details = record.exc_info[0].__name__ + "\n"
            details += "\n".join(
                f"{frame.filename}:{frame.lineno} in {frame.name}" for frame in frames
            )
        if len(source) + len(message) + len(details) > 65536:
            raise ValueError("Oversized log record")
        if connection.in_atomic_block:
            # A failed credential query must leave the caller's transaction usable.
            with transaction.atomic():
                secrets = secret_values()
        else:
            secrets = secret_values()
        return (
            redact(source, secrets)[:120],
            redact(message, secrets)[:4000],
            redact(details, secrets)[:8000],
        )
    except Exception:
        return (
            "application",
            "Log message withheld because credential redaction is unavailable.",
            "",
        )


@sensitive_variables()
def persist_record(created_at, level, source, message, details):
    previous = getattr(_state, "active", False)
    _state.active = True
    try:
        from .models import SystemLog

        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", _RETENTION_LOCK)
            SystemLog.objects.create(
                created_at=created_at,
                level=level,
                source=source,
                message=message,
                details=details,
            )
            cutoff = retention_cutoff()
            boundary = (
                SystemLog.objects.filter(created_at__gte=cutoff)
                .order_by("-pk")
                .values("pk")[MAX_ENTRIES - 1 : MAX_ENTRIES]
            )
            SystemLog.objects.filter(
                Q(created_at__lt=cutoff) | Q(pk__lt=Subquery(boundary))
            ).delete()
    except Exception:
        # Logging must not fail callers when storage is unavailable.
        pass
    finally:
        _state.active = previous


class SystemLogHandler(logging.Handler):
    def createLock(self):
        # Database transactions serialize storage across threads and processes.
        self.lock = None

    @sensitive_variables()
    def emit(self, record):
        if record.levelno < logging.INFO or getattr(_state, "active", False):
            return
        _state.active = True
        try:
            levels = (
                (50, "critical"),
                (40, "error"),
                (30, "warning"),
                (20, "info"),
            )
            level = next(
                value for threshold, value in levels if record.levelno >= threshold
            )
            created_at = timezone.now()
            event = safe_record(record)
            # Only redacted data survives until commit. The retention lock must
            # not be held while the caller still owns application row locks.
            transaction.on_commit(partial(persist_record, created_at, level, *event))
        except Exception:
            # Storage and transaction failures cannot fail the caller.
            pass
        finally:
            _state.active = False

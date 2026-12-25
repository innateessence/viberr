import logging
from enum import Enum


class Event(Enum):
    IMPORT_NO_CREDENTIAL = (
        "work_queue.tasks",
        logging.INFO,
        "Auto issue import skipped: select an available GitHub API credential in Settings.",
        0,
    )
    IMPORT_WRONG_CREDENTIAL = (
        "work_queue.tasks",
        logging.ERROR,
        "Auto issue import skipped: the selected credential must be a GitHub token.",
        0,
    )
    IMPORT_DECRYPTION_FAILED = (
        "work_queue.tasks",
        logging.ERROR,
        "Auto issue import skipped: unable to decrypt the selected credential.",
        0,
    )
    IMPORT_PROJECT_FAILED = (
        "work_queue.tasks",
        logging.WARNING,
        "GitHub import failed for project %d; check API access and retry next scheduled sync.",
        1,
    )
    DISCOVERY_PROJECT_FAILED = (
        "work_queue.tasks",
        logging.WARNING,
        "GitHub discovery failed for project %d; retry next scheduled sync.",
        1,
    )
    SYNC_FINISHED = (
        "work_queue.tasks",
        logging.INFO,
        "GitHub sync finished. Projects synced: %d. New items: %d. Failed projects: %d.",
        3,
    )
    IMPORT_RETRY_QUEUED = (
        "work_queue.import_jobs",
        logging.WARNING,
        "Issue import failed; retry queued.",
        0,
    )
    DISCOVERY_SETTINGS_SAVED = (
        "credentials.views",
        logging.INFO,
        "Issue discovery settings saved.",
        0,
    )
    CREDENTIAL_CREATED = (
        "credentials.views",
        logging.INFO,
        "Credential %d created.",
        1,
    )
    CREDENTIAL_UPDATED = (
        "credentials.views",
        logging.INFO,
        "Credential %d updated.",
        1,
    )
    CREDENTIAL_REVOKED = (
        "credentials.views",
        logging.INFO,
        "Credential %d revoked.",
        1,
    )

    def __str__(self):
        return self.value[2]


def valid_fields(fields, count):
    # Only database IDs and counters belong in this catalogue.
    return (
        type(fields) is tuple
        and len(fields) == count
        and all(type(field) is int and 0 <= field < 2**63 for field in fields)
    )


def log_event(event, *fields):
    source, level, _, count = event.value
    if not valid_fields(fields, count):
        # Keep rejected arguments out of console logs as well.
        logging.getLogger(source).log(level, "Invalid application event withheld.")
        return
    logging.getLogger(source).log(level, event, *fields, stacklevel=2)


def structured_record(record):
    source, level, message, count = record.msg.value
    if (
        type(record.name) is not str
        or record.name != source
        or type(record.levelno) is not int
        or record.levelno != level
        or record.exc_info is not None
        or not valid_fields(record.args, count)
    ):
        raise ValueError("Invalid application event")
    return source, message % record.args, ""

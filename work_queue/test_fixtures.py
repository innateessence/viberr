from django.utils import timezone

from .decisions import assessment_input_digest, triage_identity
from .models import QueueItem


def assess_issue(item, *, prerequisites=(), comments=None):
    """Give an existing test issue an explicitly reviewed, current assessment."""
    issue = {
        "number": item.issue_number,
        "title": item.source_metadata.get("title", item.title),
        "body": item.source_metadata.get("body", item.instructions),
    }
    item.assessment_version += 1
    item.assessment = {
        "identity": triage_identity(item),
        "assessed_at": timezone.now().isoformat(),
        "input_digest": assessment_input_digest(
            issue, [] if comments is None else comments
        ),
        "recommendation": "ready",
        "reason": "The test issue has implementable scope.",
        "question": "",
        "prerequisites": list(prerequisites),
    }
    QueueItem.objects.filter(pk=item.pk).update(
        assessment_version=item.assessment_version, assessment=item.assessment
    )
    return item

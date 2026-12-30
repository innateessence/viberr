from django.utils import timezone

from viberr_runner.worker_health import valid_automatic_environment

from .models import RunnerHealth

ENVIRONMENT_POLICY_FIELDS = (
    "validation_profile",
    "cpu_limit",
    "memory_mb",
    "pids_limit",
    "workspace_mb",
)


def qualified_automatic_environment(runner):
    health = RunnerHealth.objects.filter(runner=runner).first()
    if health is None or not isinstance(health.report, dict):
        return ""
    now = timezone.now()
    checked_at = health.report.get("worker_qualification_checked_at")
    digest = health.report.get("automatic_environment")
    if (
        health.report.get("worker_qualification") == "qualified"
        and 0 <= (now - health.received_at).total_seconds() <= 90
        and type(checked_at) is int
        and 0 <= int(now.timestamp()) - checked_at <= 90
        and valid_automatic_environment(digest)
    ):
        return digest
    return ""


def automatic_environment_changed(attempt, current_policy, environment):
    previous_policy = attempt.get("execution_policy", {})
    if not previous_policy or not current_policy:
        return False
    previous_environment = attempt.get("automatic_environment")
    return (
        any(
            previous_policy.get(key) != current_policy.get(key)
            for key in ENVIRONMENT_POLICY_FIELDS
        )
        or set(previous_policy.get("network_hosts", ()))
        != set(current_policy.get("network_hosts", ()))
        or bool(
            previous_environment and environment and environment != previous_environment
        )
    )

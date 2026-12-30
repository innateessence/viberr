from django.utils import timezone

from viberr_runner.automatic import automatic_project
from viberr_runner.worker_health import valid_automatic_environment

from .models import RunnerHealth

ENVIRONMENT_POLICY_FIELDS = (
    "validation_profile",
    "cpu_limit",
    "memory_mb",
    "pids_limit",
    "workspace_mb",
)
PROJECT_SETUP_VERSION = 1
PROJECT_SETUP_RECIPE = "project_setup_recipe_digest"
PROJECT_SETUP_UNQUALIFIED = "Wait for a qualified Automatic project setup worker."
LEGACY_AUTOMATIC_HOLD = (
    "The original Automatic run uses a retired setup recipe. "
    "Reconcile its existing operations with the matching worker image."
)


def current_worker_health(runner):
    health = RunnerHealth.objects.filter(runner=runner).first()
    if health is None or not isinstance(health.report, dict):
        return None
    now = timezone.now()
    checked_at = health.report.get("worker_qualification_checked_at")
    if (
        0 <= (now - health.received_at).total_seconds() <= 90
        and type(checked_at) is int
        and 0 <= int(now.timestamp()) - checked_at <= 90
    ):
        return health.report
    return None


def qualified_automatic_environment(runner):
    report = current_worker_health(runner)
    if report is None or report.get("worker_qualification") != "qualified":
        return ""
    digest = report.get(PROJECT_SETUP_RECIPE)
    if valid_automatic_environment(digest):
        return digest
    return ""


def project_setup_claim(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(
        snapshot.get("execution_policy"), dict
    ):
        return False
    version = snapshot.get("project_setup_version")
    return (
        type(version) is int
        and version == PROJECT_SETUP_VERSION
        and automatic_project(snapshot)
        and valid_automatic_environment(snapshot.get(PROJECT_SETUP_RECIPE))
    )


def automatic_environment_changed(attempt, current_policy, environment):
    previous_policy = attempt.get("execution_policy", {})
    if (
        not previous_policy
        or not current_policy
        or not project_setup_claim(attempt)
        or current_policy.get("validation_profile")
        != previous_policy.get("validation_profile")
        or not valid_automatic_environment(environment)
    ):
        return False
    previous_environment = attempt[PROJECT_SETUP_RECIPE]
    return (
        any(
            previous_policy.get(key) != current_policy.get(key)
            for key in ENVIRONMENT_POLICY_FIELDS
        )
        or set(previous_policy.get("network_hosts", ()))
        != set(current_policy.get("network_hosts", ()))
        or environment != previous_environment
    )

from django.utils import timezone

from viberr_runner.automatic import automatic_project
from viberr_runner.native_contract import (
    digest,
    identifier,
    validate_project_setup_blocker,
)
from viberr_runner.worker_health import (
    PROJECT_SETUP_CAPABILITIES,
    PROJECT_SETUP_RECIPE,
    valid_automatic_environment,
    valid_project_setup_capabilities,
)

from .models import RunnerHealth

PROJECT_SETUP_VERSION = 1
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
    if (
        report is None
        or report.get("worker_qualification") != "qualified"
        or not valid_automatic_environment(report.get(PROJECT_SETUP_RECIPE))
    ):
        return {}
    return report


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


def effective_project_setup_capabilities(environment, policy):
    capabilities = environment.get(PROJECT_SETUP_CAPABILITIES)
    if not policy or not valid_project_setup_capabilities(capabilities):
        return None
    limits = {
        "cpu": policy.get("cpu_limit"),
        "memory_mb": policy.get("memory_mb"),
        "pids": policy.get("pids_limit"),
        "workspace_mb": policy.get("workspace_mb"),
    }
    if limits != capabilities["limits"]:
        return None
    return {
        "limits": limits,
        "acquisition_hosts": sorted(
            set(capabilities["acquisition_hosts"]).intersection(
                policy.get("network_hosts", ())
            )
        ),
    }


def validate_project_setup_blocker_binding(run, blocker):
    from .project_setup_authority import require_setup_profile
    from .services import RunConflict

    if not project_setup_claim(run.configuration_snapshot):
        raise RunConflict(
            "An Automatic environment blocker requires its original project setup claim."
        )
    validate_project_setup_blocker(blocker)
    if "resource_limit" not in blocker:
        return
    proof = blocker["proof"]
    manifest, receipt = proof["manifest"], proof["receipt"]
    context = (
        run.contexts.filter(pk=identifier(run.context_reference)).first()
        if run.context_reference
        else None
    )
    if (
        manifest["run_id"] != str(run.pk)
        or context is None
        or not isinstance(context.document, dict)
        or context.document.get("run_id") != str(run.pk)
        or context.digest != digest(context.document)
    ):
        raise RunConflict(
            "The project setup resource hold lacks its original run and context."
        )
    require_setup_profile(
        run,
        context,
        {
            "manifest": manifest,
            "execution_identity": receipt["execution_identity"],
            "started_at": receipt["started_at"],
            "ended_at": receipt["ended_at"],
            "binding": proof["binding"],
        },
    )


def automatic_environment_changed(run, current_policy, environment):
    from .services import RunConflict

    attempt = run.configuration_snapshot
    previous = attempt.get(PROJECT_SETUP_CAPABILITIES)
    current = effective_project_setup_capabilities(environment, current_policy)
    if (
        not project_setup_claim(attempt)
        or not valid_project_setup_capabilities(previous)
        or current is None
    ):
        return False
    termination = run.evidence.filter(kind="native_termination").last()
    blocker = termination.payload.get("project_setup_blocker") if termination else None
    try:
        validate_project_setup_blocker_binding(run, blocker)
    except (RunConflict, ValueError, TypeError, KeyError):
        return False
    previous_hosts = set(previous["acquisition_hosts"])
    current_hosts = set(current["acquisition_hosts"])
    if not previous_hosts <= current_hosts or any(
        current["limits"][key] < limit for key, limit in previous["limits"].items()
    ):
        return False
    if "resource_limit" in blocker:
        key = blocker["resource_limit"]
        return current["limits"][key] > previous["limits"][key]
    missing = set(blocker["missing_acquisition_hosts"])
    return not missing & previous_hosts and missing <= current_hosts

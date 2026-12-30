"""Immutable recipes for the dedicated compact worker."""

from dataclasses import replace

from .build_plan import PACKAGE_HOSTS
from .contracts import Profile
from .integrated_profiles import ARGV as MODEL_ARGV, profiles as installed_profiles
from .project_setup import PROJECT_PROFILES

RUNTIME = "compact-worker-v1"
PROJECT_ARGV = (
    "/usr/local/bin/python",
    "-I",
    "-m",
    "viberr_executor.project_setup_task",
)
PROJECT_ACQUIRE_ARGV = (*PROJECT_ARGV, "acquire")
PROJECT_SETUP_ARGV = (*PROJECT_ARGV, "setup")
PROJECT_VERIFY_ARGV = (*PROJECT_ARGV, "verify")
PROJECT_OFFLINE_ARGV = {PROJECT_SETUP_ARGV, PROJECT_VERIFY_ARGV}
PROJECT_MODEL_ARGV = (*MODEL_ARGV, "--project-model")
REQUIRED_BOUNDARY_CHECKS = {
    "container-ceilings",
    "task-uid-capabilities",
    "trusted-state-denial",
    "runner-control-denial",
    "direct-egress-denial",
    "descendant-termination",
    "cross-phase-reset",
    "source-build-isolation",
    "pause-resume-deadline",
    "cancel-and-retry-reconciliation",
    "restart-reconciliation",
    "runner-worker-separation",
    "production-network-denial",
    "local-database-privilege",
    "local-database-reset",
    "pid-exhaustion-control-api",
    "memory-exhaustion-control-api",
    "bounded-logs",
    "authenticated-control",
}
ROLES = (
    "intake",
    "specification",
    "build",
    "reviewer-code",
    "reviewer-security",
    "reviewer-ux",
    "reviewer-ui",
    "decision",
)


def role_name(profile_id):
    for prefix in ("factory-", "automatic-"):
        if profile_id.startswith(prefix):
            role = profile_id.removeprefix(prefix)
            return role if role in ROLES else None
    return None


def source_access(profile_id):
    role = role_name(profile_id)
    if (
        profile_id
        in {
            "browser-ui",
            *PROJECT_PROFILES.values(),
        }
        or role in ROLES
        and role != "build"
    ):
        return "read_only"
    return "read_write"


def project_verify_profile(image, limits):
    return Profile(
        PROJECT_PROFILES["verify"], 1, image, "validation", PROJECT_VERIFY_ARGV, limits
    )


def profiles(image, requirements_digest):
    installed, validation = installed_profiles(image, requirements_digest)
    agent = next(profile for profile in installed if profile.phase == "agent")
    installed.extend(replace(agent, profile_id="factory-" + role) for role in ROLES)
    installed.extend(
        replace(
            agent,
            profile_id="automatic-" + role,
            argv=PROJECT_MODEL_ARGV,
            database_image="",
        )
        for role in ROLES
    )
    installed.extend(
        (
            Profile(
                PROJECT_PROFILES["acquire"],
                1,
                image,
                "setup",
                PROJECT_ACQUIRE_ARGV,
                agent.limits,
                PACKAGE_HOSTS,
            ),
            Profile(
                PROJECT_PROFILES["setup"],
                1,
                image,
                "setup",
                PROJECT_SETUP_ARGV,
                agent.limits,
            ),
            project_verify_profile(image, agent.limits),
        )
    )
    return installed, validation

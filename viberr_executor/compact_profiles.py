"""Immutable recipes for the dedicated compact worker."""

from dataclasses import replace

from .build_plan import PACKAGE_HOSTS
from .contracts import Profile
from .dynamic_build import SETUP_PROFILE_ID, profiles as dynamic_profiles
from .integrated_profiles import profiles as installed_profiles
from .project_setup import PROJECT_PROFILES
from .tool_resolution import TOOL_RESOLUTION_PROFILE_ID, tool_resolution_profile

RUNTIME = "compact-worker-v1"
PROJECT_ARGV = (
    "/usr/local/bin/python",
    "-I",
    "-m",
    "viberr_executor.project_setup_task",
)
PROJECT_ACQUIRE_ARGV = (*PROJECT_ARGV, "acquire")
PROJECT_SETUP_ARGV = (*PROJECT_ARGV, "setup")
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


def source_access(profile_id):
    role = profile_id.removeprefix("factory-")
    if (
        profile_id
        in {
            "browser-ui",
            SETUP_PROFILE_ID,
            TOOL_RESOLUTION_PROFILE_ID,
            *PROJECT_PROFILES.values(),
        }
        or role in ROLES
        and role != "build"
    ):
        return "read_only"
    return "read_write"


def profiles(image, requirements_digest):
    installed, validation = installed_profiles(image, requirements_digest)
    agent = next(profile for profile in installed if profile.phase == "agent")
    installed.extend(replace(agent, profile_id="factory-" + role) for role in ROLES)
    installed.extend(dynamic_profiles(image, agent.limits))
    installed.append(tool_resolution_profile(image, agent.limits))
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
        )
    )
    return installed, validation

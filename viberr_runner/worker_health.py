import os
import re
import time

WORKER_QUALIFICATION = ("qualified", "unqualified", "unavailable")
PROJECT_SETUP_RECIPE = "project_setup_recipe_digest"
PROJECT_SETUP_CAPABILITIES = "project_setup_capabilities"


def valid_automatic_environment(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def valid_project_setup_capabilities(value):
    from viberr_executor.contracts import Limits, Rejected, public_host

    if not isinstance(value, dict) or value.keys() != {"limits", "acquisition_hosts"}:
        return False
    hosts = value["acquisition_hosts"]
    if (
        not isinstance(hosts, list)
        or len(hosts) > 64
        or not all(map(public_host, hosts))
    ):
        return False
    try:
        Limits.parse(value["limits"])
    except Rejected:
        return False
    return hosts == sorted(set(hosts))


def project_setup_capabilities(capabilities, recipe):
    from viberr_executor.build_plan import PACKAGE_ORIGINS
    from viberr_executor.contracts import Rejected
    from viberr_executor.validation_profile import (
        AUTOMATIC_PROFILE_ID,
        ValidationProfile,
    )

    from .automatic import AutomaticEnvironmentError
    from .project_setup import project_operation_profiles

    try:
        selected = ValidationProfile.parse(
            capabilities.get("validation_profile")
        ).for_recipe(AUTOMATIC_PROFILE_ID)
        profiles = project_operation_profiles(None, capabilities)
        if selected.digest != recipe or selected.executor_profiles() != [
            profiles["verify"]
        ]:
            return None
    except (AutomaticEnvironmentError, Rejected, TypeError, ValueError):
        return None
    return {
        "limits": profiles["verify"].data()["limits"],
        "acquisition_hosts": sorted(
            PACKAGE_ORIGINS.keys() & set(profiles["acquire"].network_hosts)
        ),
    }


class WorkerHealth:
    """Sample authenticated worker qualification during existing runner reporting."""

    def __init__(self):
        self.report = {}

    def __call__(self):
        if not os.environ.get("VIBERR_EXECUTOR_URL"):
            return {}
        now = int(time.time())
        if 0 <= now - self.report.get("worker_qualification_checked_at", 0) < 30:
            return self.report
        status, observations = self.qualification()
        self.report = {
            "worker_qualification": status,
            "worker_qualification_checked_at": int(time.time()),
            **observations,
        }
        return self.report

    def qualification(self):
        try:
            from viberr_executor import (
                SLOT_PROTOCOL_VERSION,
                SLOT_QUALIFICATION_VERSION,
            )
            from viberr_executor.client import Client, ExecutorUnavailable
            from viberr_executor.control_token import read_control_token
        except ModuleNotFoundError as exc:
            if exc.name != "viberr_executor":
                raise
            return "unavailable", {}

        try:
            capabilities = Client(
                os.environ["VIBERR_EXECUTOR_URL"],
                read_control_token(os.environ["VIBERR_EXECUTOR_TOKEN_FILE"]),
                timeout=2,
            ).capabilities()
        except (ExecutorUnavailable, KeyError, OSError, ValueError):
            return "unavailable", {}
        if (
            capabilities.get("schema_version") != 1
            or capabilities.get("protocol_version") != SLOT_PROTOCOL_VERSION
            or capabilities.get("qualification_version") != SLOT_QUALIFICATION_VERSION
            or type(capabilities.get("qualified")) is not bool
        ):
            return "unavailable", {}
        if not capabilities["qualified"]:
            return "unqualified", {}
        environment = capabilities.get("automatic_environment")
        recipe = capabilities.get(PROJECT_SETUP_RECIPE)
        observations = {}
        if valid_automatic_environment(environment):
            observations["automatic_environment"] = environment
        if valid_automatic_environment(recipe):
            observations[PROJECT_SETUP_RECIPE] = recipe
            evidence = project_setup_capabilities(capabilities, recipe)
            if evidence is not None:
                observations[PROJECT_SETUP_CAPABILITIES] = evidence
        return "qualified", observations

import os
import re
import time

WORKER_QUALIFICATION = ("qualified", "unqualified", "unavailable")


def valid_automatic_environment(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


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
        status, environment, recipe = self.qualification()
        self.report = {
            "worker_qualification": status,
            "worker_qualification_checked_at": int(time.time()),
        }
        if environment:
            self.report["automatic_environment"] = environment
        if recipe:
            self.report["project_setup_recipe_digest"] = recipe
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
            return "unavailable", "", ""

        try:
            capabilities = Client(
                os.environ["VIBERR_EXECUTOR_URL"],
                read_control_token(os.environ["VIBERR_EXECUTOR_TOKEN_FILE"]),
                timeout=2,
            ).capabilities()
        except (ExecutorUnavailable, KeyError, OSError, ValueError):
            return "unavailable", "", ""
        if (
            capabilities.get("schema_version") != 1
            or capabilities.get("protocol_version") != SLOT_PROTOCOL_VERSION
            or capabilities.get("qualification_version") != SLOT_QUALIFICATION_VERSION
            or type(capabilities.get("qualified")) is not bool
        ):
            return "unavailable", "", ""
        if not capabilities["qualified"]:
            return "unqualified", "", ""
        environment = capabilities.get("automatic_environment")
        recipe = capabilities.get("project_setup_recipe_digest")
        return (
            "qualified",
            environment if valid_automatic_environment(environment) else "",
            recipe if valid_automatic_environment(recipe) else "",
        )

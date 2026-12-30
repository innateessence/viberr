"""Automatic selection and readback of superseded check documents."""

import re

from .native_contract import NativeContractError, canonical, digest, identifier

MAX_PROPOSAL = 16 * 1024
MAX_FROZEN_PROPOSAL = 224 * 1024
MAX_INPUTS = 128
ENVIRONMENT_BLOCKED = "environment_blocked"
TERMINAL_OUTCOMES = {"needs_input", "waiting", ENVIRONMENT_BLOCKED}

RESOLUTION_FIELDS = {
    "operation_id",
    "source_digest",
    "catalog_digest",
    "receipt_digest",
    "packages_digest",
}
BOUND_RESOLUTION_FIELDS = RESOLUTION_FIELDS | {
    "policy_digest",
    "proposal_digest",
    "worker_boot",
    "schema_version",
    "request_digest",
}
PACKAGE_OBSERVATION_FIELDS = {
    "packages",
    "packages_digest",
    "receipt_digest",
    "source_digest",
    "operation_id",
    "plan_digest",
    "policy_digest",
    "proposal_digest",
    "worker_boot",
    "maven_operations",
}
HASH = re.compile(r"[0-9a-f]{64}")


class AutomaticChecksError(ValueError):
    environment_blocker = False

    def __init__(self, message, outcome="needs_input", *, environment_blocker=False):
        self.outcome = outcome
        if environment_blocker:
            self.environment_blocker = True
        super().__init__(message)


class AutomaticEnvironmentError(AutomaticChecksError):
    environment_blocker = True

    def __init__(self, message):
        super().__init__(message, outcome="waiting")


def is_automatic_profile(profile_id):
    if not profile_id:
        return False
    try:
        from viberr_executor.validation_profile import AUTOMATIC_PROFILE_ID
    except ModuleNotFoundError as exc:
        if exc.name != "viberr_executor":
            raise
        return False
    return profile_id == AUTOMATIC_PROFILE_ID


def automatic_project(snapshot):
    profile_id = snapshot.get("execution_policy", {}).get("validation_profile")
    return is_automatic_profile(profile_id)


def _is_hash(value):
    return isinstance(value, str) and bool(HASH.fullmatch(value))


def _validate_archived_receipt(proposal):
    packages = proposal["packages"]
    tools = proposal.get("tools", [])
    receipt = proposal.get("tool_resolution")
    if (
        not isinstance(packages, list)
        or len(packages) > (512 if receipt is not None else 24)
        or not isinstance(tools, list)
        or len(tools) > 24
        or any(not isinstance(row, dict) for row in packages + tools)
    ):
        raise AutomaticChecksError(
            "Invalid archived Automatic tool or package inventory."
        )
    if receipt is None and "tool_resolution" not in proposal:
        if "jvm_resolution" in proposal:
            raise AutomaticChecksError(
                "Archived package observation has no original receipt."
            )
        return
    if not isinstance(receipt, dict) or receipt.keys() not in (
        RESOLUTION_FIELDS,
        BOUND_RESOLUTION_FIELDS,
    ):
        raise AutomaticChecksError("Invalid archived Automatic resolution receipt.")
    bound = receipt.keys() == BOUND_RESOLUTION_FIELDS
    identifiers = {"operation_id", "worker_boot"} if bound else {"operation_id"}
    for key in identifiers:
        identifier(receipt[key])
    if (
        any(
            not _is_hash(receipt[key])
            for key in receipt.keys() - identifiers - {"schema_version"}
        )
        or not packages
        or not tools
        or receipt["packages_digest"] != digest(packages)
        or bound
        and (
            type(receipt["schema_version"]) is not int
            or receipt["schema_version"] != 2
            or receipt["request_digest"] != digest(tools)
        )
    ):
        raise AutomaticChecksError(
            "Archived Automatic package observations differ from their receipt."
        )
    if "jvm_resolution" not in proposal:
        return
    extra = proposal["jvm_resolution"]
    if (
        not bound
        or not isinstance(extra, dict)
        or extra.keys() != PACKAGE_OBSERVATION_FIELDS
        or not isinstance(extra["packages"], list)
        or not 1 <= len(extra["packages"]) <= 512
        or not isinstance(extra["maven_operations"], list)
        or not _is_hash(extra["plan_digest"])
        or not _is_hash(extra["receipt_digest"])
        or extra["packages_digest"] != digest(extra["packages"])
        or any(
            extra[key] != receipt[key]
            for key in (
                "source_digest",
                "policy_digest",
                "proposal_digest",
                "worker_boot",
            )
        )
    ):
        raise AutomaticChecksError(
            "Archived package observation differs from its original authority."
        )
    identifier(extra["operation_id"])


def validate_automatic_checks(proposal):
    required = {"schema_version", "inputs", "packages", "checks"}
    if (
        not isinstance(proposal, dict)
        or not required
        <= proposal.keys()
        <= required | {"package_manifest", "tools", "tool_resolution", "jvm_resolution"}
        or type(proposal["schema_version"]) is not int
        or proposal["schema_version"] != 1
        or not isinstance(proposal["inputs"], list)
        or not 1 <= len(proposal["inputs"]) <= MAX_INPUTS
    ):
        raise AutomaticChecksError("Invalid archived Automatic checks document.")
    try:
        from viberr_executor.build_plan import (
            BuildPlanError,
            parse_build_plan,
            relative_path,
        )
    except ModuleNotFoundError as exc:
        if exc.name != "viberr_executor":
            raise
        raise AutomaticEnvironmentError(
            "Install viberr-runner[native-runtime] to validate archived Automatic checks."
        ) from None
    try:
        max_bytes = (
            MAX_FROZEN_PROPOSAL if "tool_resolution" in proposal else MAX_PROPOSAL
        )
        if len(canonical(proposal)) > max_bytes:
            raise AutomaticChecksError(
                "Archived Automatic checks exceed their byte limit."
            )
        locks = []
        for row in proposal["inputs"]:
            if (
                not isinstance(row, dict)
                or not {"path", "sha256"}
                <= row.keys()
                <= {"path", "sha256", "dependency"}
                or type(row.get("dependency", True)) is not bool
                or row["sha256"] != ""
                and not _is_hash(row["sha256"])
            ):
                raise AutomaticChecksError("Invalid archived Automatic input.")
            locks.append(
                {
                    "path": relative_path(row["path"]),
                    "sha256": row["sha256"] or "0" * 64,
                }
            )
        if "package_manifest" in proposal and relative_path(
            proposal["package_manifest"]
        ) not in {lock["path"] for lock in locks}:
            raise AutomaticChecksError(
                "Archived package manifest is outside the original inputs."
            )
        _validate_archived_receipt(proposal)
        parse_build_plan(
            {
                "schema_version": 2,
                "locks": locks,
                "packages": [],
                "checks": proposal["checks"],
            }
        )
    except (BuildPlanError, NativeContractError) as exc:
        raise AutomaticChecksError(str(exc)) from None
    return proposal


def baseline_digest(proposal):
    return digest(validate_automatic_checks(proposal))

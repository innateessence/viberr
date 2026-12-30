"""Image-owned operation contracts for supplied build plans."""

import re

from .build_outputs import BuildOutputError, parse_build_outputs
from .build_plan import (
    PACKAGE_HOSTS,
    package_host,
    parse_build_plan,
    require_separate_tool_targets,
)
from .contracts import Profile, Rejected, canonical, digest, identifier, sha256

SETUP_PROFILE_ID = "dynamic-build-setup"
VALIDATION_PROFILE_ID = "dynamic-build-validation"
TASK_ARGV = ("/usr/local/bin/python", "-I", "-m", "viberr_executor.build_task")
SETUP_ARGV = (*TASK_ARGV, "download")
VALIDATION_ARGV = (*TASK_ARGV, "validate")
BUILD_WAITING_EXPORT_ERROR = "The verified build environment is unavailable."
WAITING_EXITS = {
    20: "A pinned build package was unavailable or failed download verification.",
    21: "The pinned build environment could not be materialized within the slot limits.",
}
PREPARATION_SCHEMA = 1
PINNED_PREPARATION_SCHEMA = 1
PREPARATION_MAVEN_MISSING = "Gradle requires additional verified Maven artifacts."
PREPARATION_LAUNCHER_MISSING = (
    "A required launcher is unavailable in the resolved Linux toolchain."
)


def preparation_binding(value):
    common = {"policy_digest", "proposal_digest"}
    resolution = {
        "resolution_operation_id",
        "resolution_receipt_digest",
        "request_digest",
    }
    pinned = {"package_setup_receipt_digest"}
    if not isinstance(value, dict) or value.keys() not in (
        common | resolution,
        common | resolution | {"maven_operations"},
        common | pinned,
    ):
        raise Rejected(
            "Environment preparation requires the original setup and proposal."
        )
    if "resolution_operation_id" in value:
        identifier(value["resolution_operation_id"])
    for key in value.keys() - {"resolution_operation_id", "maven_operations"}:
        sha256(value[key])
    if "maven_operations" in value:
        from .tool_resolution_jvm import MAX_MAVEN_ROUNDS

        entries = value["maven_operations"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_MAVEN_ROUNDS:
            raise Rejected(
                "Gradle preparation exceeds its Maven acquisition round limit."
            )
        seen = set()
        for row in entries:
            if not isinstance(row, dict) or row.keys() != {
                "operation_id",
                "receipt_digest",
            }:
                raise Rejected("Gradle preparation requires each exact Maven receipt.")
            operation_id = identifier(row["operation_id"])
            sha256(row["receipt_digest"])
            if operation_id in seen:
                raise Rejected("Gradle preparation contains duplicate Maven receipts.")
            seen.add(operation_id)
    return value


def preparation_report(document, source_digest, plan_digest, *, reason="", maven=()):
    report = {
        "schema_version": PREPARATION_SCHEMA,
        "source_digest": sha256(source_digest),
        "plan_digest": sha256(plan_digest),
        "binding": preparation_binding(document["environment_preparation"]),
        "state": "waiting" if reason else "prepared",
        "reason": reason,
    }
    if maven:
        from .tool_resolution_jvm import maven_requests

        if reason != PREPARATION_MAVEN_MISSING:
            raise Rejected(
                "Missing Maven identities require an offline preparation hold."
            )
        report["maven_requests"] = maven_requests(maven)
    return report


class BuildWaiting(Rejected):
    """A bounded environment failure that candidate commands cannot report."""


def profiles(image, limits):
    return (
        Profile(SETUP_PROFILE_ID, 1, image, "setup", SETUP_ARGV, limits, PACKAGE_HOSTS),
        Profile(VALIDATION_PROFILE_ID, 1, image, "validation", VALIDATION_ARGV, limits),
    )


def context_document(
    plan,
    worker_binding,
    setup_operation_id=None,
    *,
    native_binding=None,
    build_outputs=None,
    environment_preparation=None,
    scoped_tool_count=None,
    npm_bootstrap=None,
    npm_smoke=None,
):
    result = {
        "schema_version": 1,
        "kind": "dynamic-build",
        "worker_binding": worker_binding,
        "plan": plan,
    }
    if setup_operation_id is not None:
        result["setup_operation_id"] = identifier(setup_operation_id)
    if environment_preparation is not None:
        preparation = preparation_binding(environment_preparation)
        pinned = "package_setup_receipt_digest" in preparation
        if (
            setup_operation_id is None
            or pinned != (native_binding is not None)
            or build_outputs is not None
            or not isinstance(plan, dict)
            or plan.get("schema_version") != 2
        ):
            raise Rejected("Environment preparation requires an offline check plan.")
        result["environment_preparation"] = preparation
    if build_outputs is not None:
        try:
            selected = parse_build_outputs(build_outputs)
        except BuildOutputError as exc:
            raise Rejected(str(exc)) from None
        if selected:
            if (
                setup_operation_id is None
                or not isinstance(plan, dict)
                or plan.get("schema_version") != 2
            ):
                raise Rejected(
                    "Build downloads require independent Automatic validation."
                )
            result["build_outputs"] = list(selected)
    if native_binding is not None:
        if (
            not isinstance(plan, dict)
            or plan.get("schema_version") != 2
            or not isinstance(native_binding, dict)
            or set(native_binding) != {"commit_sha", "tree_sha", "baseline_digest"}
            or not all(
                isinstance(native_binding[key], str)
                and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", native_binding[key])
                for key in ("commit_sha", "tree_sha")
            )
        ):
            raise Rejected(
                "Native build context requires an exact v2 candidate and baseline."
            )
        sha256(native_binding["baseline_digest"])
        result["native_binding"] = native_binding
    if scoped_tool_count is not None:
        if (
            native_binding is None
            or environment_preparation is not None
            or type(scoped_tool_count) is not int
            or not isinstance(plan.get("packages"), list)
            or not 1 <= scoped_tool_count <= len(plan["packages"])
        ):
            raise Rejected(
                "Scoped build tools require a bounded prefix of the bound Automatic plan."
            )
        result["scoped_tool_count"] = scoped_tool_count
    if npm_bootstrap is not None:
        from .npm_bootstrap import bootstrap_context

        if (
            native_binding is not None
            or not isinstance(plan, dict)
            or plan.get("schema_version") != 2
            or (setup_operation_id is not None and environment_preparation is None)
        ):
            raise Rejected("npm bootstrap requires the original Automatic preparation.")
        result["npm_bootstrap"] = bootstrap_context(
            npm_bootstrap, offline=setup_operation_id is not None
        )
    if npm_smoke is not None:
        from .npm_bootstrap import lock_reference

        if (
            native_binding is not None
            or npm_bootstrap is not None
            or not isinstance(plan, dict)
            or plan.get("schema_version") != 2
            or setup_operation_id is not None
            and environment_preparation is None
            or not isinstance(npm_smoke, dict)
            or npm_smoke.keys() != {"lock", "base_probe_id"}
        ):
            raise Rejected(
                "npm smoke tests require the original Automatic preparation and generated lock."
            )
        identifier(npm_smoke["base_probe_id"])
        lock_reference(npm_smoke["lock"])
        result["npm_smoke"] = npm_smoke
    return result


def check_context(document, profile, worker_binding):
    plan = document.get("plan")
    setup = document.get("setup_operation_id")
    preparation = document.get("environment_preparation")
    scoped_tool_count = document.get("scoped_tool_count")
    if (profile.argv == VALIDATION_ARGV) != (setup is not None) or canonical(
        document
    ) != canonical(
        context_document(
            plan,
            worker_binding,
            setup,
            native_binding=document.get("native_binding"),
            build_outputs=document.get("build_outputs"),
            environment_preparation=preparation,
            scoped_tool_count=scoped_tool_count,
            npm_bootstrap=document.get("npm_bootstrap"),
            npm_smoke=document.get("npm_smoke"),
        )
    ):
        raise Rejected(
            "Build context differs from the registered phase or worker policy."
        )
    parsed = parse_build_plan(plan, preparation=preparation is not None)
    if scoped_tool_count is not None:
        require_separate_tool_targets(parsed.packages, scoped_tool_count)
    return parsed, digest(canonical(plan))


def plan_hosts(plan):
    hosts = {package_host(package) for package in plan.packages}
    if plan.npm_projects:
        hosts.add("registry.npmjs.org")
    return sorted(hosts)

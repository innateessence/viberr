"""Image-owned operation contracts for supplied build plans."""

import re

from .build_outputs import BuildOutputError, parse_build_outputs
from .build_plan import PACKAGE_HOSTS, package_host, parse_build_plan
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
):
    result = {
        "schema_version": 1,
        "kind": "dynamic-build",
        "worker_binding": worker_binding,
        "plan": plan,
    }
    if setup_operation_id is not None:
        result["setup_operation_id"] = identifier(setup_operation_id)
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
    return result


def check_context(document, profile, worker_binding):
    plan = document.get("plan")
    setup = document.get("setup_operation_id")
    if (profile.argv == VALIDATION_ARGV) != (setup is not None) or canonical(
        document
    ) != canonical(
        context_document(
            plan,
            worker_binding,
            setup,
            native_binding=document.get("native_binding"),
            build_outputs=document.get("build_outputs"),
        )
    ):
        raise Rejected(
            "Build context differs from the registered phase or worker policy."
        )
    return parse_build_plan(plan), digest(canonical(plan))


def plan_hosts(plan):
    return sorted({package_host(package) for package in plan.packages})

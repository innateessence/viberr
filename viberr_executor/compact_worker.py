"""Authenticated execution in a container separate from trusted runner state."""

import argparse
import base64
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import threading
import time

from .artifacts import source_tree, unpack
from .automatic_evidence import (
    MAX_REPORT_BYTES,
    NATIVE_ARTIFACT,
    native_output,
    parse_report,
    require_plan_report,
    verify_native_png,
)
from .automatic_task import AUTOMATIC_EXITS
from .build_cache import BuildCache, cache_key
from .build_downloads import SETUP_WAIT_REASONS
from .build_outputs import (
    MAX_BUILD_OUTPUT_BYTES,
    BuildOutputError,
    build_output_evidence,
    build_output_plan_paths,
    parse_build_outputs,
)
from .build_plan import (
    MAX_DOWNLOAD_BYTES,
    MAX_NATIVE_BYTES,
    NATIVE_EVIDENCE,
    parse_build_plan,
    require_separate_tool_targets,
    validate_locks,
)
from .client import Client
from .compact_profiles import (
    REQUIRED_BOUNDARY_CHECKS,
    ROLES,
    RUNTIME,
    profiles,
    source_access,
)
from .contracts import (
    Conflict,
    Manifest,
    NotFound,
    Rejected,
    VISUAL_REVIEW_PROFILES,
    canonical,
    digest,
    identifier,
    sha256,
    visual_inputs_digest,
)
from .control_token import read_control_token
from .dependency_gateway import DependencyGateway
from .dynamic_build import (
    BUILD_WAITING_EXPORT_ERROR,
    PREPARATION_MAVEN_MISSING,
    SETUP_ARGV,
    SETUP_PROFILE_ID,
    VALIDATION_ARGV,
    VALIDATION_PROFILE_ID,
    WAITING_EXITS,
    BuildWaiting,
    check_context,
    plan_hosts,
    preparation_report,
)
from .local_database import LocalDatabase
from .npm_setup import NPM_PINS, npm_packages, read_npm_pins
from . import npm_worker
from .private_review_task import (
    ROLE,
    TRIAGE_PROVIDERS,
    private_isolation_qualified,
    private_stdin,
    private_workflow,
)
from .runtime import durable
from .server import Handler
from .slot_build_outputs import BuildOutputStore, build_output_range
from .slot_http import SlotServer
from .slot_network import configure
from .slot_safety import ImageFacts
from .slots import PreparationCancellation, SlotRuntime
from .tool_resolution import (
    TOOL_RESOLUTION_ARGV,
    TOOL_RESOLUTION_PROFILE_ID,
    TOOL_RESOLUTION_SCHEMA,
    automatic_environment,
    catalog_digest,
    check_tool_resolution_context,
    reviewed_packages,
    tool_resolution_hosts,
    validate_resolved_pins,
    validate_tool_resolution,
)
from .tool_resolution_jvm import (
    MAX_MAVEN_ROUNDS,
    maven_identities,
    maven_repository_overlap,
)
from .gradle_environment import checked_gradle_roots
from .tool_resolution_jvm_download import validate_maven_pins
from .tool_resolution_task import TOOL_WAIT_REASONS, read_resolved_pins
from .validation_profile import (
    STDLIB_ARGV,
    STDLIB_PROFILE_ID,
    ValidationProfile,
    uses_validation_copy,
)
from .worker_resources import ceilings_match, worker_limits
from .worker import NATIVE_APP_UID, NATIVE_RENDER_UID

MAX_BROWSER = 16 * 1024 * 1024
TASK_UIDS = (1000, 10003, NATIVE_RENDER_UID, NATIVE_APP_UID)
PACKAGE_SETUP_ARGV = {SETUP_ARGV, TOOL_RESOLUTION_ARGV}
PACKAGE_SETUP_PROFILES = {SETUP_PROFILE_ID, TOOL_RESOLUTION_PROFILE_ID}


def setup_evidence_key(record):
    if record["manifest"]["profile_id"] != TOOL_RESOLUTION_PROFILE_ID:
        return "dynamic_build"
    return "maven_resolution" if record.get("maven_acquisition") else "tool_resolution"


class CompactWorkerRuntime(SlotRuntime):
    task_uids = TASK_UIDS

    def __init__(
        self,
        directory,
        installed,
        *,
        connections=None,
        services=None,
        validation_profile=None,
        **kwargs,
    ):
        self.connections = connections
        self.services = services
        self.pending_operation = ""
        self.connection_controls = threading.Lock()
        self.granted_operation = ""
        self.source_modes = {}
        self.validation_profile = validation_profile
        self.image_facts = ImageFacts()
        if connections is not None:
            connections.bind(self)
        if services is not None and hasattr(services, "bind"):
            services.bind(self)
        super().__init__(directory, installed, configure_network=self.network, **kwargs)
        from .slot_builds import DependencyBuilds

        self.dependency_builds = DependencyBuilds(DependencyGateway(self))
        self.build_cache = BuildCache(self.directory / "build-cache")
        self.build_output_store = BuildOutputStore(self.directory / "build-outputs")
        self.build_cache.prune_unsealed(self.successful_build_setup)
        self.build_missing = {}
        self.build_keys = set()
        self.build_download_bytes = 0
        if self.validation_profile is not None:
            durable(
                self.directory / "validation-profile.json",
                canonical(self.validation_profile),
            )

    def boundary(self):
        from .slot_safety import binding

        limits = worker_limits()
        if any(profile.limits != limits for profile in self.profiles.values()):
            raise Rejected("Worker profiles differ from the configured slot ceilings.")
        value = binding(self, image_facts=self.image_facts)
        value["runtime"] = RUNTIME
        return value

    def execution_identity(self, *, boundary=None):
        if boundary is None:
            boundary = self.boundary()
        return {
            "runtime": RUNTIME,
            "protocol_version": 2,
            "instance_id": self.instance,
            "worker_boot": self.boot,
            "binding_digest": digest(canonical(boundary)),
        }

    def capabilities(self):
        self.sweep_abandoned_uploads()
        boundary = self.boundary()
        identity = self.execution_identity(boundary=boundary)
        profile = next(iter(self.profiles.values()))
        path = self.directory / "compact-qualification.json"
        report = json.loads(path.read_bytes()) if path.exists() else {}
        qualified = (
            report.get("schema_version") == 1
            and report.get("runtime") == RUNTIME
            and report.get("binding_digest") == identity["binding_digest"]
            and report.get("passed") is True
            and report.get("worker_boot") == self.boot
            and report.get("instance_id") == self.instance
            and report.get("image_digest") == profile.image
            and report.get("checks") == sorted(REQUIRED_BOUNDARY_CHECKS)
            and ceilings_match(report.get("resources", {}), profile.limits)
            and bool(report.get("restart_receipt"))
            and bool(report.get("receipts"))
            and not self.qualifying
        )
        roles = {}
        browser = None
        if qualified:
            from .compact_role_qualification import qualified_roles

            roles = qualified_roles(self, identity)
            browser = roles.pop("browser", None)
        # Connection mediation must be able to inspect admission during slot startup.
        with self.admission_lock:
            active_operation_id = self.active or None
            fence_reason = self.fenced
        return {
            "schema_version": 1,
            "protocol_version": 2,
            "qualification_version": 1,
            **identity,
            "qualified": qualified,
            "accepting_work": qualified
            and active_operation_id is None
            and not fence_reason,
            "active_operation_id": active_operation_id,
            "fenced": bool(fence_reason),
            "profiles": [
                {**profile.data(), "profile_digest": profile.digest}
                for profile in self.profiles.values()
            ],
            "factory_roles": roles,
            "factory_browser": browser,
            "validation_profile": self.validation_profile,
            "automatic_environment": automatic_environment(self.profiles),
            "image_digest": profile.image,
            "qualification_digest": digest(canonical(report)) if qualified else "",
            "tool_provenance": boundary.get("local_database", {}),
            "reason": fence_reason
            or (
                "Compact worker boot qualified."
                if qualified
                else "Qualify this compact worker boot."
            ),
        }

    def context(self, record):
        checksum = record["manifest"]["context_digest"]
        content = (self.artifacts / checksum).read_bytes()
        if digest(content) != checksum:
            raise Rejected("Worker context bytes differ from the prepared manifest.")
        document = json.loads(content)
        if not isinstance(document, dict):
            raise Rejected("Worker context must be an object.")
        return document

    def prepare(self, data):
        operation_id = identifier(data.get("operation_id"))
        with self.lock:
            if "manifest" in self.record(operation_id):
                return super().prepare(data)
            profile = self.profile_for(data)
            if profile is not None and profile.argv == STDLIB_ARGV:
                self.check_stdlib_context(Manifest.parse(data, profile), profile)
            if profile is not None and profile.phase == "agent":
                Manifest.parse(data, profile)
                try:
                    document = self.context({"manifest": data})
                except (FileNotFoundError, ValueError):
                    raise Rejected("Upload the bound worker context first.") from None
                role = (
                    profile.profile_id.removeprefix("factory-")
                    if profile.profile_id.startswith("factory-")
                    else None
                )
                probe = (
                    self.qualifying
                    and operation_id == self.probe_operation
                    and profile is self.probe_profile
                )
                if (
                    role is not None
                    and not probe
                    and document.get("factory_role") != role
                ):
                    raise Rejected("Factory role differs from its registered profile.")
                workflow = private_workflow(document, role)
                self.check_visual_inputs(data, profile, document)
                if "prepared_npm_lock" in document:
                    npm_worker.require_builder_profile(profile, document)
                    npm_worker.builder_attachment(
                        self,
                        data,
                        self.execution_identity(),
                        document["prepared_npm_lock"],
                    )
                if workflow == "triage" and (
                    not isinstance(document.get("adapter"), str)
                    or document["adapter"] not in TRIAGE_PROVIDERS
                ):
                    raise Rejected(
                        "Private triage requires a qualified tool-free provider."
                    )
                if workflow is not None:
                    try:
                        private_stdin(self.artifacts / data["source_digest"], workflow)
                    except FileNotFoundError:
                        raise Rejected(
                            f"Upload the bound private {workflow} source first."
                        ) from None
            return super().prepare(data)

    @staticmethod
    def check_visual_inputs(manifest, profile, document):
        selected = visual_inputs_digest(document)
        expected = manifest.get("visual_inputs_digest")
        if selected is not None and (
            profile.phase != "agent" or profile.profile_id not in VISUAL_REVIEW_PROFILES
        ):
            raise Rejected(
                "Only registered visual reviewers may receive visual evidence."
            )
        if expected is not None and selected != expected:
            raise Rejected(
                "Visual evidence references differ from the authorized job manifest."
            )
        if expected is None and "native_capture" in document:
            raise Rejected(
                "Native visual evidence requires authorized job manifest references."
            )

    def operation_metadata(self, manifest, profile):
        if profile.phase == "agent":
            return super().operation_metadata(manifest, profile)
        document = self.context({"manifest": manifest.data()})
        if "prepared_npm_lock" in document:
            npm_worker.require_builder_profile(profile, document)
        if profile.argv == TOOL_RESOLUTION_ARGV:
            document = check_tool_resolution_context(
                document,
                self.execution_identity()["binding_digest"],
            )
            unpack((self.artifacts / manifest.source_digest).read_bytes())
            if "maven_round" in document:
                return {
                    "build_hosts": self.require_maven_round(document, manifest.data()),
                    "maven_acquisition": True,
                    "tool_catalog_digest": catalog_digest(),
                }
            return {
                "build_hosts": tool_resolution_hosts(document["requests"]),
                "tool_catalog_digest": catalog_digest(),
            }
        if profile.argv not in {SETUP_ARGV, VALIDATION_ARGV}:
            return super().operation_metadata(manifest, profile)
        identity = self.execution_identity()
        plan, plan_digest = check_context(document, profile, identity["binding_digest"])
        source = (self.artifacts / manifest.source_digest).read_bytes()
        validate_locks(plan, unpack(source))
        native_binding = document.get("native_binding")
        preparation = document.get("environment_preparation")
        bootstrap = document.get("npm_bootstrap")
        smoke = document.get("npm_smoke")
        if preparation is None and any(
            entry.kind == NATIVE_EVIDENCE
            for check in plan.checks
            for entry in check.evidence
        ):
            if (
                native_binding is None
                or source_tree(source, len(native_binding["tree_sha"]))
                != native_binding["tree_sha"]
            ):
                raise Rejected(
                    "Native X11 validation requires the exact committed Git tree."
                )
        metadata = {"build_plan_digest": plan_digest, "build_hosts": plan_hosts(plan)}
        if plan.npm_projects and bootstrap is None:
            metadata["npm_project_count"] = len(plan.npm_projects)
        if smoke is not None:
            metadata["npm_project_count"] = 1
        if plan.version == 2:
            metadata.update(
                build_plan_version=2,
                native_build_binding=native_binding,
                scoped_tool_count=document.get("scoped_tool_count"),
            )
        if document.get("build_outputs"):
            metadata["build_outputs_selected"] = True
        if preparation is not None:
            count, _ = self.require_preparation_setup(
                document, manifest.data(), plan, plan_digest, identity
            )
            metadata["environment_preparation"] = True
            if bootstrap is not None:
                npm_worker.prepare_bootstrap(
                    self,
                    document,
                    manifest.data(),
                    plan,
                    identity,
                    offline=True,
                    tool_count=count,
                )
        elif profile.argv == VALIDATION_ARGV:
            self.require_build_setup(
                document["setup_operation_id"],
                manifest.data(),
                plan_digest,
                identity,
                native_binding=native_binding,
                scoped_tool_count=document.get("scoped_tool_count"),
                allow_pending=plan.version == 2,
            )
        elif bootstrap is not None:
            npm_worker.prepare_bootstrap(
                self, document, manifest.data(), plan, identity, offline=False
            )
            metadata["build_hosts"] = ["registry.npmjs.org"]
        if bootstrap is not None:
            metadata["npm_bootstrap"] = True
        if smoke is not None:
            npm_worker.prepare_smoke(self, document, manifest.data(), identity)
            if profile.argv == SETUP_ARGV:
                metadata["build_hosts"] = ["registry.npmjs.org"]
        return metadata

    def sealed_maven_result(self, entry, manifest, resolution):
        operation = self.successful_build_setup(entry["operation_id"])
        result = (
            operation.get("result", {}).get("maven_resolution") if operation else None
        )
        if (
            operation is None
            or "source" in operation.get("resources_removed", ())
            or not isinstance(result, dict)
            or operation["receipt_digest"] != entry["receipt_digest"]
            or operation["execution_identity"] != resolution["execution_identity"]
            or any(
                operation["manifest"].get(key) != manifest[key]
                for key in ("run_id", "source_digest", "deadline")
            )
            or type(result.get("downloaded_bytes")) is not int
            or not 0 <= result["downloaded_bytes"] <= MAX_DOWNLOAD_BYTES
        ):
            raise Rejected(
                "Gradle preparation requires a sealed Maven acquisition from this source and worker."
            )
        request = self.context(operation)["maven_round"]
        if result.get("round") != request:
            raise Rejected(
                "The Maven acquisition differs from its authenticated request."
            )
        validate_maven_pins(
            request["requests"], result["packages"], remaining=request["remaining"]
        )
        return result

    def require_maven_round(self, document, manifest):
        round = document["maven_round"]
        preparation = self.record(round["operation_id"])
        outcome = preparation.get("result", {})
        report = outcome.get("environment_preparation", {})
        original = preparation.get("manifest", {})
        if (
            preparation.get("state") != "exited"
            or outcome.get("terminated") is not True
            or any(
                outcome.get(key) is not False
                for key in ("canceled", "timed_out", "log_truncated")
            )
            or type(outcome.get("exit_code")) is not int
            or outcome["exit_code"] != AUTOMATIC_EXITS["waiting"]
            or outcome.get("export_error") != BUILD_WAITING_EXPORT_ERROR
            or outcome.get("wait_reason") != PREPARATION_MAVEN_MISSING
            or outcome.get("error")
            or report.get("state") != "waiting"
            or report.get("reason") != PREPARATION_MAVEN_MISSING
            or preparation.get("descendants_terminated") is not True
            or preparation.get("receipt_digest") != self.receipt_digest(preparation)
            or preparation.get("receipt_digest") != round["receipt_digest"]
            or preparation.get("execution_identity") != self.execution_identity()
            or any(
                original.get(key) != manifest[key]
                for key in ("run_id", "source_digest", "deadline")
            )
            or type(outcome.get("ended_at")) not in {int, float}
            or outcome["ended_at"]
            >= datetime.fromisoformat(manifest["deadline"]).timestamp()
            or any(
                report.get("binding", {}).get(key) != document["proposal"][key]
                for key in ("policy_digest", "proposal_digest")
            )
            or not report.get("maven_requests")
            or not set(maven_identities(round["requests"]))
            <= set(maven_identities(report["maven_requests"]))
        ):
            raise Rejected(
                "Maven acquisition requires the exact sealed offline dependency request."
            )
        preparation_context = self.context(preparation)
        binding = preparation_context["environment_preparation"]
        resolution_id = binding["resolution_operation_id"]
        resolution = self.successful_build_setup(resolution_id)
        if resolution is None or "source" in resolution.get("resources_removed", ()):
            raise Rejected(
                "Maven acquisition requires its original verified tool resolution."
            )
        previous = binding.get("maven_operations", [])
        if len(previous) >= MAX_MAVEN_ROUNDS:
            raise Rejected(
                "Gradle preparation exceeds its Maven acquisition round limit."
            )
        previous_ids = [row["operation_id"] for row in previous]
        existing = resolution.get("maven_followups", [])
        operation_id = manifest["operation_id"]
        if existing not in (previous_ids, [*previous_ids, operation_id]):
            raise Rejected(
                "This offline Maven request has already authorized an acquisition."
            )
        sizes = {
            item["sha256"]: item["size"]
            for item in preparation_context["plan"]["packages"]
        }
        latest = resolution["result"]["tool_resolution"]["downloaded_bytes"]
        stage_id = preparation_context["setup_operation_id"]
        if stage_id != resolution_id:
            original_setup = self.successful_build_setup(stage_id)
            if original_setup is None or "source" in original_setup.get(
                "resources_removed", ()
            ):
                raise Rejected(
                    "The original extra package setup is no longer available."
                )
            latest += original_setup["result"]["dynamic_build"]["downloaded_bytes"]
        attempted = set()
        for entry in previous:
            prior = self.sealed_maven_result(entry, manifest, resolution)
            latest += prior["downloaded_bytes"]
            attempted.update(
                maven_identities(prior["round"]["requests"], include_module=True)
            )
        potential = maven_identities(round["requests"], include_module=True)
        if attempted & set(potential):
            raise Rejected(
                "This Maven artifact was already requested for the same Gradle root."
            )
        if len(preparation_context["plan"]["packages"]) + len(potential) > 512:
            raise Rejected(
                "Maven acquisition exceeds the aggregate package count limit."
            )
        if round["remaining"] != min(
            MAX_DOWNLOAD_BYTES - sum(sizes.values()), MAX_DOWNLOAD_BYTES - latest
        ):
            raise Rejected(
                "Maven acquisition differs from the remaining cumulative transfer budget."
            )
        if existing == previous_ids:
            resolution["maven_followups"] = [*existing, operation_id]
            self.save(resolution)
        return sorted(
            {
                artifact.publisher[0]
                for _, artifact in maven_identities(round["requests"])
            }
        )

    def require_preparation_setup(
        self, document, manifest, plan, plan_digest, identity
    ):
        binding = document["environment_preparation"]
        if "package_setup_receipt_digest" in binding:
            return self.require_pinned_preparation_setup(
                document, manifest, plan_digest, identity
            )
        resolution_id = binding["resolution_operation_id"]
        setup = self.successful_build_setup(resolution_id)
        if setup is None or (
            setup["manifest"]["profile_id"] != TOOL_RESOLUTION_PROFILE_ID
            or setup["manifest"]["run_id"] != manifest["run_id"]
            or setup["manifest"]["source_digest"] != manifest["source_digest"]
            or setup["manifest"]["deadline"] != manifest["deadline"]
            or setup["execution_identity"] != identity
            or "source" in setup.get("resources_removed", ())
            or setup["receipt_digest"] != binding["resolution_receipt_digest"]
        ):
            raise Conflict(
                "Environment preparation requires the sealed resolution for this source and boot."
            )
        resolved = check_tool_resolution_context(
            self.context(setup), identity["binding_digest"]
        )
        proposal = resolved.get("proposal")
        if (
            proposal is None
            or any(
                proposal[key] != binding[key]
                for key in ("policy_digest", "proposal_digest")
            )
            or digest(canonical(resolved["requests"])) != binding["request_digest"]
        ):
            raise Rejected(
                "Environment preparation differs from the original tool request or policy."
            )
        pins = validate_tool_resolution(
            setup["result"]["tool_resolution"],
            resolved["requests"],
            junit_tools=resolved["junit_tools"],
        )
        count = len(pins)
        if document["plan"]["packages"][:count] != pins:
            raise Rejected(
                "Environment preparation differs from the original verified tools."
            )
        require_separate_tool_targets(plan.packages, count)
        junit_paths = sorted(
            {
                check.argv[0].removeprefix("${TOOLS}/")
                for check in plan.checks
                if any(entry.kind == "junit" for entry in check.evidence)
            }
        )
        if junit_paths != resolved["junit_tools"]:
            raise Rejected(
                "Environment preparation differs from the required JUnit launchers."
            )
        maven_operations = binding.get("maven_operations", [])
        if [row["operation_id"] for row in maven_operations] != setup.get(
            "maven_followups", []
        ):
            raise Rejected(
                "Gradle preparation differs from its authenticated Maven acquisition sequence."
            )
        maven_packages = []
        current = {}
        for entry in maven_operations:
            acquired = self.sealed_maven_result(entry, manifest, setup)
            for pin in acquired["packages"]:
                if pin["target"] in current and current[pin["target"]] != pin:
                    raise Rejected(
                        "Maven acquisition contains conflicting pins for the same target."
                    )
                if pin["target"] not in current:
                    current[pin["target"]] = pin
                    maven_packages.append(pin)
        original_packages = document["plan"]["packages"]
        if maven_packages:
            if original_packages[-len(maven_packages) :] != maven_packages:
                raise Rejected(
                    "Gradle preparation differs from its sealed Maven artifacts."
                )
            original_packages = original_packages[: -len(maven_packages)]
        gradle_roots = checked_gradle_roots(
            plan.packages[:count], [check.argv for check in plan.checks]
        )
        if any(
            maven_repository_overlap(pin["target"], gradle_roots)
            for pin in original_packages[count:]
        ):
            raise Rejected(
                "Maven repository paths require sealed JVM acquisition receipts."
            )
        setup_id = document["setup_operation_id"]
        if setup_id != resolution_id:
            original_plan = {**document["plan"], "packages": original_packages}
            original_digest = (
                plan_digest
                if "npm_smoke" in document
                or document.get("npm_bootstrap", {}).get("metadata_ids")
                else digest(canonical(original_plan))
            )
            self.require_build_setup(setup_id, manifest, original_digest, identity)
            if self.record(setup_id)["manifest"]["deadline"] != manifest["deadline"]:
                raise Rejected(
                    "Preparation must use the original package setup allowance."
                )
        elif (
            len(original_packages) != count
            or plan.npm_projects
            and "npm_bootstrap" not in document
        ):
            raise Rejected(
                "Environment preparation requires verified setup for its additional packages."
            )
        return count, len(maven_packages)

    def require_pinned_preparation_setup(
        self, document, manifest, plan_digest, identity
    ):
        setup_id = document["setup_operation_id"]
        setup = self.record(setup_id)
        count = setup.get("scoped_tool_count")
        binding = document["environment_preparation"]
        if (
            type(count) is not int
            or count < 1
            or setup.get("receipt_digest") != binding["package_setup_receipt_digest"]
            or setup.get("manifest", {}).get("deadline") != manifest["deadline"]
        ):
            raise Conflict(
                "Environment preparation requires the original sealed pinned package setup."
            )
        self.require_build_setup(
            setup_id,
            manifest,
            plan_digest,
            identity,
            native_binding=document["native_binding"],
            scoped_tool_count=count,
        )
        return count, 0

    def successful_build_setup(self, operation_id):
        setup = self.record(operation_id)
        original = setup.get("manifest", {})
        result = setup.get("result", {})
        identity = setup.get("execution_identity", {})
        receipt = setup.get("receipt_digest", "")
        plan_digest = setup.get("build_plan_digest", "")
        resolution = original.get("profile_id") == TOOL_RESOLUTION_PROFILE_ID
        if resolution:
            catalog = setup.get("tool_catalog_digest", "")
            verified = bool(re.fullmatch(r"[a-f0-9]{64}", catalog)) and (
                result.get(setup_evidence_key(setup), {}).get("catalog_digest")
                == catalog
            )
        else:
            verified = bool(re.fullmatch(r"[a-f0-9]{64}", plan_digest)) and (
                result.get("dynamic_build", {}).get("plan_digest") == plan_digest
            )
        if (
            setup["state"] != "exited"
            or setup.get("descendants_terminated") is not True
            or original.get("profile_id") not in PACKAGE_SETUP_PROFILES
            or original.get("phase") != "setup"
            or original.get("operation_id") != operation_id
            or result.get("operation_id") != operation_id
            or result.get("run_id") != original.get("run_id")
            or result.get("execution_identity") != identity
            or identity.get("instance_id") != self.instance
            or identity.get("worker_boot") != setup.get("worker_boot")
            or result.get("exit_code") != 0
            or result.get("terminated") is not True
            or result.get("timed_out") is not False
            or result.get("canceled") is not False
            or result.get("export_error")
            or not verified
            or not re.fullmatch(r"[a-f0-9]{64}", receipt)
        ):
            return None
        expected = (
            setup.get("verified_termination_digest")
            if "source" in setup.get("resources_removed", ())
            else self.receipt_digest(setup)
        )
        return setup if receipt == expected else None

    def require_build_setup(
        self,
        operation_id,
        manifest,
        plan_digest,
        identity,
        *,
        native_binding=None,
        scoped_tool_count=None,
        allow_pending=False,
    ):
        setup = self.record(operation_id)
        original = setup.get("manifest", {})
        if (
            "source" in setup.get("resources_removed", ())
            or setup.get("execution_identity") != identity
            or setup.get("worker_boot") != self.boot
            or original.get("profile_id") != SETUP_PROFILE_ID
            or original.get("phase") != "setup"
            or original.get("run_id") != manifest["run_id"]
            or original.get("source_digest") != manifest["source_digest"]
            or setup.get("build_plan_digest") != plan_digest
            or setup.get("native_build_binding") != native_binding
            or setup.get("scoped_tool_count") != scoped_tool_count
        ):
            raise Conflict(
                "Offline build validation requires a verified setup for the same run, source and plan."
            )
        if allow_pending and setup["state"] in {"prepared", "launching", "running"}:
            return
        if self.successful_build_setup(operation_id) is None:
            raise Conflict(
                "Offline build validation requires a successful sealed setup receipt."
            )

    def check_stdlib_context(self, manifest, profile):
        selected = ValidationProfile.parse(self.validation_profile).for_recipe(
            STDLIB_PROFILE_ID
        )
        if profile not in selected.executor_profiles():
            raise Rejected(
                "The standard-library check differs from the installed profile."
            )
        try:
            document = self.context({"manifest": manifest.data()})
        except (FileNotFoundError, ValueError):
            raise Rejected(
                "Upload the bound standard-library validation context first."
            ) from None
        tree = document.get("tree_sha")
        if (
            not isinstance(tree, str)
            or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", tree)
            or canonical(document)
            != canonical(
                {
                    "schema_version": 1,
                    "kind": "validation",
                    "tree_sha": tree,
                    "source_digest": manifest.source_digest,
                    "validation_profile_digest": selected.digest,
                }
            )
        ):
            raise Rejected(
                "The validation context differs from the installed recipe or its source."
            )

    def supply_secret(self, operation_id, secret):
        if self.qualifying and operation_id == self.probe_operation:
            return super().supply_secret(operation_id, secret)
        if self.connections is None:
            raise Rejected("Runner connection mediation is not configured.")
        record = self.record(operation_id)
        validated = self.connections.validate_secret(operation_id, secret, record)
        return super().supply_secret(operation_id, validated)

    def connection_binding(self, operation_id):
        identifier(operation_id)
        record = self.record(operation_id)
        if "manifest" not in record or record.get("worker_boot") != self.boot:
            raise Conflict("Connection operation does not belong to this worker boot.")
        manifest = record["manifest"]
        profile = self.profile_for(manifest)
        identity = self.execution_identity()
        if profile is None or record.get("execution_identity") != identity:
            raise Conflict("Connection profile or boundary changed.")
        build_setup = profile.argv in PACKAGE_SETUP_ARGV
        context = {} if build_setup else self.context(record)
        binding = {
            "scope": {
                "operation_id": operation_id,
                "phase": profile.phase,
                "worker_instance": self.instance,
                "worker_boot": self.boot,
                "binding_digest": identity["binding_digest"],
                "source_digest": manifest["source_digest"],
                "context_digest": manifest["context_digest"],
            },
            "provider": context.get("adapter", ""),
            "model": context.get("model", ""),
            "credential_id": context.get("credential_id"),
            "deadline": manifest["deadline"],
            "run_id": manifest["run_id"],
            "manifest_digest": digest(canonical(manifest)),
            "state": self.public(record)["state"],
            "descendants_terminated": record.get("descendants_terminated", False),
        }
        if build_setup:
            binding["build_setup"] = {
                "profile_id": profile.profile_id,
                "hosts": record["build_hosts"],
            }
        return binding

    def connection_termination(self, operation_id):
        with self.lock:
            record = self.record(operation_id)
            receipt = self.termination_receipt(operation_id)
            identity = record.get("execution_identity", {})
            boot = record.get("worker_boot")
            manifest = record["manifest"]
            result = record.get("result", {})
            if (
                not boot
                or boot == self.boot
                or record["operation_id"] != operation_id
                or manifest["operation_id"] != operation_id
                or identity.get("worker_boot") != boot
                or identity.get("instance_id") != self.instance
                or receipt["state"] != "exited"
                or receipt["resources_terminated"] is not True
                or result.get("terminated") is not True
                or result.get("operation_id") != operation_id
                or result.get("run_id") != manifest["run_id"]
                or receipt["receipt_digest"]
                != (
                    record.get("verified_termination_digest")
                    if "source" in record.get("resources_removed", [])
                    else self.receipt_digest(record)
                )
            ):
                raise Conflict("No matching historical connection operation.")
            return {
                "current_boot": self.boot,
                "scope": {
                    "operation_id": operation_id,
                    "phase": manifest["phase"],
                    "worker_instance": self.instance,
                    "worker_boot": boot,
                    "binding_digest": sha256(identity.get("binding_digest")),
                    "source_digest": manifest["source_digest"],
                    "context_digest": manifest["context_digest"],
                },
                "receipt": receipt,
            }

    def network(self, profile):
        if (
            profile.phase == "validation"
            or not profile.network_hosts
            or self.qualifying
            and profile is self.probe_profile
        ):
            configure([], blocked_ports="8791,8792,9001", task_uids=TASK_UIDS)
            return []
        if self.connections is None:
            if profile.argv in PACKAGE_SETUP_ARGV:
                raise BuildWaiting("Runner package mediation is unavailable.")
            raise Rejected("Runner connection mediation is not configured.")
        try:
            destinations = self.activate_network(self.pending_operation, profile)
        except Rejected:
            if profile.argv in PACKAGE_SETUP_ARGV:
                raise BuildWaiting(
                    "The runner could not activate the build package grant."
                ) from None
            raise
        configure(destinations, blocked_ports="8791,8792,9001", task_uids=TASK_UIDS)
        return destinations

    def activate_network(self, operation_id, profile):
        record = self.record(operation_id)
        deadline = datetime.fromisoformat(record["manifest"]["deadline"]).timestamp()
        while True:
            with self.lock:
                self.wait_for_launch(record, deadline)
            # Mediation callbacks may inspect the worker while its grant changes.
            with self.connection_controls:
                with self.lock:
                    self.check_preparation(record)
                    if self.record(operation_id).get("paused"):
                        continue
                self.granted_operation = operation_id
                return self.connections.network(operation_id, profile)

    def start(self, operation_id):
        with self.lock:
            record = self.record(operation_id)
            if record["state"] != "prepared":
                return super().start(operation_id)
            if self.active or self.fenced:
                raise Conflict("Worker phase is active or fenced.")
            if record.get("environment_preparation"):
                document = self.context(record)
                identity = self.execution_identity()
                plan, plan_digest = check_context(
                    document,
                    self.profile_for(record["manifest"]),
                    identity["binding_digest"],
                )
                self.require_preparation_setup(
                    document, record["manifest"], plan, plan_digest, identity
                )
            elif (
                record.get("build_plan_version") == 2
                and record["manifest"]["phase"] == "validation"
            ):
                document = self.context(record)
                self.require_build_setup(
                    document["setup_operation_id"],
                    record["manifest"],
                    record["build_plan_digest"],
                    self.execution_identity(),
                    native_binding=record.get("native_build_binding"),
                    scoped_tool_count=record.get("scoped_tool_count"),
                )
            if record["manifest"]["profile_id"] == "factory-" + ROLE:
                workflow = private_workflow(self.context(record), ROLE)
                if workflow is not None and not (
                    self.qualifying and operation_id == self.probe_operation
                ):
                    from .compact_role_qualification import qualified_roles

                    roles = qualified_roles(self, self.execution_identity())
                    checks = (
                        roles.get(ROLE, {}).get("qualification", {}).get("checks", {})
                    )
                    if not private_isolation_qualified(
                        checks,
                        analysis=workflow == "analysis",
                        triage=workflow == "triage",
                    ):
                        raise Rejected(
                            f"Qualify private {workflow} isolation on this worker boot."
                        )
            self.pending_operation = operation_id
            return super().start(operation_id)

    def prepare_database(self, operation_id, deadline):
        return self.database.prepare(
            operation_id,
            allow_createdb=self.database_creation_allowed(operation_id),
            cancel=PreparationCancellation(self.cancel, deadline),
        )

    def database_creation_allowed(self, operation_id):
        from .validation_profile import TASK_ARGV

        if self.qualifying or self.validation_profile is None:
            return False
        record = self.record(operation_id)
        data = record.get("manifest", {})
        if (
            record.get("operation_id") != operation_id
            or data.get("operation_id") != operation_id
        ):
            return False
        try:
            parent = ValidationProfile.parse(self.validation_profile)
            expected = next(
                profile
                for profile in parent.executor_profiles()
                if profile.argv == (*TASK_ARGV, "django")
            )
            registered = self.profiles.get(expected.profile_id)
            if registered != expected or self.profile_for(data) is not registered:
                return False
            manifest = Manifest.parse(data, expected)
        except (Rejected, StopIteration):
            return False
        return (
            manifest.phase == "validation"
            and manifest.limits == expected.limits
            and manifest.network_hosts == expected.network_hosts
            and record.get("execution_identity") == self.execution_identity()
        )

    def prepare_source(self, profile, record):
        self.source_modes = {}
        read_only = source_access(profile.profile_id) == "read_only"
        if not (read_only or uses_validation_copy(profile.argv)):
            return
        for path in [self.work, *sorted(self.work.rglob("*"))]:
            if path.is_symlink():
                raise Rejected("Read-only source cannot contain links.")
            self.source_modes[str(path)] = stat.S_IMODE(path.stat().st_mode)
            os.chown(path, 0, 0)
            path.chmod(0o555 if path.is_dir() else path.stat().st_mode & 0o555)

    def finish_source(self, profile, record):
        for name, mode in self.source_modes.items():
            path = Path(name)
            if not path.exists() or path.is_symlink():
                raise Rejected("Read-only candidate changed during its role.")
            path.chmod(mode)
        self.source_modes = {}

    def task_environment(self, operation_id, profile, environment):
        environment = dict(environment)
        record = self.record(operation_id)
        document = self.context(record)
        if "prepared_npm_lock" in document:
            npm_worker.require_builder_profile(profile, document)
        self.check_visual_inputs(record["manifest"], profile, document)
        if "browser_capture" in document and self.services is None:
            raise Rejected("The registered browser evidence mount is unavailable.")
        visual_mounts = (
            {kind + "_capture": self.inputs / kind for kind in ("browser", "native")}
            if profile.phase == "agent"
            else {}
        )
        if any(path.exists() or path.is_symlink() for path in visual_mounts.values()):
            raise Rejected(
                "Visual input mounts already exist before reviewer preparation."
            )
        if profile.profile_id.startswith("factory-"):
            role = profile.profile_id.removeprefix("factory-")
            if role not in ROLES:
                raise Rejected("Unknown registered factory role.")
            environment["VIBERR_FACTORY_ROLE"] = role
        if self.connections is not None and not (
            self.qualifying and operation_id == self.probe_operation
        ):
            environment = self.connections.environment(
                operation_id, profile, environment
            )
        if profile.argv in PACKAGE_SETUP_ARGV | {VALIDATION_ARGV}:
            self.prepare_build_environment(operation_id, profile, environment)
        if "prepared_npm_lock" in document:
            npm_worker.builder_attachment(
                self,
                record["manifest"],
                self.execution_identity(),
                document["prepared_npm_lock"],
                stage=True,
            )
        if "native_capture" in document:
            self.native_review_inputs(record, document["native_capture"])
        if self.services is not None:
            self.services.before_phase(
                operation_id,
                profile,
                {
                    "document": document,
                    "environment": environment,
                    "manifest": record["manifest"],
                    "execution_identity": self.execution_identity(),
                },
            )
        for name, target in visual_mounts.items():
            if name in document:
                if (
                    target.is_symlink()
                    or not target.is_dir()
                    or stat.S_IMODE(target.stat().st_mode) != 0o555
                ):
                    raise Rejected(
                        "An authorized visual input could not be mounted read-only."
                    )
            elif target.exists() or target.is_symlink():
                raise Rejected(
                    "A visual input mount lacks an authorized capture reference."
                )
        return environment

    def prepare_build_environment(self, operation_id, profile, environment):
        record = self.record(operation_id)
        manifest = record["manifest"]
        document = self.context(record)
        identity = self.execution_identity()
        resolve_tools = profile.argv == TOOL_RESOLUTION_ARGV
        download = profile.argv in PACKAGE_SETUP_ARGV
        if resolve_tools:
            document = check_tool_resolution_context(
                document, identity["binding_digest"]
            )
            if record.get("tool_catalog_digest") != catalog_digest():
                raise Rejected("The tool catalog changed before setup.")
            packages = tuple(
                package
                for row in document["requests"]
                if "maven_round" not in document
                for package in reviewed_packages().get(
                    (row["name"], row["version"]), ()
                )
            )
        else:
            plan, plan_digest = check_context(
                document, profile, identity["binding_digest"]
            )
            if plan_digest != record["build_plan_digest"]:
                raise Rejected("The prepared build plan changed before launch.")
            packages = plan.packages
        count = None
        if record.get("environment_preparation"):
            count, maven_count = self.require_preparation_setup(
                document, manifest, plan, plan_digest, identity
            )
            environment["VIBERR_PREPARE_ENVIRONMENT"] = "1"
            environment["VIBERR_RESOLVED_TOOL_COUNT"] = str(count)
            environment["VIBERR_ATTESTED_MAVEN_COUNT"] = str(maven_count)
        elif not download:
            self.require_build_setup(
                document["setup_operation_id"],
                manifest,
                plan_digest,
                identity,
                native_binding=document.get("native_binding"),
                scoped_tool_count=document.get("scoped_tool_count"),
            )
            if document.get("scoped_tool_count") is not None:
                environment["VIBERR_SCOPED_BUILD_TOOLS"] = str(
                    document["scoped_tool_count"]
                )
        bootstrap = record.get("npm_bootstrap")
        smoke = None
        if bootstrap:
            npm_worker.prepare_bootstrap(
                self,
                document,
                manifest,
                plan,
                identity,
                offline=not download,
                tool_count=count,
                environment=environment,
            )
        if document.get("npm_smoke"):
            smoke = npm_worker.prepare_smoke(
                self, document, manifest, identity, environment=environment
            )
        if not download and (plan.npm_projects or smoke) and not bootstrap:
            content, npm = self.build_npm_pins(
                document["setup_operation_id"],
                plan,
                manifest["source_digest"],
                sealed=True,
                smoke=smoke,
            )
            packages = (*packages, *npm)
            path = self.inputs / NPM_PINS
            durable(path, content, 0o444)
            environment["VIBERR_NPM_PINS"] = str(path)
        directory = self.scratch / "verified-packages"
        directory.mkdir(mode=0o700)
        cancel = PreparationCancellation(
            self.cancel, datetime.fromisoformat(manifest["deadline"]).timestamp()
        )
        missing, seeded = self.build_cache.seed(
            directory, packages, cancel, download=download and not (bootstrap or smoke)
        )
        if download:
            self.build_missing = missing
            self.build_keys = {cache_key(package) for package in packages}
            unique_misses = {
                package.sha256: package.size for package in missing.values()
            }
            self.build_download_bytes = sum(
                size for sha, size in unique_misses.items() if sha not in seeded
            )
            os.chown(directory, 1000, 1000)
        else:
            directory.chmod(0o555)
        if not resolve_tools:
            path = self.inputs / "build-plan.json"
            durable(path, canonical(document["plan"]), 0o444)
            environment["VIBERR_BUILD_PLAN"] = str(path)
        environment["VIBERR_BUILD_PACKAGES"] = str(directory)

    def build_npm_pins(self, setup_id, plan, source_digest, *, sealed, smoke=None):
        directory = (
            self.path(setup_id) if sealed else self.scratch / "verified-packages"
        )
        try:
            content, pins = read_npm_pins(directory / NPM_PINS)
            if (
                sealed
                and digest(content)
                != self.record(setup_id)["result"]["dynamic_build"]["npm_pins_digest"]
            ):
                raise BuildWaiting("The sealed npm archive inputs have changed.")
            source = unpack((self.artifacts / source_digest).read_bytes())
            spent = 0
            if smoke:
                project, lock, spent = smoke
                source[project.lock] = (0o644, lock)
                plan = replace(plan, npm_projects=(project,))
            return content, npm_packages(plan, source, pins, spent=spent)
        except (OSError, KeyError, Rejected):
            raise BuildWaiting(
                "The verified npm closure is missing or differs from the exact lock."
            ) from None

    def observe_phase(self, operation_id, profile, record, result):
        if profile.argv != VALIDATION_ARGV or record.get("build_plan_version") != 2:
            return
        source_digest = record["manifest"]["source_digest"]
        plan_digest = record["build_plan_digest"]
        with (self.path(operation_id) / "automatic-checks.json").open("rb") as stream:
            content = stream.read(MAX_REPORT_BYTES + 1)
        if len(content) > MAX_REPORT_BYTES:
            raise Rejected("Automatic validation receipt exceeds its byte limit.")
        context = self.context(record)
        report = json.loads(content)
        if record.get("environment_preparation"):
            reason = report.get("reason") if isinstance(report, dict) else None
            if (
                not isinstance(reason, str)
                or len(reason) > 256
                or reason
                and not reason.isprintable()
                or report
                != preparation_report(
                    context,
                    source_digest,
                    plan_digest,
                    reason=reason,
                    maven=report.get("maven_requests", ()),
                )
                or result["exit_code"]
                != AUTOMATIC_EXITS["waiting" if reason else "passed"]
            ):
                raise Rejected(
                    "Environment preparation proof differs from the protected operation."
                )
            result["environment_preparation"] = report
            if record.get("npm_bootstrap") and not reason:
                result["npm_bootstrap"] = npm_worker.read_probe(
                    self, record, context["npm_bootstrap"]
                )
            return
        report = parse_report(
            report, source_digest=source_digest, plan_digest=plan_digest
        )
        plan, bound_digest = check_context(
            context, profile, record["execution_identity"]["binding_digest"]
        )
        require_plan_report(report, plan)
        if (
            bound_digest != plan_digest
            or result["exit_code"] != AUTOMATIC_EXITS[report["state"]]
        ):
            raise Rejected(
                "Automatic validation receipt differs from the protected operation."
            )
        output = native_output(report)
        if output is not None and report["state"] == "passed":
            binding = context.get("native_binding")
            if binding is None or binding != record.get("native_build_binding"):
                raise Rejected(
                    "Native render source differs from its prepared Git binding."
                )
            self.read_native_png(operation_id, output)
            result["native_render_binding"] = binding
        result["automatic_checks"] = report

    def complete_phase(self, operation_id, profile, record, result):
        if profile.argv == TOOL_RESOLUTION_ARGV:
            self.complete_tool_resolution(record, result)
            return
        if profile.argv not in {SETUP_ARGV, VALIDATION_ARGV}:
            return
        if record.get("environment_preparation"):
            reason = result["environment_preparation"]["reason"]
            if reason:
                raise BuildWaiting(reason)
            return
        if (
            profile.argv == SETUP_ARGV
            and record.get("build_plan_version") == 2
            and result["exit_code"] in SETUP_WAIT_REASONS
        ):
            raise BuildWaiting(SETUP_WAIT_REASONS[result["exit_code"]])
        if result["exit_code"] in WAITING_EXITS:
            reason = result.get("automatic_checks", {}).get(
                "reason", WAITING_EXITS[result["exit_code"]]
            )
            raise BuildWaiting(reason)
        if (
            record.get("build_outputs_selected")
            and result.get("automatic_checks", {}).get("state") == "passed"
        ):
            try:
                self.stage_build_outputs(
                    operation_id, profile, record, result["automatic_checks"]
                )
            except (OSError, Rejected, BuildOutputError):
                pass
        if profile.argv == SETUP_ARGV and result["exit_code"] == 0:
            deadline = datetime.fromisoformat(
                record["manifest"]["deadline"]
            ).timestamp()
            cancel = PreparationCancellation(self.cancel, deadline)
            npm_receipt = {}
            if record.get("npm_bootstrap"):
                result["npm_metadata_digest"] = npm_worker.finish_metadata(
                    self, operation_id
                )
            if record.get("npm_project_count"):
                context = self.context(record)
                plan, _ = check_context(
                    context,
                    profile,
                    record["execution_identity"]["binding_digest"],
                )
                smoke = (
                    npm_worker.prepare_smoke(
                        self, context, record["manifest"], record["execution_identity"]
                    )
                    if "npm_smoke" in context
                    else None
                )
                content, packages = self.build_npm_pins(
                    operation_id,
                    plan,
                    record["manifest"]["source_digest"],
                    sealed=False,
                    smoke=smoke,
                )
                for package in packages:
                    key = cache_key(package)
                    if key not in self.build_keys:
                        self.build_missing[key] = package
                        self.build_keys.add(key)
                npm_bytes = sum(package.size for package in packages)
                self.build_download_bytes += npm_bytes
                durable(self.path(operation_id) / NPM_PINS, content)
                npm_receipt = {
                    "npm_pins_digest": digest(content),
                    "npm_archives": len(packages),
                    "npm_downloaded_bytes": npm_bytes,
                }
            self.build_cache.stage(
                self.scratch / "verified-packages",
                self.build_missing,
                self.build_keys,
                cancel,
            )
            result["dynamic_build"] = {
                "plan_digest": record["build_plan_digest"],
                "downloaded_bytes": self.build_download_bytes,
                **npm_receipt,
            }

    def complete_tool_resolution(self, record, result):
        exit_code = result["exit_code"]
        if exit_code != 0:
            raise BuildWaiting(
                TOOL_WAIT_REASONS.get(exit_code)
                or SETUP_WAIT_REASONS.get(exit_code)
                or "Tool resolution did not complete."
            )
        document = check_tool_resolution_context(
            self.context(record), record["execution_identity"]["binding_digest"]
        )
        directory = self.scratch / "verified-packages"
        pins = read_resolved_pins(directory)
        round = document.get("maven_round")
        packages = (
            validate_maven_pins(round["requests"], pins, remaining=round["remaining"])
            if round is not None
            else validate_resolved_pins(pins, document["requests"])
        )
        known_digests = {
            package.sha256
            for package in packages
            if cache_key(package) in self.build_keys
        }
        additional_downloads = {}
        for package in packages:
            key = cache_key(package)
            if key not in self.build_keys:
                self.build_missing[key] = package
                if package.sha256 not in known_digests:
                    additional_downloads[package.sha256] = package.size
                self.build_keys.add(key)
        deadline = datetime.fromisoformat(record["manifest"]["deadline"]).timestamp()
        cancel = PreparationCancellation(self.cancel, deadline)
        protected_keys = self.build_keys
        if round is not None:
            preceding = self.record(round["operation_id"])
            if preceding.get("receipt_digest") != round[
                "receipt_digest"
            ] or "source" in preceding.get("resources_removed", ()):
                raise BuildWaiting(
                    "Maven acquisition lost its preceding sealed offline plan."
                )
            previous_plan = parse_build_plan(
                self.context(preceding)["plan"], preparation=True
            )
            protected_keys = protected_keys | {
                cache_key(package) for package in previous_plan.packages
            }
        self.build_cache.stage(directory, self.build_missing, protected_keys, cancel)
        if round is not None:
            result["maven_resolution"] = {
                "round": round,
                "packages": pins,
                "catalog_digest": catalog_digest(),
                "downloaded_bytes": sum(
                    {package.url: package.size for package in packages}.values()
                ),
            }
            return
        result["tool_resolution"] = {
            "schema_version": TOOL_RESOLUTION_SCHEMA,
            "requests": document["requests"],
            "packages": pins,
            "junit_tools": document["junit_tools"],
            "catalog_digest": catalog_digest(),
            "downloaded_bytes": self.build_download_bytes
            + sum(additional_downloads.values()),
        }

    def stage_build_outputs(self, operation_id, profile, record, report):
        context = self.context(record)
        if "build_outputs" not in context:
            return
        plan, _ = check_context(
            context, profile, record["execution_identity"]["binding_digest"]
        )
        selected = parse_build_outputs(context["build_outputs"])
        manifest = record["manifest"]
        deadline = datetime.fromisoformat(manifest["deadline"]).timestamp()
        # Leave the slot time to clean up and seal the required validation receipt.
        cancel = PreparationCancellation(
            self.cancel, min(deadline - 5, time.time() + 10)
        )

        def check():
            if cancel.is_set():
                raise BuildOutputError("Optional build package capture ended.")

        remaining = MAX_BUILD_OUTPUT_BYTES
        for path in build_output_plan_paths(plan, selected):
            if cancel.is_set():
                return
            output = build_output_evidence(report, path)
            if output is None or output["bytes"] > remaining:
                continue
            try:
                self.build_output_store.stage(
                    manifest["run_id"],
                    operation_id,
                    self.scratch / "validation",
                    output,
                    check,
                )
            except (OSError, Rejected, BuildOutputError):
                continue
            remaining -= output["bytes"]

    def purge(self, operation_id, run_id, resources):
        with self.lock:
            result = super().purge(operation_id, run_id, resources)
            if "source" in resources:
                self.build_output_store.discard(run_id, operation_id)
                (self.path(operation_id) / NPM_PINS).unlink(missing_ok=True)
                npm_worker.discard_metadata(self.path(operation_id))
            return result

    def finalize_phase(self, operation_id, record, result):
        if record.get("environment_preparation"):
            path = self.path(operation_id)
            for name in (
                "automatic-checks.json",
                "automatic-checks.pending",
                "source.tar",
            ):
                (path / name).unlink(missing_ok=True)
            result.pop("artifact", None)
            deadline = datetime.fromisoformat(
                record["manifest"]["deadline"]
            ).timestamp()
            result["timed_out"] = result["timed_out"] or time.time() >= deadline
            proof = result.get("environment_preparation", {})
            if (
                result["timed_out"]
                or result["canceled"]
                or not result["terminated"]
                or (proof.get("state") == "prepared" and result.get("export_error"))
            ):
                result.pop("environment_preparation", None)
            if record.get("npm_bootstrap"):
                npm_worker.discard_bootstrap(path, result, setup=False)
            return
        if (
            record.get("build_plan_version") == 2
            and record["manifest"]["phase"] == "validation"
        ):
            path = self.path(operation_id)
            (path / "automatic-checks.json").unlink(missing_ok=True)
            (path / "automatic-checks.pending").unlink(missing_ok=True)
            deadline = datetime.fromisoformat(
                record["manifest"]["deadline"]
            ).timestamp()
            result["ended_at"] = time.time()
            result["timed_out"] = result["timed_out"] or result["ended_at"] >= deadline
            report = result.get("automatic_checks", {})
            if (
                report.get("state") != "passed"
                or result["timed_out"]
                or result["canceled"]
                or result.get("export_error")
                or not result["terminated"]
            ):
                if record.get("build_outputs_selected"):
                    try:
                        self.build_output_store.discard(
                            record["manifest"]["run_id"], operation_id
                        )
                    except OSError:
                        # A failed or unsealed operation cannot export staged packages.
                        pass
                (path / NATIVE_ARTIFACT).unlink(missing_ok=True)
                (path / NATIVE_ARTIFACT).with_suffix(".pending").unlink(missing_ok=True)
            if result["timed_out"]:
                result.pop("automatic_checks", None)
            elif report.get("state") == "passed" and (
                result["canceled"]
                or result.get("export_error")
                or not result["terminated"]
            ):
                report.update(
                    state="failed",
                    reason="Automatic validation did not finish with a verified source export.",
                )
            else:
                return
            result.pop("artifact", None)
            (path / "source.tar").unlink(missing_ok=True)
            return
        profile_id = record["manifest"]["profile_id"]
        if profile_id not in PACKAGE_SETUP_PROFILES:
            return
        evidence = setup_evidence_key(record)
        try:
            if evidence in result:
                deadline = datetime.fromisoformat(
                    record["manifest"]["deadline"]
                ).timestamp()
                result["timed_out"] = result["timed_out"] or time.time() >= deadline
                if result["terminated"] and not (
                    result["canceled"]
                    or result["timed_out"]
                    or result.get("export_error")
                ):
                    try:
                        self.build_cache.publish(operation_id)
                        return
                    except OSError:
                        if (self.build_cache.directory / operation_id).exists():
                            raise
                        result["wait_reason"] = (
                            "The worker could not publish its verified build cache."
                        )
                        result["export_error"] = BUILD_WAITING_EXPORT_ERROR
                result.pop(evidence)
                result.pop("artifact", None)
                (self.path(operation_id) / "source.tar").unlink(missing_ok=True)
        finally:
            if record.get("npm_bootstrap"):
                npm_worker.discard_bootstrap(
                    self.path(operation_id), result, setup=True
                )
            if evidence not in result:
                (self.path(operation_id) / NPM_PINS).unlink(missing_ok=True)
            self.build_cache.discard()
            self.build_missing = {}
            self.build_keys = set()
            self.build_download_bytes = 0

    def end_phase(self, operation_id):
        try:
            if self.services is not None:
                self.services.after_phase(operation_id)
        finally:
            if self.connections is not None and not (
                self.qualifying and operation_id == self.probe_operation
            ):
                with self.connection_controls:
                    self.connections.finish(
                        operation_id, self.home, self.record(operation_id)
                    )
                    if self.granted_operation == operation_id:
                        self.granted_operation = ""

    def protected_material(self, secret, record):
        if self.connections is not None and not (
            self.qualifying and record["operation_id"] == self.probe_operation
        ):
            return self.connections.protected_material(secret, record)
        return super().protected_material(secret, record)

    def reset(self):
        super().reset()
        self.source_modes = {}

    def stop(self, operation_id):
        with self.lock:
            record = self.record(operation_id)
            if record.get("worker_boot") not in {None, self.boot}:
                return super().stop(operation_id)
            prepared = record["state"] == "prepared"
            if operation_id == self.active:
                self.cancel.set()
                self.launch_changed.notify_all()
        if self.connections is not None:
            try:
                with self.connection_controls:
                    self.connections.revoke(operation_id)
            except Exception:
                self.fenced = "Connection revocation is unknown; worker remains fenced."
        result = super().stop(operation_id)
        if prepared and self.connections is not None:
            try:
                self.connections.finish(
                    operation_id, self.home, self.record(operation_id)
                )
            except Exception:
                self.fenced = "Connection return is unknown; worker remains fenced."
        return result

    def pause(self, operation_id):
        with self.connection_controls:
            result = super().pause(operation_id)
            if (
                self.connections is not None
                and result["state"] == "running"
                and (
                    self.granted_operation == operation_id
                    or self.record(operation_id)["state"] == "running"
                )
            ):
                try:
                    self.connections.suspend(operation_id)
                except Exception:
                    self.fenced = (
                        "Connection suspension is unknown; worker remains fenced."
                    )
                    raise
            return result

    def resume(self, operation_id):
        with self.connection_controls:
            with self.lock:
                record = self.record(operation_id)
                if self.controls_complete(record):
                    return self.public(record)
                if (
                    operation_id != self.active
                    or record.get("worker_boot") != self.boot
                    or record["state"] not in {"launching", "running"}
                    or self.fenced
                    or self.cancel.is_set()
                ):
                    raise Conflict("Operation cannot resume in this worker boot.")
                if not record.get("paused"):
                    return self.public(record)
            if self.connections is not None and (
                self.granted_operation == operation_id or record["state"] == "running"
            ):
                self.connections.resume(operation_id)
            return super().resume(operation_id)

    def browser_result(self, operation_id):
        identifier(operation_id)
        record = self.record(operation_id)
        result = record.get("result", {})
        if (
            self.services is None
            or record.get("manifest", {}).get("profile_id") != "browser-ui"
            or record.get("state") != "exited"
            or record.get("descendants_terminated") is not True
            or result.get("exit_code") != 0
            or result.get("terminated") is not True
            or result.get("timed_out") is not False
            or result.get("canceled") is not False
            or result.get("export_error")
        ):
            raise Conflict(
                "Browser output requires a confirmed successful terminal phase."
            )
        report, content = self.services.export(operation_id)
        if len(content) > MAX_BROWSER:
            raise Rejected("Browser output exceeds its byte limit.")
        return {
            "operation_id": operation_id,
            "execution_identity": record["execution_identity"],
            "report": report,
            "sha256": digest(content),
            "bytes": len(content),
            "content": base64.b64encode(content).decode(),
        }

    def read_native_png(self, operation_id, output):
        path = self.path(operation_id) / NATIVE_ARTIFACT
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise Rejected("Native render output is not private worker evidence.")
            content = stream.read(MAX_NATIVE_BYTES + 1)
        verify_native_png(content, output)
        return content

    def native_capture(self, operation_id):
        from .retention import require_available

        record = self.record(identifier(operation_id))
        require_available(record, "source")
        manifest = record.get("manifest", {})
        result = record.get("result", {})
        identity = self.execution_identity()
        binding = result.get("native_render_binding")
        if (
            manifest.get("phase") != "validation"
            or manifest.get("profile_id") != VALIDATION_PROFILE_ID
            or manifest.get("operation_id") != operation_id
            or record.get("build_plan_version") != 2
            or not binding
            or binding != record.get("native_build_binding")
            or record.get("state") != "exited"
            or record.get("descendants_terminated") is not True
            or result.get("exit_code") != 0
            or result.get("terminated") is not True
            or result.get("timed_out") is not False
            or result.get("canceled") is not False
            or result.get("log_truncated") is not False
            or result.get("error")
            or result.get("export_error")
            or result.get("run_id") != manifest.get("run_id")
            or result.get("operation_id") != operation_id
            or result.get("execution_identity") != identity
            or record.get("execution_identity") != identity
            or record.get("receipt_digest") != self.receipt_digest(record)
        ):
            raise Conflict(
                "Native render output requires a successful sealed validation on this worker boot."
            )
        source_digest = manifest["source_digest"]
        plan_digest = record["build_plan_digest"]
        report = parse_report(
            result.get("automatic_checks"),
            source_digest=source_digest,
            plan_digest=plan_digest,
        )
        artifact = result.get("artifact", {})
        if (
            report["state"] != "passed"
            or artifact.get("source_digest") != source_digest
            or artifact.get("result_digest") != source_digest
        ):
            raise Conflict("Native render output lacks a verified exact-source export.")
        output = native_output(report)
        if output is None:
            raise Conflict("Validation has no protected native X11 capture.")
        try:
            content = self.read_native_png(operation_id, output)
        except OSError:
            raise Conflict("Protected native render PNG is unavailable.") from None
        return {
            "operation_id": operation_id,
            "run_id": manifest["run_id"],
            "source_digest": source_digest,
            "commit_sha": binding["commit_sha"],
            "tree_sha": binding["tree_sha"],
            "execution_identity": identity,
            "evidence": output,
            "receipt_digest": record["receipt_digest"],
            "result_digest": digest(canonical(result)),
        }, content

    def native_result(self, operation_id):
        with self.lock:
            report, content = self.native_capture(operation_id)
        return {**report, "content": base64.b64encode(content).decode()}

    def build_output_chunk(self, operation_id, run_id, path, offset, limit):
        from .retention import require_available

        identifier(operation_id)
        identifier(run_id)
        build_output_range(path, offset, limit)
        with self.lock:
            record = self.record(operation_id)
            manifest = record.get("manifest", {})
            result = record.get("result", {})
            if (
                manifest.get("run_id") != run_id
                or manifest.get("operation_id") != operation_id
            ):
                raise NotFound("Verified build package is unavailable.")
            require_available(record, "source")
            identity = self.execution_identity()
            source_digest = manifest.get("source_digest")
            artifact = result.get("artifact", {})
            if (
                manifest.get("profile_id") != VALIDATION_PROFILE_ID
                or manifest.get("phase") != "validation"
                or record.get("build_plan_version") != 2
                or record["state"] != "exited"
                or record.get("descendants_terminated") is not True
                or result.get("exit_code") != 0
                or result.get("terminated") is not True
                or result.get("timed_out") is not False
                or result.get("canceled") is not False
                or result.get("log_truncated") is not False
                or result.get("error")
                or result.get("export_error")
                or result.get("run_id") != run_id
                or result.get("operation_id") != operation_id
                or result.get("execution_identity") != identity
                or record.get("execution_identity") != identity
                or record.get("receipt_digest") != self.receipt_digest(record)
                or artifact.get("source_digest") != source_digest
                or artifact.get("result_digest") != source_digest
            ):
                raise NotFound("Verified build package is unavailable.")
            context = self.context(record)
            if path not in parse_build_outputs(context.get("build_outputs", [])):
                raise NotFound("Verified build package is unavailable.")
            report = parse_report(
                result.get("automatic_checks"),
                source_digest=source_digest,
                plan_digest=record["build_plan_digest"],
            )
            output = build_output_evidence(report, path)
            if output is None:
                raise NotFound("Verified build package is unavailable.")
            content = self.build_output_store.read(
                run_id, operation_id, output, offset, limit
            )
        return {
            "operation_id": operation_id,
            "run_id": run_id,
            "execution_identity": identity,
            "path": path,
            "size": output["bytes"],
            "sha256": output["sha256"],
            "offset": offset,
            "next_offset": offset + len(content),
            "content": base64.b64encode(content).decode(),
        }

    def native_review_inputs(self, record, reference):
        if not isinstance(reference, dict) or set(reference) != {
            "operation_id",
            "artifact_digest",
        }:
            raise Rejected("Select one protected native render for visual review.")
        with self.lock:
            report, content = self.native_capture(reference["operation_id"])
        if (
            report["source_digest"] != record["manifest"]["source_digest"]
            or report["run_id"] != record["manifest"]["run_id"]
            or report["execution_identity"] != record["execution_identity"]
            or report["evidence"]["sha256"] != reference["artifact_digest"]
        ):
            raise Rejected(
                "Native render output differs from this visual review's source or run."
            )
        target = self.inputs / "native"
        target.mkdir(mode=0o755)
        durable(target / "render.png", content, 0o444)
        durable(target / "render.json", canonical(report), 0o444)
        target.chmod(0o555)


class CompactHandler(Handler):
    def request_limit(self):
        if self.path.endswith("/build-output"):
            return 2048
        return super().request_limit()

    def route(self, data):
        runtime = self.server.runtime
        if self.command == "POST":
            from .compact_protocol import PREFIX, recovery_request

            if self.path.startswith(PREFIX + "/"):
                if runtime.execution_identity().get("runtime") != RUNTIME:
                    raise Rejected(
                        "Compact writes require the registered worker boundary."
                    )
                self.path = self.path[len(PREFIX) :]
            elif not recovery_request(self.path):
                raise Rejected("Compact writes require the versioned worker route.")
            parts = self.path.split("/")
            if (
                len(parts) == 5
                and parts[:3] == ["", "v2", "operations"]
                and parts[4] == "build-output"
            ):
                if set(data) != {"run_id", "path", "offset", "limit"}:
                    raise Rejected(
                        "Supply the owning run and exact build package range."
                    )
                return runtime.build_output_chunk(
                    parts[3],
                    data["run_id"],
                    data["path"],
                    data["offset"],
                    data["limit"],
                )
        if self.command == "GET" and self.path == "/v4/qualification" and not data:
            path = runtime.directory / "compact-qualification.json"
            report = json.loads(path.read_bytes()) if path.exists() else {}
            return {"report": report, "sha256": digest(canonical(report))}
        if self.command == "GET" and not data:
            parts = self.path.split("/")
            if (
                len(parts) == 5
                and parts[:3] == ["", "v4", "native-render"]
                and parts[4] == "result"
            ):
                return runtime.native_result(parts[3])
            if len(parts) == 5 and parts[:3] == ["", "v4", "operations"]:
                if parts[4] == "connection-binding":
                    return runtime.connection_binding(parts[3])
                if parts[4] == "connection-termination":
                    return runtime.connection_termination(parts[3])
        if self.command == "POST" and self.path == "/v4/qualify":
            from .compact_protocol import qualification_targets

            if set(data) != {"targets"}:
                raise Rejected("Supply only the inspected qualification targets.")
            targets = qualification_targets(data["targets"])
            from .compact_qualification import qualify

            return qualify(runtime, targets=targets)
        if self.command == "POST" and not data:
            if self.path == "/v4/qualify-roles":
                from .compact_role_qualification import qualify_roles

                return qualify_roles(runtime)
            if self.path == "/v4/restart-witness":
                from .slot_qualification import prepare_restart, restart_witness

                if runtime.active:
                    return restart_witness(runtime)
                if not runtime.qualification_lock.acquire(blocking=False):
                    raise Conflict("Another qualification owns the worker.")
                try:
                    return prepare_restart(runtime)
                finally:
                    runtime.qualification_lock.release()
            parts = self.path.split("/")
            if (
                len(parts) == 5
                and parts[:3] == ["", "v4", "browser"]
                and parts[4] == "result"
            ):
                return runtime.browser_result(parts[3])
        return super().route(data)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        nargs="?",
        choices=["serve", "health", "qualify", "qualify-roles", "restart-witness"],
        default="serve",
    )
    args = parser.parse_args()
    os.umask(0o077)
    token_path = Path(
        os.environ.get("VIBERR_EXECUTOR_TOKEN_FILE", "/run/viberr/worker/control-token")
    )
    token = read_control_token(token_path)
    if (token_path.parent / "restore-required.json").exists():
        raise Rejected(
            "Restored worker authority must be retired and reprovisioned before startup."
        )
    if args.action != "serve":
        origin = "http://127.0.0.1:8791"
        if args.action == "qualify" and os.environ.get("VIBERR_EXECUTOR_URL"):
            origin = os.environ["VIBERR_EXECUTOR_URL"]
            if origin != "http://worker:8791":
                raise Rejected("Qualification requires the registered worker origin.")
        client = Client(
            origin,
            token,
            timeout={"health": 3, "qualify": 600}.get(args.action, 90),
        )
        if args.action == "health":
            observed = client.capabilities()
            if observed.get("runtime") != RUNTIME or observed.get(
                "image_digest"
            ) != os.environ.get("VIBERR_WORKER_IMAGE_ID"):
                raise Rejected("Worker health identity differs from installed image.")
            return
        data = {}
        if args.action == "qualify":
            from .compact_protocol import qualification_targets

            targets = os.environ.get("VIBERR_QUALIFICATION_TARGETS", "")
            if len(targets.encode()) > 512:
                raise Rejected("Qualification targets exceed their byte limit.")
            try:
                decoded = json.loads(targets)
            except ValueError:
                raise Rejected(
                    "Supply inspected qualification targets as JSON."
                ) from None
            data = {"targets": qualification_targets(decoded)}
        print(json.dumps(client.request("/v4/" + args.action, data)))
        return
    from .slot_safety import resource_ceilings

    resource_ceilings(worker_limits())
    requirements = Path("/opt/validation/project-requirements.txt").read_bytes()
    installed, validation = profiles(
        os.environ["VIBERR_WORKER_IMAGE_ID"], hashlib.sha256(requirements).hexdigest()
    )
    database = LocalDatabase()
    services = None
    try:
        from .local_services import LocalServices, browser_profile
    except ModuleNotFoundError as error:
        if error.name != "viberr_executor.local_services":
            raise
    else:
        services = LocalServices(database=database)
        installed.append(
            browser_profile(os.environ["VIBERR_WORKER_IMAGE_ID"], installed[0].limits)
        )
    connections = None
    if os.environ.get("VIBERR_MEDIATION_URL"):
        from .compact_connections import WorkerConnections

        secret = read_control_token(Path(os.environ["VIBERR_MEDIATION_TOKEN_FILE"]))
        connections = WorkerConnections(os.environ["VIBERR_MEDIATION_URL"], secret)
    configure([], blocked_ports="8791,8792,9001", task_uids=TASK_UIDS)
    database.reset("")
    runtime = CompactWorkerRuntime(
        Path(os.environ.get("VIBERR_WORKER_CONTROL_DIR", "/control")),
        installed,
        connections=connections,
        services=services,
        validation_profile=validation.data(),
        database=database,
    )
    stopping = threading.Event()
    with SlotServer(("0.0.0.0", 8791), CompactHandler) as server:
        server.runtime, server.token = runtime, token
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: stopping.set())
        try:
            while not stopping.is_set():
                server.handle_request()
                try:
                    runtime.build_output_store.sweep()
                except OSError:
                    pass
        finally:
            runtime.close()
            database.reset("")


if __name__ == "__main__":
    main()

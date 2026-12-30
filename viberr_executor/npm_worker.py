"""Protect npm bootstrap inputs across the existing isolated worker phases."""

import shutil

from .artifacts import unpack
from .contracts import Rejected, canonical, digest
from .build_plan import MAX_DOWNLOAD_BYTES, NpmProject
from .dynamic_build import SETUP_PROFILE_ID, VALIDATION_PROFILE_ID, BuildWaiting
from .integrated_profiles import ARGV as NATIVE_ARGV
from .npm_acquisition import MAX_METADATA_TOTAL, MAX_PACKUMENTS
from .npm_bootstrap import (
    BOOTSTRAP_REPORT,
    GENERATED_LOCK,
    METADATA,
    METADATA_INDEX,
    MAX_BOOTSTRAP_REPORT,
    authorized_project,
    copy_delta,
    lock_reference,
    missing_identities,
    read_bounded,
    read_delta,
)
from .npm_locks import npm_json
from .runtime import durable
from .tool_resolution import TOOL_RESOLUTION_PROFILE_ID


def _sealed(runtime, operation_id, manifest, identity, profile, *, same_deadline=True):
    record = runtime.record(operation_id)
    original = record.get("manifest", {})
    result = record.get("result", {})
    if (
        record["state"] != "exited"
        or record.get("descendants_terminated") is not True
        or "source" in record.get("resources_removed", ())
        or record.get("execution_identity") != identity
        or record.get("worker_boot") != identity["worker_boot"]
        or original.get("profile_id") != profile
        or original.get("operation_id") != operation_id
        or original.get("run_id") != manifest["run_id"]
        or original.get("source_digest") != manifest["source_digest"]
        or same_deadline
        and original.get("deadline") != manifest["deadline"]
        or result.get("operation_id") != operation_id
        or result.get("run_id") != manifest["run_id"]
        or result.get("execution_identity") != identity
        or result.get("exit_code") != 0
        or result.get("terminated") is not True
        or result.get("canceled") is not False
        or result.get("timed_out") is not False
        or result.get("export_error")
        or not record.get("receipt_digest")
        or record["receipt_digest"] != runtime.receipt_digest(record)
    ):
        raise BuildWaiting(
            "npm bootstrap requires an exact sealed operation on this source and worker boot."
        )
    return record


def _previous_probe(runtime, document, manifest, identity):
    spec = document["npm_bootstrap"]
    previous = _sealed(
        runtime, spec["probe_id"], manifest, identity, VALIDATION_PROFILE_ID
    )
    prior = runtime.context(previous)
    expected = _scope(spec)
    if prior.get("npm_bootstrap") != expected or prior.get("plan") != document["plan"]:
        raise BuildWaiting(
            "npm metadata request is unrelated to the sealed offline probe."
        )
    report = previous["result"].get("npm_bootstrap", {})
    if report.keys() != {"missing"}:
        raise BuildWaiting("The sealed npm probe did not request package metadata.")
    return missing_identities(report["missing"]), prior["environment_preparation"]


def _scope(spec):
    return {key: spec[key] for key in ("project", "metadata_ids", "base_probe_id")}


def _require_budget(runtime, resolution, expected, *, grant=None):
    initial = {**expected, "metadata_ids": []}
    initial.pop("smoke_setup", None)
    active = resolution.get("npm_followups", initial)
    if active == expected:
        if grant is not None:
            resolution["npm_followups"] = grant
            runtime.save(resolution)
    elif grant is None or active != grant:
        raise BuildWaiting(
            "npm acquisition has already advanced beyond this preparation operation."
        )


def _metadata_rounds(runtime, document, manifest, identity, binding):
    spec = document["npm_bootstrap"]
    names: set[str] = set()
    received = 0
    deltas = []
    for number, operation in enumerate(spec["metadata_ids"]):
        record = _sealed(runtime, operation, manifest, identity, SETUP_PROFILE_ID)
        original = runtime.context(record)
        old = original.get("npm_bootstrap", {})
        if (
            old.get("project") != spec["project"]
            or old.get("metadata_ids") != spec["metadata_ids"][:number]
            or old.get("base_probe_id") != spec["base_probe_id"]
            or original.get("plan") != document["plan"]
        ):
            raise BuildWaiting(
                "npm metadata rounds changed their source or project binding."
            )
        missing, observed_binding = _previous_probe(
            runtime, original, manifest, identity
        )
        if observed_binding != binding:
            raise BuildWaiting(
                "npm metadata rounds require the original policy and tool resolution."
            )
        directory = runtime.path(operation) / METADATA
        content, index = read_delta(directory)
        if (
            record["result"].get("npm_metadata_digest") != digest(content)
            or set(index["pins"]) != set(missing)
            or names & index["pins"].keys()
        ):
            raise BuildWaiting(
                "Sealed npm publisher metadata is missing or differs from its request."
            )
        names.update(index["pins"])
        received += max(index["received"], index["stored"])
        deltas.append((directory, index))
    if received > MAX_METADATA_TOTAL or len(names) > MAX_PACKUMENTS:
        raise BuildWaiting(
            "npm bootstrap exceeds the aggregate publisher metadata allowance."
        )
    return deltas, names, received


def _base_transfer(runtime, document, manifest, identity, binding):
    spec = document["npm_bootstrap"]
    probe = _sealed(
        runtime, spec["base_probe_id"], manifest, identity, VALIDATION_PROFILE_ID
    )
    original = runtime.context(probe)
    if (
        original.get("environment_preparation") != binding
        or original.get("plan") != document["plan"]
        or "npm_bootstrap" in original
        or "npm_smoke" in original
        or probe["result"].get("environment_preparation", {}).get("state") != "prepared"
    ):
        raise BuildWaiting(
            "npm bootstrap requires the original prepared source, policy and plan."
        )
    resolution_id = binding["resolution_operation_id"]
    resolved = _sealed(
        runtime, resolution_id, manifest, identity, TOOL_RESOLUTION_PROFILE_ID
    )
    if resolved["receipt_digest"] != binding["resolution_receipt_digest"]:
        raise BuildWaiting("npm bootstrap has a different tool resolution receipt.")
    spent = resolved["result"]["tool_resolution"]["downloaded_bytes"]
    if original["setup_operation_id"] != resolution_id:
        setup = _sealed(
            runtime,
            original["setup_operation_id"],
            manifest,
            identity,
            SETUP_PROFILE_ID,
        )
        spent += setup["result"]["dynamic_build"]["downloaded_bytes"]
    for entry in binding.get("maven_operations", ()):
        batch = _sealed(
            runtime,
            entry["operation_id"],
            manifest,
            identity,
            TOOL_RESOLUTION_PROFILE_ID,
        )
        if batch["receipt_digest"] != entry["receipt_digest"]:
            raise BuildWaiting("npm bootstrap has a different prior Maven receipt.")
        spent += batch["result"]["maven_resolution"]["downloaded_bytes"]
    if not 0 <= spent <= MAX_DOWNLOAD_BYTES:
        raise BuildWaiting("The original environment exceeded its download allowance.")
    return resolved, spent


def prepare_bootstrap(
    runtime,
    document,
    manifest,
    plan,
    identity,
    *,
    offline,
    tool_count=None,
    environment=None,
):
    spec = document["npm_bootstrap"]
    source = (runtime.artifacts / manifest["source_digest"]).read_bytes()
    project = authorized_project(
        spec,
        plan,
        unpack(source),
        packages=plan.packages[:tool_count] if tool_count is not None else None,
    )
    if offline:
        binding = document["environment_preparation"]
        if (
            spec["metadata_ids"]
            and document["setup_operation_id"] != spec["metadata_ids"][-1]
        ):
            raise BuildWaiting(
                "Offline npm resolution requires the latest sealed metadata setup."
            )
    else:
        missing, binding = _previous_probe(runtime, document, manifest, identity)
    deltas, names, received = _metadata_rounds(
        runtime, document, manifest, identity, binding
    )
    resolution, spent = _base_transfer(runtime, document, manifest, identity, binding)
    remaining = min(
        MAX_METADATA_TOTAL - received, MAX_DOWNLOAD_BYTES - spent - received
    )
    if remaining < 0:
        raise BuildWaiting(
            "npm bootstrap exceeds the shared preparation transfer allowance."
        )
    if not offline and (
        names & set(missing)
        or len(names) + len(missing) > MAX_PACKUMENTS
        or remaining == 0
    ):
        raise BuildWaiting(
            "npm bootstrap cannot request more publisher metadata within the original allowance."
        )
    expected = _scope(spec)
    grant = (
        None
        if offline
        else {
            **expected,
            "metadata_ids": [*expected["metadata_ids"], manifest["operation_id"]],
        }
    )
    _require_budget(runtime, resolution, expected, grant=grant)
    if environment is None:
        return
    if offline:
        directory = runtime.inputs / METADATA
        directory.mkdir(mode=0o700)
        for previous, index in deltas:
            copy_delta(previous, directory, index)
        directory.chmod(0o555)
        environment.update(
            VIBERR_NPM_METADATA=str(directory),
            VIBERR_NPM_MANIFEST=project.manifest,
            VIBERR_NPM_NODE=project.node,
        )
    else:
        request = {"missing": missing, "remaining": remaining}
        path = runtime.inputs / METADATA_INDEX
        durable(path, canonical(request), 0o444)
        environment["VIBERR_NPM_METADATA_FETCH"] = str(path)


def finish_metadata(runtime, operation_id) -> str:
    source = runtime.scratch / "verified-packages" / METADATA
    destination = runtime.path(operation_id) / METADATA
    content, index = read_delta(source)
    data = npm_json(
        read_bounded(runtime.inputs / METADATA_INDEX, MAX_BOOTSTRAP_REPORT),
        MAX_BOOTSTRAP_REPORT,
    )
    if (
        set(index["pins"]) != set(data["missing"])
        or max(index["received"], index["stored"]) > data["remaining"]
    ):
        raise BuildWaiting(
            "npm metadata acquisition differs from its protected request."
        )
    destination.mkdir(mode=0o700)
    copy_delta(source, destination, index)
    durable(destination / METADATA_INDEX, content)
    return digest(content)


def read_probe(runtime, record, spec):
    path = runtime.path(record["operation_id"])
    proof = npm_json(
        read_bounded(path / BOOTSTRAP_REPORT, MAX_BOOTSTRAP_REPORT),
        MAX_BOOTSTRAP_REPORT,
    )
    if proof.keys() == {"missing"}:
        missing_identities(proof["missing"])
    else:
        _read_generated_lock(path, proof, spec["project"]["lock"])
    return proof


def _read_generated_lock(directory, proof, path):
    from .npm_locks import MAX_LOCK_BYTES

    lock = read_bounded(directory / GENERATED_LOCK, MAX_LOCK_BYTES)
    if proof != {"path": path, "sha256": digest(lock), "size": len(lock)}:
        raise BuildWaiting(
            "The prepared npm project lock differs from its sealed digest."
        )
    return lock


def _prepared_lock(runtime, manifest, identity, reference, *, same_deadline):
    reference = lock_reference(reference)
    if any(reference[key] != manifest[key] for key in ("run_id", "source_digest")):
        raise Rejected("The npm lock attachment belongs to another source or run.")
    operation_id = reference["operation_id"]
    record = _sealed(
        runtime,
        operation_id,
        manifest,
        identity,
        VALIDATION_PROFILE_ID,
        same_deadline=same_deadline,
    )
    spec = runtime.context(record).get("npm_bootstrap")
    proof = {key: reference[key] for key in ("path", "sha256", "size")}
    if (
        spec is None
        or record["receipt_digest"] != reference["receipt_digest"]
        or record["result"].get("npm_bootstrap") != proof
    ):
        raise Rejected(
            "The npm lock attachment requires its original successful preparation."
        )
    lock = _read_generated_lock(
        runtime.path(operation_id), proof, spec["project"]["lock"]
    )
    return record, NpmProject(**spec["project"]), lock


def require_builder_profile(profile, document):
    from viberr_runner.native_codex import AUTH_PROMPT

    if (
        profile.profile_id not in {"native-default", "factory-build"}
        or profile.phase != "agent"
        or profile.argv != NATIVE_ARGV
        or document.get("factory_role")
        != ("build" if profile.profile_id == "factory-build" else None)
        or document.get("adapter") not in ("codex", "claude", "opencode")
        or document.get("prompt") == AUTH_PROMPT
    ):
        raise Rejected("A prepared npm lock requires an editable builder session.")


def builder_attachment(runtime, manifest, identity, reference, *, stage=False):
    _, _, lock = _prepared_lock(
        runtime, manifest, identity, reference, same_deadline=False
    )
    if "smoke_operation_id" not in reference:
        raise Rejected(
            "The prepared npm lock requires a successful offline install probe."
        )
    verified = _sealed(
        runtime,
        reference["smoke_operation_id"],
        manifest,
        identity,
        VALIDATION_PROFILE_ID,
        same_deadline=False,
    )
    smoke = runtime.context(verified).get("npm_smoke", {})
    expected = {
        key: value for key, value in reference.items() if not key.startswith("smoke_")
    }
    if (
        smoke.get("lock") != expected
        or verified["receipt_digest"] != reference["smoke_receipt_digest"]
        or verified["result"].get("environment_preparation", {}).get("state")
        != "prepared"
    ):
        raise Rejected(
            "The prepared npm lock differs from its verified offline install."
        )
    if stage:
        durable(runtime.inputs / GENERATED_LOCK, lock, 0o444)


def prepare_smoke(runtime, document, manifest, identity, *, environment=None):
    smoke = document["npm_smoke"]
    record, project, lock = _prepared_lock(
        runtime, manifest, identity, smoke["lock"], same_deadline=True
    )
    generated = runtime.context(record)
    binding = generated["environment_preparation"]
    if (
        document.get("environment_preparation", binding) != binding
        or generated.get("plan") != document["plan"]
        or generated["npm_bootstrap"]["base_probe_id"] != smoke["base_probe_id"]
    ):
        raise BuildWaiting(
            "npm install smoke requires the original prepared source, policy and plan."
        )
    _, _, metadata_bytes = _metadata_rounds(
        runtime, generated, manifest, identity, binding
    )
    resolution, prior = _base_transfer(runtime, generated, manifest, identity, binding)
    reserved = sum(
        {
            package["sha256"]: package["size"]
            for package in document["plan"]["packages"]
        }.values()
    )
    spent = metadata_bytes + max(0, prior - reserved)
    if not 0 <= spent < MAX_DOWNLOAD_BYTES:
        raise BuildWaiting(
            "npm install smoke exceeds the original preparation download allowance."
        )
    expected = _scope(generated["npm_bootstrap"])
    if "setup_operation_id" in document:
        setup = _sealed(
            runtime,
            document["setup_operation_id"],
            manifest,
            identity,
            SETUP_PROFILE_ID,
        )
        if runtime.context(setup).get("npm_smoke") != smoke:
            raise BuildWaiting(
                "npm install smoke requires setup for the same generated lock."
            )
        _require_budget(
            runtime,
            resolution,
            {**expected, "smoke_setup": document["setup_operation_id"]},
        )
    else:
        _require_budget(
            runtime,
            resolution,
            expected,
            grant={**expected, "smoke_setup": manifest["operation_id"]},
        )
    if environment is not None:
        path = runtime.inputs / GENERATED_LOCK
        durable(path, lock, 0o444)
        environment.update(
            VIBERR_NPM_SMOKE_LOCK=str(path),
            VIBERR_NPM_SMOKE_ROOT=project.root,
            VIBERR_NPM_SMOKE_MANIFEST=project.manifest,
            VIBERR_NPM_SMOKE_PATH=project.lock,
            VIBERR_NPM_SMOKE_NODE=project.node,
            VIBERR_NPM_SMOKE_SPENT=str(spent),
        )
    return project, lock, spent


def discard_bootstrap(directory, result, *, setup):
    (directory / BOOTSTRAP_REPORT).unlink(missing_ok=True)
    if not setup:
        if "environment_preparation" not in result or result.get("export_error"):
            result.pop("npm_bootstrap", None)
        if "npm_bootstrap" not in result:
            (directory / GENERATED_LOCK).unlink(missing_ok=True)
    elif "dynamic_build" not in result:
        result.pop("npm_metadata_digest", None)
        discard_metadata(directory)


def discard_metadata(directory):
    shutil.rmtree(directory / METADATA, ignore_errors=True)
    (directory / GENERATED_LOCK).unlink(missing_ok=True)

"""Drive bounded npm bootstrap rounds through the existing worker operations."""

from viberr_executor.artifacts import unpack
from viberr_executor.build_plan import BuildPlanError
from viberr_executor.contracts import canonical, digest, sha256
from viberr_executor.dynamic_build import context_document, preparation_report
from viberr_executor.npm_bootstrap import (
    MAX_BOOTSTRAP_ROUNDS,
    lock_reference,
    missing_identities,
)
from viberr_executor.npm_locks import NPM_LOCKS, npm_manifest, registry_dependencies

from .automatic import AutomaticChecksError, validate_automatic_checks
from .npm_packages import project_npm_inputs
from .recovery import ReconciliationRequired


def bootstrap_project(proposal, source):
    files = unpack(source.archive)
    absent = set()
    for path in files:
        if path.rsplit("/", 1)[-1] != "package.json":
            continue
        prefix = path.removesuffix("package.json")
        if not any(prefix + name in files for name in NPM_LOCKS):
            absent.add(prefix + "package-lock.json")
    roots = project_npm_inputs(proposal, files.keys() | absent)
    try:
        projects = [
            root
            for root in roots
            if root["lock"] in absent
            and registry_dependencies(npm_manifest(files[root["manifest"]][1]))
        ]
    except BuildPlanError as exc:
        raise AutomaticChecksError(str(exc), "waiting") from None
    if len(projects) > 1:
        anticipated = {entry["path"] for entry in proposal["inputs"]}
        explicit = [project for project in projects if project["lock"] in anticipated]
        if len(explicit) != 1:
            raise AutomaticChecksError(
                "Select one absent npm lock for Automatic intake to generate.",
                "waiting",
            )
        return explicit[0]
    return projects[0] if projects else None


def prepare_generated_lock(
    host,
    entry,
    source,
    plan,
    project,
    identity,
    profiles,
    deadline,
    capabilities,
    base_setup,
    binding,
    base_probe_id,
):
    from .automatic_setup import (
        preparation_operation,
        require_preparation_success,
        sealed_result,
    )

    setup_id = base_setup
    metadata_ids = []
    plan_digest = digest(canonical(plan))
    for number in range(MAX_BOOTSTRAP_ROUNDS + 1):
        context = {
            "project": project,
            "metadata_ids": list(metadata_ids),
            "base_probe_id": base_probe_id,
        }
        document = context_document(
            plan,
            identity["binding_digest"],
            setup_id,
            environment_preparation=binding,
            npm_bootstrap=context,
        )
        round_entry = entry.setdefault(str(number), {})
        probe = round_entry.setdefault("resolution", {})
        observed = preparation_operation(
            host, probe, source, identity, profiles[1], document, deadline, capabilities
        )
        if observed is None:
            return None
        result = sealed_result(observed, probe)
        require_preparation_success(result, probe)
        if result.get("environment_preparation") != preparation_report(
            document, source.digest, plan_digest
        ):
            raise ReconciliationRequired(
                "The npm resolver did not prove the original tool setup."
            )
        proof = result.get("npm_bootstrap")
        if not isinstance(proof, dict):
            raise ReconciliationRequired(
                "The worker did not return a verified npm resolution result."
            )
        if proof.keys() != {"missing"}:
            reference = {
                **proof,
                "operation_id": probe["manifest"]["operation_id"],
                "receipt_digest": observed["receipt_digest"],
                "run_id": host.run_id,
                "source_digest": source.digest,
            }
            if reference.get("path") != project["lock"]:
                raise ReconciliationRequired(
                    "The generated npm lock has a different project path."
                )
            try:
                return lock_reference(reference)
            except ValueError as exc:
                raise ReconciliationRequired(str(exc)) from None
        try:
            missing_identities(proof["missing"])
        except BuildPlanError as exc:
            raise ReconciliationRequired(str(exc)) from None
        if number == MAX_BOOTSTRAP_ROUNDS:
            raise AutomaticChecksError(
                "npm resolution reached the metadata round limit.", "waiting"
            )
        setup = round_entry.setdefault("metadata", {})
        document = context_document(
            plan,
            identity["binding_digest"],
            npm_bootstrap={**context, "probe_id": probe["manifest"]["operation_id"]},
        )
        observed = preparation_operation(
            host, setup, source, identity, profiles[0], document, deadline, capabilities
        )
        if observed is None:
            return None
        result = sealed_result(observed, setup)
        require_preparation_success(result, setup)
        if result.get("dynamic_build", {}).get("plan_digest") != plan_digest:
            raise ReconciliationRequired(
                "npm metadata setup differs from the frozen build plan."
            )
        try:
            sha256(result.get("npm_metadata_digest"))
        except ValueError:
            raise ReconciliationRequired(
                "The worker did not seal the npm metadata round."
            ) from None
        setup_id = setup["manifest"]["operation_id"]
        metadata_ids.append(setup_id)
    raise AutomaticChecksError("npm resolution did not return a lock.", "waiting")


def bind_generated_lock(proposal, reference):
    inputs = list(proposal["inputs"])
    if not any(entry["path"] == reference["path"] for entry in inputs):
        inputs.append({"path": reference["path"], "sha256": "", "dependency": True})
    return validate_automatic_checks(
        {**proposal, "inputs": inputs, "generated_npm_lock": reference}
    )


def verify_generated_lock(
    host,
    entry,
    source,
    plan,
    reference,
    identity,
    profiles,
    deadline,
    capabilities,
    binding,
    base_probe,
):
    from .automatic_setup import (
        preparation_operation,
        require_preparation_success,
        sealed_result,
    )

    smoke = {"lock": reference, "base_probe_id": base_probe}
    setup = entry.setdefault("setup", {})
    document = context_document(plan, identity["binding_digest"], npm_smoke=smoke)
    observed = preparation_operation(
        host, setup, source, identity, profiles[0], document, deadline, capabilities
    )
    if observed is None:
        return None
    result = sealed_result(observed, setup)
    require_preparation_success(result, setup)
    plan_digest = digest(canonical(plan))
    if result.get("dynamic_build", {}).get("plan_digest") != plan_digest:
        raise ReconciliationRequired(
            "npm install setup differs from the generated lock's build plan."
        )
    probe = entry.setdefault("validation", {})
    document = context_document(
        plan,
        identity["binding_digest"],
        setup["manifest"]["operation_id"],
        environment_preparation=binding,
        npm_smoke=smoke,
    )
    observed = preparation_operation(
        host, probe, source, identity, profiles[1], document, deadline, capabilities
    )
    if observed is None:
        return None
    result = sealed_result(observed, probe)
    require_preparation_success(result, probe)
    if result.get("environment_preparation") != preparation_report(
        document, source.digest, plan_digest
    ):
        raise ReconciliationRequired(
            "The worker did not install the generated npm lock offline."
        )
    return lock_reference(
        {
            **reference,
            "smoke_operation_id": probe["manifest"]["operation_id"],
            "smoke_receipt_digest": observed["receipt_digest"],
        }
    )

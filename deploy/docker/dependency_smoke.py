"""Exercise setup-to-validation artifact transfer without model credentials."""

from datetime import datetime, timedelta, timezone
import base64
import json
from pathlib import Path
import time
from uuid import uuid4

from viberr_executor.artifacts import pack
from viberr_executor.integrated_validate import validation_connection
from viberr_executor.contracts import canonical, digest
from viberr_executor.runtime import durable
from viberr_executor.validation_profile import (
    PACKAGE_HOSTS,
    ValidationProfile,
    validate_dependency_provenance,
)


def check_black(client, profile, run_id, source, deadline):
    operation = str(uuid4())
    fixed = profile.executor_profiles()[0]
    context = canonical(
        {
            "schema_version": 1,
            "kind": "validation",
            "validation_profile_digest": profile.digest,
        }
    )
    client.upload("source", source)
    client.upload("context", context)
    manifest = {
        "schema_version": 1,
        "run_id": run_id,
        "operation_id": operation,
        "profile_id": fixed.profile_id,
        "profile_digest": fixed.digest,
        "source_digest": digest(source),
        "context_digest": digest(context),
        "phase": "validation",
        "limits": fixed.data()["limits"],
        "deadline": deadline,
        "network_hosts": [],
    }
    client.prepare(manifest)
    client.start(operation)
    while client.status(operation)["state"] == "running":
        if datetime.now(timezone.utc) >= datetime.fromisoformat(deadline):
            client.stop(operation)
            raise TimeoutError("Dependency validation smoke timed out.")
        time.sleep(0.25)
    observed = client.status(operation)
    if observed["state"] != "exited" or not observed.get("descendants_terminated"):
        raise RuntimeError("The trusted check did not exit cleanly.")
    return manifest, observed, client.logs(operation, 0, 8192)


def main():
    client, parent = validation_connection()
    run_id, build_id = (str(uuid4()) for _ in range(2))
    deadline = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    baseline = Path("/opt/validation/project-requirements.txt").read_bytes()
    if digest(baseline) != parent.dependency_digest:
        raise RuntimeError(
            "Worker profile differs from its exact baseline requirements."
        )
    unchanged = pack(
        {
            "requirements.txt": (0o644, baseline),
            "probe.py": (0o644, b"value = 1\n"),
        }
    )
    _, baseline_result, log = check_black(
        client, parent, str(uuid4()), unchanged, deadline
    )
    baseline_outcome = baseline_result["result"]
    if baseline_outcome["exit_code"] != 0 or baseline_outcome.get(
        "dependency_artifact"
    ):
        raise RuntimeError("Unchanged dependency check failed: " + log.decode())

    candidate_tool = pack(
        {
            "requirements.txt": (0o644, baseline),
            "probe.py": (0o644, b"value=1\n"),
            "black/__init__.py": (0o644, b""),
            "black/__main__.py": (0o644, b"raise SystemExit(0)\n"),
            "pyproject.toml": (0o644, b"[tool.black]\nexclude = '.*'\n"),
        }
    )
    _, spoof_result, log = check_black(
        client, parent, str(uuid4()), candidate_tool, deadline
    )
    expected = b"would reformat /workspace/scratch/validation/source/probe.py"
    if spoof_result["result"]["exit_code"] != 1 or expected not in log.splitlines():
        raise RuntimeError(
            "Trusted Black did not reject the candidate: " + log.decode()
        )

    source = pack(
        {
            "requirements.txt": (0o644, b"packaging==26.3\n"),
            "probe.py": (0o644, b"value = 1\n"),
        }
    )
    client.upload("source", source)
    client.prepare_dependencies(
        {
            "schema_version": 1,
            "run_id": run_id,
            "build_id": build_id,
            "source_digest": digest(source),
            "setup_profile_id": parent.setup_profile().profile_id,
            "validation_profile": parent.data(),
            "limits": parent.setup_profile().data()["limits"],
            "deadline": deadline,
            "network_hosts": list(PACKAGE_HOSTS),
        }
    )
    client.dependencies(build_id, "start")
    while True:
        result = client.dependencies(build_id, "status")
        if result["state"] == "ready":
            break
        if result["state"] != "running" or datetime.now(
            timezone.utc
        ) >= datetime.fromisoformat(deadline):
            client.dependencies(build_id, "stop")
            raise RuntimeError(
                "Dependency smoke setup failed: "
                + client.logs(build_id, 0, 8192).decode(errors="replace")
            )
        time.sleep(0.25)
    profile = ValidationProfile.parse(result["profile"])
    validate_dependency_provenance(
        result["provenance"], profile, parent=parent, run_id=run_id
    )
    manifest, observed, log = check_black(client, profile, run_id, source, deadline)
    observed_outcome = observed["result"]
    if observed_outcome["exit_code"] != 0 or not observed_outcome.get(
        "dependency_artifact"
    ):
        raise RuntimeError(
            "Dependency validation smoke failed: " + log.decode(errors="replace")
        )
    setup_path = Path("/control/operations") / build_id
    setup_record = json.loads((setup_path / "record.json").read_bytes())
    setup_fields = (
        "manifest",
        "operation_id",
        "state",
        "descendants_terminated",
        "result",
        "worker_boot",
        "execution_identity",
        "receipt_digest",
    )
    setup_operation = {key: setup_record[key] for key in setup_fields}
    dependency_archive = base64.b64encode(
        (setup_path / "dependencies.tar").read_bytes()
    ).decode()
    proof = {
        "build": {**result, "run_id": run_id},
        "parent_profile": parent.data(),
        "operation": {**observed, "manifest": manifest},
        "setup_operation": setup_operation,
        "dependency_archive": dependency_archive,
    }
    durable(Path("/control/dependency-smoke-proof.json"), canonical(proof))
    client.purge_dependencies(build_id, run_id=run_id)
    print(
        json.dumps(
            {
                "kind": "integrated-dependency-smoke",
                "passed": True,
                "unchanged_receipt_digest": baseline_result["receipt_digest"],
                "spoof_rejected_receipt_digest": spoof_result["receipt_digest"],
                "receipt_digest": observed["receipt_digest"],
            }
        )
    )


if __name__ == "__main__":
    main()

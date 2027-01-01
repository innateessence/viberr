"""Project setup grants, retained observations, and protected slot inputs."""

from datetime import datetime
import json
import os
import shutil
import time
from types import SimpleNamespace

from .artifacts import extract, source_tree, unpack
from .build_cache import BuildCache, InvalidBlob, require_active, verified_copy
from .build_downloads import read_package
from .build_plan import MAX_DOWNLOAD_BYTES, MAX_PLAN_BYTES
from .contracts import (
    MAX_CONTEXT,
    BuildWaiting,
    Manifest,
    Rejected,
    canonical,
    digest,
    identifier,
    sha256,
)
from .project_acquisition import acquisition_hosts
from .project_setup import (
    MAX_PRIOR_RECEIPTS,
    SETUP_RESOURCE_LIMITS,
    _verification_observation,
    bind_inputs,
    check_context,
    validate_observation,
    verify_handoff,
)
from .project_setup_task import (
    ACQUISITION_REPORT,
    HANDOFF,
    PROVENANCE,
    SETUP_REPORT,
    clean_operation_files,
)
from .runtime import durable
from .slots import PreparationCancellation


class ProjectSetup:
    def __init__(self, worker):
        self.worker = worker
        self.cache = BuildCache(worker.directory / "project-input-cache")
        self.cache.prune_unsealed(self.sealed_acquisition_inputs)

    def sealed_acquisition_inputs(self, operation):
        record = self.worker.record(operation)
        result = record.get("result", {})
        if (
            record.get("state") == "exited"
            and record.get("project_setup_mode") == "acquire"
            and record.get("descendants_terminated") is True
            and result.get("terminated") is True
            and "source" not in record.get("resources_removed", [])
            and result.get("exit_code") == 0
            and result.get("project_setup")
            and not any(
                result.get(key)
                for key in (
                    "canceled",
                    "timed_out",
                    "export_error",
                    "wait_reason",
                    "log_truncated",
                )
            )
            and record.get("receipt_digest") == self.worker.receipt_digest(record)
        ):
            return result["project_setup"]["inputs"]
        return []

    @property
    def directory(self):
        return self.worker.scratch / "project-setup"

    def context(self, manifest, identity):
        document = self.worker.context({"manifest": manifest.data()})
        return check_context(
            document,
            manifest,
            policy_digest=document.get("policy_digest"),
            worker_binding=identity["binding_digest"],
        )

    def observation(self, reference, run_id, source_digest, identity):
        operation = identifier(reference["operation_id"])
        checksum = sha256(reference["receipt_digest"])
        prior = self.worker.record(operation)
        data = prior.get("manifest", {})
        profile = self.worker.profile_for(data)
        if (
            profile is None
            or data.get("run_id") != run_id
            or data.get("source_digest") != source_digest
            or prior.get("receipt_digest") != checksum
            or prior.get("worker_boot") != identity["worker_boot"]
            or "source" in prior.get("resources_removed", [])
        ):
            raise Rejected(
                "The project setup receipt differs from its owning source and worker boot."
            )
        result = prior.get("result", {})
        if (
            result.get("canceled")
            or result.get("timed_out")
            or result.get("export_error")
            or result.get("wait_reason")
            or result.get("exit_code") != 0
            or result.get("log_truncated")
        ):
            raise Rejected("The original project setup operation did not complete.")
        manifest = Manifest.parse_archived(data, profile, result["started_at"])
        document = self.context(manifest, identity)
        payload = validate_observation(
            self.worker.public(prior),
            manifest,
            document,
            identity,
            policy_digest=document["policy_digest"],
        )
        return manifest, document, payload

    def require_inputs(self, manifest, document, identity):
        available = {}
        latest = None
        prefix = []
        deadline = datetime.fromisoformat(manifest.deadline)
        for reference in document["prior_receipts"]:
            prior, context, payload = self.observation(
                reference, manifest.run_id, manifest.source_digest, identity
            )
            if (
                datetime.fromisoformat(prior.deadline) != deadline
                or context["policy_digest"] != document["policy_digest"]
                or context["request"] != document["request"]
                or context["prior_receipts"] != prefix
            ):
                raise Rejected(
                    "Project setup continuation differs from the original request or allowance."
                )
            self.require_next(context, latest)
            latest = context["mode"], payload
            prefix.append(reference)
            if context["mode"] == "acquire":
                for entry in payload["inputs"]:
                    if entry["target"] in available:
                        raise Rejected(
                            "A verified project input target was acquired twice."
                        )
                    available[entry["target"]] = prior.operation_id, entry
        self.require_next(document, latest)
        if document["mode"] == "acquire":
            batch = document["download_batch"]
            if any(entry["target"] in available for entry in batch):
                raise Rejected(
                    "A project acquisition batch repeats an existing input target."
                )
        elif {row["target"]: row for row in document["verified_inputs"]} != {
            target: row for target, (_, row) in available.items()
        }:
            raise Rejected(
                "Offline project setup requires the complete sealed acquisition inventory."
            )
        return available

    @staticmethod
    def require_next(document, latest):
        mode = document["mode"]
        if mode == "acquire":
            expected = document["request"]["downloads"] if latest is None else None
            if (
                latest is not None
                and latest[0] == "setup"
                and latest[1]["next_downloads"]
            ):
                expected = latest[1]["next_downloads"]["downloads"]
            if expected != document["download_batch"]:
                raise Rejected(
                    "The acquisition batch differs from its authorized request or sealed setup output."
                )
        elif mode == "setup":
            if latest is not None and latest[0] != "acquire":
                raise Rejected(
                    "Offline setup continuation requires the last verified acquisition."
                )
        elif latest is None or latest[0] != "setup" or latest[1]["next_downloads"]:
            raise Rejected(
                "Project verification requires the completed offline setup receipt."
            )

    def metadata(self, manifest):
        identity = self.worker.execution_identity()
        document = self.context(manifest, identity)
        source = (self.worker.artifacts / manifest.source_digest).read_bytes()
        files = unpack(source)
        if document["mode"] == "verify":
            verification = document.get("verification")
            if verification is None:
                raise Rejected(
                    "Fresh project verification requires frozen independent evidence."
                )
            tree = verification["tree_sha"]
            if source_tree(source, len(tree)) != tree:
                raise Rejected(
                    "The verification archive differs from its exact committed tree."
                )
            for row in document["protected_inputs"]:
                found = files.get(row["path"])
                if (
                    found is None
                    or found[0] != row["mode"]
                    or digest(found[1]) != row["sha256"]
                ):
                    raise Rejected(
                        "A protected verifier differs from its frozen candidate binding."
                    )
        if (
            bind_inputs(document["request"], files, allow_anticipated=True)
            != document["request"]
        ):
            raise Rejected(
                "Project setup inputs have not been bound to the exact source."
            )
        self.require_inputs(manifest, document, identity)
        metadata = {
            "project_setup_mode": document["mode"],
            "project_setup_binding": {
                "request_digest": digest(canonical(document["request"])),
                "policy_digest": document["policy_digest"],
                "context_digest": manifest.context_digest,
            },
        }
        if document["mode"] == "acquire":
            hosts = acquisition_hosts(
                document["download_batch"], manifest.network_hosts
            )
            if tuple(hosts) != manifest.network_hosts:
                raise Rejected(
                    "Project acquisition must grant its exact requested hosts."
                )
            metadata["build_hosts"] = hosts
        return metadata

    def remaining(self, manifest):
        operations = 0
        transferred = 0
        deadline = datetime.fromisoformat(manifest.deadline)
        for path in self.worker.operations.iterdir():
            record = self.worker.record(path.name)
            previous = record.get("manifest", {})
            if (
                previous.get("run_id") != manifest.run_id
                or record.get("worker_boot") != self.worker.boot
                or not record.get("project_setup_started")
                or previous.get("operation_id") == manifest.operation_id
                or datetime.fromisoformat(previous["deadline"]) != deadline
            ):
                continue
            operations += 1
            transferred += record.get(
                "project_setup_transfer", record.get("project_setup_reserved", 0)
            )
        if operations >= MAX_PRIOR_RECEIPTS or transferred > MAX_DOWNLOAD_BYTES:
            raise BuildWaiting(
                "Project setup exhausted its cumulative operation or transfer allowance."
            )
        return MAX_DOWNLOAD_BYTES - transferred

    @staticmethod
    def writable(directory):
        directory.mkdir(mode=0o700)
        os.chown(directory, 1000, 1000)

    def stage_cached_inputs(self, batch, input_bytes, cancel):
        require_active(cancel)
        directory = self.directory / "cached"
        directory.mkdir(mode=0o711)
        directory.chmod(0o711)
        # Leave room for a complete incoming batch even when a candidate is stale.
        budget = min(
            input_bytes, shutil.disk_usage(directory).free - input_bytes - MAX_CONTEXT
        )
        wanted = {entry["url"] for entry in batch}
        candidates = {}
        with self.worker.lock:
            generations = sorted(
                self.cache.generations(),
                key=lambda path: path.stat().st_mtime_ns,
                reverse=True,
            )
        for generation in generations:
            require_active(cancel)
            if not wanted or budget <= 0:
                break
            for row in self.sealed_acquisition_inputs(generation.name):
                url = row["url"]
                if url not in wanted or row["size"] > budget:
                    continue
                name = str(len(candidates))
                package = SimpleNamespace(
                    sha256=sha256(row["sha256"]), size=row["size"]
                )
                try:
                    verified_copy(
                        generation / package.sha256,
                        directory / name,
                        package,
                        cancel,
                        cached=True,
                    )
                except (InvalidBlob, OSError):
                    continue
                wanted.remove(url)
                candidates[url] = name
                budget -= package.size
        return [candidates.get(entry["url"]) for entry in batch]

    def reserve(self, record, profile):
        manifest = Manifest.parse(record["manifest"], profile)
        remaining = self.remaining(manifest)
        if record["project_setup_mode"] == "acquire" and remaining <= 0:
            raise BuildWaiting(
                "Project acquisition exhausted its cumulative transfer allowance."
            )
        record["project_setup_started"] = True
        self.worker.save_preparation(record)
        return remaining

    def prepare(self, record, profile, environment, remaining):
        manifest = Manifest.parse(record["manifest"], profile)
        identity = self.worker.execution_identity()
        document = self.context(manifest, identity)
        available = self.require_inputs(manifest, document, identity)
        self.directory.mkdir(mode=0o711)
        self.directory.chmod(0o711)
        (self.worker.inputs / "context").chmod(0o400)
        if document["mode"] == "acquire":
            self.worker.work.chmod(0o700)
            (self.worker.inputs / "source.tar").chmod(0o400)
            self.writable(self.directory / "incoming")
            input_bytes = MAX_DOWNLOAD_BYTES - sum(
                row["size"] for _, row in available.values()
            )
            cancel = PreparationCancellation(
                self.worker.cancel,
                datetime.fromisoformat(manifest.deadline).timestamp(),
            )
            candidates = self.stage_cached_inputs(
                document["download_batch"], input_bytes, cancel
            )
            config = self.worker.inputs / "project-acquisition.json"
            durable(
                config,
                canonical(
                    {
                        "batch": document["download_batch"],
                        "hosts": record["build_hosts"],
                        "remaining": remaining,
                        "input_bytes": input_bytes,
                        "candidates": candidates,
                    }
                ),
                0o444,
            )
            environment.update(
                VIBERR_PROJECT_CONFIG=str(config),
                VIBERR_PROJECT_DIRECTORY=str(self.directory / "incoming"),
            )
            record["project_setup_reserved"] = remaining
            record["project_setup_cache_protected"] = sorted(
                {
                    f"{operation}/{row['sha256']}"
                    for operation, row in available.values()
                }
            )
        else:
            self.prepare_offline(manifest, available)
        return environment

    def prepare_offline(self, manifest, available):
        source, scratch, tools, inputs = (
            self.directory / name for name in ("source", "scratch", "tools", "inputs")
        )
        extract((self.worker.artifacts / manifest.source_digest).read_bytes(), source)
        for path in [source, *source.rglob("*")]:
            os.chown(path, 1000, 1000)
        for directory in (scratch, tools, scratch / "home", scratch / "tmp"):
            self.writable(directory)
        inputs.mkdir(mode=0o755)
        cancel = PreparationCancellation(
            self.worker.cancel, datetime.fromisoformat(manifest.deadline).timestamp()
        )
        try:
            for target, (operation, row) in available.items():
                path = inputs / target
                path.parent.mkdir(parents=True, exist_ok=True)
                blob = SimpleNamespace(sha256=row["sha256"], size=row["size"])
                verified_copy(
                    self.cache.directory / operation / blob.sha256,
                    path,
                    blob,
                    cancel,
                    cached=True,
                )
                path.chmod(0o555)
        except InvalidBlob:
            raise BuildWaiting(
                "A project input is missing or damaged in the verified cache."
            ) from None
        except OSError:
            raise BuildWaiting(
                "Verified project inputs did not fit in the offline workspace."
            ) from None
        for path in [inputs, *inputs.rglob("*")]:
            if path.is_dir():
                path.chmod(0o555)

    @staticmethod
    def read(path, limit):
        with read_package(path) as stream:
            content = stream.read(limit + 1)
        if len(content) > limit:
            raise Rejected("Project setup observation exceeds its byte limit.")
        return content

    def observe(self, record, result):
        path = self.worker.path(record["operation_id"])
        if record["project_setup_mode"] == "verify":
            return self.observe_verification(record, result, path)
        if record["project_setup_mode"] != "acquire":
            report = json.loads(self.read(path / SETUP_REPORT, MAX_CONTEXT))
            reason = report.pop("wait_reason")
            if reason:
                result["wait_reason"] = reason
            resource_limit = report.pop("resource_limit", None)
            if resource_limit is not None:
                if (
                    resource_limit not in SETUP_RESOURCE_LIMITS
                    or not reason
                    or result["exit_code"] in (None, 0)
                ):
                    raise Rejected(
                        "Project setup reported inconsistent resource evidence."
                    )
                result["project_setup_resource_limit"] = resource_limit
            if failure := report.pop("failure"):
                result["project_setup_failure"] = failure
            result["project_setup"] = report
            return
        incoming = self.directory / "incoming"
        report = json.loads(self.read(incoming / ACQUISITION_REPORT, MAX_CONTEXT))
        spent = report["transferred"]
        reserved = record["project_setup_reserved"]
        if type(spent) is not int or not 0 <= spent <= reserved:
            raise Rejected("Project acquisition reported inconsistent transfer use.")
        record["project_setup_transfer"] = spent
        rows, proofs = report["inputs"], report["proofs"]
        reused_inputs, reused_bytes = report["reused_inputs"], report["reused_bytes"]
        if (
            type(reused_inputs) is not int
            or not 0 <= reused_inputs <= len(rows)
            or type(reused_bytes) is not int
            or not reused_inputs <= reused_bytes <= sum(row["size"] for row in rows)
            or bool(reused_inputs) != bool(reused_bytes)
        ):
            raise Rejected("Project acquisition reported inconsistent reuse.")
        result["project_acquisition"] = {
            "transferred_bytes": spent,
            "reused_inputs": reused_inputs,
            "reused_bytes": reused_bytes,
        }
        result["project_setup"] = {
            "inputs": rows,
            "launches": [],
            "next_downloads": None,
            "handoff": [],
        }
        if report["wait_reason"]:
            result["wait_reason"] = report["wait_reason"]
        if result["exit_code"] != 0:
            return
        blobs = {}
        for row, proof in zip(rows, proofs, strict=True):
            checksum = sha256(row["sha256"])
            if digest(canonical(proof)) != row["provenance_digest"]:
                raise Rejected(
                    "Project acquisition lost its independent publisher evidence."
                )
            blobs[checksum] = SimpleNamespace(sha256=checksum, size=row["size"])
        deadline = datetime.fromisoformat(record["manifest"]["deadline"]).timestamp()
        cancel = PreparationCancellation(self.worker.cancel, deadline)
        protected = {
            self.cache.directory / path
            for path in record["project_setup_cache_protected"]
        }
        self.cache.stage(incoming, blobs, protected, cancel)
        durable(path / PROVENANCE, canonical(proofs))

    def observe_verification(self, record, result, path):
        from .build_outputs import BuildOutputError
        from .project_verification import OUTPUTS, REPORT

        document = self.worker.context(record)
        report = json.loads(self.read(path / REPORT, MAX_CONTEXT))
        proof = _verification_observation(
            report["proof"], document, clean_exit=result["exit_code"] == 0
        )
        if reason := report["wait_reason"]:
            result["wait_reason"] = reason
        if failure := report["failure"]:
            result["project_verification_failure"] = failure
        saved = []
        manifest = record["manifest"]
        deadline = datetime.fromisoformat(manifest["deadline"]).timestamp()
        cancel = PreparationCancellation(
            self.worker.cancel, min(deadline - 5, time.time() + 10)
        )

        def active():
            if cancel.is_set():
                raise BuildOutputError(
                    "Verified project package retention exceeded its deadline."
                )

        for output in proof["build_outputs"]:
            if output["path"] not in document["build_outputs"]:
                raise Rejected(
                    "Project verification selected an unauthorized build package."
                )
            try:
                self.worker.build_output_store.stage(
                    manifest["run_id"],
                    manifest["operation_id"],
                    self.directory / OUTPUTS,
                    output,
                    active,
                )
            except (OSError, Rejected, BuildOutputError):
                continue
            saved.append(output)
        result["project_verification"] = {**proof, "build_outputs": saved}

    def finalize(self, operation, record, result):
        path = self.worker.path(operation)
        deadline = datetime.fromisoformat(record["manifest"]["deadline"]).timestamp()
        result["timed_out"] = result["timed_out"] or result["ended_at"] > deadline
        if (
            result["timed_out"]
            or result["canceled"]
            or not result["terminated"]
            or result.get("export_error")
        ):
            result.pop("project_setup", None)
            result.pop("project_acquisition", None)
            result.pop("project_setup_failure", None)
            result.pop("project_setup_resource_limit", None)
            result.pop("project_verification", None)
            result.pop("project_verification_failure", None)
        if "project_setup" in result:
            result["project_setup_binding"] = record["project_setup_binding"]
        if record["project_setup_mode"] == "verify":
            proof = result.get("project_verification", {})
            accepted = proof.get("state") == "passed"
            if not accepted:
                self.worker.build_output_store.discard(
                    record["manifest"]["run_id"], operation
                )
            clean_operation_files(path, verification=bool(proof))
            return
        retained_provenance = False
        try:
            if (
                record["project_setup_mode"] == "acquire"
                and result.get("project_setup")
                and result["exit_code"] == 0
            ):
                self.cache.publish(operation)
                retained_provenance = True
        finally:
            try:
                self.cache.discard()
            finally:
                clean_operation_files(
                    path,
                    handoff=bool(result.get("project_setup", {}).get("handoff")),
                    provenance=retained_provenance,
                )

    def handoff(self, manifest, profile, attachment, *, install=False):
        if profile.profile_id != "automatic-build":
            raise Rejected(
                "Generated project handoff is available only to the registered builder."
            )
        if not isinstance(attachment, dict) or set(attachment) != {
            "operation_id",
            "receipt_digest",
            "files",
        }:
            raise Rejected("Supply the complete generated project handoff reference.")
        reference = {key: attachment[key] for key in ("operation_id", "receipt_digest")}
        prior, document, payload = self.observation(
            reference,
            manifest.run_id,
            manifest.source_digest,
            self.worker.execution_identity(),
        )
        if (
            document["mode"] != "setup"
            or payload["next_downloads"] is not None
            or not payload["handoff"]
            or attachment["files"] != payload["handoff"]
        ):
            raise Rejected(
                "The builder handoff differs from the observed offline setup files."
            )
        if not install:
            return
        source = self.worker.path(prior.operation_id) / HANDOFF
        files = unpack(self.read(source, 2 * MAX_PLAN_BYTES))
        if set(files) != {entry["path"] for entry in payload["handoff"]}:
            raise Rejected("The retained builder handoff inventory changed.")
        for entry in payload["handoff"]:
            verify_handoff(entry, files[entry["path"]][1])
        directory = self.worker.inputs / "project-setup"
        directory.mkdir(mode=0o700)
        for entry in payload["handoff"]:
            content = files[entry["path"]][1]
            target = directory / entry["path"].removeprefix("source/")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(content)
                os.fchmod(stream.fileno(), 0o444)
        for path in [directory, *directory.rglob("*")]:
            if path.is_dir():
                path.chmod(0o555)

    def purge(self, operation):
        clean_operation_files(self.worker.path(operation))
        generation = self.cache.directory / operation
        if generation.exists():
            shutil.rmtree(generation)

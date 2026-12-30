"""Durable jobs in a fixed Compose worker, without engine access."""

import fcntl
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import threading
import time
from datetime import datetime
from uuid import uuid4

from .artifacts import (
    extract,
    require_original_files,
    result_manifest,
    snapshot,
    unpack,
)
from .automatic_evidence import NATIVE_ARTIFACT
from .compact_profiles import PROJECT_ACQUIRE_ARGV, PROJECT_SETUP_ARGV
from .contracts import (
    MAX_ARCHIVE,
    MAX_CONTEXT,
    MAX_LOG,
    Conflict,
    Manifest,
    NotFound,
    PhaseEvidenceRejected,
    Rejected,
    canonical,
    digest,
    identifier,
    sha256,
)
from .dynamic_build import (
    BUILD_WAITING_EXPORT_ERROR,
    SETUP_ARGV,
    VALIDATION_ARGV,
    BuildWaiting,
)
from .tool_resolution import TOOL_RESOLUTION_ARGV
from .runtime import durable
from .secret_material import contains_secret, protection_material, redact
from .slot_ipc_cleanup import cleanup as cleanup_task_ipc
from .validation_profile import BUILD_ARGV, STDLIB_ARGV, uses_validation_copy
from .worker import JOB_UIDS, kill_task_group, terminate_children
from .worker_resources import BuildResourceSamples, MIB

PROTOCOL_VERSION = 2
RUNTIME = "compose-slot-v2"
MAX_ARTIFACT_STORAGE = 512 * 1024**2
ABANDONED_UPLOAD_MAX_AGE = 24 * 60 * 60
ABANDONED_UPLOAD_SWEEP_INTERVAL = 60 * 60
STORED_ARTIFACT_NAME = re.compile(r"[a-f0-9]{64}(?:\.pending)?")
BASELINE_REQUIREMENTS = Path("/opt/validation/project-requirements.txt")


class PreparationCancellation:
    def __init__(self, event, deadline):
        self.event, self.deadline = event, deadline

    def is_set(self):
        return self.event.is_set() or time.time() >= self.deadline


class SlotRuntime:
    def __init__(
        self,
        directory,
        profiles,
        *,
        work=Path("/workspace/source"),
        scratch=Path("/workspace/scratch"),
        home=Path("/home/task"),
        inputs=Path("/input"),
        secrets=Path("/secrets"),
        configure_network=None,
        database=None,
    ):
        self.directory = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        self.lockfile = (directory / "worker.lock").open("a")
        fcntl.flock(self.lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.lock = threading.RLock()
        self.launch_changed = threading.Condition(self.lock)
        self.admission_lock = threading.Lock()
        self.profiles = {value.profile_id: value for value in profiles}
        if not profiles or len(self.profiles) != len(profiles):
            raise Rejected("Register unique image-owned slot profiles.")
        self.operations = directory / "operations"
        self.artifacts = directory / "artifacts"
        self.next_upload_sweep = float("-inf")
        for path in (self.operations, self.artifacts):
            path.mkdir(mode=0o700, exist_ok=True)
        instance = directory / "instance"
        if not instance.exists():
            durable(instance, str(uuid4()).encode())
        self.instance = identifier(instance.read_text())
        self.boot = str(uuid4())
        self.work, self.home, self.inputs, self.secrets = work, home, inputs, secrets
        self.scratch = scratch
        self.configure_network = configure_network or (lambda profile: [])
        self.database = database
        self.thread = None
        self.cancel = threading.Event()
        self.process = None
        self.auxiliary_processes = []
        self._active = ""
        self._fenced = ""
        self.qualifying = False
        from .slot_artifacts import DependencyArtifacts

        self.dependency_artifacts = DependencyArtifacts(self)
        self.probe_operation = ""
        self.probe_profile = None
        self.qualification_lock = threading.Lock()
        terminate_children()
        self.reset()
        for path in self.operations.iterdir():
            record = self.record(path.name)
            if mode := record.get("project_setup_mode"):
                from .project_setup_task import clean_operation_files

                result = record.get("result", {})
                accepted = (
                    record.get("state") == "exited"
                    and record.get("descendants_terminated") is True
                    and result.get("exit_code") == 0
                    and "source" not in record.get("resources_removed", [])
                    and result.get("project_setup")
                    and not any(
                        result.get(key)
                        for key in (
                            "canceled",
                            "timed_out",
                            "export_error",
                            "wait_reason",
                        )
                    )
                )
                clean_operation_files(
                    path,
                    handoff=bool(accepted and result["project_setup"].get("handoff")),
                    provenance=bool(accepted and mode == "acquire"),
                )
            if record.get("state") in {"launching", "running", "stopping", "unknown"}:
                (path / "automatic-checks.json").unlink(missing_ok=True)
                (path / "automatic-checks.pending").unlink(missing_ok=True)
                (path / NATIVE_ARTIFACT).unlink(missing_ok=True)
                (path / NATIVE_ARTIFACT).with_suffix(".pending").unlink(missing_ok=True)
                record.update(
                    state="exited",
                    descendants_terminated=True,
                    paused=False,
                    result={
                        "schema_version": 1,
                        "run_id": record["manifest"]["run_id"],
                        "operation_id": record["operation_id"],
                        "exit_code": None,
                        "terminated": True,
                        "timed_out": False,
                        "worker_restart": True,
                        "reconciled_boot": self.boot,
                        "started_at": None,
                        "ended_at": time.time(),
                        "export_error": "Worker restarted; no verified candidate export survived.",
                    },
                )
                if "execution_identity" in record:
                    record["result"]["execution_identity"] = record[
                        "execution_identity"
                    ]
                (path / "backend-secret").unlink(missing_ok=True)
                self.seal(record)
            elif record.get("state") == "prepared":
                # The old boot's prepared operation can never launch on this boot.
                SlotRuntime.stop(self, record["operation_id"])
        self.sweep_abandoned_uploads()

    @property
    def active(self):
        return self._active

    @active.setter
    def active(self, operation_id):
        with self.admission_lock:
            self._active = operation_id

    @property
    def fenced(self):
        return self._fenced

    @fenced.setter
    def fenced(self, reason):
        with self.admission_lock:
            self._fenced = reason

    def reset(self):
        terminate_children()
        self.work.mkdir(mode=0o700, exist_ok=True)
        self.scratch.mkdir(mode=0o711, exist_ok=True)
        self.scratch.chmod(0o711)
        for path in (
            self.work,
            self.scratch,
            self.home,
            self.inputs,
            self.secrets,
            Path("/tmp"),
            Path("/dev/shm"),
            Path("/dev/mqueue"),
            Path("/opt/candidate"),
        ):
            for child in path.iterdir():
                if child.is_symlink() or not child.is_dir():
                    child.unlink()
                else:
                    shutil.rmtree(child)
        for uid in JOB_UIDS:
            cleanup_task_ipc(uid)
        for path in (self.work, self.home):
            path.chmod(0o700)
            os.chown(path, 1000, 1000)
        for name in ("dependencies", "build", "validation"):
            path = self.scratch / name
            path.mkdir(mode=0o700)
            os.chown(path, 1000, 1000)
        self.inputs.chmod(0o711)
        self.secrets.chmod(0o711)

    def path(self, operation_id):
        return self.operations / identifier(operation_id)

    def record(self, operation_id):
        path = self.path(operation_id) / "record.json"
        if not path.exists():
            return {"operation_id": operation_id, "state": "not-started"}
        return json.loads(path.read_bytes())

    def save(self, record):
        durable(self.path(record["operation_id"]) / "record.json", canonical(record))

    def execution_identity(self):
        from .slot_safety import binding

        return {
            "runtime": "compose-slot-v2",
            "protocol_version": 2,
            "instance_id": self.instance,
            "worker_boot": self.boot,
            "binding_digest": digest(canonical(binding(self))),
        }

    @staticmethod
    def receipt_digest(record):
        return digest(
            canonical(
                {
                    "manifest": record["manifest"],
                    "result": record["result"],
                    "boot": record["worker_boot"],
                }
            )
        )

    def seal(self, record):
        record["receipt_digest"] = self.receipt_digest(record)
        self.save(record)

    @staticmethod
    def public(record):
        fields = {
            "operation_id",
            "state",
            "descendants_terminated",
            "result",
            "paused",
            "receipt_digest",
            "wait_reason",
            "worker_boot",
            "execution_identity",
            "resources_removed",
            "tombstone",
        }
        result = {key: value for key, value in record.items() if key in fields}
        result["state"] = {"prepared": "not-started", "launching": "running"}.get(
            record["state"], record["state"]
        )
        return result

    def upload(self, kind, content, expected_digest):
        sha256(expected_digest)
        maximum = {"source": MAX_ARCHIVE, "context": MAX_CONTEXT}.get(kind, 0)
        if not maximum or len(content) > maximum or digest(content) != expected_digest:
            raise Rejected("Artifact kind, size or digest differs.")
        if kind == "source":
            unpack(content)
        with self.lock:
            path = self.artifacts / expected_digest
            if path.exists():
                os.utime(path, None, follow_symlinks=False)
            else:
                used = sum(path.stat().st_size for path in self.artifacts.iterdir())
                if used + len(content) > MAX_ARTIFACT_STORAGE:
                    raise Rejected("Worker artifact capacity is exhausted.")
                durable(path, content)
        return {
            "handle": expected_digest,
            "sha256": expected_digest,
            "bytes": len(content),
        }

    def sweep_abandoned_uploads(self):
        # Let existing health polls retry if a write already owns the slot lock.
        if time.monotonic() < self.next_upload_sweep or not self.lock.acquire(
            blocking=False
        ):
            return
        try:
            now = time.monotonic()
            if now < self.next_upload_sweep:
                return
            self.next_upload_sweep = now + ABANDONED_UPLOAD_SWEEP_INTERVAL
            cutoff = time.time() - ABANDONED_UPLOAD_MAX_AGE
            expired = set()
            for path in self.artifacts.iterdir():
                if STORED_ARTIFACT_NAME.fullmatch(path.name):
                    metadata = path.stat(follow_symlinks=False)
                    if stat.S_ISREG(metadata.st_mode) and metadata.st_mtime <= cutoff:
                        expired.add(path.name)
            if not expired:
                return
            for path in self.operations.iterdir():
                record = self.record(path.name)
                manifest = record.get("manifest")
                if manifest and "source" not in record.get("resources_removed", []):
                    expired.discard(manifest["source_digest"])
                    expired.discard(manifest["context_digest"])
                    if not expired:
                        return
            for name in expired:
                (self.artifacts / name).unlink(missing_ok=True)
        finally:
            self.lock.release()

    def prepare(self, data):
        operation_id = identifier(data.get("operation_id"))
        with self.lock:
            record = self.record(operation_id)
            if "manifest" in record:
                if canonical(record["manifest"]) != canonical(data):
                    raise Conflict("Operation already binds a different manifest.")
                return self.public(record)
            profile = self.profile_for(data)
            if profile is None:
                raise Rejected("Profile is not registered on this worker.")
            manifest = Manifest.parse(data, profile)
            if manifest.limits != profile.limits or (
                profile.argv != PROJECT_ACQUIRE_ARGV
                and manifest.network_hosts != profile.network_hosts
            ):
                raise Rejected(
                    "Requested limits and egress must match this fixed slot exactly."
                )
            for key in ("source_digest", "context_digest"):
                path = self.artifacts / data[key]
                if not path.is_file() or digest(path.read_bytes()) != data[key]:
                    raise Rejected("Upload the bound artifacts before preparing a job.")
            metadata = self.operation_metadata(manifest, profile)
            retained = sum(
                not self.record(path.name).get("tombstone")
                for path in self.operations.iterdir()
            )
            if retained >= 1000:
                raise Rejected("Worker journal capacity is exhausted.")
            self.path(operation_id).mkdir(mode=0o700)
            record = {
                "operation_id": operation_id,
                "manifest": data,
                "state": "prepared",
                "worker_boot": self.boot,
                "execution_identity": self.execution_identity(),
                "task_launch_intent": False,
                **metadata,
            }
            self.save(record)
            return self.public(record)

    def operation_metadata(self, manifest, profile):
        return {}

    def supply_secret(self, operation_id, secret):
        with self.lock:
            record = self.record(operation_id)
            profile = self.profile_for(record.get("manifest", {}))
            if (
                profile is None
                or profile.phase != "agent"
                or not profile.backend_secret_env
            ):
                raise Rejected(
                    "Only an agent operation may receive a model credential."
                )
            if (
                record["state"] != "prepared"
                or not isinstance(secret, str)
                or not 1 <= len(secret.encode()) <= 16384
            ):
                raise Conflict("Credential requires a prepared agent operation.")
            path = self.path(operation_id) / "backend-secret"
            if path.exists() and path.read_text() != secret:
                raise Conflict("Operation already binds a different credential.")
            durable(path, secret.encode())
            return self.public(record)

    def start(self, operation_id):
        with self.lock:
            record = self.record(operation_id)
            if record["state"] != "prepared":
                if record["state"] == "not-started":
                    raise NotFound("Operation was never prepared.")
                return self.public(record)
            if self.active or self.fenced:
                raise Conflict("Worker slot is busy or fenced for reconciliation.")
            if record["worker_boot"] != self.boot:
                raise Conflict(
                    "Prepared operation belongs to an earlier worker boot; reconcile it before new work."
                )
            if (
                self.qualifying
                and self.probe_operation
                and operation_id != self.probe_operation
            ):
                raise Conflict("Boundary qualification owns the slot.")
            if not self.qualifying and not self.capabilities()["qualified"]:
                raise Rejected("Qualify this Docker worker boot before task execution.")
            profile = self.profile_for(record["manifest"])
            if profile is None:
                raise Rejected("The prepared recipe is no longer installed.")
            Manifest.parse(record["manifest"], profile)
            secret_path = self.path(operation_id) / "backend-secret"
            if profile.backend_secret_env and not secret_path.exists():
                raise Conflict("Supply the selected model credential before start.")
            if record["execution_identity"] != self.execution_identity():
                raise Conflict("Prepared execution boundary changed before launch.")
            record.update(
                state="launching",
                task_launch_intent=False,
                paused=False,
            )
            self.save(record)
            self.active = operation_id
            self.cancel.clear()
            self.thread = threading.Thread(
                target=self.run,
                args=(operation_id, profile),
                daemon=True,
            )
            try:
                self.thread.start()
            except Exception:
                self.fenced = "Preparation thread did not start; reconcile the worker before reuse."
                record.update(
                    state="unknown",
                    descendants_terminated=False,
                    wait_reason=self.fenced,
                )
                self.save(record)
                self.active, self.thread = "", None
                raise Conflict(self.fenced) from None
            return self.public(record)

    def check_preparation(self, record):
        deadline = datetime.fromisoformat(record["manifest"]["deadline"]).timestamp()
        if self.cancel.is_set() or time.time() >= deadline:
            raise Rejected("Operation stopped or expired before task launch.")

    def wait_for_launch(self, record, deadline):
        while True:
            remaining = deadline - time.time()
            if self.cancel.is_set() or remaining <= 0:
                raise Rejected("Operation stopped or expired before task launch.")
            if self.fenced:
                raise Conflict("Worker remains fenced before task launch.")
            if not self.record(record["operation_id"]).get("paused"):
                return
            self.launch_changed.wait(timeout=remaining)

    def save_preparation(self, record):
        with self.lock:
            record["paused"] = self.record(record["operation_id"]).get("paused", False)
            self.save(record)

    def prepare_database(self, operation_id, deadline):
        return self.database.prepare(operation_id)

    def prepare_phase(self, operation_id, profile, record):
        self.check_preparation(record)
        self.reset()
        self.check_preparation(record)
        destinations = self.configure_network(profile)
        self.check_preparation(record)
        deadline = datetime.fromisoformat(record["manifest"]["deadline"]).timestamp()
        database_url = (
            self.prepare_database(operation_id, deadline)
            if profile.database_image and self.database
            else ""
        )
        record["database_url"] = database_url
        self.save_preparation(record)
        if profile.database_image and not database_url:
            raise Rejected("This profile requires an isolated test database slot.")
        self.check_preparation(record)
        data = record["manifest"]
        source = (self.artifacts / data["source_digest"]).read_bytes()
        extract(source, self.work)
        dependency = None
        if profile.phase == "validation" and profile.argv not in {
            STDLIB_ARGV,
            VALIDATION_ARGV,
        }:
            requirements = self.work / "requirements.txt"
            if (
                requirements.exists()
                and BASELINE_REQUIREMENTS.exists()
                and digest(requirements.read_bytes())
                != digest(BASELINE_REQUIREMENTS.read_bytes())
            ):
                dependency = self.dependency_artifacts.install(
                    data["run_id"], digest(requirements.read_bytes())
                )
        trees = [self.work]
        if uses_validation_copy(profile.argv):
            disposable = self.scratch / "validation" / "source"
            extract(source, disposable)
            os.chown(disposable, 1000, 1000)
            trees.append(disposable)
        for tree in trees:
            for parent, directories, names in os.walk(tree):
                for name in directories + names:
                    os.chown(Path(parent) / name, 1000, 1000)
        context = self.inputs / "context"
        durable(self.inputs / "source.tar", source, 0o444)
        context.write_bytes((self.artifacts / data["context_digest"]).read_bytes())
        context.chmod(0o444)
        self.prepare_source(profile, record)
        self.check_preparation(record)
        secret_path = self.path(operation_id) / "backend-secret"
        secret = secret_path.read_bytes() if secret_path.exists() else b""
        environment = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "VIBERR_CONTEXT": str(context),
            "VIBERR_PHASE": profile.phase,
            "VIBERR_DEPENDENCY_DIR": str(self.scratch / "dependencies"),
            "VIBERR_BUILD_DIR": str(self.scratch / "build"),
            "VIBERR_VALIDATION_DIR": str(self.scratch / "validation"),
            "TMPDIR": "/tmp",
        }
        if profile.phase == "setup":
            environment["TMPDIR"] = environment["VIBERR_BUILD_DIR"]
        elif profile.phase == "validation":
            environment["TMPDIR"] = environment["VIBERR_VALIDATION_DIR"]
        if destinations:
            proxy = f"http://{destinations[0][0]}:{destinations[0][1]}"
            environment.update(
                HTTP_PROXY=proxy, HTTPS_PROXY=proxy, http_proxy=proxy, https_proxy=proxy
            )
        if database_url:
            environment.update(
                DATABASE_URL=database_url, VIBERR_DISPOSABLE_DATABASE_URL=database_url
            )
        if secret:
            target = self.secrets / "backend"
            target.write_bytes(secret)
            target.chmod(0o400)
            os.chown(target, 1000, 1000)
            environment["VIBERR_BACKEND_SECRET_FILE"] = str(target)
        environment = self.task_environment(operation_id, profile, environment)
        self.check_preparation(record)
        record["dependency_artifact"] = dependency
        self.save_preparation(record)
        return environment, secret

    def protected_material(self, secret, record):
        return protection_material(secret, record.get("database_url", ""))

    def prepare_source(self, profile, record):
        pass

    def finish_source(self, profile, record):
        pass

    def task_environment(self, operation_id, profile, environment):
        return environment

    def end_phase(self, operation_id):
        pass

    def complete_phase(self, operation_id, profile, record, result):
        pass

    def observe_phase(self, operation_id, profile, record, result):
        pass

    def finalize_phase(self, operation_id, record, result):
        pass

    def run(self, operation_id, profile, environment=None, secret=b""):
        record = self.record(operation_id)
        protected = protection_material(secret, record.get("database_url", ""))
        logs = bytearray()
        result = {
            "schema_version": 1,
            "run_id": record["manifest"]["run_id"],
            "operation_id": operation_id,
            "execution_identity": record["execution_identity"],
            "exit_code": None,
            "terminated": False,
            "timed_out": False,
            "canceled": False,
            "log_truncated": False,
            "started_at": time.time(),
        }
        deadline = float("inf")
        automatic = (
            profile.argv == VALIDATION_ARGV and record.get("build_plan_version") == 2
        )
        project_setup = profile.argv == PROJECT_SETUP_ARGV
        supervised = automatic or project_setup
        samples = (
            BuildResourceSamples(self.scratch)
            if profile.argv
            in {
                SETUP_ARGV,
                VALIDATION_ARGV,
                TOOL_RESOLUTION_ARGV,
                PROJECT_ACQUIRE_ARGV,
                PROJECT_SETUP_ARGV,
            }
            else None
        )
        try:
            deadline = datetime.fromisoformat(
                record["manifest"]["deadline"]
            ).timestamp()
            if environment is None:
                environment, secret = self.prepare_phase(operation_id, profile, record)
            if samples is not None:
                samples.observe()
            protected = self.protected_material(secret, record)
            from .compact_profiles import source_access

            file_limit = MAX_ARCHIVE
            editable_agent = (
                profile.phase == "agent"
                and source_access(profile.profile_id) == "read_write"
            )
            if (
                editable_agent
                or profile.phase == "setup"
                or profile.argv in {STDLIB_ARGV, VALIDATION_ARGV}
            ):
                file_limit = profile.limits.workspace_mb * MIB
            validation_copy = uses_validation_copy(profile.argv)
            directory = (
                self.scratch / "validation" / "source" if validation_copy else self.work
            )
            if profile.argv == PROJECT_ACQUIRE_ARGV:
                directory = Path("/opt/executor")
            command = [
                "/usr/local/bin/python",
                "-I",
                "-m",
                "viberr_executor.slot_child",
                str(file_limit),
                str(directory),
                *profile.argv,
            ]
            if automatic:
                from .automatic_task import AUTOMATIC_ARGV

                command = [
                    *AUTOMATIC_ARGV,
                    str(file_limit),
                    str(self.path(operation_id) / "automatic-checks.json"),
                    record["manifest"]["source_digest"],
                    record["build_plan_digest"],
                ]
            elif project_setup:
                from .project_setup_task import SETUP_REPORT

                command = [
                    *PROJECT_SETUP_ARGV,
                    str(self.path(operation_id) / SETUP_REPORT),
                    str(self.scratch / "project-setup"),
                    str(self.inputs / "context"),
                    str(file_limit),
                ]
            with self.lock:
                self.wait_for_launch(record, deadline)
                record["paused"] = False
                record["task_launch_intent"] = True
                self.save(record)
                self.process = subprocess.Popen(
                    command,
                    cwd="/opt/executor",
                    env=environment,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                record["state"] = "running"
                self.save(record)
            assert self.process.stdout is not None
            while True:
                if samples is not None:
                    samples.observe()
                if self.cancel.is_set() or time.time() >= deadline:
                    result["timed_out"] = time.time() >= deadline
                    if supervised:
                        kill_task_group(self.process.pid)
                    else:
                        self.process.kill()
                    result["exit_code"] = self.process.wait(timeout=10)
                    terminate_children()
                ready, _, _ = select.select([self.process.stdout], [], [], 0.1)
                if ready:
                    content = os.read(self.process.stdout.fileno(), 65536)
                    logs.extend(content)
                    protected = self.protected_material(secret, record)
                    if len(logs) > MAX_LOG:
                        raise Rejected("Task output exceeds the bounded log limit.")
                    durable(
                        self.path(operation_id) / "logs.bin",
                        redact(bytes(logs), protected, incomplete=True),
                    )
                    if not content and self.process.poll() is not None:
                        break
                if self.process.poll() is not None:
                    terminate_children()
            result["exit_code"] = self.process.wait(timeout=10)
            terminate_children()
            result["terminated"] = True
            if record.get("dependency_artifact"):
                result["dependency_artifact"] = record["dependency_artifact"]
            if not self.cancel.is_set() and not result["timed_out"]:
                protected = self.protected_material(secret, record)
                self.observe_phase(operation_id, profile, record, result)
                self.finish_source(profile, record)
                source = snapshot(self.work, exclude_git=False)
                if contains_secret(source, protected):
                    raise Rejected(
                        "Candidate export contains selected credential material."
                    )
                original = (
                    self.artifacts / record["manifest"]["source_digest"]
                ).read_bytes()
                dependency_build = (
                    profile.phase == "setup" and profile.argv == BUILD_ARGV
                )
                if (
                    profile.phase == "validation"
                    or dependency_build
                    or profile.argv
                    in {
                        SETUP_ARGV,
                        TOOL_RESOLUTION_ARGV,
                        PROJECT_ACQUIRE_ARGV,
                        PROJECT_SETUP_ARGV,
                    }
                ) and source != original:
                    raise Rejected(
                        "Setup or validation modified its exact source input."
                    )
                if validation_copy:
                    require_original_files(directory, original)
                if dependency_build and result["exit_code"] == 0:
                    from .dependency_artifacts import capture, manifest

                    requirements = unpack(original)["requirements.txt"][1]
                    content = capture(self.scratch / "dependencies", requirements)
                    durable(self.path(operation_id) / "dependencies.tar", content)
                    result["dependency_artifact"] = manifest(content)
                result["artifact"] = result_manifest(original, source)
                durable(self.path(operation_id) / "source.tar", source)
                self.complete_phase(operation_id, profile, record, result)
        except BuildWaiting as error:
            result["timed_out"] = time.time() >= deadline
            result["wait_reason"] = str(error)
            result["export_error"] = BUILD_WAITING_EXPORT_ERROR
            result.pop("artifact", None)
            (self.path(operation_id) / "source.tar").unlink(missing_ok=True)
        except Exception:
            if record.get("task_launch_intent") is not True:
                result["timed_out"] = time.time() >= deadline
            result["export_error"] = (
                "Worker task failed; inspect bounded redacted diagnostics."
            )
        finally:
            if samples is not None:
                samples.observe(force=True)
                result["build_resources"] = samples.data()
            try:
                try:
                    if self.process is not None:
                        running = self.process.poll() is None
                        exit_code = result["exit_code"]
                        if supervised and (
                            running
                            or self.cancel.is_set()
                            or exit_code is None
                            or exit_code < 0
                        ):
                            kill_task_group(self.process.pid)
                        elif running:
                            self.process.kill()
                        if running:
                            result["exit_code"] = self.process.wait(timeout=10)
                    terminate_children()
                    try:
                        self.end_phase(operation_id)
                    except PhaseEvidenceRejected:
                        result["export_error"] = (
                            "Phase evidence was rejected after confirmed process cleanup."
                        )
                        result.pop("artifact", None)
                        (self.path(operation_id) / "source.tar").unlink(missing_ok=True)
                finally:
                    try:
                        if self.database and profile.database_image:
                            self.database.reset(operation_id)
                    finally:
                        self.reset()
                result["terminated"] = True
            except Exception:
                self.fenced = "Termination or reset is unknown; worker remains fenced."
                result["terminated"] = False
            content = redact(bytes(logs[:MAX_LOG]), protected, incomplete=True)
            durable(self.path(operation_id) / "logs.bin", content)
            result.update(
                ended_at=time.time(),
                canceled=self.cancel.is_set(),
                log_digest=digest(content),
                log_bytes=len(content),
                log_truncated=len(logs) > MAX_LOG,
            )
            (self.path(operation_id) / "backend-secret").unlink(missing_ok=True)
            with self.lock:
                result["canceled"] = self.cancel.is_set()
                try:
                    self.finalize_phase(operation_id, record, result)
                except OSError:
                    self.fenced = (
                        "Phase storage cleanup is unknown; worker remains fenced."
                    )
                    result["terminated"] = False
                record.pop("database_url", None)
                record.update(
                    state="exited" if result["terminated"] else "unknown",
                    result=result,
                    descendants_terminated=result["terminated"],
                    paused=False,
                )
                try:
                    self.seal(record)
                except Exception:
                    self.fenced = "Terminal operation receipt could not be sealed; worker remains fenced."
                    raise
                self.process = None
                self.active = ""

    def status(self, operation_id):
        with self.lock:
            return self.public(self.record(operation_id))

    def stop(self, operation_id):
        thread = None
        with self.lock:
            record = self.record(operation_id)
            if record["state"] == "prepared":
                result = {
                    "schema_version": 1,
                    "run_id": record["manifest"]["run_id"],
                    "operation_id": operation_id,
                    "exit_code": None,
                    "terminated": True,
                    "timed_out": False,
                    "canceled": True,
                    "started_at": None,
                    "ended_at": time.time(),
                    "log_digest": digest(b""),
                    "log_bytes": 0,
                    "log_truncated": False,
                }
                if "execution_identity" in record:
                    result["execution_identity"] = record["execution_identity"]
                record.update(
                    state="exited",
                    descendants_terminated=True,
                    result=result,
                    paused=False,
                )
                (self.path(operation_id) / "backend-secret").unlink(missing_ok=True)
                self.seal(record)
            elif operation_id == self.active:
                self.cancel.set()
                self.launch_changed.notify_all()
                thread = self.thread
        if thread is not None:
            thread.join(timeout=20)
            if thread.is_alive():
                self.fenced = (
                    "Phase cancellation did not finish; worker remains fenced."
                )
        return self.status(operation_id)

    def pause(self, operation_id):
        return self.set_pause(operation_id, paused=True)

    def resume(self, operation_id):
        return self.set_pause(operation_id, paused=False)

    @staticmethod
    def controls_complete(record):
        return (
            record["state"] == "exited" and record.get("descendants_terminated") is True
        )

    def signal_auxiliary_processes(self, signum):
        processes = [
            process for process in self.auxiliary_processes if process.poll() is None
        ]
        for process in processes:
            try:
                os.killpg(process.pid, signum)
            except ProcessLookupError:
                pass
        if signum != signal.SIGSTOP:
            return
        # A trusted launcher can still be root when the task UID sweep runs.
        deadline = time.monotonic() + 5
        flags = os.WSTOPPED | os.WEXITED | os.WNOWAIT | os.WNOHANG
        for process in processes:
            while True:
                try:
                    if os.waitid(os.P_PID, process.pid, flags) is not None:
                        break
                except ChildProcessError:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Candidate service launcher could not be paused."
                    )
                time.sleep(0.01)

    def set_pause(self, operation_id, *, paused):
        from .slot_processes import signal_tasks

        with self.lock:
            record = self.record(operation_id)
            if self.controls_complete(record):
                return self.public(record)
            if (
                operation_id != self.active
                or record.get("worker_boot") != self.boot
                or record["state"] not in {"launching", "running"}
                or (not paused and (self.fenced or self.cancel.is_set()))
            ):
                raise Conflict(
                    "Operation cannot change pause state in this worker boot."
                )
            if record.get("paused", False) is paused:
                return self.public(record)
            signum = signal.SIGSTOP if paused else signal.SIGCONT
            if record["state"] == "running":
                if self.process is None:
                    raise Conflict("Running operation has no owned process.")
                try:
                    os.killpg(self.process.pid, signum)
                except ProcessLookupError:
                    if self.process.poll() is None:
                        raise
            if self.auxiliary_processes:
                self.signal_auxiliary_processes(signum)
            if record["state"] == "running" or self.auxiliary_processes:
                signal_tasks(signum, getattr(self, "task_uids", (1000,)))
            record["paused"] = paused
            self.save(record)
            if not paused:
                self.launch_changed.notify_all()
            return self.public(record)

    def logs(self, operation_id, offset, limit):
        from .retention import require_available

        require_available(self.record(operation_id), "logs")
        if (
            type(offset) is not int
            or type(limit) is not int
            or offset < 0
            or not 1 <= limit <= 65536
        ):
            raise Rejected("Invalid bounded log range.")
        path = self.path(operation_id) / "logs.bin"
        if not path.exists():
            return b""
        with path.open("rb") as stream:
            stream.seek(offset)
            return stream.read(limit)

    def export(self, operation_id):
        from .retention import require_available

        record = self.record(operation_id)
        require_available(record, "source")
        if (
            record["state"] != "exited"
            or not record.get("descendants_terminated")
            or not record.get("result", {}).get("artifact")
        ):
            raise Conflict("No terminated verified source export is available.")
        return (
            record["result"]["artifact"],
            (self.path(operation_id) / "source.tar").read_bytes(),
        )

    def termination_receipt(self, operation_id):
        record = self.record(operation_id)
        if "manifest" not in record:
            raise NotFound("Operation was never prepared.")
        result = {
            "schema_version": 1,
            "instance_id": self.instance,
            "operation_id": operation_id,
            "run_id": record["manifest"]["run_id"],
            "manifest_digest": digest(canonical(record["manifest"])),
            "state": record["state"],
            "resources_terminated": record.get("descendants_terminated") is True,
        }
        if result["resources_terminated"]:
            result["receipt_digest"] = record["receipt_digest"]
        return result

    def close(self):
        if self.active:
            self.stop(self.active)
        self.lockfile.close()

    def purge(self, operation_id, run_id, resources):
        from .retention import compact_result, resources as selected_resources

        selected = selected_resources(resources)
        identifier(run_id)
        with self.lock:
            record = self.record(operation_id)
            if record.get("manifest", {}).get("run_id") != run_id:
                raise Conflict("Retention run does not own this operation.")
            if record["state"] != "exited" or not record.get("descendants_terminated"):
                raise Conflict("Only terminated operations may be purged.")
            done = set(record.get("resources_removed", [])) | selected
            if (
                "source" in selected
                and "source" not in record.get("resources_removed", [])
                and record["receipt_digest"] == self.receipt_digest(record)
            ):
                record["verified_termination_digest"] = record["receipt_digest"]
            record["resources_removed"] = sorted(done)
            self.save(record)
            if "source" in selected:
                (self.path(operation_id) / "source.tar").unlink(missing_ok=True)
                (self.path(operation_id) / "dependencies.tar").unlink(missing_ok=True)
                (self.path(operation_id) / NATIVE_ARTIFACT).unlink(missing_ok=True)
                compact_result(record)
            if "logs" in selected:
                (self.path(operation_id) / "logs.bin").unlink(missing_ok=True)
            if "source" in selected:
                for key in ("source_digest", "context_digest"):
                    value = record["manifest"][key]
                    referenced = any(
                        value
                        in (
                            other.get("manifest", {}).get("source_digest"),
                            other.get("manifest", {}).get("context_digest"),
                        )
                        and "source" not in other.get("resources_removed", [])
                        for other in (
                            self.record(path.name) for path in self.operations.iterdir()
                        )
                    )
                    if not referenced:
                        (self.artifacts / value).unlink(missing_ok=True)
            record["tombstone"] = done == {"source", "logs"}
            self.save(record)
            return self.public(record)

    def capabilities(self):
        raise Rejected("Use the dedicated worker's boot-bound capabilities.")

    def profile_for(self, data):
        if (
            self.qualifying
            and self.probe_profile
            and data.get("operation_id") == self.probe_operation
        ):
            if data.get("profile_id") == self.probe_profile.profile_id:
                return self.probe_profile
        return self.profiles.get(data.get("profile_id"))

    def dependency_chunk(self, operation_id, offset, limit):
        from .retention import require_available

        require_available(self.record(operation_id), "source")
        if (
            type(offset) is not int
            or type(limit) is not int
            or offset < 0
            or not 1 <= limit <= 65536
        ):
            raise Rejected("Invalid dependency artifact byte range.")
        record = self.record(operation_id)
        if (
            record["state"] != "exited"
            or not record.get("descendants_terminated")
            or record.get("result", {}).get("exit_code") != 0
            or not record.get("result", {}).get("dependency_artifact")
        ):
            raise Conflict("No terminated dependency artifact is available.")
        with (self.path(operation_id) / "dependencies.tar").open("rb") as stream:
            stream.seek(offset)
            return stream.read(limit)

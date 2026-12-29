"""Current worker restart witnesses and fixed qualification operations."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import time
from uuid import uuid4

from .artifacts import pack
from .contracts import Conflict, Manifest, Rejected, canonical, digest
from .runtime import durable

ARGV = ("/usr/local/bin/python", "-I", "-m", "viberr_executor.slot_probe")
BUILD_SCRIPT = b"""#!/usr/local/bin/python3.12
from pathlib import Path
from zipfile import ZipFile

assert Path.cwd() != Path('/work').resolve()
assert Path('package.lock').read_text() == 'locked\\n'
assert Path('check.sh').stat().st_mode & 0o100
command = Path('node_modules/.bin/build')
command.parent.mkdir(parents=True)
command.symlink_to('../../build-fixture')
apk = Path('build/outputs/apk/debug/fixture-debug.apk')
apk.parent.mkdir(parents=True)
with ZipFile(apk, 'w') as archive:
    archive.writestr('AndroidManifest.xml', '<manifest package="org.viberr.fixture"/>')
    with archive.open('assets/content.bin', 'w') as output:
        block = bytes(1024 * 1024)
        for _ in range(34):
            output.write(block)
"""
BUILD_TEST = b"""import subprocess
import unittest
from pathlib import Path
from zipfile import ZipFile


class TestBuild(unittest.TestCase):
    def test_relative_outputs(self):
        subprocess.run(['./check.sh'], check=True)
        self.assertTrue(Path('node_modules/.bin/build').is_symlink())
        apk = Path('build/outputs/apk/debug/fixture-debug.apk')
        self.assertGreater(apk.stat().st_size, 32 * 1024 * 1024)
        with ZipFile(apk) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn('AndroidManifest.xml', archive.namelist())
        print('Disposable build produced package links and a >32 MiB APK fixture.', flush=True)
"""


def wait(runtime, operation, *, terminal=True, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = runtime.status(operation)
        if terminal and value["state"] in {"exited", "unknown"}:
            return value
        if not terminal and runtime.logs(operation, 0, 65536):
            return value
        time.sleep(0.05)
    raise Rejected("Qualification operation did not reach its bounded checkpoint.")


def prepare(runtime, case, *, seconds=30):
    base = next(iter(runtime.profiles.values()))
    profile = replace(
        base,
        profile_id="worker-qualification",
        argv=ARGV,
        backend_secret_env="",
    )
    if case == "validation-change":
        profile = replace(
            profile, phase="validation", network_hosts=(), database_image=""
        )
    operation = str(uuid4())
    runtime.probe_operation, runtime.probe_profile = operation, profile
    runtime.qualifying = True
    files = {"payload.txt": (0o644, b"fresh candidate\n")}
    if case == "source-build":
        files.update(
            {
                ".gitignore": (0o644, b"build/\nnode_modules/\n"),
                "build-fixture": (0o755, BUILD_SCRIPT),
                "obsolete.txt": (0o644, b"removed by fixture\n"),
                "tests/test_build.py": (0o644, BUILD_TEST),
            }
        )
    source = pack(files)
    context = canonical({"case": case})
    for kind, content in (("source", source), ("context", context)):
        runtime.upload(kind, content, digest(content))
    manifest = Manifest(
        1,
        str(uuid4()),
        operation,
        profile.profile_id,
        profile.digest,
        digest(source),
        digest(context),
        profile.phase,
        profile.limits,
        (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(),
        profile.network_hosts,
    )
    first = runtime.prepare(manifest.data())
    if first != runtime.prepare(manifest.data()):
        raise Rejected("Repeated prepare changed the qualification operation.")
    return operation


def restart_witness(runtime):
    path = runtime.directory / "restart-witness.json"
    if not path.exists():
        raise Conflict("Active work is not the qualification restart witness.")
    value = json.loads(path.read_bytes())
    if value["operation_id"] != runtime.active or value["worker_boot"] != runtime.boot:
        raise Conflict("Active work is not the current restart witness.")
    return value


def prepare_restart(runtime):
    identity = prepare(runtime, "wait", seconds=180)
    value = {
        "operation_id": identity,
        "worker_boot": runtime.boot,
        "instance_id": runtime.instance,
    }
    durable(runtime.directory / "restart-witness.json", canonical(value))
    runtime.start(identity)
    wait(runtime, identity, terminal=False)
    return value


def check_restart(runtime):
    path = runtime.directory / "restart-witness.json"
    if not path.exists():
        raise Rejected(
            "Prepare a witness and restart this Docker worker before qualification."
        )
    value = json.loads(path.read_bytes())
    record = runtime.record(value["operation_id"])
    if value["instance_id"] != runtime.instance or value["worker_boot"] == runtime.boot:
        raise Rejected(
            "Qualification requires the same worker volume and a new worker boot."
        )
    limits = next(iter(runtime.profiles.values())).limits
    if record.get("manifest", {}).get("limits") != limits.__dict__:
        raise Rejected("The restart witness uses different worker resource ceilings.")
    if (
        record["state"] != "exited"
        or record.get("descendants_terminated") is not True
        or record.get("result", {}).get("worker_restart") is not True
    ):
        raise Rejected(
            "The interrupted witness was not reconciled as terminated without re-execution."
        )
    if record["result"].get("exit_code") is not None or record["result"].get(
        "artifact"
    ):
        raise Rejected("Restart reconciliation fabricated an execution result.")
    return record["receipt_digest"]

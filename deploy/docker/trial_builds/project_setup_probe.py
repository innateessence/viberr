"""Exercise generic acquisition and offline setup on a qualified disposable worker."""

from datetime import datetime, timedelta, timezone
import json
import os
from socket import create_connection
import sys
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request
from uuid import uuid4

from viberr_executor.artifacts import pack
from viberr_executor.build_plan import MAX_DOWNLOAD_BYTES
from viberr_executor.client import Client
from viberr_executor.compact_protocol import PREFIX
from viberr_executor.contracts import Manifest, Profile, canonical, digest
from viberr_executor.project_acquisition import acquisition_hosts
from viberr_executor.project_setup import (
    PROJECT_PROFILES,
    context_document,
    validate_observation,
)
from viberr_runner.compact_connections import CompactClient

HOST = "deb.debian.org"
BASE = f"https://{HOST}/debian/pool/main/"
JINJA = {
    "url": BASE + "j/jinja2/jinja2_3.1.6.orig.tar.gz",
    "metadata_url": BASE + "j/jinja2/jinja2_3.1.6-4.dsc",
    "target": "template-tool",
}
MARKUP = {
    "url": BASE + "m/markupsafe/markupsafe_2.1.5.orig.tar.gz",
    "metadata_url": BASE + "m/markupsafe/markupsafe_2.1.5-1.dsc",
    "target": "markup",
}
BOOTSTRAP = b"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile

inputs, tools, scratch = map(Path, sys.argv[1:])
assert os.getuid() == 1000
assert not (set(os.environ) & {
    'HTTP_PROXY', 'HTTPS_PROXY', 'VIBERR_CONTEXT', 'VIBERR_EXECUTOR_TOKEN_FILE',
    'VIBERR_MEDIATION_TOKEN_FILE', 'VIBERR_BACKEND_SECRET_FILE',
})
for value in ('/input/context', '/run/viberr/worker/control-token', '/control/project-input-cache'):
    assert not os.access(value, os.R_OK), value
assert not Path('/input/project-acquisition.json').exists()
assert not (scratch.parent / 'cached').exists()
for host, port in json.loads(Path('network.json').read_bytes()):
    try:
        with socket.create_connection((host, port), timeout=1):
            raise AssertionError('Offline task connected to ' + host)
    except OSError:
        pass
with socket.socket() as listener:
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    with socket.create_connection(listener.getsockname(), timeout=1):
        pass

marker = scratch / 'fresh'
assert not marker.exists()
marker.touch()
for target in ('template-tool', 'markup'):
    archive = inputs / target
    if archive.exists():
        assert not os.access(archive, os.W_OK)
        destination = tools / target
        with tarfile.open(archive) as reader:
            reader.extractall(destination, filter='data')
        sys.path[:0] = [str(path) for path in destination.glob('*/src')]

requests = []
try:
    from jinja2 import Environment
except ModuleNotFoundError as error:
    if error.name != 'markupsafe':
        raise
    requests = json.loads(Path('dependencies.json').read_bytes())
else:
    rendered = Environment().from_string('Hello {{ name | e }}').render(name='<Viberr>')
    assert rendered == 'Hello &lt;Viberr&gt;'
    (scratch / 'rendered').write_text(rendered)

(scratch / 'requests.json').write_text(json.dumps(requests, sort_keys=True, separators=(',', ':')))
# A descendant that has its own process group still belongs to this slot.
descendant = subprocess.Popen(['sleep', '90'], stdin=subprocess.DEVNULL, start_new_session=True)
(scratch / 'descendant.pid').write_text(str(descendant.pid))
"""

HANDOFF = b"""
from hashlib import file_digest
import json
import os
from pathlib import Path
import sys

scratch, inputs, tools = map(Path, sys.argv[1:])
try:
    os.kill(int((scratch / 'descendant.pid').read_text()), 0)
except ProcessLookupError:
    pass
else:
    raise AssertionError('Detached setup child survived into the next command')
assert (scratch / 'rendered').read_bytes() == b'Hello &lt;Viberr&gt;'
for target in ('template-tool', 'markup'):
    sys.path[:0] = [str(path) for path in (tools / target).glob('*/src')]
import jinja2
import markupsafe

inventory = {}
for name, target, version in (
    ('jinja2', 'template-tool', jinja2.__version__),
    ('markupsafe', 'markup', markupsafe.__version__),
):
    with (inputs / target).open('rb') as artifact:
        inventory[name] = {'sha256': file_digest(artifact, 'sha256').hexdigest(), 'version': version}
with Path('environment.lock').open('x') as output:
    json.dump(inventory, output, sort_keys=True, separators=(',', ':'))
"""

STORAGE = b"""
import errno
from pathlib import Path
import signal
import sys

case, directory = sys.argv[1:]
directory = Path(directory)
if case == 'file_ceiling':
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    with (directory / 'ceiling').open('wb', buffering=0) as output:
        output.seek(4096 * 1024**2)
        output.write(b'x')
else:
    block = bytes(1024**2)
    try:
        for name in ('first', 'second'):
            with (directory / name).open('wb', buffering=0) as output:
                for _ in range(1400):
                    output.write(block)
    except OSError as error:
        if error.errno != errno.ENOSPC:
            raise
        raise SystemExit(7) from None
raise AssertionError('The bounded workspace unexpectedly allowed the write')
"""


def request(setup, *, downloads=(), handoff=()):
    return {
        "schema_version": 1,
        "inputs": [],
        "downloads": list(downloads),
        "setup": setup,
        "handoff": list(handoff),
        "checks": [
            {
                "cwd": ".",
                "argv": ["printf", "fixture"],
                "evidence": [{"kind": "stdout", "exact": "fixture"}],
            }
        ],
    }


def trial_scope(seconds):
    return (
        str(uuid4()),
        (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(),
    )


class Trial:
    def __init__(
        self,
        client,
        source,
        proposal,
        *,
        seconds=480,
        hosts=(HOST,),
        policy=None,
        scope=None,
    ):
        self.client = client
        self.source = source if isinstance(source, bytes) else pack(source)
        self.request = proposal
        self.hosts = hosts
        self.run_id, self.deadline = scope or trial_scope(seconds)
        self.status = client.capabilities()
        if not self.status["qualified"] or not self.status["accepting_work"]:
            raise RuntimeError("Use a newly qualified disposable worker.")
        self.identity = {
            key: self.status[key]
            for key in (
                "runtime",
                "protocol_version",
                "instance_id",
                "worker_boot",
                "binding_digest",
            )
        }
        self.policy_digest = (
            policy.digest
            if policy
            else digest(canonical({"public_download_hosts": list(hosts)}))
        )
        assert client.upload("source", self.source)["sha256"] == digest(self.source)

    def prepare(self, mode, *, grant=None, expected_denial=None, **kwargs):
        profile_data = next(
            row
            for row in self.status["profiles"]
            if row["profile_id"] == PROJECT_PROFILES[mode]
        )
        profile = Profile.parse(
            {
                key: value
                for key, value in profile_data.items()
                if key != "profile_digest"
            }
        )
        document = context_document(
            self.request,
            mode=mode,
            source_digest=digest(self.source),
            policy_digest=self.policy_digest,
            worker_binding=self.identity["binding_digest"],
            **kwargs,
        )
        content = canonical(document)
        assert self.client.upload("context", content)["sha256"] == digest(content)
        if grant is None:
            grant = (
                acquisition_hosts(document["download_batch"], self.hosts)
                if mode == "acquire"
                else []
            )
        manifest = Manifest.parse(
            {
                "schema_version": 1,
                "run_id": self.run_id,
                "operation_id": str(uuid4()),
                "source_digest": digest(self.source),
                "context_digest": digest(content),
                "profile_id": profile.profile_id,
                "profile_digest": profile.digest,
                "phase": profile.phase,
                "limits": profile.data()["limits"],
                "deadline": self.deadline,
                "network_hosts": grant,
            },
            profile,
        )
        if expected_denial is None:
            self.client.prepare(manifest.data())
        else:
            expect_prepare_denial(self.client.worker, manifest, expected_denial)
        return manifest, document

    def start(self, mode, **kwargs):
        manifest, document = self.prepare(mode, **kwargs)
        self.client.start(manifest.operation_id)
        return manifest, document

    def wait(self, manifest):
        end = monotonic() + 500
        while monotonic() < end:
            value = self.client.status(manifest.operation_id)
            if value["state"] not in {"not-started", "running"}:
                if (
                    value["state"] != "exited"
                    or value["descendants_terminated"] is not True
                ):
                    raise RuntimeError("The disposable worker did not confirm cleanup.")
                termination = self.client.termination_receipt(manifest.operation_id)
                if (
                    termination["state"] != "exited"
                    or termination["resources_terminated"] is not True
                    or termination["run_id"] != manifest.run_id
                    or termination["operation_id"] != manifest.operation_id
                    or termination["instance_id"] != self.identity["instance_id"]
                    or termination["manifest_digest"]
                    != digest(canonical(manifest.data()))
                    or termination["receipt_digest"] != value["receipt_digest"]
                ):
                    raise RuntimeError(
                        "The disposable worker returned different termination evidence."
                    )
                return value
            sleep(0.25)
        self.client.stop(manifest.operation_id)
        raise TimeoutError("The disposable worker operation exceeded its allowance.")

    def complete(self, mode, **kwargs):
        manifest, document = self.start(mode, **kwargs)
        value = self.wait(manifest)
        result = value["result"]
        if (
            result["exit_code"] != 0
            or result.get("wait_reason")
            or result.get("export_error")
        ):
            reason = result.get("wait_reason") or result.get("export_error")
            raise RuntimeError(
                f"{mode} operation {manifest.operation_id} did not complete ({reason})."
            )
        receipt = {
            "operation_id": manifest.operation_id,
            "receipt_digest": value["receipt_digest"],
        }
        evidence = validate_observation(
            value, manifest, document, self.identity, policy_digest=self.policy_digest
        )
        return receipt, evidence


def expect_prepare_denial(worker, manifest, expected):
    # The normal SDK intentionally discards error bodies. Read the exact bounded denial for this test.
    request = Request(
        worker.url + PREFIX + "/v1/prepare",
        data=canonical(manifest.data()),
        headers={
            "Authorization": "Bearer " + worker.token,
            "Content-Type": "application/json",
        },
    )
    try:
        with worker.opener.open(request, timeout=30):
            pass
    except HTTPError as error:
        with error:
            body = error.read(2049)
        document = json.loads(body) if error.code == 400 and len(body) <= 2048 else {}
        message = document.get("error") if isinstance(document, dict) else None
        if error.code == 400 and isinstance(message, str) and expected in message:
            return
        raise RuntimeError(
            f"Expected worker denial containing {expected!r}; received HTTP {error.code}."
        ) from None
    raise RuntimeError(f"The qualified worker did not reject {expected}.")


def denied(trial, mode, expected, **kwargs):
    trial.prepare(mode, expected_denial=expected, **kwargs)
    return expected


def acquisition_denials(client):
    proposal = request([], downloads=[JINJA])
    ungranted = Trial(client, {}, proposal)
    outside = Trial(
        client, {}, request([], downloads=[{**JINJA, "url": f"https://{HOST}/outside"}])
    )
    aliased = Trial(
        client, {}, request([], downloads=[{**JINJA, "metadata_url": JINJA["url"]}])
    )
    return {
        "missing_grant": denied(
            ungranted, "acquire", "approved public paths", grant=[]
        ),
        "path_outside_grant": denied(
            outside, "acquire", "approved public paths", grant=[HOST]
        ),
        "self_attested_input": denied(
            aliased, "acquire", "own integrity metadata", grant=[HOST]
        ),
    }


def live_targets():
    with create_connection(("worker", 8791), timeout=5) as control:
        worker, worker_port = control.getpeername()[:2]
        runner = control.getsockname()[0]
    targets = [(runner, 3128), (runner, 8792), (worker, worker_port)]
    for address in targets:
        with create_connection(address, timeout=5):
            pass
    return [*targets, ("127.0.0.1", worker_port)]


def public_setup(client):
    trial = Trial(
        client,
        {
            "bootstrap.py": (0o644, BOOTSTRAP),
            "dependencies.json": (0o644, canonical([MARKUP])),
            "handoff.py": (0o644, HANDOFF),
            "network.json": (0o644, canonical(live_targets())),
        },
        request(
            [
                {
                    "cwd": ".",
                    "argv": [
                        "python3",
                        "-S",
                        "bootstrap.py",
                        "${INPUTS}",
                        "${TOOLS}",
                        "${SCRATCH}",
                    ],
                    "outputs": ["scratch/requests.json"],
                    "requests": "scratch/requests.json",
                },
                {
                    "cwd": ".",
                    "argv": [
                        "python3",
                        "-S",
                        "handoff.py",
                        "${SCRATCH}",
                        "${INPUTS}",
                        "${TOOLS}",
                    ],
                    "outputs": ["source/environment.lock"],
                },
            ],
            downloads=[JINJA],
            handoff=["source/environment.lock"],
        ),
    )
    initial, acquired = trial.complete("acquire")
    forged_input = {**acquired["inputs"][0], "sha256": "0" * 64}
    denied(
        trial,
        "setup",
        "sealed acquisition inventory",
        verified_inputs=[forged_input],
        prior_receipts=[initial],
    )
    discovery, pending = trial.complete(
        "setup", verified_inputs=acquired["inputs"], prior_receipts=[initial]
    )
    extra = pending["next_downloads"]["downloads"]
    assert extra == [MARKUP]
    supplemental, added = trial.complete(
        "acquire", download_batch=extra, prior_receipts=[initial, discovery]
    )
    completed, setup = trial.complete(
        "setup",
        verified_inputs=[*acquired["inputs"], *added["inputs"]],
        prior_receipts=[initial, discovery, supplemental],
    )
    expected = canonical(
        {
            "jinja2": {"version": "3.1.6", "sha256": acquired["inputs"][0]["sha256"]},
            "markupsafe": {"version": "2.1.5", "sha256": added["inputs"][0]["sha256"]},
        }
    )
    assert setup["handoff"] == [
        {
            "path": "source/environment.lock",
            "sha256": digest(expected),
            "size": len(expected),
        }
    ]
    _, exported = client.export(completed["operation_id"], trial.source)
    assert exported == trial.source
    acquisition = [
        client.status(receipt["operation_id"])["result"]["project_acquisition"]
        for receipt in (initial, supplemental)
    ]
    sizes = [acquired["inputs"][0]["size"], added["inputs"][0]["size"]]
    assert sum(row["transferred_bytes"] for row in acquisition) <= MAX_DOWNLOAD_BYTES
    return (
        [initial, discovery, supplemental, completed],
        acquisition,
        sizes,
        setup["handoff"],
    )


def public_reuse(client):
    cold, cold_metrics, cold_sizes, cold_handoff = public_setup(client)
    warm, warm_metrics, warm_sizes, warm_handoff = public_setup(client)
    assert cold_sizes == warm_sizes and cold_handoff == warm_handoff
    for field in ("operation_id", "receipt_digest"):
        assert {row[field] for row in cold}.isdisjoint(row[field] for row in warm)
    for phase, cold_input, warm_input, size in zip(
        ("initial", "supplemental"), cold_metrics, warm_metrics, cold_sizes, strict=True
    ):
        assert cold_input["reused_inputs"] == cold_input["reused_bytes"] == 0, (
            f"Cold {phase} acquisition unexpectedly reused {cold_input['reused_inputs']} "
            f"inputs and {cold_input['reused_bytes']} bytes."
        )
        assert (
            warm_input["reused_inputs"] == 1 and warm_input["reused_bytes"] == size
        ), (
            f"Warm {phase} acquisition reused {warm_input['reused_inputs']} inputs and "
            f"{warm_input['reused_bytes']} bytes. Expected 1 input and {size} bytes."
        )
        assert 0 < warm_input["transferred_bytes"] < cold_input["transferred_bytes"]
    return {
        "cold_setup": cold,
        "warm_setup": warm,
        "acquisition_reuse": {"cold": cold_metrics, "warm": warm_metrics},
    }


def limits_and_cleanup(client):
    reports = {}
    setup_profile = next(
        row
        for row in client.capabilities()["profiles"]
        if row["profile_id"] == PROJECT_PROFILES["setup"]
    )
    if setup_profile["limits"]["memory_mb"] < 4096:
        raise RuntimeError(
            "Use the disposable worker with at least 4 GiB of memory for the storage ceiling probe."
        )
    for name, args, seconds in (
        ("expanded_tools", ["truncate", "-s", "1300M", "${TOOLS}/oversized"], 60),
        (
            "file_ceiling",
            ["python3", "-S", "storage.py", "file_ceiling", "${SCRATCH}"],
            60,
        ),
        ("disk_full", ["python3", "-S", "storage.py", "disk_full", "${SCRATCH}"], 90),
        ("command_failure", ["sh", "-c", "exit 23"], 60),
        ("timeout", ["sleep", "90"], 5),
        ("cancel", ["sh", "-c", "echo started; exec sleep 90"], 60),
        (
            "fresh",
            [
                "sh",
                "-c",
                'test ! -e "${TOOLS}/oversized" && test ! -e "${SCRATCH}/fresh"',
            ],
            60,
        ),
    ):
        steps = [{"cwd": ".", "argv": args, "outputs": []}]
        handoff = []
        if name == "command_failure":
            handoff = ["source/ignored"]
            steps.append({"cwd": ".", "argv": ["touch", "ignored"], "outputs": handoff})
        trial = Trial(
            client,
            {"storage.py": (0o644, STORAGE)},
            request(steps, handoff=handoff),
            seconds=seconds,
        )
        manifest, _ = trial.start("setup")
        if name == "cancel":
            end = monotonic() + 15
            while (
                b"started" not in client.logs(manifest.operation_id)
                and monotonic() < end
            ):
                sleep(0.1)
            client.stop(manifest.operation_id)
        value = trial.wait(manifest)
        result = value["result"]
        if name == "timeout":
            assert result["timed_out"]
        elif name == "cancel":
            assert result["canceled"]
        elif name == "fresh":
            assert result["exit_code"] == 0
        elif name == "command_failure":
            setup = result["project_setup"]
            assert result["exit_code"] != 0 and not result.get("wait_reason")
            assert [row["exit_code"] for row in setup["launches"]] == [
                23
            ] and not setup["handoff"]
        else:
            assert result["exit_code"] != 0 and result.get("wait_reason")
            if name == "disk_full":
                assert result["project_setup"]["launches"][0]["exit_code"] == 7
                assert result.get("project_setup_resource_limit") == "workspace_mb"
            else:
                assert "project_setup_resource_limit" not in result
        reports[name] = value["receipt_digest"]
    return reports


def qualified_client():
    if os.environ.get("VIBERR_DISPOSABLE_ACCEPTANCE") != "1":
        raise RuntimeError(
            "The project setup probe requires the disposable qualification stack."
        )
    executor = Client.from_environment()
    if not isinstance(executor, CompactClient):
        raise RuntimeError(
            "Use the disposable runner's authenticated mediation client."
        )
    return executor


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"offline", "public"}:
        raise SystemExit("Select the offline or public project setup probe.")
    executor = qualified_client()
    reuse = public_reuse(executor) if sys.argv[1] == "public" else {"cold_setup": None}
    print(
        json.dumps(
            {
                "state": "passed",
                "acquisition_denials": acquisition_denials(executor),
                **reuse,
                "limits": limits_and_cleanup(executor),
            },
            sort_keys=True,
        )
    )

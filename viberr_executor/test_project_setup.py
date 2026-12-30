"""The setup contract accepts unfamiliar project commands and binds observations."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from unittest import TestCase

from .artifacts import pack, unpack
from .contracts import Limits, Manifest, Profile, Rejected, canonical, digest
from .project_setup import (
    MAX_DOWNLOADS,
    PROJECT_PROFILES,
    bind_inputs,
    check_context,
    context_document,
    parse_downloads,
    parse_request,
    validate_observation,
    verify_handoff,
)
from .tool_resolution import ToolUnavailable, parse_tool_requests

ROOT = "first project"
CONFIG = f"{ROOT}/build.scroll"
TEST_FILE = "other project/check case"
REQUESTS = "scratch/needed inputs.json"
GENERATED = f"source/{ROOT}/Resolved dependencies"
PRIMARY = {
    "url": "https://releases.example.org/project/rillforge-3-nightly%20preview",
    "target": "first release/rillforge",
    "metadata_url": "https://meta.example.org/project/checksums",
}
SECONDARY = {
    "url": "https://releases.example.org/project/secondary-data",
    "target": "other release/secondary",
}
POLICY = digest(b"current policy")
IDENTITY = {
    "instance_id": "00000000-0000-0000-0000-000000000001",
    "worker_boot": "00000000-0000-0000-0000-000000000002",
    "binding_digest": digest(b"binding"),
    "runtime": "compact-worker-v1",
    "protocol_version": 2,
}
PRIOR = {
    "operation_id": "00000000-0000-0000-0000-000000000003",
    "receipt_digest": digest(b"prior observation"),
}


def project_request():
    return {
        "schema_version": 1,
        "inputs": [{"path": CONFIG, "sha256": ""}, {"path": TEST_FILE, "sha256": ""}],
        "downloads": [PRIMARY.copy()],
        "setup": [
            {
                "cwd": ROOT,
                "argv": [
                    "${TOOLS}/odd tool",
                    "scan",
                    "${INPUTS}/first release/rillforge",
                ],
                "outputs": [REQUESTS],
                "requests": REQUESTS,
                "helper": {
                    "path": "scratch/temporary translator",
                    "text": "literal untrusted\ntext\n",
                },
            },
            {
                "cwd": ROOT,
                "argv": ["${TOOLS}/odd tool", "resolve", "Resolved dependencies"],
                "outputs": [GENERATED],
            },
        ],
        "checks": [
            {
                "cwd": ROOT,
                "argv": ["./unlisted launcher", "exercise"],
                "evidence": [{"kind": "stdout", "exact": "result: 42\n"}],
            },
            {
                "cwd": "other project",
                "argv": ["${TOOLS}/other release/odd tool", "test", "check case"],
                "evidence": [{"kind": "junit", "path": "scratch/result log"}],
            },
        ],
        "handoff": [GENERATED],
    }


def verified_input(reference, content=b"verified bytes"):
    return {
        "url": reference["url"],
        "target": reference["target"],
        "sha256": digest(content),
        "size": len(content),
        "provenance_digest": digest(b"authorized independent provenance"),
    }


def file_observation(path, data):
    return {"path": path, "size": len(data), "sha256": digest(data)}


def launch_observation(step, *, stdout=b"", outputs=(), exit_code=0):
    return {
        "cwd": step["cwd"],
        "argv": step["argv"].copy(),
        "executable_sha256": digest(b"actual executable"),
        "exit_code": exit_code,
        "stdout_sha256": digest(stdout),
        "outputs": list(outputs),
    }


def setup_context(mode, **kwargs):
    files = {CONFIG: (0o644, b"bound source"), TEST_FILE: (0o755, b"bound test")}
    return context_document(
        bind_inputs(project_request(), files),
        mode=mode,
        source_digest=digest(pack(files)),
        policy_digest=POLICY,
        worker_binding=IDENTITY["binding_digest"],
        **kwargs,
    )


def operation(document, *, network_hosts=(), profile_id=None, phase=None):
    profile = Profile(
        profile_id or PROJECT_PROFILES[document["mode"]],
        1,
        "sha256:" + digest(b"worker"),
        phase or ("validation" if document["mode"] == "verify" else "setup"),
        ("/usr/bin/worker",),
        Limits(),
        network_hosts,
    )
    data = {
        "schema_version": 1,
        "run_id": "00000000-0000-0000-0000-000000000004",
        "operation_id": "00000000-0000-0000-0000-000000000005",
        "profile_id": profile.profile_id,
        "profile_digest": profile.digest,
        "source_digest": document["source_digest"],
        "context_digest": digest(canonical(document)),
        "phase": profile.phase,
        "limits": profile.data()["limits"],
        "deadline": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        "network_hosts": list(network_hosts),
    }
    return Manifest.parse(data, profile)


def worker_observation(manifest, project_setup, *, exit_code=0, **result_fields):
    now = datetime.now(timezone.utc).timestamp()
    result = {
        "schema_version": 1,
        "run_id": manifest.run_id,
        "operation_id": manifest.operation_id,
        "terminated": True,
        "execution_identity": IDENTITY,
        "canceled": False,
        "timed_out": False,
        "log_truncated": False,
        "started_at": now - 0.001,
        "ended_at": now,
        "exit_code": exit_code,
        "project_setup": project_setup,
        **result_fields,
    }
    return {
        "state": "exited",
        "descendants_terminated": True,
        "result": result,
        "receipt_digest": digest(
            canonical(
                {
                    "manifest": manifest.data(),
                    "result": result,
                    "boot": IDENTITY["worker_boot"],
                }
            )
        ),
    }


class ProjectSetupRequestTests(TestCase):
    def test_unfamiliar_commands_round_trip_and_old_resolution_cannot_select_them(self):
        with self.assertRaisesRegex(ToolUnavailable, "cannot resolve rillforge 3.0.0"):
            parse_tool_requests(
                [{"name": "rillforge", "version": "3.0.0", "root": ROOT}]
            )
        request = project_request()
        self.assertEqual(parse_request(json.loads(canonical(request))), request)
        self.assertEqual(parse_downloads([SECONDARY]), [SECONDARY])

    def test_exact_inputs_and_later_candidate_files(self):
        request = project_request()
        base = unpack(pack({CONFIG: (0o644, b"configuration")}))
        inspection = bind_inputs(request, base, allow_anticipated=True)
        self.assertEqual(
            inspection["inputs"],
            [
                {"path": CONFIG, "sha256": digest(b"configuration")},
                {"path": TEST_FILE, "sha256": ""},
            ],
        )
        self.assertEqual(inspection["checks"], request["checks"])
        with self.assertRaisesRegex(Rejected, "missing"):
            bind_inputs(inspection, base)
        candidate = {**base, TEST_FILE: (0o755, b"candidate test")}
        self.assertEqual(
            bind_inputs(inspection, candidate)["inputs"][1]["sha256"],
            digest(b"candidate test"),
        )
        with self.assertRaisesRegex(Rejected, "differs"):
            bind_inputs(inspection, {**candidate, CONFIG: (0o644, b"changed")})
        with self.assertRaisesRegex(Rejected, "conflicts"):
            bind_inputs(
                request,
                {**base, f"{TEST_FILE}/nested": (0o644, b"x")},
                allow_anticipated=True,
            )

    def test_rejects_path_escapes_and_aliases(self):
        for path in (
            "../start",
            "/absolute",
            "foo//bar",
            "foo/./bar",
            "foo/.git/x",
            "foo\\bar",
            "foo/../bar",
        ):
            with self.subTest(path=path):
                request = project_request()
                request["inputs"][0]["path"] = path
                with self.assertRaises(Rejected):
                    parse_request(request)
                request = project_request()
                request["checks"][0]["argv"][0] = "${TOOLS}/" + path
                with self.assertRaises(Rejected):
                    parse_request(request)
        for url in (
            "http://example.org/file",
            "https://127.0.0.1/file",
            "https://user@example.org/file",
            "https://example.org/%2e%2e/file",
            "https://example.org/a%2fb",
            "https://example.org/a?auth=b",
            "https://service.internal/x",
        ):
            with self.subTest(url=url), self.assertRaises(Rejected):
                parse_downloads([{**PRIMARY, "url": url}])
        with self.assertRaisesRegex(Rejected, "file and directory"):
            parse_downloads(
                [{**PRIMARY, "target": path} for path in ("a", "a 1", "a/b")]
            )

    def test_rejects_proposal_authority_forged_success_and_generated_file_aliases(self):
        for key in (
            "network_hosts",
            "policy_digest",
            "receipt_digest",
            "success",
            "execution_identity",
        ):
            with self.subTest(key=key), self.assertRaises(Rejected):
                parse_request({**project_request(), key: "untrusted"})
        with self.assertRaises(Rejected):
            parse_downloads([{**PRIMARY, "sha256": digest(b"agent pin")}])
        request = project_request()
        request["setup"][0]["outputs"].append(GENERATED)
        with self.assertRaisesRegex(Rejected, "one declared source output"):
            parse_request(request)
        request = project_request()
        request["setup"][0]["helper"]["path"] = REQUESTS
        with self.assertRaisesRegex(Rejected, "unique"):
            parse_request(request)
        request = project_request()
        request["checks"][0]["evidence"][0]["exact"] = " \n"
        with self.assertRaisesRegex(Rejected, "meaningful"):
            parse_request(request)

    def test_existing_output_kinds_do_not_require_known_launchers(self):
        request = project_request()
        request["checks"][0]["evidence"] += [
            {"kind": "lint", "path": "scratch/lint result"},
            {"kind": "file", "path": "scratch/plain result", "prefix": "aabb"},
            {
                "kind": "zip",
                "path": "scratch/archive result",
                "required_entries": ["payload with spaces"],
                "entry_prefixes": {"payload with spaces": "cc"},
            },
            {"kind": "native-x11", "path": "scratch/render.png"},
        ]
        self.assertEqual(parse_request(request), request)


class ProjectSetupObservationTests(TestCase):
    def read(self, observed, manifest, context):
        return validate_observation(
            observed, manifest, context, IDENTITY, policy_digest=POLICY
        )

    def test_unbound_anticipated_inputs_cannot_authorize_verification(self):
        with self.assertRaisesRegex(Rejected, "every candidate input"):
            context_document(
                project_request(),
                mode="verify",
                source_digest=digest(b"planned source"),
                policy_digest=POLICY,
                worker_binding=IDENTITY["binding_digest"],
                verified_inputs=[verified_input(PRIMARY)],
                prior_receipts=[PRIOR],
            )

    def test_direct_input_launch_binds_the_staged_target_and_executable_digest(self):
        inputs = [verified_input(PRIMARY)]
        context = setup_context("setup", verified_inputs=inputs, prior_receipts=[PRIOR])
        step = {"cwd": ROOT, "argv": ["${INPUTS}/" + PRIMARY["target"]], "outputs": []}
        context["request"].update(setup=[step], handoff=[])
        manifest = operation(context)
        launch = launch_observation(step)
        launch["executable_sha256"] = inputs[0]["sha256"]
        proof = {
            "inputs": inputs,
            "launches": [launch],
            "next_downloads": None,
            "handoff": [],
        }
        self.assertEqual(
            self.read(worker_observation(manifest, proof), manifest, context), proof
        )
        substituted = {
            **proof,
            "launches": [{**launch, "executable_sha256": digest(b"different file")}],
        }
        with self.assertRaisesRegex(Rejected, "staged verified input"):
            self.read(worker_observation(manifest, substituted), manifest, context)
        step["argv"] = ["${INPUTS}/staged elsewhere"]
        manifest = operation(context)
        launch["argv"] = step["argv"]
        with self.assertRaisesRegex(Rejected, "staged verified input"):
            self.read(worker_observation(manifest, proof), manifest, context)

    def test_supplemental_batch_and_verified_inputs_share_one_target_limit(self):
        inputs = [verified_input(PRIMARY)] + [
            verified_input({**PRIMARY, "target": f"extra input {index}"})
            for index in range(MAX_DOWNLOADS - 1)
        ]
        context = setup_context("setup", verified_inputs=inputs, prior_receipts=[PRIOR])
        manifest = operation(context)
        requested = file_observation(REQUESTS, canonical([SECONDARY]))
        launch = launch_observation(context["request"]["setup"][0], outputs=[requested])
        proof = {
            "inputs": inputs,
            "launches": [launch],
            "handoff": [],
            "next_downloads": {
                "path": REQUESTS,
                "sha256": requested["sha256"],
                "downloads": [SECONDARY],
            },
        }
        with self.assertRaisesRegex(Rejected, "cumulative project input limit"):
            self.read(worker_observation(manifest, proof), manifest, context)

    def test_acquisition_and_offline_context_bind_prior_observations_and_policy(self):
        context = setup_context("acquire")
        manifest = operation(context)
        proof = {
            "inputs": [verified_input(PRIMARY)],
            "launches": [],
            "next_downloads": None,
            "handoff": [],
        }
        self.assertEqual(
            self.read(worker_observation(manifest, proof), manifest, context), proof
        )
        for changes in (
            {"sha256": "bogus"},
            {"url": SECONDARY["url"]},
            {"size": 0},
            {"size": 900 * 1024 * 1024},
            {"target": "substituted"},
        ):
            bad_proof = {**proof, "inputs": [{**proof["inputs"][0], **changes}]}
            with self.subTest(changes=changes), self.assertRaises(Rejected):
                self.read(worker_observation(manifest, bad_proof), manifest, context)
        for changes in (
            {"policy_digest": digest(b"different policy")},
            {"source_digest": digest(b"different source")},
            {"worker_binding": digest(b"different boot")},
            {"download_batch": [SECONDARY]},
        ):
            with self.subTest(changes=changes), self.assertRaises(Rejected):
                self.read(
                    worker_observation(manifest, proof),
                    manifest,
                    {**context, **changes},
                )
        with self.assertRaisesRegex(Rejected, "Supplemental acquisition"):
            setup_context("acquire", download_batch=[SECONDARY])
        extra = setup_context(
            "acquire", download_batch=[SECONDARY], prior_receipts=[PRIOR]
        )
        self.assertEqual(extra["prior_receipts"], [PRIOR])
        with self.assertRaisesRegex(Rejected, "prior worker receipts"):
            setup_context("setup", verified_inputs=proof["inputs"])
        offline = setup_context(
            "setup", verified_inputs=proof["inputs"], prior_receipts=[PRIOR]
        )
        for manifest in (
            operation(offline, network_hosts=("example.org",)),
            operation(offline, profile_id="dynamic-build-setup"),
            operation(offline, phase="validation"),
        ):
            with self.assertRaises(Rejected):
                check_context(
                    offline,
                    manifest,
                    policy_digest=POLICY,
                    worker_binding=IDENTITY["binding_digest"],
                )

    def test_later_download_is_tied_to_an_observed_step(self):
        context = setup_context(
            "setup", verified_inputs=[verified_input(PRIMARY)], prior_receipts=[PRIOR]
        )
        manifest = operation(context)
        requested = file_observation(REQUESTS, canonical([SECONDARY]))
        launch = launch_observation(context["request"]["setup"][0], outputs=[requested])
        pending = {
            "path": REQUESTS,
            "sha256": requested["sha256"],
            "downloads": [SECONDARY],
        }
        proof = {
            "inputs": context["verified_inputs"],
            "launches": [launch],
            "next_downloads": pending,
            "handoff": [],
        }
        self.assertEqual(
            self.read(worker_observation(manifest, proof), manifest, context), proof
        )
        for changes in (
            {"sha256": digest(b"different batch")},
            {"path": "scratch/unrelated"},
            {"downloads": [{**SECONDARY, "url": PRIMARY["url"]}]},
        ):
            other = {**proof, "next_downloads": {**pending, **changes}}
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(Rejected, "producer output"),
            ):
                self.read(worker_observation(manifest, other), manifest, context)
        for changes in (
            {"canceled": True},
            {"timed_out": True},
            {"error": "failed"},
            {"exit_code": 1},
            {"export_error": "failed"},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(Rejected, "offline setup step"),
            ):
                self.read(
                    worker_observation(manifest, proof, **changes), manifest, context
                )
        for changes in (
            {"exit_code": 19},
            {"outputs": [{**requested, "size": len(canonical([SECONDARY])) + 1}]},
        ):
            other = {**proof, "launches": [{**launch, **changes}]}
            with self.subTest(changes=changes), self.assertRaises(Rejected):
                self.read(worker_observation(manifest, other), manifest, context)

    def test_handoff_and_input_bytes_must_bind_to_worker_observations(self):
        inputs = [verified_input(PRIMARY), verified_input(SECONDARY)]
        context = setup_context("setup", verified_inputs=inputs, prior_receipts=[PRIOR])
        manifest = operation(context)
        setup = context["request"]["setup"]
        lockfile = file_observation(GENERATED, b"ordinary generated lock")
        launches = [
            launch_observation(setup[0], outputs=[file_observation(REQUESTS, b"[]")]),
            launch_observation(setup[1], outputs=[lockfile]),
        ]
        proof = {
            "inputs": inputs,
            "launches": launches,
            "next_downloads": None,
            "handoff": [lockfile],
        }
        actual = self.read(worker_observation(manifest, proof), manifest, context)
        verify_handoff(actual["handoff"][0], b"ordinary generated lock")
        with self.assertRaisesRegex(Rejected, "bytes differ"):
            verify_handoff(actual["handoff"][0], b"forged lock")
        for changes in (
            {"handoff": [{**lockfile, "sha256": digest(b"different file")}]},
            {"inputs": [verified_input(PRIMARY, b"different bytes"), inputs[1]]},
        ):
            with self.subTest(changes=changes), self.assertRaises(Rejected):
                self.read(
                    worker_observation(manifest, {**proof, **changes}),
                    manifest,
                    context,
                )

    def test_a_successful_setup_cannot_suppress_an_observed_download_batch(self):
        inputs = [verified_input(PRIMARY)]
        context = setup_context("setup", verified_inputs=inputs, prior_receipts=[PRIOR])
        setup = context["request"]["setup"]
        earlier = file_observation(REQUESTS, canonical([SECONDARY]))
        later_path = "scratch/later batch"
        later_reference = {**SECONDARY, "target": "later release/secondary"}
        later = file_observation(later_path, canonical([later_reference]))
        context["request"]["handoff"] = []
        setup[1].update(outputs=[later_path], requests=later_path)
        manifest = operation(context)
        launches = [launch_observation(setup[0], outputs=[earlier])]
        proof = {
            "inputs": inputs,
            "launches": launches,
            "handoff": [],
            "next_downloads": None,
        }
        self.assertEqual(
            self.read(
                worker_observation(manifest, proof, exit_code=1), manifest, context
            ),
            proof,
        )
        for output, batch in (
            (file_observation(later_path, b"[]"), None),
            (
                later,
                {
                    "path": later_path,
                    "sha256": later["sha256"],
                    "downloads": [later_reference],
                },
            ),
        ):
            with (
                self.subTest(batch=batch),
                self.assertRaisesRegex(Rejected, "omitted its observed download batch"),
            ):
                suppressed = {
                    **proof,
                    "launches": [
                        *launches,
                        launch_observation(setup[1], outputs=[output]),
                    ],
                    "next_downloads": batch,
                }
                self.read(worker_observation(manifest, suppressed), manifest, context)

    def test_verification_observes_actual_invocations_but_does_not_establish_semantic_pass(
        self,
    ):
        inputs = [verified_input(PRIMARY)]
        context = setup_context(
            "verify", verified_inputs=inputs, prior_receipts=[PRIOR]
        )
        manifest = operation(context)
        checks = context["request"]["checks"]
        launches = [
            launch_observation(checks[0], stdout=b"result: 42\n"),
            launch_observation(
                checks[1],
                outputs=[file_observation("scratch/result log", b"candidate claim")],
            ),
        ]
        proof = {
            "inputs": inputs,
            "launches": launches,
            "next_downloads": None,
            "handoff": [],
        }
        observed = worker_observation(manifest, proof)
        self.assertEqual(self.read(observed, manifest, context), proof)
        deadline = datetime.fromisoformat(manifest.deadline).timestamp()
        for changes in (
            {"schema_version": 2},
            {"schema_version": True},
            {"log_truncated": True},
            {"log_truncated": None},
            {"started_at": None},
            {"started_at": True},
            {"started_at": float("nan")},
            {"ended_at": float("inf")},
            {"ended_at": 0},
            {"ended_at": deadline},
            {"ended_at": deadline + 1},
        ):
            with self.subTest(changes=changes), self.assertRaises(Rejected):
                self.read(
                    worker_observation(manifest, proof, **changes), manifest, context
                )
        for changed_launches in (
            launches[:1],
            [{**launches[0], "argv": ["fake-launcher"]}, launches[1]],
            [{**launches[0], "stdout_sha256": digest(b"forged stdout")}, launches[1]],
            [launches[0], {**launches[1], "outputs": []}],
        ):
            with self.subTest(launches=changed_launches), self.assertRaises(Rejected):
                self.read(
                    worker_observation(
                        manifest, {**proof, "launches": changed_launches}
                    ),
                    manifest,
                    context,
                )
        with self.assertRaises(Rejected):
            self.read(
                worker_observation(manifest, {**proof, "passed": True}),
                manifest,
                context,
            )
        forged = deepcopy(observed)
        forged["result"]["project_setup"]["launches"][0]["executable_sha256"] = digest(
            b"substituted"
        )
        with self.assertRaisesRegex(Rejected, "sealed worker observation"):
            self.read(forged, manifest, context)

    def test_nonzero_launch_and_unconfirmed_termination_remain_distinct(self):
        context = setup_context(
            "setup", verified_inputs=[verified_input(PRIMARY)], prior_receipts=[PRIOR]
        )
        manifest = operation(context)
        launch = launch_observation(context["request"]["setup"][0], exit_code=17)
        proof = {
            "inputs": context["verified_inputs"],
            "launches": [launch],
            "next_downloads": None,
            "handoff": [],
        }
        observed = worker_observation(
            manifest, proof, exit_code=17, started_at=None, log_truncated=True
        )
        self.assertEqual(self.read(observed, manifest, context), proof)
        for changes in (
            {"descendants_terminated": False},
            {"operation_id": PRIOR["operation_id"]},
            {"worker_boot": PRIOR["operation_id"]},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(Rejected, "sealed worker observation"),
            ):
                self.read({**observed, **changes}, manifest, context)

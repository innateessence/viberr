from base64 import b64encode
from copy import deepcopy
from hashlib import sha256, sha512
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from .automatic import (
    AutomaticChecksError,
    AutomaticEnvironmentError,
    GradleResolutionRequired,
    MissingAutomaticVerificationInputs,
    append_native_visual_check,
    baseline_digest,
    cache_binding,
    committed_tool_pins,
    freeze_automatic_checks,
    load_baseline,
    proposed_tool_requests,
    resolve_automatic_checks,
    save_baseline,
    with_resolved_tools,
)
from .native_contract import digest
from .native_validation import CandidateSource

PACKAGE = {
    "name": "fixture-tool",
    "version": "1.0",
    "url": "https://nodejs.org/dist/v1.0/fixture.tar.gz",
    "sha256": "a" * 64,
    "size": 100,
    "format": "tar",
    "target": "fixture-tool",
    "strip_components": 0,
}


def proposed_checks():
    return {
        "schema_version": 1,
        "inputs": [{"path": "requirements.txt", "sha256": ""}],
        "packages": [],
        "checks": [
            {
                "cwd": ".",
                "argv": ["${TOOLS}/bin/test-runner", "test"],
                "evidence": [{"kind": "junit", "path": "source/reports/test.xml"}],
            },
            {
                "cwd": "module",
                "argv": ["fixture-tool", "lint"],
                "evidence": [{"kind": "lint", "path": "source/module/lint.xml"}],
            },
        ],
    }


def source(files):
    from viberr_executor.artifacts import pack

    return CandidateSource(
        "a" * 40,
        "b" * 40,
        pack({path: (0o644, content) for path, content in files.items()}),
    )


def encoded(value):
    return json.dumps(value).encode()


def bound_npm_source(files, manifest):
    inputs = [
        {"path": path, "sha256": sha256(content).hexdigest()}
        for path, content in files.items()
    ]
    return source({**files, "packages.json": encoded({**manifest, "inputs": inputs})})


def legacy_tool_receipt(base, packages):
    return {
        "operation_id": "00000000-0000-0000-0000-000000000001",
        "source_digest": base.digest,
        "catalog_digest": "b" * 64,
        "receipt_digest": "c" * 64,
        "packages_digest": digest(packages),
    }


def npm_fixture(version="1.0.0"):
    url = f"https://registry.npmjs.org/fixture/-/fixture-{version}.tgz"
    body = f"fixture archive {version}".encode()
    root = {"name": "demo", "version": "0.0.0", "dependencies": {"fixture": version}}
    checksum = sha512(body)
    files = {
        "watch/package.json": encoded(root),
        "watch/package-lock.json": encoded(
            {
                "name": "demo",
                "version": "0.0.0",
                "lockfileVersion": 3,
                "packages": {
                    "": root,
                    "node_modules/fixture": {
                        "version": version,
                        "resolved": url,
                        "integrity": "sha512-" + b64encode(checksum.digest()).decode(),
                    },
                },
            }
        ),
    }
    package = {
        **PACKAGE,
        "name": "fixture",
        "version": version,
        "url": url,
        "sha256": sha256(body).hexdigest(),
        "size": len(body),
    }
    manifest = {
        "schema_version": 1,
        "inputs": [
            {"path": path, "sha256": sha256(content).hexdigest()}
            for path, content in files.items()
        ],
        "packages": [package],
    }
    lock = "watch/package-lock.json"
    proposal = proposed_checks()
    proposal["inputs"] = [
        {"path": path, "sha256": ""} for path in (lock, "packages.json")
    ]
    proposal["package_manifest"] = "packages.json"
    return proposal, files, manifest, checksum.hexdigest()


@skipUnless(
    find_spec("viberr_executor"),
    "Install the native-runtime extra for Automatic checks",
)
class AutomaticChecksTests(TestCase):
    def test_fresh_package_pins_must_be_committed_or_requested_from_the_worker(self):
        proposal = proposed_checks()
        proposal["packages"] = [PACKAGE]
        base = {"requirements.txt": b""}
        with self.assertRaisesRegex(AutomaticChecksError, "already committed"):
            committed_tool_pins(proposal, source(base))

        lock = {"schema_version": 1, "artifacts": [PACKAGE]}
        with_lock = source({**base, "tools.lock.json": encoded(lock)})
        committed_tool_pins(proposal, with_lock)
        frozen = freeze_automatic_checks(proposal, with_lock)
        self.assertEqual(
            resolve_automatic_checks(frozen, with_lock)["packages"], [PACKAGE]
        )

    def test_provisional_selection_accepts_tool_releases_without_package_metadata(self):
        selected = {"name": "node", "version": "22.14.0"}
        proposal = {**proposed_checks(), "tool_requests": [selected]}
        self.assertEqual(proposed_tool_requests(proposal), [selected])
        with self.assertRaisesRegex(
            AutomaticChecksError, "either resolver tool requests"
        ):
            proposed_tool_requests({**proposal, "packages": [PACKAGE]})
        selected["url"] = "https://example.org/toolchain"
        with self.assertRaisesRegex(
            AutomaticChecksError, "name, version and optional root"
        ):
            proposed_tool_requests(proposal)

    def test_monorepo_can_request_different_releases_of_each_tool(self):
        default = {"name": "node", "version": "22.14.0"}
        web = {"name": "node", "version": "20.19.0", "root": "apps/web"}
        cli = {"name": "npm:uglify-js", "version": "^3.19.0", "root": "apps/web"}
        watch = {"name": "npm:@zeppos/zeus-cli", "version": "~1.8.0", "root": "watch"}
        proposal = {
            **proposed_checks(),
            "tool_requests": [watch, cli, web, {**default, "root": "."}],
        }
        self.assertEqual(proposed_tool_requests(proposal), [default, web, cli, watch])
        self.assertEqual(proposal["tool_requests"][-1]["root"], ".")
        proposal["tool_requests"].append({**cli, "version": "3.18.0"})
        with self.assertRaisesRegex(
            AutomaticChecksError, "per tool in each project root"
        ) as conflict:
            proposed_tool_requests(proposal)
        self.assertEqual(conflict.exception.outcome, "needs_input")

    def test_tool_request_fields_cannot_select_sources_or_escape_the_project(self):
        request = {"name": "npm:@scope/package", "version": "1.2.3"}
        invalid = (
            {"url": "https://registry.npmjs.org/package"},
            {"sha256": "a" * 64},
            {"target": "path"},
            {"version": "latest"},
            {"version": "*"},
            {"version": ">=1.1.0"},
            {"version": "1.02.3"},
            {"version": "1.2.3-beta"},
            {"version": "10000.2.3"},
            {"version": "file:../package"},
            {"name": "npm:@scope/../../package"},
            {"name": "npm:Package"},
            {"root": "../parent"},
            {"root": "/absolute"},
            {"root": "repo/.git"},
            {"root": "web//nested"},
            {"root": "web/./nested"},
            {"root": "web\\nested"},
            {"root": "/".join(["long" * 62] * 2)},
        )
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(AutomaticChecksError):
                proposed_tool_requests(
                    {**proposed_checks(), "tool_requests": [{**request, **change}]}
                )

    def test_tool_requests_validate_the_complete_draft_before_resolution(self):
        requests = [{"name": "node", "version": "22.14.0"}]
        proposal = {**proposed_checks(), "tool_requests": requests}
        with self.assertRaises(AutomaticEnvironmentError):
            proposed_tool_requests({**proposal, "tool_requests": requests * 25})
        with self.assertRaisesRegex(AutomaticChecksError, "at least one JUnit suite"):
            proposed_tool_requests({**proposal, "checks": proposal["checks"][1:]})
        large = {
            **proposal,
            "inputs": [
                {"path": "a" * 200 + f"/file-{index}", "sha256": ""}
                for index in range(52)
            ],
        }
        self.assertEqual(proposed_tool_requests(large), requests)
        large["tool_requests"] = [
            {
                "name": "npm:" + "a" * 120 + str(index),
                "version": "1.0.0",
                "root": "a" * 140,
            }
            for index in range(24)
        ]
        with self.assertRaisesRegex(
            AutomaticChecksError, "proposal exceeds its byte limit"
        ):
            proposed_tool_requests(large)

    def test_scoped_requests_need_a_bound_receipt_and_preserve_locked_inputs(self):
        _, files, manifest, checksum = npm_fixture("1.2.3")
        files["watch/.nvmrc"] = b"22.14.0"
        base = source(files)
        proposal = proposed_checks()
        proposal["inputs"] = [{"path": "watch/package-lock.json", "sha256": ""}]
        requests = [{"name": "npm:fixture", "version": "^1.2.0", "root": "watch"}]
        proposal["tool_requests"] = requests
        packages = [
            {
                **manifest["packages"][0],
                "target": "roots/watch/npm/fixture",
                "sha512": checksum,
            }
        ]
        legacy = legacy_tool_receipt(base, packages)
        binding = {
            "operation_id": legacy["operation_id"],
            "source_digest": base.digest,
            "policy_digest": "d" * 64,
            "proposal_digest": digest(proposal),
            "worker_boot": "00000000-0000-0000-0000-000000000002",
        }
        receipt = {
            **legacy,
            **binding,
            "schema_version": 2,
            "request_digest": digest(requests),
        }
        legacy_pins = manifest["packages"]
        with self.assertRaisesRegex(
            AutomaticChecksError, "bounded names and exact versions"
        ):
            with_resolved_tools(
                proposal, legacy_pins, legacy_tool_receipt(base, legacy_pins)
            )
        with self.assertRaisesRegex(
            AutomaticChecksError, "authenticated setup operation"
        ):
            with_resolved_tools(proposal, packages, receipt)
        with self.assertRaisesRegex(AutomaticChecksError, "canonical UUID"):
            with_resolved_tools(
                proposal,
                packages,
                {**receipt, "worker_boot": "invalid"},
                binding=binding,
            )
        for field in binding:
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(
                    AutomaticChecksError, "authenticated setup operation"
                ),
            ):
                with_resolved_tools(
                    proposal, packages, receipt, binding={**binding, field: None}
                )
        with self.assertRaisesRegex(
            AutomaticChecksError, "authenticated setup operation"
        ):
            with_resolved_tools(
                {**proposal, "checks": proposal["checks"][:1]},
                packages,
                receipt,
                binding=binding,
            )
        with self.assertRaisesRegex(
            AutomaticChecksError, "requests differ from the setup receipt"
        ):
            with_resolved_tools(
                proposal,
                packages,
                {**receipt, "request_digest": "e" * 64},
                binding=binding,
            )
        with self.assertRaisesRegex(
            AutomaticChecksError, "pins differ from the setup receipt"
        ):
            with_resolved_tools(
                proposal,
                [{**packages[0], "version": "1.2.4"}],
                receipt,
                binding=binding,
            )
        with self.assertRaisesRegex(AutomaticChecksError, "Only the worker records"):
            proposed_tool_requests({**proposal, "tool_resolution": receipt})
        with self.assertRaises(AutomaticChecksError):
            freeze_automatic_checks(proposal, base)
        resolved = with_resolved_tools(proposal, packages, receipt, binding=binding)
        with self.assertRaisesRegex(AutomaticChecksError, "Only the worker records"):
            committed_tool_pins(resolved, base)
        frozen = freeze_automatic_checks(resolved, base)
        self.assertEqual(proposed_tool_requests(frozen), [])
        self.assertEqual(frozen["tool_resolution"], receipt)
        self.assertEqual(frozen["tools"], requests)
        self.assertEqual({item["path"] for item in frozen["inputs"]}, set(files))
        self.assertEqual(
            baseline_digest(frozen), baseline_digest(json.loads(encoded(frozen)))
        )
        plan = resolve_automatic_checks(frozen, base)
        self.assertEqual(plan["schema_version"], 2)
        self.assertEqual(plan["packages"], packages)
        self.assertEqual(plan["checks"], proposal["checks"])
        for path in ("admin/package.json", "watch/.nvmrc", "nested/.tool-versions"):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(AutomaticChecksError, "exact lock inputs"),
            ):
                resolve_automatic_checks(
                    frozen, source({**files, path: b"unexpected input"})
                )
        extra_lock = {
            "schema_version": 1,
            "artifacts": [{**PACKAGE, "target": "roots/admin/fixture-tool"}],
        }
        with self.assertRaisesRegex(
            AutomaticChecksError, "reserved for verified setup packages"
        ):
            resolve_automatic_checks(
                frozen, source({**files, "admin/tools.lock.json": encoded(extra_lock)})
            )

        capture = {
            "cwd": ".",
            "argv": ["python", "-I", "${SOURCE}/render.py"],
            "evidence": [{"kind": "native-x11", "path": "scratch/render.png"}],
        }
        retained = append_native_visual_check(
            json.loads(encoded(frozen)), {"native_check": capture}
        )
        self.assertEqual(retained["tool_resolution"], receipt)
        candidate = source({**files, "render.py": b"# capture entrypoint"})
        self.assertEqual(
            resolve_automatic_checks(retained, candidate)["checks"],
            [*plan["checks"], capture],
        )

    def test_old_receipts_and_anticipated_inputs_still_round_trip(self):
        proposal = {
            **proposed_checks(),
            "inputs": [
                {"path": "PLAN.md", "sha256": "", "dependency": False},
                {"path": "module/artifacts.lock.json", "sha256": ""},
            ],
            "tool_requests": [{"name": "node", "version": "22.14.0"}],
        }
        base_files = {
            "PLAN.md": b"Build the module and report tests.",
            ".nvmrc": b"22.14.0",
        }
        base = source(base_files)
        packages = [PACKAGE]
        receipt = legacy_tool_receipt(base, packages)
        with self.assertRaisesRegex(
            AutomaticChecksError, "authenticated setup operation"
        ):
            with_resolved_tools(
                proposal, packages, receipt, binding={"source_digest": base.digest}
            )
        frozen = freeze_automatic_checks(
            with_resolved_tools(proposal, packages, receipt), base
        )
        self.assertEqual(frozen["inputs"][1]["sha256"], "")
        retained = json.loads(encoded(frozen))
        self.assertEqual(baseline_digest(retained), baseline_digest(frozen))
        lock = {"schema_version": 1, "artifacts": [PACKAGE]}
        candidate = source({**base_files, "module/artifacts.lock.json": encoded(lock)})
        plan = resolve_automatic_checks(retained, candidate)
        self.assertEqual(plan["checks"], proposal["checks"])
        self.assertEqual(plan["packages"], packages)

    def test_native_visual_check_can_extend_only_an_unchanged_cached_baseline(self):
        baseline = freeze_automatic_checks(
            proposed_checks(), source({"requirements.txt": b""})
        )
        proposed = deepcopy(baseline)
        proposed["inputs"].append(
            {"path": "render.py", "sha256": "", "dependency": False}
        )
        proposed["checks"].append(
            {
                "cwd": ".",
                "argv": ["python", "-I", "${SOURCE}/render.py"],
                "evidence": [{"kind": "native-x11", "path": "scratch/render.png"}],
            }
        )
        self.assertEqual(append_native_visual_check(baseline, proposed), proposed)
        self.assertEqual(append_native_visual_check(baseline, None), baseline)
        proposed["checks"][0]["argv"].append("--skip")
        with self.assertRaisesRegex(
            AutomaticChecksError, "Keep the verified Automatic baseline"
        ):
            append_native_visual_check(baseline, proposed)

    def test_only_missing_nondependency_verification_inputs_get_candidate_feedback(
        self,
    ):
        proposal = proposed_checks()
        proposal["inputs"] = [
            {"path": "requirements.txt", "sha256": "", "dependency": False},
            {"path": "verify.sh", "sha256": "", "dependency": False},
        ]
        lock = b"original dependency lock"
        for previous in ({}, {"verify.sh": b"original verification entry"}):
            with self.subTest(previous=previous):
                baseline = freeze_automatic_checks(
                    proposal, source({"requirements.txt": lock, **previous})
                )
                candidate = source({"requirements.txt": lock})
                with self.assertRaises(MissingAutomaticVerificationInputs) as error:
                    resolve_automatic_checks(
                        baseline, candidate, candidate_feedback=True
                    )
                self.assertEqual(error.exception.paths, ["verify.sh"])
                with self.assertRaisesRegex(
                    AutomaticChecksError, "Required build input is missing"
                ) as error:
                    resolve_automatic_checks(baseline, candidate)
                self.assertNotIsInstance(
                    error.exception, MissingAutomaticVerificationInputs
                )
                for other in ({}, {"requirements.txt": b"unresolved change"}):
                    with self.assertRaisesRegex(
                        AutomaticChecksError, "requirements.txt"
                    ) as error:
                        resolve_automatic_checks(
                            baseline, source(other), candidate_feedback=True
                        )
                    self.assertNotIsInstance(
                        error.exception, MissingAutomaticVerificationInputs
                    )
                    self.assertEqual(error.exception.outcome, "waiting")

    def test_plan_only_base_freezes_first_build_before_inputs_exist(self):
        proposed = proposed_checks()
        lock = "tools.lock.json"
        proposed["inputs"][0]["path"] = lock
        proposed["inputs"].append(
            {"path": "PLAN.md", "sha256": "", "dependency": False}
        )
        base = source({"PLAN.md": b"Use the tool to build and test."})
        frozen = freeze_automatic_checks(proposed, base)
        self.assertEqual(frozen["inputs"][0]["sha256"], "")
        self.assertEqual(len(frozen["inputs"][1]["sha256"]), 64)
        with self.assertRaisesRegex(
            AutomaticChecksError, "Required build input is missing"
        ):
            resolve_automatic_checks(frozen, base)
        candidate = source(
            {
                "PLAN.md": b"Use the tool to build and test.",
                lock: encoded({"schema_version": 1, "artifacts": [PACKAGE]}),
            }
        )
        plan = resolve_automatic_checks(frozen, candidate)
        self.assertEqual(plan["schema_version"], 2)
        self.assertEqual(plan["checks"], proposed["checks"])
        self.assertEqual(plan["packages"], [PACKAGE])
        self.assertTrue(all(len(lock["sha256"]) == 64 for lock in plan["locks"]))

    def test_obsolete_hash_missing_input_and_lint_only_are_blocked(self):
        proposed = proposed_checks()
        base = source({"requirements.txt": b"deps1"})
        with self.assertRaisesRegex(
            AutomaticChecksError, "Proposed input hash differs"
        ):
            freeze_automatic_checks(
                {
                    **proposed,
                    "inputs": [{"path": "requirements.txt", "sha256": "a" * 64}],
                },
                base,
            )
        frozen = freeze_automatic_checks(proposed, base)
        with self.assertRaisesRegex(
            AutomaticChecksError, "Required build input is missing"
        ) as error:
            resolve_automatic_checks(frozen, source({"other": b"no lock"}))
        self.assertEqual(error.exception.outcome, "waiting")
        with self.assertRaisesRegex(AutomaticChecksError, "JUnit"):
            freeze_automatic_checks(
                {**proposed, "checks": proposed["checks"][1:]}, base
            )

    def test_changed_lock_rejects_an_unrelated_pin_even_with_current_input_hashes(self):
        proposal, base, baseline, _ = npm_fixture()
        frozen = freeze_automatic_checks(
            proposal, source({**base, "packages.json": encoded(baseline)})
        )
        _, files, manifest, _ = npm_fixture("2.0.0")
        manifest["packages"] = baseline["packages"] + [PACKAGE]
        with self.assertRaisesRegex(
            AutomaticChecksError, "unrelated or duplicate pin"
        ) as failure:
            resolve_automatic_checks(
                frozen, source({**files, "packages.json": encoded(manifest)})
            )
        self.assertEqual(failure.exception.outcome, "waiting")

    def test_new_undeclared_lock_blocks_an_otherwise_valid_resolution(self):
        proposal, files, manifest, _ = npm_fixture()
        base = {**files, "packages.json": encoded(manifest)}
        frozen = freeze_automatic_checks(proposal, source(base))
        candidate = source({**base, "nested/module/Cargo.lock": b"version = 4\n"})
        with self.assertRaisesRegex(
            AutomaticChecksError, "exact lock inputs: nested/module/Cargo.lock"
        ):
            resolve_automatic_checks(frozen, candidate)

    def test_lock_named_code_and_documentation_are_ordinary_source_files(self):
        files = {"requirements.txt": b"deps==1"}
        frozen = freeze_automatic_checks(proposed_checks(), source(files))
        original = resolve_automatic_checks(frozen, source(files))
        changed = source(
            {**files, "lock.py": b"", "thread-lock.go": b"", "lock.md": b""}
        )
        self.assertEqual(resolve_automatic_checks(frozen, changed), original)

    def test_exact_changed_npm_resolution_preserves_the_checks(self):
        proposal, base, baseline, _ = npm_fixture()
        original_source = source({**base, "packages.json": encoded(baseline)})
        frozen = freeze_automatic_checks(proposal, original_source)
        self.assertIn(
            "watch/package.json", {entry["path"] for entry in frozen["inputs"]}
        )
        original = resolve_automatic_checks(frozen, original_source)
        _, files, manifest, checksum = npm_fixture("2.0.0")
        with self.assertRaisesRegex(
            AutomaticChecksError, "does not bind the exact input"
        ):
            resolve_automatic_checks(
                frozen, source({**files, "packages.json": encoded(baseline)})
            )
        changed = resolve_automatic_checks(
            frozen, source({**files, "packages.json": encoded(manifest)})
        )
        self.assertNotEqual(original["locks"], changed["locks"])
        self.assertEqual(
            changed["packages"], [{**manifest["packages"][0], "sha512": checksum}]
        )
        self.assertEqual(original["checks"], changed["checks"])

    def test_npm_manifest_cannot_disguise_a_stale_version_or_borrow_a_pin(self):
        proposal, files, manifest, _ = npm_fixture()
        baseline = source({**files, "packages.json": encoded(manifest)})
        frozen = freeze_automatic_checks(proposal, baseline)
        lock = "watch/package-lock.json"
        parsed = json.loads(files[lock])
        parsed["packages"][""]["dependencies"]["fixture"] = "2.0.0"
        package = json.loads(files["watch/package.json"])
        package["dependencies"]["fixture"] = "2.0.0"
        candidate = {lock: encoded(parsed), "watch/package.json": encoded(package)}
        with self.assertRaisesRegex(
            AutomaticChecksError,
            "Regenerate the npm lock for fixture at its exact declared version",
        ):
            resolve_automatic_checks(frozen, bound_npm_source(candidate, manifest))

        with self.assertRaisesRegex(AutomaticChecksError, "Bind one npm lock"):
            resolve_automatic_checks(
                frozen,
                source(
                    {
                        **files,
                        "packages.json": encoded(npm_fixture()[2]),
                        "watch/npm-shrinkwrap.json": files[lock],
                    }
                ),
            )

    def test_exact_npm_runtime_and_scoped_development_dependencies_resolve(self):
        proposal, files, manifest, _ = npm_fixture()
        frozen = freeze_automatic_checks(proposal, bound_npm_source(files, manifest))
        lock = "watch/package-lock.json"
        package_json = "watch/package.json"
        dev_name = "@fixture/verify"
        dev_url = "https://registry.npmjs.org/@fixture/verify/-/verify-1.0.0.tgz"
        declarations = json.loads(files[package_json])
        declarations["devDependencies"] = {dev_name: "1.0.0"}
        locked = json.loads(files[lock])
        locked["packages"][""] = declarations
        locked["packages"][f"node_modules/{dev_name}"] = {
            **locked["packages"]["node_modules/fixture"],
            "resolved": dev_url,
            "dev": True,
        }
        manifest["packages"].append(
            {
                **manifest["packages"][0],
                "name": dev_name,
                "url": dev_url,
                "target": "scoped-tool",
            }
        )
        candidate = bound_npm_source(
            {lock: encoded(locked), package_json: encoded(declarations)}, manifest
        )
        plan = resolve_automatic_checks(frozen, candidate)
        self.assertEqual(
            {item["name"] for item in plan["packages"]}, {"fixture", dev_name}
        )
        self.assertEqual(plan["checks"], frozen["checks"])

    def test_npm_ranges_tags_and_aliases_fail_before_package_setup(self):
        proposal, files, manifest, _ = npm_fixture()
        frozen = freeze_automatic_checks(proposal, bound_npm_source(files, manifest))
        lock = "watch/package-lock.json"
        package_json = "watch/package.json"
        for specifier in (
            "^2.0.0",
            "~1.0.0",
            "latest",
            "npm:elsewhere@1.0.0",
            "file:../dependency",
        ):
            with self.subTest(specifier=specifier):
                declarations = json.loads(files[package_json])
                declarations["dependencies"]["fixture"] = specifier
                locked = json.loads(files[lock])
                locked["packages"][""] = declarations
                candidate = bound_npm_source(
                    {lock: encoded(locked), package_json: encoded(declarations)},
                    manifest,
                )
                with self.assertRaisesRegex(
                    AutomaticChecksError, "one exact registry version"
                ) as blocked:
                    resolve_automatic_checks(frozen, candidate)
                self.assertEqual(blocked.exception.outcome, "waiting")

    def test_npm_unreachable_locked_package_cannot_authorize_a_pin(self):
        proposal, files, manifest, _ = npm_fixture()
        frozen = freeze_automatic_checks(proposal, bound_npm_source(files, manifest))
        lock = "watch/package-lock.json"
        locked = json.loads(files[lock])
        unrelated = "https://registry.npmjs.org/unrelated/-/unrelated-1.0.0.tgz"
        locked["packages"]["node_modules/unrelated"] = {
            **locked["packages"]["node_modules/fixture"],
            "resolved": unrelated,
        }
        manifest["packages"].append(
            {**manifest["packages"][0], "name": "unrelated", "url": unrelated}
        )
        candidate = bound_npm_source({**files, lock: encoded(locked)}, manifest)
        with self.assertRaisesRegex(
            AutomaticChecksError, "exactly the declared direct packages"
        ) as blocked:
            resolve_automatic_checks(frozen, candidate)
        self.assertEqual(blocked.exception.outcome, "waiting")

    def test_npm_unsupported_dependency_graphs_are_blocked(self):
        proposal, files, manifest, _ = npm_fixture()
        frozen = freeze_automatic_checks(proposal, bound_npm_source(files, manifest))
        lock = "watch/package-lock.json"
        package_json = "watch/package.json"
        for field in (
            "optionalDependencies",
            "peerDependencies",
            "workspaces",
            "overrides",
        ):
            with self.subTest(root_field=field):
                declarations = json.loads(files[package_json])
                declarations[field] = {"extra": "1.0.0"}
                locked = json.loads(files[lock])
                locked["packages"][""] = declarations
                candidate = bound_npm_source(
                    {lock: encoded(locked), package_json: encoded(declarations)},
                    manifest,
                )
                with self.assertRaisesRegex(
                    AutomaticChecksError, "direct registry dependencies only"
                ):
                    resolve_automatic_checks(frozen, candidate)
        locked = json.loads(files[lock])
        locked["packages"]["node_modules/fixture"]["dependencies"] = {"extra": "1.0.0"}
        with self.assertRaisesRegex(AutomaticChecksError, "cannot verify transitive"):
            resolve_automatic_checks(
                frozen, bound_npm_source({**files, lock: encoded(locked)}, manifest)
            )

    def test_npm_manifest_cannot_remove_the_frozen_lock_scope(self):
        proposed, files, manifest, _ = npm_fixture()
        frozen = freeze_automatic_checks(
            proposed, source({**files, "packages.json": encoded(manifest)})
        )
        manifest.update(inputs=[], packages=[])
        with self.assertRaisesRegex(
            AutomaticChecksError, "exact lock inputs: watch/package-lock.json"
        ):
            resolve_automatic_checks(
                frozen, source({**files, "packages.json": encoded(manifest)})
            )

    def test_dependency_flag_cannot_exempt_a_conventional_lock(self):
        proposed = proposed_checks()
        proposed["inputs"][0]["dependency"] = False
        frozen = freeze_automatic_checks(
            proposed, source({"requirements.txt": b"deps==1"})
        )
        with self.assertRaisesRegex(
            AutomaticChecksError, "exact lock inputs: requirements.txt"
        ):
            resolve_automatic_checks(frozen, source({"requirements.txt": b"deps==2"}))

    def test_candidate_artifact_targets_cannot_supply_or_extend_frozen_junit_tools(
        self,
    ):
        proposal = proposed_checks()
        lock = "artifacts.lock.json"
        proposal["inputs"][0]["path"] = lock
        proposal["packages"] = [{**PACKAGE, "target": "."}]
        proposal["checks"][0]["argv"].append(
            "-cp=${TOOLS}/library.jar:${TOOLS}/gradle/lib/launcher.jar"
        )
        frozen = freeze_automatic_checks(proposal, source({}))
        package = {**PACKAGE, "name": "candidate-artifact", "sha256": "b" * 64}

        for target in (".", "bin", "bin/launcher", "gradle/lib", "library.jar"):
            with self.subTest(target=target):
                candidate = source(
                    {
                        lock: encoded(
                            {
                                "schema_version": 1,
                                "artifacts": [{**package, "target": target}],
                            }
                        )
                    }
                )
                with self.assertRaisesRegex(
                    AutomaticChecksError,
                    "dedicated tools subdirectory|overlaps a frozen JUnit tool",
                ) as blocked:
                    resolve_automatic_checks(frozen, candidate)
                self.assertEqual(blocked.exception.outcome, "waiting")

        for target in (
            "bin-extra",
            "gradle-plugins",
            "library.jar.old",
            "maven",
            "npm/packages",
            "go-proxy",
        ):
            with self.subTest(target=target):
                pin = {**package, "target": target}
                candidate = source(
                    {lock: encoded({"schema_version": 1, "artifacts": [pin]})}
                )
                plan = resolve_automatic_checks(frozen, candidate)
                self.assertEqual(plan["packages"], [*proposal["packages"], pin])

    def test_candidate_npm_install_target_cannot_overlap_frozen_junit_tools(self):
        proposed, files, manifest, _ = npm_fixture()
        frozen = freeze_automatic_checks(proposed, bound_npm_source(files, manifest))
        manifest["packages"][0]["target"] = "bin/node_modules/fixture.tgz"
        with self.assertRaisesRegex(
            AutomaticChecksError, "overlaps a frozen JUnit tool"
        ):
            resolve_automatic_checks(frozen, bound_npm_source(files, manifest))

    def test_new_generic_lock_supplies_its_own_exact_closure(self):
        proposal = proposed_checks()
        proposal["inputs"] = [{"path": "PLAN.md", "sha256": "", "dependency": False}]
        base = {"PLAN.md": b"Build and verify offline."}
        frozen = freeze_automatic_checks(proposal, source(base))
        lock = "nested/build-artifacts.lock.json"
        content = encoded({"schema_version": 1, "artifacts": [PACKAGE]})
        original = source({**base, lock: content})
        candidate = resolve_automatic_checks(frozen, original)
        self.assertEqual(
            candidate["locks"],
            [{"path": "PLAN.md", "sha256": frozen["inputs"][0]["sha256"]}],
        )
        self.assertEqual(candidate["packages"], [PACKAGE])
        self.assertEqual(candidate["checks"], frozen["checks"])
        reformatted = source({**base, lock: content + b"\n"})
        self.assertNotEqual(original.digest, reformatted.digest)
        self.assertEqual(resolve_automatic_checks(frozen, reformatted), candidate)
        package = {
            **PACKAGE,
            "version": "2.0",
            "url": PACKAGE["url"].replace("v1.0", "v2.0"),
            "sha256": "b" * 64,
        }
        changed = source(
            {**base, lock: encoded({"schema_version": 1, "artifacts": [package]})}
        )
        plan = resolve_automatic_checks(frozen, changed)
        self.assertEqual(plan["packages"], [package])
        self.assertEqual(plan["locks"], candidate["locks"])
        with self.assertRaisesRegex(
            AutomaticChecksError, "Invalid exact artifact lock"
        ):
            resolve_automatic_checks(
                frozen,
                source(
                    {
                        **base,
                        lock: encoded(
                            {
                                "schema_version": 1,
                                "artifacts": [PACKAGE],
                                "ignored": "required dependency",
                            }
                        ),
                    }
                ),
            )

    def test_resolution_json_rejects_duplicate_fields(self):
        proposed = proposed_checks()
        lock = "packages.lock.json"
        proposed["inputs"][0]["path"] = lock
        frozen = freeze_automatic_checks(
            proposed, source({"PLAN.md": b"Build offline."})
        )
        candidate = source(
            {lock: b'{"schema_version":1,"artifacts":[{"bad":"first"}],"artifacts":[]}'}
        )
        with self.assertRaisesRegex(
            AutomaticChecksError, "Invalid dependency resolution JSON"
        ):
            resolve_automatic_checks(frozen, candidate)

    def test_unsafe_package_origins_block_setup(self):
        proposed = proposed_checks()
        proposed["packages"] = [
            {**PACKAGE, "url": "https://example.invalid/artifact.tar.gz"}
        ]
        with self.assertRaisesRegex(
            AutomaticChecksError, "approved artifact paths"
        ) as error:
            freeze_automatic_checks(proposed, source({"requirements.txt": b"deps1"}))
        self.assertEqual(error.exception.outcome, "waiting")

    def test_cache_reuses_frozen_project_checks_only_for_matching_inputs_and_policy(
        self,
    ):
        context = {
            "repository": {"repository_id": 1, "base_branch": "main"},
            "source": {"title": "Issue A"},
            "policy_digest": "a" * 64,
            "runtime_binding_digest": "b" * 64,
            "validation_profile": {"profile_digest": "c" * 64},
        }
        files = {"requirements.txt": b"deps1", "main.py": b"original"}
        base = source(files)
        frozen = freeze_automatic_checks(proposed_checks(), base)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            binding = cache_binding(context, base, project_id=1)
            self.assertIsNone(load_baseline(root, binding, base))
            save_baseline(root, binding, frozen)
            other_issue = deepcopy(context)
            other_issue["source"]["title"] = "Issue B"
            files["main.py"] = b"unrelated patch"
            second_source = source(files)
            self.assertEqual(
                load_baseline(
                    root,
                    cache_binding(other_issue, second_source, project_id=1),
                    second_source,
                ),
                frozen,
            )
            self.assertIsNone(load_baseline(root, {**binding, "project": 2}, base))
            self.assertIsNone(
                load_baseline(root, {**binding, "policy_digest": "d" * 64}, base)
            )
            added = source({**files, "new": b"path"})
            self.assertIsNone(
                load_baseline(root, cache_binding(context, added, project_id=1), added)
            )
            self.assertIsNone(
                load_baseline(
                    root, binding, source({**files, "requirements.txt": b"deps2"})
                )
            )


@skipUnless(find_spec("viberr_executor") is not None, "The worker package is required")
class GradleCandidatePlanTests(TestCase):
    def test_changed_gradle_dependencies_require_fresh_worker_resolution(self):
        from viberr_executor.tool_resolution_jvm import MavenArtifact

        base = source({"build.gradle": b"old dependency\n"})
        requests = [{"name": "gradle", "version": "8.14.3"}]
        proposal = proposed_checks()
        proposal.update(
            inputs=[{"path": "build.gradle", "sha256": ""}], tool_requests=requests
        )
        tools = [
            {
                **PACKAGE,
                "name": "gradle",
                "url": "https://mirrors.huaweicloud.com/gradle/gradle-8.14.3-bin.zip",
                "version": "8.14.3",
                "target": "gradle",
                "format": "zip",
                "strip_components": 1,
            }
        ]
        legacy = legacy_tool_receipt(base, tools)
        binding = {
            "operation_id": legacy["operation_id"],
            "source_digest": base.digest,
            "policy_digest": "d" * 64,
            "proposal_digest": digest(proposal),
            "worker_boot": "00000000-0000-0000-0000-000000000002",
        }
        receipt = {
            **legacy,
            **binding,
            "schema_version": 2,
            "request_digest": digest(requests),
        }
        baseline = with_resolved_tools(proposal, tools, receipt, binding=binding)
        artifact = MavenArtifact("central", "fixture/app/1.0/app-1.0.pom")
        packages = [
            {
                **PACKAGE,
                "name": artifact.name,
                "version": artifact.version,
                "url": artifact.url,
                "format": "file",
                "target": artifact.target(),
            }
        ]
        baseline["jvm_resolution"] = {
            "packages": packages,
            "packages_digest": digest(packages),
            "receipt_digest": "e" * 64,
            "operation_id": "00000000-0000-0000-0000-000000000003",
            "plan_digest": "e" * 64,
            "policy_digest": binding["policy_digest"],
            "proposal_digest": binding["proposal_digest"],
            "worker_boot": binding["worker_boot"],
            "maven_operations": [
                {
                    "operation_id": "00000000-0000-0000-0000-000000000004",
                    "receipt_digest": "e" * 64,
                }
            ],
            "source_digest": base.digest,
        }
        frozen = freeze_automatic_checks(baseline, base)
        self.assertEqual(
            resolve_automatic_checks(frozen, base)["packages"], tools + packages
        )
        with self.assertRaises(GradleResolutionRequired):
            resolve_automatic_checks(
                frozen, source({"build.gradle": b"new dependency\n"})
            )
        with self.assertRaisesRegex(AutomaticChecksError, "exact lock inputs"):
            resolve_automatic_checks(
                frozen,
                source(
                    {
                        "build.gradle": b"old dependency\n",
                        "requirements.txt": b"new unrelated input",
                    }
                ),
            )

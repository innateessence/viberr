from base64 import b64encode
from dataclasses import replace
from hashlib import sha512
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from .build_plan import BuildPlanError, NpmProject, parse_build_plan
from .contracts import digest
from .dynamic_build import plan_hosts
from .npm_locks import NpmPlatform, npm_closure, tarball_url
from .npm_setup import _unique_archives, npm_packages
from .npm_workspace import project_closure
from .tool_resolution import reviewed_tool_pins

LINUX = NpmPlatform("linux", "x64", "glibc")
CHECKSUM = "sha512-" + b64encode(sha512(b"archive").digest()).decode("ascii")


def archive(name, version="1.0.0", **extra):
    return {
        "version": version,
        "resolved": tarball_url(name, version),
        "integrity": CHECKSUM,
        **extra,
    }


def documents():
    manifest = {
        "name": "demo",
        "version": "1.0.0",
        "devDependencies": {"cli": "^1.0.0", "other": "1.0.0"},
    }
    return manifest, {
        "name": "demo",
        "version": "1.0.0",
        "lockfileVersion": 3,
        "packages": {
            "": dict(manifest),
            "node_modules/cli": archive(
                "cli",
                dependencies={"@scope/transitive": "^2.0.0"},
                optionalDependencies={"for-linux": "1.0.0", "for-mac": "1.0.0"},
            ),
            "node_modules/cli/node_modules/@scope/transitive": archive(
                "@scope/transitive", "2.0.0-beta.1"
            ),
            "node_modules/cli/node_modules/for-linux": archive(
                "for-linux", cpu=["x64"], os=["linux"], optional=True
            ),
            "node_modules/cli/node_modules/for-mac": archive(
                "for-mac", os=["darwin"], optional=True
            ),
            "node_modules/other": archive("other", dependencies={"cli": "^1.0.0"}),
            "node_modules/other/node_modules/cli": archive("cli"),
        },
    }


def parse(manifest, lock):
    return npm_closure(json.dumps(manifest).encode(), json.dumps(lock).encode(), LINUX)


class NpmLockTests(TestCase):
    def test_full_registry_closure_deduplicates_nested_releases_and_selects_platform(
        self,
    ):
        closure = parse(*documents())
        self.assertEqual(
            [item.name for item in closure.archives],
            ["@scope/transitive", "cli", "for-linux", "other"],
        )
        self.assertEqual(
            closure.platform_entries,
            (
                (
                    "node_modules/cli/node_modules/for-linux",
                    tarball_url("for-linux", "1.0.0"),
                ),
            ),
        )
        self.assertEqual(dict(closure.copies)[tarball_url("cli", "1.0.0")], 2)

    def test_a_changed_lock_has_a_different_binding(self):
        manifest, lock = documents()
        first = parse(manifest, lock)
        lock["packages"]["node_modules/cli/node_modules/@scope/transitive"] = archive(
            "@scope/transitive", "2.1.0"
        )
        second = parse(manifest, lock)
        self.assertNotEqual(first.lock_sha256, second.lock_sha256)
        self.assertEqual(second.archives[0].version, "2.1.0")

    def test_project_paths_continue_to_reject_npmrc_and_directory_symlinks(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            source.mkdir()
            project = NpmProject(
                "ui", "ui/package.json", "ui/package-lock.json", "node"
            )
            external = Path(temporary) / "external"
            external.mkdir()
            (source / "ui").symlink_to(external)
            with self.assertRaisesRegex(BuildPlanError, "regular project directory"):
                project_closure(source, project)
            (source / "ui").unlink()
            (source / "ui").mkdir()
            (source / ".npmrc").touch()
            with self.assertRaisesRegex(BuildPlanError, "without .npmrc"):
                project_closure(source, project)

    def test_hoisted_transitive_needs_a_platform_compatible_path(self):
        manifest, lock = documents()
        packages = lock["packages"]
        packages["node_modules/cli/node_modules/for-mac"]["dependencies"] = {
            "child": "1.0.0"
        }
        packages["node_modules/child"] = archive("child", optional=True)
        self.assertNotIn("child", {pin.name for pin in parse(manifest, lock).archives})
        packages["node_modules/other"]["dependencies"]["child"] = "1.0.0"
        self.assertIn("child", {pin.name for pin in parse(manifest, lock).archives})

    def test_unrelated_registry_artifacts_cannot_enter_the_closure(self):
        manifest, lock = documents()
        lock["packages"]["node_modules/unrelated"] = archive("unrelated")
        with self.assertRaisesRegex(
            BuildPlanError, "outside the declared dependency tree"
        ):
            parse(manifest, lock)

    def test_two_locks_can_share_the_same_archive_when_one_omits_libc(self):
        closure = parse(*documents())
        original = closure.archives[0]
        explicit = replace(original, constraints=((), (), ("glibc",)))
        second = replace(closure, archives=(explicit, *closure.archives[1:]))
        self.assertEqual(
            len(_unique_archives((closure, second))), len(closure.archives)
        )

    def test_rejects_bad_integrity_nonregistry_paths_and_required_platform_mismatch(
        self,
    ):
        for change, diagnostic in (
            ({"integrity": "sha512-x"}, "SHA-512"),
            ({"resolved": "https://evil.example/cli.tgz"}, "canonical registry"),
            ({"cpu": ["arm64"]}, "incompatible"),
            ({"dependencies": {"extra": "file:../../other"}}, "registry names"),
            ({"link": True}, "without links"),
        ):
            with self.subTest(change=change):
                manifest, lock = documents()
                lock["packages"]["node_modules/cli"].update(change)
                if "cpu" in change:
                    lock["packages"]["node_modules/other/node_modules/cli"].update(
                        change
                    )
                with self.assertRaisesRegex(BuildPlanError, diagnostic):
                    parse(manifest, lock)

    def test_incorrect_root_binding_and_conflicting_transitive_pin_are_rejected(self):
        manifest, lock = documents()
        with self.assertRaisesRegex(BuildPlanError, "matching its package.json"):
            parse({**manifest, "devDependencies": {"cli": "2.0.0"}}, lock)
        lock["packages"]["node_modules/other/node_modules/cli"]["integrity"] = (
            "sha512-" + b64encode(sha512(b"different").digest()).decode("ascii")
        )
        with self.assertRaisesRegex(BuildPlanError, "conflicting integrity"):
            parse(manifest, lock)

    def test_compact_plan_binds_project_inputs_without_listing_transitive_packages(
        self,
    ):
        manifest, lock = documents()
        files = {
            "ui/package.json": (0o644, json.dumps(manifest).encode()),
            "ui/package-lock.json": (0o644, json.dumps(lock).encode()),
        }
        data = {
            "schema_version": 2,
            "locks": [
                {"path": path, "sha256": digest(content)}
                for path, (_, content) in files.items()
            ],
            "packages": reviewed_tool_pins("node", "22.14.0", "ui"),
            "checks": [
                {
                    "cwd": "ui",
                    "argv": ["${TOOLS}/roots/ui/node/bin/node", "--test"],
                    "evidence": [{"kind": "junit", "path": "scratch/test.xml"}],
                }
            ],
            "npm_projects": [
                {
                    "root": "ui",
                    "manifest": "ui/package.json",
                    "lock": "ui/package-lock.json",
                    "node": "roots/ui/node",
                }
            ],
        }
        plan = parse_build_plan(data)
        self.assertEqual(len(plan.packages), 1)
        self.assertEqual(plan_hosts(plan), ["nodejs.org", "registry.npmjs.org"])
        closure = parse(manifest, lock)
        pins = {
            archive.url: [digest(archive.url.encode()), 128]
            for archive in closure.archives
        }
        self.assertEqual(len(npm_packages(plan, files, pins)), len(closure.archives))
        pins.pop(closure.archives[-1].url)
        with self.assertRaisesRegex(
            BuildPlanError, "differs from the exact project lock"
        ):
            npm_packages(plan, files, pins)
        data["npm_projects"][0]["node"] = "node"
        with self.assertRaisesRegex(BuildPlanError, "verified Node"):
            parse_build_plan(data)

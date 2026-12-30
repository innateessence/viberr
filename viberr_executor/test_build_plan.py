"""Read archived package pins with their original plan validation."""

from hashlib import sha512
import unittest
from unittest.mock import patch

from .build_plan import BuildPlanError, parse_build_plan
from .contracts import digest

LOCK = b"version=1.0\n"
PACKAGE = b"package content"


def package():
    return {
        "name": "fixture",
        "version": "1.0",
        "url": "https://repo.maven.apache.org/maven2/tool/1.0/tool.bin",
        "sha256": digest(PACKAGE),
        "size": len(PACKAGE),
        "format": "file",
        "target": "inputs/tool",
        "strip_components": 0,
    }


def plan(*packages):
    return {
        "schema_version": 1,
        "locks": [{"path": "versions.lock", "sha256": digest(LOCK)}],
        "packages": list(packages),
        "checks": [{"cwd": ".", "argv": ["./check"]}],
    }


def automatic_plan(*packages):
    data = plan(*packages)
    data["schema_version"] = 2
    data["checks"][0]["argv"] = ["${TOOLS}/fixture/test-tool"]
    data["checks"][0]["evidence"] = [{"kind": "junit", "path": "source/results.xml"}]
    return data


class BuildPlanTests(unittest.TestCase):
    def test_archived_plan_keeps_exact_lock_identity_and_rejects_duplicates(self):
        raw = plan(package())
        (lock,) = parse_build_plan(raw).locks
        self.assertEqual(lock.path, "versions.lock")
        self.assertEqual(lock.sha256, digest(LOCK))
        raw["locks"].append(dict(raw["locks"][0]))
        with self.assertRaisesRegex(BuildPlanError, "Duplicate build lock"):
            parse_build_plan(raw)

    def test_only_version_two_accepts_a_canonical_additional_sha512_digest(self):
        integrity = sha512(PACKAGE).hexdigest()
        pinned = {**package(), "sha512": integrity}
        with self.assertRaises(BuildPlanError):
            parse_build_plan(plan(pinned))
        parsed = parse_build_plan(automatic_plan(pinned))
        self.assertEqual(parsed.packages[0].sha512, integrity)
        with self.assertRaisesRegex(BuildPlanError, "exact SHA-512"):
            parse_build_plan(automatic_plan({**pinned, "sha512": integrity.upper()}))

    def test_refuses_unapproved_url_forms_and_path_prefixes(self):
        for url in (
            "http://repo.maven.apache.org/maven2/x",
            "https://repo.maven.apache.org/maven2/x?token=example",
            "https://repo.maven.apache.org/maven2/x#fragment",
            "https://repo.maven.apache.org/maven2/%2e%2e/",
            "https://repo.maven.apache.org/maven2/../x",
            "https://repo.maven.apache.org/maven2-other/x",
            "https://name:password@repo.maven.apache.org/maven2/x",
            "https://repo.maven.apache.org:443/maven2/x",
            "https://registry.npmjs.org/-/user/test",
            "https://proxy.golang.org/sumdb/sum.golang.org/supported",
        ):
            with (
                self.subTest(url=url),
                self.assertRaisesRegex(BuildPlanError, "artifact paths"),
            ):
                parse_build_plan(plan(dict(package(), url=url)))

    def test_refuses_unbounded_or_unsafe_values(self):
        for changes in (
            {"target": "../../outside"},
            {"target": "/outside"},
            {"target": "a/./b"},
            {"size": True},
            {"size": 2**32},
            {"strip_components": 9},
            {"format": "shell"},
            {"sha256": "unlocked"},
        ):
            with self.subTest(changes=changes), self.assertRaises(BuildPlanError):
                parse_build_plan(plan(dict(package(), **changes)))
        for check in (
            {"cwd": "../escape", "argv": ["check"]},
            {"cwd": ".", "argv": ["/outside"]},
            {"cwd": ".", "argv": ["check", "$" + "{UNKNOWN}"]},
            {
                "cwd": ".",
                "argv": ["check"],
                "env": {"HTTPS_PROXY": "https://example.com"},
            },
        ):
            with self.subTest(check=check), self.assertRaises(BuildPlanError):
                parse_build_plan(dict(plan(package()), checks=[check]))
        with (
            patch("viberr_executor.build_plan.MAX_PLAN_BYTES", 100),
            self.assertRaisesRegex(BuildPlanError, "byte limit"),
        ):
            parse_build_plan(plan(package()))

    def test_multiple_versions_may_reference_same_bytes(self):
        first = package()
        second = dict(first, version="2.0", target="inputs/tool2")
        self.assertEqual(len(parse_build_plan(plan(first, second)).packages), 2)
        with self.assertRaisesRegex(BuildPlanError, "conflicting byte counts"):
            parse_build_plan(plan(first, dict(second, size=first["size"] + 1)))

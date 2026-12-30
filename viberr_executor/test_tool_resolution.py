"""Exact publisher inputs and protected worker tool resolution evidence."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from .automatic_evidence import EvidenceError
from .automatic_task import verify_junit_tool
from .build_downloads import PackageError, transfer
from .build_plan import parse_packages
from .compact_profiles import profiles
from .contracts import Rejected, canonical, digest
from .dynamic_build import BuildWaiting
from .tool_resolution import (
    TOOL_RESOLUTION_PROFILE_ID,
    TOOL_RESOLUTION_SCHEMA,
    ToolUnavailable,
    automatic_environment,
    catalog_digest,
    check_tool_resolution_context,
    package_pin,
    parse_tool_requests,
    publisher_pin,
    reviewed_packages,
    tool_resolution_context,
    tool_resolution_hosts,
    validate_resolved_pins,
    validate_tool_resolution,
)
from .tool_resolution_task import (
    go_archive,
    node_checksum,
    publisher_metadata,
    resolve_pins,
)


class ToolResolutionTests(unittest.TestCase):
    def test_context_holds_only_exact_requests_and_junit_launchers(self):
        requests = [
            {"name": "node", "version": "22.15.0"},
            {"name": "android", "version": "4.1.3"},
            {"name": "corretto", "version": "11.0.28.6.1"},
        ]
        binding = "b" * 64
        context = tool_resolution_context(
            requests, binding, junit_tools=["node/bin/node", "jdk/bin/java"]
        )
        self.assertEqual(check_tool_resolution_context(context, binding), context)
        self.assertEqual(
            [row["name"] for row in context["requests"]],
            ["android", "corretto", "node"],
        )
        self.assertEqual(context["junit_tools"], ["jdk/bin/java", "node/bin/node"])
        self.assertEqual(
            tool_resolution_hosts(requests),
            [
                "corretto.aws",
                "deb.debian.org",
                "dl.google.com",
                "mirrors.huaweicloud.com",
                "nodejs.org",
                "repo.maven.apache.org",
            ],
        )
        with self.assertRaisesRegex(Rejected, "worker binding"):
            check_tool_resolution_context(context, "a" * 64)
        with self.assertRaises(Rejected):
            check_tool_resolution_context(
                {**context, "url": "https://go.dev/"}, binding
            )

    def test_unsafe_or_unsupported_requests_are_rejected(self):
        request = {"name": "node", "version": "22.15.0"}
        for malformed in (
            [{**request, "url": "https://nodejs.org/"}],
            [{**request, "version": "../22.15.0"}],
            [{**request, "version": "latest"}],
            [request, {**request, "version": "22.16.0"}],
            [],
        ):
            with self.subTest(malformed=malformed), self.assertRaises(Rejected):
                parse_tool_requests(malformed)
        with self.assertRaisesRegex(ToolUnavailable, "android 99.0.1"):
            parse_tool_requests([{"name": "android", "version": "99.0.1"}])
        with self.assertRaises(Rejected):
            tool_resolution_context([request], "b" * 64, junit_tools=["../node"])

    def test_resolution_result_rejects_pin_scope_version_and_byte_changes(self):
        requests = [{"name": "node", "version": "22.15.0"}]
        pin = publisher_pin("node", "22.15.0", "b" * 64, 37123)
        report = {
            "schema_version": TOOL_RESOLUTION_SCHEMA,
            "packages": [pin],
            "catalog_digest": catalog_digest(),
            "downloaded_bytes": pin["size"],
            "requests": requests,
            "junit_tools": ["node/bin/node"],
        }
        self.assertEqual(
            validate_tool_resolution(report, requests, junit_tools=["node/bin/node"]),
            [pin],
        )
        for change in (
            {"schema_version": True},
            {"packages": [{**pin, "url": pin["url"].replace("22.15.0", "22.16.0")}]},
            {"packages": [{**pin, "target": "jdk"}]},
            {"downloaded_bytes": 37124},
            {"junit_tools": []},
            {"requests": [{"name": "go", "version": "1.24.11"}]},
        ):
            with self.subTest(change=change), self.assertRaises(Rejected):
                validate_tool_resolution(
                    {**report, **change}, requests, junit_tools=["node/bin/node"]
                )

    def test_reviewed_android_and_kotlin_metadata_has_fixed_pins(self):
        catalog = reviewed_packages()
        android = catalog["android", "4.1.3"]
        kotlin = catalog["kotlin", "1.4.32"]
        self.assertEqual(len(kotlin), 7)
        self.assertIn("gradle", {package.name for package in android})
        self.assertGreater(len(android), 170)
        self.assertTrue(
            all(package.target.startswith("compiler/") for package in kotlin)
        )
        for release in (android, kotlin):
            self.assertEqual(
                parse_packages([package_pin(package) for package in release]), release
            )

    def test_identical_builtin_releases_share_one_publisher_pin_across_roots(self):
        for name, version in (("node", "22.15.0"), ("go", "1.25.2")):
            with self.subTest(name=name), TemporaryDirectory() as directory:
                requests = [
                    {"name": name, "version": version, "root": "first"},
                    {"name": name, "version": version, "root": "second"},
                ]
                token = "a" * 48
                with patch(
                    "viberr_executor.tool_resolution_task.publisher_metadata",
                    return_value=("b" * 64, 893),
                ) as metadata:
                    pins = resolve_pins(
                        requests,
                        Path(directory),
                        f"http://grant:{token}@172.17.0.42:3128",
                    )
                metadata.assert_called_once_with(name, version, ("172.17.0.42", token))
                self.assertEqual(
                    [pin["target"] for pin in pins],
                    [f"roots/first/{name}", f"roots/second/{name}"],
                )
                self.assertEqual(
                    validate_resolved_pins(pins, requests), parse_packages(pins)
                )
                for changes in (
                    {"sha256": "c" * 64},
                    {"sha256": "c" * 64, "size": 899},
                ):
                    with (
                        self.subTest(changes=changes),
                        self.assertRaisesRegex(Rejected, "conflicting pins"),
                    ):
                        validate_resolved_pins(
                            [pins[0], {**pins[1], **changes}], requests
                        )

    def test_environment_identity_survives_image_rebuild_and_detects_policy_changes(
        self,
    ):
        installed, _ = profiles("sha256:" + "b" * 64, "a" * 64)
        registry = {profile.profile_id: profile for profile in installed}
        identity = automatic_environment(registry)
        rebuilt = {
            key: replace(profile, image="sha256:" + "c" * 64)
            for key, profile in registry.items()
        }
        self.assertEqual(automatic_environment(rebuilt), identity)
        resolver = registry[TOOL_RESOLUTION_PROFILE_ID]
        rebuilt[TOOL_RESOLUTION_PROFILE_ID] = replace(resolver, version=2)
        self.assertNotEqual(automatic_environment(rebuilt), identity)


class ReleaseMetadataTests(unittest.TestCase):
    def test_node_metadata_is_the_exact_release_archive(self):
        ver = "22.15.0"
        filename = f"node-v{ver}-linux-x64.tar.xz"
        checksum = "e" * 64
        row = f"{checksum}  {filename}\n".encode()
        self.assertEqual(node_checksum(row, filename), checksum)
        for malformed in (
            row * 2,
            b"bad " + filename.encode(),
            b"",
            row.replace(b"linux-x64", b"linux-arm64"),
        ):
            with self.assertRaises(ToolUnavailable):
                node_checksum(malformed, filename)
        with patch(
            "viberr_executor.tool_resolution_task._metadata", return_value=row
        ) as get:
            with patch(
                "viberr_executor.tool_resolution_task.publisher_response"
            ) as head:
                head.return_value.__enter__.return_value.getheader.return_value = (
                    "30000000"
                )
                self.assertEqual(
                    publisher_metadata("node", ver, ("proxy", "grant")),
                    (checksum, 30000000),
                )
                get.assert_called_once_with(
                    ("proxy", "grant"),
                    "nodejs.org",
                    f"/dist/v{ver}/SHASUMS256.txt",
                    65536,
                )
                head.assert_called_once_with(
                    ("proxy", "grant"), "nodejs.org", f"/dist/v{ver}/{filename}", "HEAD"
                )

    def test_go_metadata_requires_one_matching_linux_amd64_archive(self):
        version = "1.25.2"
        filename = f"go{version}.linux-amd64.tar.gz"
        checksum = "4" * 64
        row = {
            "filename": filename,
            "sha256": checksum,
            "size": 2877,
            "version": "go" + version,
            "os": "linux",
            "arch": "amd64",
            "kind": "archive",
            "url": "https://invalid.example/object",
        }
        release = {"version": "go" + version, "files": [row]}
        self.assertEqual(
            go_archive(canonical([release]), version, filename), (checksum, 2877)
        )
        for changed in (
            {"size": True},
            {"sha256": "bad"},
            {"arch": "arm64"},
            {"os": "darwin"},
        ):
            with self.subTest(changed=changed), self.assertRaises(ToolUnavailable):
                malformed = {**release, "files": [{**row, **changed}]}
                go_archive(json.dumps([malformed]).encode(), version, filename)
        with self.assertRaises(ToolUnavailable):
            go_archive(canonical([release, release]), version, filename)

    def test_matched_metadata_does_not_accept_modified_archive_bytes(self):
        from io import BytesIO

        body = b"published release"
        pin = publisher_pin("node", "22.15.0", digest(body), len(body))
        (package,) = parse_packages([pin])
        transfer(BytesIO(body), package)
        for content in (body + b"x", body[:-1], b"x" + body[1:]):
            with self.assertRaises(PackageError):
                transfer(BytesIO(content), package)

    def test_junit_materialization_rejects_missing_linked_and_non_native_launchers(
        self,
    ):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as root:
            root = Path(root)
            path = root / "tools" / "node" / "bin" / "node"
            path.parent.mkdir(parents=True)
            launcher = "${TOOLS}/node/bin/node"
            with self.assertRaises(BuildWaiting):
                verify_junit_tool(root, launcher, sealed=False)
            path.write_bytes(b"#!/bin/sh\n")
            path.chmod(0o700)
            with self.assertRaises(EvidenceError):
                verify_junit_tool(root, launcher, sealed=False)
            path.unlink()
            path.symlink_to("/bin/sh")
            with self.assertRaises(EvidenceError):
                verify_junit_tool(root, launcher, sealed=False)

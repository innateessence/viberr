"""Exercise registry discovery, scoped acquisition and archive verification."""

from base64 import b64encode
from copy import deepcopy
from dataclasses import replace
import hashlib
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from .build_downloads import DownloadExit, PackageError
from .build_packages import materialize_packages
from .build_plan import MAX_PACKAGE_BYTES, BuildPlan, parse_packages
from .contracts import Rejected, canonical, digest
from .tool_resolution import (
    npm_tool_pin,
    parse_tool_requests,
    tool_resolution_context,
    tool_resolution_hosts,
    validate_resolved_pins,
)
from .tool_resolution_npm import (
    NPM_ORIGIN,
    NpmLock,
    npm_release,
    npm_tarball_url,
    stage_npm_release,
    verify_npm_manifest,
)
from .tool_resolution_task import (
    TOOL_METADATA_EXIT,
    TOOL_RELEASE_MISSING_EXIT,
    read_resolved_pins,
    run,
)

NAME = "@fixture/new-cli"
METADATA = "/@fixture%2Fnew-cli"
ENDPOINT = ("172.17.0.42", "a" * 48)
REQUEST = {"name": f"npm:{NAME}", "version": "^1.2.0", "root": "web"}


class Response(BytesIO):
    def __init__(self, body, *, status=200, headers=None):
        super().__init__(body)
        self.status = status
        self.headers = {"Content-Length": str(len(body)), **(headers or {})}
        self.chunked = False

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


def cli_archive(version, *, name=NAME, extra=None):
    contents = {
        "package/package.json": canonical(
            {
                "name": name,
                "version": version,
                "bin": {"new-cli": "bin/cli.js"},
                "scripts": {"install": "echo running install"},
            }
        ),
        "package/bin/cli.js": b'console.log("fixture CLI");\n',
    }
    contents.update(extra or {})
    output = BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for path, body in contents.items():
            entry = tarfile.TarInfo(path)
            entry.size = len(body)
            entry.mode = 0o755 if path.endswith(".js") else 0o644
            archive.addfile(entry, BytesIO(body))
    return output.getvalue()


def chunked_response(body, terminator, *, size=None):
    socket = MagicMock()
    socket.makefile.return_value = BytesIO(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        + f"{len(body) if size is None else size:x}\r\n".encode("ascii")
        + body
        + terminator
    )
    response = HTTPResponse(socket)
    response.begin()
    return response


class NpmRequestTests(unittest.TestCase):
    def test_request_contract_limits_registry_identities_and_installed_paths(self):
        requests = [
            REQUEST,
            {"name": "node", "version": "22.14.0", "root": "."},
            {"name": f"npm:{NAME}", "version": "~1.2.0", "root": "tools/ci"},
        ]
        self.assertEqual(
            parse_tool_requests(requests),
            [
                {"name": "node", "version": "22.14.0"},
                requests[2],
                REQUEST,
            ],
        )
        self.assertEqual(
            tool_resolution_hosts(requests), ["nodejs.org", "registry.npmjs.org"]
        )
        for changes in (
            {"name": "npm:@fixture%2Fnew-cli"},
            {"name": "npm:@fixture/../new-cli"},
            {"name": "npm:new-cli?x"},
            {"name": "npm:other/new-cli"},
            {"name": "npm:Foo"},
            {"name": "npm:" + "x" * 129},
            {"version": "latest"},
            {"version": "^~1.2.0"},
            {"version": "1.2.0-rc.0"},
            {"version": "1.2.0+build"},
            {"version": "^1.2"},
            {"version": "01.2.0"},
            {"root": ".git/config"},
            {"root": "../web"},
            {"root": "web//test"},
            {"url": "https://registry.npmjs.org/"},
            {"sha512": "a" * 128},
        ):
            with self.subTest(changes=changes), self.assertRaises(Rejected):
                parse_tool_requests([{**REQUEST, **changes}])
        with self.assertRaises(Rejected):
            parse_tool_requests([REQUEST, {**REQUEST, "version": "1.2.0"}])

    def test_pins_are_bound_to_the_original_request_and_one_release_integrity(self):
        pin = npm_tool_pin(NAME, "1.2.1", "a" * 64, "b" * 128, 892, root="web")
        self.assertEqual(
            validate_resolved_pins([pin], [REQUEST]), parse_packages([pin])
        )
        for changes in (
            {"version": "2.0.0"},
            {"target": f"roots/other/npm/{NAME}"},
            {"url": npm_tarball_url(NAME, "1.2.2")},
            {"name": "other"},
            {"strip_components": 0},
        ):
            with self.subTest(changes=changes), self.assertRaises(Rejected):
                validate_resolved_pins([{**pin, **changes}], [REQUEST])
        no_integrity = dict(pin)
        del no_integrity["sha512"]
        with self.assertRaises(Rejected):
            validate_resolved_pins([no_integrity], [REQUEST])
        other = {**pin, "target": f"roots/site/npm/{NAME}", "sha256": "c" * 64}
        with self.assertRaisesRegex(Rejected, "conflicting pins"):
            validate_resolved_pins([other, pin], [{**REQUEST, "root": "site"}, REQUEST])

    def test_requests_reject_overlapping_install_paths_across_roots(self):
        root = f"web/npm/{NAME}"
        requests = [
            REQUEST,
            {"name": "npm:other-cli", "version": "2.3.0", "root": root},
        ]
        with self.assertRaisesRegex(Rejected, "overlap across project roots"):
            parse_tool_requests(requests)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root / "packages"
        self.directory.mkdir()
        self.context_path = self.root / "context.json"
        self.env = {
            "VIBERR_PHASE": "setup",
            "HTTPS_PROXY": f"http://grant:{ENDPOINT[1]}@{ENDPOINT[0]}:3128",
            "VIBERR_CONTEXT": str(self.context_path),
            "VIBERR_BUILD_PACKAGES": str(self.directory),
        }
        self.connection = self.enterContext(
            patch("viberr_executor.build_downloads.HTTPSConnection")
        )
        self.enterContext(
            patch("viberr_executor.tool_resolution_task.os.getuid", return_value=1000)
        )
        self.enterContext(patch("builtins.print"))
        self.records = {}
        self.replies = {}
        self.requests = []
        self.add_version("1.2.1")
        self.add_version("1.3.0")
        self.add_version("1.3.1-rc.0")
        self.add_version("2.0.0")
        self.refresh_index()
        session = MagicMock()
        self.connection.return_value = session
        session.request.side_effect = (
            lambda method, path, *, headers: self.requests.append(
                (method, path, headers)
            )
        )
        session.getresponse.side_effect = self.response

    def response(self):
        method, path, _ = self.requests[-1]
        return Response(*self.replies[method, path][0], **self.replies[method, path][1])

    def reply(self, method, path, body, **kwargs):
        self.replies[method, path] = ((body,), kwargs)

    def add_version(self, version, *, body=None):
        body = cli_archive(version) if body is None else body
        checksum = b64encode(hashlib.sha512(body).digest()).decode("ascii")
        url = npm_tarball_url(NAME, version)
        path = url.removeprefix(NPM_ORIGIN)
        release = {
            "name": NAME,
            "version": version,
            "dist": {"integrity": "sha512-" + checksum, "tarball": url},
        }
        self.records[version] = release
        self.reply("GET", f"{METADATA}/{version}", canonical(release))
        self.reply("GET", path, body)
        return body

    def refresh_index(self):
        self.reply(
            "GET",
            METADATA,
            canonical(
                {
                    "name": NAME,
                    "versions": self.records,
                    "dist-tags": {"latest": "2.0.0"},
                }
            ),
        )

    def setup_tools(self, requests):
        self.context_path.write_bytes(
            canonical(tool_resolution_context(requests, "b" * 64))
        )
        return run(self.env)

    def test_discovers_two_releases_and_installs_them_in_separate_roots(self):
        second = {**REQUEST, "root": "watch/tools", "version": "~1.2.0"}
        self.assertEqual(self.setup_tools([REQUEST, second]), 0)
        pins = read_resolved_pins(self.directory)
        self.assertEqual([pin["version"] for pin in pins], ["1.2.1", "1.3.0"])
        tools = self.root / "offline-tools"
        self.assertEqual(
            set(self.directory.iterdir()),
            {
                self.directory / "resolved-pins.json",
                *(self.directory / pin["sha256"] for pin in pins),
            },
        )
        packages = parse_packages(pins)
        materialize_packages(BuildPlan((), packages, (), 2), self.directory, tools)
        for package in packages:
            verify_npm_manifest(package, tools)
            self.assertTrue((tools / package.target / "bin/cli.js").is_file())
            self.assertFalse((tools / package.target / ".bin").exists())
        for pin in pins:
            self.assertEqual(
                pin["sha256"], digest((self.directory / pin["sha256"]).read_bytes())
            )
        self.assertEqual(
            [pin["target"] for pin in pins],
            [f"roots/watch/tools/npm/{NAME}", f"roots/web/npm/{NAME}"],
        )
        self.connection.return_value.set_tunnel.assert_called_with(
            "registry.npmjs.org",
            443,
            headers={
                "Proxy-Authorization": "Basic "
                + b64encode(f"grant:{ENDPOINT[1]}".encode()).decode()
            },
        )
        for method, path, headers in self.requests:
            self.assertIn(method, {"GET", "HEAD"})
            self.assertTrue(path == METADATA or path.startswith(f"/{NAME}/-/new-cli-"))
            self.assertEqual(headers["Host"], "registry.npmjs.org")
            self.assertNotIn("Proxy-Authorization", headers)
            self.assertNotIn("Authorization", headers)

    def test_exact_requests_use_the_exact_metadata_endpoint_and_accept_unknown_archive_size(
        self,
    ):
        version = "1.2.1"
        body = self.add_version(version)
        path = npm_tarball_url(NAME, version).removeprefix(NPM_ORIGIN)
        self.reply("GET", path, body, headers={"Content-Length": None})
        self.assertEqual(self.setup_tools([{**REQUEST, "version": version}]), 0)
        self.assertEqual(read_resolved_pins(self.directory)[0]["size"], len(body))
        self.assertEqual(
            [(method, path) for method, path, _ in self.requests],
            [("GET", f"{METADATA}/{version}"), ("GET", path)],
        )

    def test_agrees_with_an_existing_locked_release_and_digest(self):
        version = "1.2.1"
        body = self.add_version(version)
        lock = NpmLock(
            NAME,
            version,
            npm_tarball_url(NAME, version),
            hashlib.sha512(body).hexdigest(),
        )
        release = npm_release(NAME, "^1.2.0", ENDPOINT, lock=lock)
        self.assertEqual(release.version, version)
        self.assertEqual(
            stage_npm_release(
                release, self.directory, ENDPOINT, remaining=MAX_PACKAGE_BYTES
            ),
            (digest(body), len(body)),
        )
        self.assertEqual(self.requests[0][:2], ("GET", f"{METADATA}/{version}"))

    def test_existing_lock_rejects_invalid_identity_and_integrity_before_network_access(
        self,
    ):
        version = "1.2.1"
        lock = NpmLock(NAME, version, npm_tarball_url(NAME, version), "a" * 128)
        for changes in (
            {"name": "other"},
            {"version": "2.0.0"},
            {"url": "https://other.example/artifact.tgz"},
            {"url": f"{lock.url}?other=1"},
            {"sha512": "b" * 64},
            {"sha256": "invalid"},
            {"size": True},
            {"size": MAX_PACKAGE_BYTES + 1},
        ):
            with self.subTest(changes=changes), self.assertRaises(Rejected):
                npm_release(NAME, "^1.2.0", ENDPOINT, lock=replace(lock, **changes))
        self.connection.assert_not_called()

    def test_lock_publisher_conflict_and_optional_known_sha256_and_size(self):
        version = "1.2.1"
        body = self.add_version(version)
        lock = NpmLock(
            NAME,
            version,
            npm_tarball_url(NAME, version),
            hashlib.sha512(body).hexdigest(),
            size=len(body),
            sha256=digest(body),
        )
        release = npm_release(NAME, "^1.2.0", ENDPOINT, lock=lock)
        self.assertEqual(
            stage_npm_release(
                release, self.directory, ENDPOINT, remaining=MAX_PACKAGE_BYTES
            ),
            (digest(body), len(body)),
        )
        with self.assertRaisesRegex(Rejected, "conflicts"):
            npm_release(NAME, "^1.2.0", ENDPOINT, lock=replace(lock, sha512="a" * 128))
        release = npm_release(
            NAME, "^1.2.0", ENDPOINT, lock=replace(lock, size=len(body) + 1)
        )
        with self.assertRaisesRegex(PackageError, "byte count"):
            stage_npm_release(
                release, self.directory, ENDPOINT, remaining=MAX_PACKAGE_BYTES
            )
        release = npm_release(
            NAME, "^1.2.0", ENDPOINT, lock=replace(lock, sha256="a" * 64)
        )
        with self.assertRaisesRegex(PackageError, "SHA-256"):
            stage_npm_release(
                release, self.directory, ENDPOINT, remaining=MAX_PACKAGE_BYTES
            )

    def test_chunked_metadata_rejects_a_complete_json_payload_without_a_zero_chunk(
        self,
    ):
        version = "1.2.1"
        content = canonical(self.records[version])
        self.connection.return_value.getresponse.side_effect = None
        self.connection.return_value.getresponse.return_value = chunked_response(
            content, b"\r\n"
        )
        self.assertEqual(
            self.setup_tools([{**REQUEST, "version": version}]), TOOL_METADATA_EXIT
        )
        self.assertFalse(list(self.directory.iterdir()))

    def test_chunked_archive_requires_the_zero_chunk_and_the_complete_payload(self):
        version = "1.2.1"
        body = self.add_version(version)
        path = npm_tarball_url(NAME, version).removeprefix(NPM_ORIGIN)
        exact = {**REQUEST, "version": version}

        for payload, terminator, exit_code in (
            (body[:-1], b"", DownloadExit.UNAVAILABLE),
            (body, b"\r\n", DownloadExit.UNAVAILABLE),
            (body, b"\r\n0\r\n", 0),
        ):
            with self.subTest(received=len(payload), terminator=terminator):
                self.connection.return_value.getresponse.side_effect = lambda: (
                    chunked_response(payload, terminator, size=len(body))
                    if self.requests[-1][1] == path
                    else self.response()
                )
                self.assertEqual(self.setup_tools([exact]), exit_code)
                if exit_code:
                    self.assertFalse(list(self.directory.iterdir()))

    def test_rejects_registry_redirects_bad_metadata_and_oversize_artifacts(self):
        version = "1.2.1"
        path = npm_tarball_url(NAME, version).removeprefix(NPM_ORIGIN)
        exact = {**REQUEST, "version": version}
        for malformed in (
            {"tarball": "https://unapproved.example/new-cli.tgz"},
            {"tarball": f"{NPM_ORIGIN}/unrelated/-/unrelated-1.2.1.tgz"},
            {"tarball": f"{NPM_ORIGIN}{path}?other=1"},
            {"integrity": "sha1-aabb"},
        ):
            with self.subTest(malformed=malformed):
                release = deepcopy(self.records[version])
                release["dist"].update(malformed)
                self.reply("GET", f"{METADATA}/{version}", canonical(release))
                self.assertEqual(self.setup_tools([exact]), TOOL_METADATA_EXIT)
        self.reply(
            "GET", f"{METADATA}/{version}", b"", status=302, headers={"Location": path}
        )
        self.assertEqual(self.setup_tools([exact]), TOOL_METADATA_EXIT)
        self.reply(
            "GET",
            f"{METADATA}/{version}",
            canonical(self.records[version]),
            headers={"Content-Length": "8192"},
        )
        self.assertEqual(self.setup_tools([exact]), TOOL_METADATA_EXIT)
        self.assertEqual(
            {path for _, path, _ in self.requests}, {f"{METADATA}/{version}"}
        )
        self.reply("GET", f"{METADATA}/{version}", canonical(self.records[version]))
        self.reply(
            "GET", path, b"", headers={"Content-Length": str(MAX_PACKAGE_BYTES + 1)}
        )
        self.assertEqual(self.setup_tools([exact]), DownloadExit.INTEGRITY)
        self.assertFalse(list(self.directory.iterdir()))

    def test_stops_unknown_size_archive_at_the_remaining_budget(self):
        version = "1.2.1"
        path = npm_tarball_url(NAME, version).removeprefix(NPM_ORIGIN)
        self.reply(
            "GET", path, self.add_version(version), headers={"Content-Length": None}
        )
        with patch("viberr_executor.tool_resolution_task.MAX_DOWNLOAD_BYTES", 1):
            self.assertEqual(
                self.setup_tools([{**REQUEST, "version": version}]),
                DownloadExit.INTEGRITY,
            )
        self.assertEqual([method for method, _, _ in self.requests], ["GET", "GET"])
        self.assertFalse(list(self.directory.iterdir()))

    def test_rejects_tampering_and_partial_archive_responses(self):
        version = "1.2.1"
        path = npm_tarball_url(NAME, version).removeprefix(NPM_ORIGIN)
        body = self.add_version(version)
        for content, headers in (
            (body[:-1] + b"x", {}),
            (body[:-1], {"Content-Length": str(len(body))}),
            (body, {"Content-Range": f"bytes 0-{len(body) - 1}/{len(body)}"}),
            (body, {"Transfer-Encoding": "chunked"}),
        ):
            with self.subTest(headers=headers):
                self.reply("GET", path, content, headers=headers)
                self.assertEqual(
                    self.setup_tools([{**REQUEST, "version": version}]),
                    DownloadExit.INTEGRITY,
                )
                self.assertFalse(list(self.directory.iterdir()))

    def test_rejects_unsafe_archive_paths_and_mismatched_package_identity(self):
        version = "1.2.1"
        for number, body in enumerate(
            (
                cli_archive(version, name="imposter"),
                cli_archive(version, extra={"package/../escape": b"x"}),
            )
        ):
            with self.subTest(number=number):
                self.directory = self.root / str(number)
                self.directory.mkdir()
                self.env["VIBERR_BUILD_PACKAGES"] = str(self.directory)
                self.add_version(version, body=body)
                self.assertEqual(self.setup_tools([{**REQUEST, "version": version}]), 0)
                packages = parse_packages(read_resolved_pins(self.directory))
                tools = self.root / f"offline-{number}"
                with self.assertRaises(PackageError):
                    materialize_packages(
                        BuildPlan((), packages, (), 2), self.directory, tools
                    )
                    verify_npm_manifest(packages[0], tools)
                self.assertFalse((self.directory / "escape").exists())

    def test_missing_release_has_a_distinct_setup_exit(self):
        version = "1.2.1"
        self.reply("GET", f"{METADATA}/{version}", b"", status=404)
        self.assertEqual(
            self.setup_tools([{**REQUEST, "version": version}]),
            TOOL_RELEASE_MISSING_EXIT,
        )
        self.assertEqual(
            self.setup_tools([{**REQUEST, "version": "^9.9.9"}]),
            TOOL_RELEASE_MISSING_EXIT,
        )
        self.reply("GET", f"{METADATA}/{version}", b"{}")
        self.assertEqual(
            self.setup_tools([{**REQUEST, "version": version}]), TOOL_METADATA_EXIT
        )

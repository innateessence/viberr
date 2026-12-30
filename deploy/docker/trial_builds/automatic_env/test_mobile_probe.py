import hashlib
import json
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from . import android_probe, zepp


class DownloadResponse(BytesIO):
    def __init__(self, body: bytes, length: int):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Length"] = str(length)


class ZeppProbeTests(unittest.TestCase):
    def test_linux_fetched_lock_closure_is_stable(self) -> None:
        result: dict[str, object] = {}
        packages = zepp.blobs(Path(__file__).with_name("zepp"), result)
        self.assertEqual(len(packages), 706)
        self.assertEqual(result["first_plan_limit"], "package_count")
        self.assertFalse(any("qjsc-darwin" in package.url for package in packages))
        self.assertTrue(any("qjsc-linux-x64" in package.url for package in packages))

    def test_platform_selectors_handle_exclusions(self) -> None:
        self.assertTrue(zepp.allows(["!darwin"], "linux"))
        self.assertFalse(zepp.allows(["!linux", "any"], "linux"))
        self.assertFalse(zepp.allows(["darwin", "win32"], "linux"))

    def test_only_canonical_npm_archive_for_locked_name_and_version_is_allowed(
        self,
    ) -> None:
        canonical = "https://registry.npmjs.org/@scope/tools/-/tools-1.2.3.tgz"
        invalid = (
            canonical + "?download=1",
            canonical.replace("1.2.3.tgz", "1.2.4.tgz"),
            canonical.replace("tools/-/", "other/-/"),
            canonical.replace("registry.npmjs.org", "npm.example"),
            canonical.replace("@scope/tools", "@scope%2ftools"),
        )
        entry = {"version": "1.2.3", "integrity": "sha512-" + "A" * 86 + "=="}
        with TemporaryDirectory() as directory:
            path = Path(directory)
            for resolved in (canonical, *invalid):
                with self.subTest(resolved=resolved):
                    (path / "package-lock.json").write_text(
                        json.dumps(
                            {
                                "packages": {
                                    "node_modules/a/node_modules/@scope/tools": {
                                        **entry,
                                        "resolved": resolved,
                                    }
                                }
                            }
                        )
                    )
                    if resolved == canonical:
                        self.assertEqual(zepp.blobs(path, {})[-1].url, canonical)
                    else:
                        with self.assertRaisesRegex(
                            ValueError, "Unexpected npm artifact URL"
                        ):
                            zepp.blobs(path, {})

    def test_cumulative_download_cap_rejects_before_reading_body(self) -> None:
        data = b"abc"
        first = zepp.Blob(
            "https://registry.npmjs.org/a/-/a-1.0.0.tgz",
            "sha256",
            hashlib.sha256(data).hexdigest(),
        )
        second = zepp.Blob(
            "https://registry.npmjs.org/b/-/b-1.0.0.tgz", "sha256", "0" * 64
        )
        budget = zepp.DownloadBudget(5)
        response = DownloadResponse(data, 3)
        with (
            TemporaryDirectory() as directory,
            patch.object(
                zepp, "request", side_effect=[DownloadResponse(data, 3), response]
            ),
            patch.object(
                response,
                "read",
                side_effect=AssertionError("Over-budget body was read"),
            ),
        ):
            cache = Path(directory)
            self.assertEqual(zepp.retrieve(first, cache, budget), 3)
            with self.assertRaisesRegex(ValueError, "Downloaded bytes exceed"):
                zepp.retrieve(second, cache, budget)
            self.assertTrue(budget.cancelled.is_set())
            self.assertFalse((cache / second.filename).exists())

    def test_truncated_response_is_rejected(self) -> None:
        blob = zepp.Blob(
            "https://registry.npmjs.org/a/-/a-1.0.0.tgz", "sha256", "0" * 64
        )
        with (
            TemporaryDirectory() as directory,
            patch.object(zepp, "request", return_value=DownloadResponse(b"ab", 3)),
            self.assertRaisesRegex(ValueError, "Truncated package"),
        ):
            zepp.retrieve(blob, Path(directory), zepp.DownloadBudget(3))


def write_zab(
    path: Path,
    *,
    page: str = "page/index.bin",
    page_bytes: bytes = b"compiled-code",
    declared: str = "balance.zpk",
    device_source: int = zepp.BALANCE_DEVICE_SOURCE,
    app_id: int = 1000000,
    extra_package: bool = False,
) -> None:
    version = {"code": 1, "name": "1.0.0"}
    app = {"appId": app_id, "appName": "Viberr DEMO", "version": version}
    device = BytesIO()
    with ZipFile(device, "w") as archive:
        archive.writestr("app.json", json.dumps({"app": app}))
        archive.writestr(page, page_bytes)
    container = BytesIO()
    with ZipFile(container, "w") as archive:
        archive.writestr("device.zip", device.getvalue())
    target = {
        "name": declared,
        "version": version,
        "platforms": [{"deviceSource": device_source}],
    }
    with ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"zpks": [target]}))
        archive.writestr("balance.zpk", container.getvalue())
        if extra_package:
            archive.writestr("undeclared.zpk", container.getvalue())


class ZabProbeTests(unittest.TestCase):
    def test_reads_compiled_fixture_page(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.zab"
            write_zab(path)
            result = zepp.inspect_zab(path)
            self.assertEqual(
                result["device_packages"],
                [
                    {
                        "package": "balance.zpk",
                        "page": "page/index.bin",
                        "page_bytes": len(b"compiled-code"),
                    },
                ],
            )

    def test_rejects_js_only_or_empty_compiled_page(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.zab"
            for page, page_bytes in (
                ("page/index.js", b'export default "DEMO";'),
                ("page/index.bin", b""),
            ):
                with self.subTest(page=page):
                    write_zab(path, page=page, page_bytes=page_bytes)
                    with self.assertRaisesRegex(
                        ValueError, "nonempty compiled device page"
                    ):
                        zepp.inspect_zab(path)

    def test_rejects_wrong_declared_package_and_additional_package(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.zab"
            write_zab(path, declared="other.zpk")
            with self.assertRaisesRegex(ValueError, "sole packaged device archive"):
                zepp.inspect_zab(path)
            write_zab(path, extra_package=True)
            with self.assertRaisesRegex(ValueError, "sole packaged device archive"):
                zepp.inspect_zab(path)

    def test_rejects_wrong_balance_target_or_fixture_app(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.zab"
            write_zab(path, device_source=123)
            with self.assertRaisesRegex(ValueError, "Balance fixture device"):
                zepp.inspect_zab(path)
            write_zab(path, app_id=1000001)
            with self.assertRaisesRegex(ValueError, "identity does not match"):
                zepp.inspect_zab(path)


class AndroidProbeTests(unittest.TestCase):
    def test_probe_requires_publishers_package(self) -> None:
        response = BytesIO(ElementTree.tostring(ElementTree.Element("repository")))
        with (
            patch.object(android_probe, "request", return_value=response),
            self.assertRaisesRegex(
                ValueError, "Missing published Linux x86_64 archive"
            ),
        ):
            android_probe.package_metadata(
                "repository2-3.xml", ("platforms;android-36",)
            )

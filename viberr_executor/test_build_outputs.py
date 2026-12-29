from contextlib import contextmanager
import io
import os
from pathlib import Path
import stat
from struct import pack
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from .build_downloads import read_package
from .build_outputs import (
    MAX_BUILD_OUTPUT_BYTES,
    BuildOutputError,
    parse_build_outputs,
    validate_build_output,
)
from .contracts import ArtifactRemoved, NotFound, digest
from .slot_build_outputs import STAGING_SECONDS, BuildOutputStore


SELECTION = "scratch/release.zip"


def package(members=None, *, method=ZIP_DEFLATED, comment=b""):
    source = io.BytesIO()
    with ZipFile(source, "w", compression=method) as archive:
        for name, data in (members or {"payload.txt": b"verified package"}).items():
            archive.writestr(name, data)
        archive.comment = comment
    return source.getvalue()


def malformed_utf8_package():
    content = bytearray(package())
    directory = content.index(b"PK\x01\x02")
    content[directory + 9] |= 0x08
    content[directory + 46] = 0xFF
    return bytes(content)


class BuildOutputTests(unittest.TestCase):
    def test_selection_is_exact_and_bounded(self):
        self.assertEqual(parse_build_outputs([]), ())
        selected = ["scratch/pkg-a.zip", "source/dist/a.whl", "scratch/pkg.jar"]
        self.assertEqual(parse_build_outputs(selected), tuple(selected))
        for invalid in (
            ["scratch/a.zip", "scratch/A.zip"],
            selected + ["scratch/pkg.apk"],
            "scratch/pkg.zip",
            [None],
            ["cache/pkg.zip"],
            ["scratch/../pkg.zip"],
            ["scratch/*.zip"],
            ["scratch/.hidden/pkg.zip"],
            ["scratch/.env.zip"],
            ["scratch/cache/pkg.zip"],
            ["scratch/keystore.zip"],
            ["scratch/pkg.zip/"],
            ["source/CON.zip"],
            ["scratch/private-key.zip"],
            ["scratch/ghp_" + "z" * 36 + ".zip"],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(BuildOutputError):
                parse_build_outputs(invalid)

    def test_bounded_packages_use_expected_format_markers(self):
        for path, members in (
            (SELECTION, {"payload.txt": b"package"}),
            (
                "scratch/unsigned.apk",
                {"AndroidManifest.xml": b"\x03\x00\x08\x00manifest"},
            ),
            (
                "scratch/bundle.aab",
                {
                    "BundleConfig.pb": b"bundle",
                    "base/manifest/AndroidManifest.xml": b"manifest",
                },
            ),
            (
                "scratch/core.jar",
                {
                    "META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\n",
                    "core/Item.class": b"class",
                },
            ),
            (
                "scratch/pkg-1.0-py3-none-any.whl",
                {
                    "pkg/__init__.py": b"# package",
                    "pkg-1.0.dist-info/WHEEL": b"Wheel-Version: 1.0",
                    "pkg-1.0.dist-info/METADATA": b"Version: 1.0",
                    "pkg-1.0.dist-info/RECORD": b"pkg/__init__.py,,",
                },
            ),
        ):
            with self.subTest(path=path):
                content = package(members)
                validate_build_output(path, io.BytesIO(content), len(content))
        content = package()
        for path in (
            "scratch/a.apk",
            "scratch/a.aab",
            "scratch/a.jar",
            "scratch/a.whl",
        ):
            with self.subTest(path=path), self.assertRaises(BuildOutputError):
                validate_build_output(path, io.BytesIO(content), len(content))

    def test_jar_allows_only_the_fixed_reproducible_timestamp(self):
        path = "scratch/handset.jar"
        timestamp = bytes.fromhex("55 54 05 00 01 00 a6 ce 12")
        manifest = ZipInfo("META-INF/MANIFEST.MF")
        manifest.extra = timestamp + bytes.fromhex("fe ca 00 00")
        compiled = ZipInfo("Frame.class")
        compiled.extra = timestamp
        members = {
            manifest: b"Manifest-Version: 1.0\r\n",
            compiled: b"\xca\xfe\xba\xbe",
        }
        content = package(members)
        validate_build_output(path, io.BytesIO(content), len(content))
        with self.assertRaisesRegex(BuildOutputError, "Unsupported.*extra data"):
            validate_build_output(SELECTION, io.BytesIO(content), len(content))

        # Substitute an otherwise allowed alignment field in only the local header.
        alignment = bytes.fromhex("35 d9 05 00 04 00 00 00 00")
        mismatched = content.replace(timestamp, alignment, 1)
        with self.assertRaisesRegex(BuildOutputError, "Inconsistent.*timestamp"):
            validate_build_output(path, io.BytesIO(mismatched), len(mismatched))

        for extra in (
            bytes.fromhex("55 54 05 00 01 01 a6 ce 12"),
            bytes.fromhex("55 54 06 00 01 00 a6 ce 12 00"),
            timestamp + timestamp,
        ):
            with (
                self.subTest(extra=extra),
                self.assertRaisesRegex(BuildOutputError, "Unsupported.*extra data"),
            ):
                compiled.extra = extra
                invalid = package(members)
                validate_build_output(path, io.BytesIO(invalid), len(invalid))

    def test_archives_with_private_files_links_collisions_or_nested_data_fail(self):
        linked = ZipInfo("asset")
        linked.external_attr = (stat.S_IFLNK | 0o755) << 16
        altered_extra = ZipInfo("payload.txt")
        altered_extra.extra = pack("<HH", 0xABCD, 4) + b"data"
        for members in (
            {linked: b"target"},
            {"app/.hidden": b"secret"},
            {"pkg/../../x": b"x"},
            {"pkg/id_rsa": b"key"},
            {"app/signing.jks": b"key"},
            {"app/cache/y": b"x"},
            {"pkg/secret.txt": b"credentials"},
            {"META-INF/KEY.RSA": b"signature"},
            {"pkg/nested.bin": package()},
            {"pkg/inner.jar": b"not a jar"},
            {"pkg/x": b"x", "pkg/x/y": b"y"},
            {"pkg/X": b"x", "pkg/x": b"y"},
            {"Package/a": b"a", "package/b": b"b"},
            {altered_extra: b"package"},
            {"payload": b"-----BEGIN OPENSSH PRIVATE KEY-----"},
            {"payload": b'{"api_key":"synthetic-marker-for-fixture"}'},
            {"payload": b"export APP_TOKEN=synthetic-marker-for-fixture"},
            {"ghp_" + "z" * 36 + ".txt": b"package data"},
            {"payload": b"password : short.part.with.punctuation"},
            {"payload": b"Authorization: Bearer prefix.second.third"},
            {"payload": b"service_url = postgres://demo:pass.1234@db.local/sample"},
        ):
            with (
                self.subTest(members=tuple(members)),
                self.assertRaises(BuildOutputError),
            ):
                data = package(members)
                validate_build_output(SELECTION, io.BytesIO(data), len(data))

    def test_malformed_utf8_zip_name_is_a_safe_package_rejection(self):
        content = malformed_utf8_package()
        with self.assertRaisesRegex(BuildOutputError, "Invalid build package ZIP data"):
            validate_build_output(SELECTION, io.BytesIO(content), len(content))

    def test_zip64_directory_cannot_override_the_bounded_directory(self):
        ordinary = package()
        with ZipFile(io.BytesIO(ordinary)) as archive:
            directory = archive.start_dir
        end = bytearray(ordinary[-22:])
        zip64_record = pack(
            "<4sQ2H2I4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, 1, 1, 2**63, directory
        )
        locator = pack("<4sIQI", b"PK\x06\x07", 0, len(ordinary) - len(end), 1)
        end[12:16] = pack(
            "<I",
            len(ordinary) - len(end) - directory + len(zip64_record) + len(locator),
        )
        content = ordinary[: -len(end)] + zip64_record + locator + end
        with patch("viberr_executor.build_outputs.ZipFile") as parser:
            with self.assertRaisesRegex(BuildOutputError, "ZIP64"):
                validate_build_output(SELECTION, io.BytesIO(content), len(content))
        parser.assert_not_called()

    def test_zip_parser_overflow_is_a_safe_package_rejection(self):
        content = package()
        with patch("viberr_executor.build_outputs.ZipFile", side_effect=OverflowError):
            with self.assertRaisesRegex(
                BuildOutputError, "Invalid build package ZIP data"
            ):
                validate_build_output(SELECTION, io.BytesIO(content), len(content))

    def test_rejects_untracked_bytes_metadata_and_size_changes(self):
        normal = package()
        source = io.BytesIO(normal)
        with ZipFile(source) as archive:
            directory = archive.start_dir
        extra = b"unchecked"
        end = bytearray(normal[-22:])
        end[16:20] = pack("<I", directory + len(extra))
        hidden = normal[:directory] + extra + normal[directory:-22] + end
        for data in (normal + b"trailing", hidden, package(comment=b"private")):
            with self.assertRaises(BuildOutputError):
                validate_build_output(SELECTION, io.BytesIO(data), len(data))
        for declared_size in (len(normal) + 1, MAX_BUILD_OUTPUT_BYTES + 1, True):
            with self.assertRaises(BuildOutputError):
                validate_build_output(SELECTION, io.BytesIO(normal), declared_size)
        with patch("viberr_executor.build_outputs.MAX_EXPANDED_BYTES", 1):
            with self.assertRaises(BuildOutputError):
                validate_build_output(SELECTION, io.BytesIO(normal), len(normal))

    def test_deflate_consumes_all_data_and_scans_across_read_boundaries(self):
        credential = b"local-fixture-value-kerwen"
        data = b"m" * 65528 + credential + b"n" * 65540
        for method in (ZIP_STORED, ZIP_DEFLATED):
            content = package({"payload.bin": data}, method=method)
            validate_build_output(SELECTION, io.BytesIO(content), len(content))
            with self.assertRaisesRegex(BuildOutputError, "private material"):
                validate_build_output(
                    SELECTION, io.BytesIO(content), len(content), secrets=[credential]
                )

    def test_explicit_parent_directory_may_follow_its_member(self):
        content = package({"pkg/marker.txt": b"marker", "pkg/": b""})
        validate_build_output(SELECTION, io.BytesIO(content), len(content))


class BuildOutputStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.store = BuildOutputStore(root / "store")
        self.validation = root / "validation"
        (self.validation / "scratch").mkdir(parents=True)
        self.path = self.validation / SELECTION
        self.data = package()
        self.path.write_bytes(self.data)
        self.output = {
            "path": SELECTION,
            "bytes": len(self.data),
            "sha256": digest(self.data),
        }

    def stage(self):
        self.store.stage(
            "owning-run", "owning-operation", self.validation, self.output, lambda: None
        )

    def read(self, offset=0, limit=4096):
        return self.store.read(
            "owning-run", "owning-operation", self.output, offset, limit
        )

    def test_staging_is_exact_and_disappears_on_expiry_or_restart(self):
        self.stage()
        self.path.unlink()
        self.assertEqual(self.read(2, 20), self.data[2:22])
        (saved,) = self.store.directory.glob("*/*")
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        cutoff = time.time() - STAGING_SECONDS - 1
        os.utime(saved, (cutoff, cutoff))
        with self.assertRaises(ArtifactRemoved):
            self.read()
        self.store.sweep()
        self.assertFalse(saved.exists())
        self.path.write_bytes(self.data)
        self.stage()
        BuildOutputStore(self.store.directory)
        with self.assertRaises(NotFound):
            self.read()

    def test_staging_rejects_changed_bytes_links_and_capacity_exhaustion(self):
        self.output["sha256"] = "1" * 64
        with self.assertRaisesRegex(BuildOutputError, "changed"):
            self.stage()
        self.output["sha256"] = digest(self.data)
        with patch("viberr_executor.slot_build_outputs.MAX_STAGING_BYTES", 1):
            with self.assertRaisesRegex(BuildOutputError, "full"):
                self.stage()
        copy = self.path.with_name("linked.zip")
        os.link(self.path, copy)
        with self.assertRaisesRegex(BuildOutputError, "unavailable"):
            self.stage()
        self.path.unlink()
        copy.unlink()
        self.path.symlink_to(self.path.with_name("unavailable.zip"))
        with self.assertRaisesRegex(BuildOutputError, "unavailable"):
            self.stage()
        with self.assertRaises(NotFound):
            self.read()

    def test_new_operation_supersedes_staging_for_the_same_run(self):
        self.stage()
        self.store.stage(
            "owning-run", "new-operation", self.validation, self.output, lambda: None
        )
        with self.assertRaises(NotFound):
            self.read()
        self.assertEqual(
            self.store.read("owning-run", "new-operation", self.output, 0, 4096),
            self.data,
        )

    def test_range_rejects_staged_file_changed_during_read(self):
        self.stage()

        @contextmanager
        def read_with_change(path):
            with read_package(path) as source:

                def read(size):
                    content = source.read(size)
                    info = path.stat()
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns - 1))
                    return content

                yield SimpleNamespace(read=read, seek=source.seek, fileno=source.fileno)

        with patch("viberr_executor.slot_build_outputs.read_package", read_with_change):
            with self.assertRaises(NotFound):
                self.read()

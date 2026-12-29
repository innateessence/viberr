import base64
from dataclasses import replace
import errno
import gzip
from hashlib import sha512
import io
import lzma
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import call, patch
import zipfile

from .build_downloads import DownloadExit, PackageError, download_packages
from .build_packages import materialize_packages
from .build_plan import MIB, BuildPlanError, parse_build_plan, validate_locks
from .build_task import DOWNLOAD_WAIT, _run_checks, _verify_locks, run
from .contracts import digest


LOCK = b"version=1.0\n"
PACKAGE = b"package content"
TOKEN = "grant_" + "a" * 48
PROXY = f"http://grant:{TOKEN}@172.22.0.2:3128"


def package(content=PACKAGE, *, kind="file", target="inputs/tool", strip=0):
    return {
        "name": "fixture",
        "version": "1.0",
        "url": "https://repo.maven.apache.org/maven2/tool/1.0/tool.bin",
        "sha256": digest(content),
        "size": len(content),
        "format": kind,
        "target": target,
        "strip_components": strip,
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


def tar(*members, mode="w:gz"):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode=mode) as archive:
        for name, kind, data in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.mode = 0o4755
            if kind == tarfile.REGTYPE:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            else:
                info.linkname = data
                archive.addfile(info)
    return output.getvalue()


def zip_data(name, content):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, content)
    return output.getvalue()


def deb(data):
    def ar(name, content):
        return (
            f"{name:<16}{0:<12}{0:<6}{0:<6}{0:<8}{len(content):<10}\x60\n".encode()
            + content
            + b"\n" * (len(content) % 2)
        )

    return (
        b"!<arch>\n"
        + ar("debian-binary", b"2.0\n")
        + ar("control.tar.gz", b"#!/bin/sh\nexit 77\n")
        + ar("data.tar.xz", data)
    )


class BuildPlanTests(unittest.TestCase):
    def test_binds_exact_lock_paths_and_bytes(self):
        frozen = parse_build_plan(plan(package()))
        validate_locks(frozen, {"versions.lock": (0o644, LOCK)})
        for files in ({}, {"versions.lock": (0o644, LOCK + b"\n")}):
            with self.assertRaisesRegex(BuildPlanError, "missing or changed"):
                validate_locks(frozen, files)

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


class _Response(io.BytesIO):
    status = 200

    def getheader(self, key, default=None):
        return default


class BuildDownloadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.build = parse_build_plan(plan(package()))
        mock = patch("viberr_executor.build_downloads.HTTPSConnection")
        self.connection = mock.start()
        self.addCleanup(mock.stop)

    def test_credentials_only_sent_in_connect(self):
        connection = self.connection.return_value
        connection.getresponse.return_value = _Response(PACKAGE)
        download_packages(self.build, self.directory, PROXY)
        self.connection.assert_called_once_with("172.22.0.2", 3128, timeout=45)
        authorization = base64.b64encode(f"grant:{TOKEN}".encode()).decode()
        connection.set_tunnel.assert_called_once_with(
            "repo.maven.apache.org",
            443,
            headers={"Proxy-Authorization": f"Basic {authorization}"},
        )
        connection.request.assert_called_once_with(
            "GET",
            "/maven2/tool/1.0/tool.bin",
            headers={"Host": "repo.maven.apache.org", "Accept-Encoding": "identity"},
        )
        self.assertEqual((self.directory / digest(PACKAGE)).read_bytes(), PACKAGE)
        download_packages(self.build, self.directory, PROXY)
        self.connection.assert_called_once()

    def test_rejects_absent_or_unscoped_proxy_with_a_cache_hit(self):
        (self.directory / digest(PACKAGE)).write_bytes(PACKAGE)
        for proxy in (
            "",
            "http://172.22.0.2:3128",
            f"http://grant:{TOKEN}@192.0.2.3:3130",
        ):
            with (
                self.subTest(proxy=proxy),
                self.assertRaisesRegex(PackageError, "scoped HTTPS"),
            ):
                download_packages(self.build, self.directory, proxy)
        self.connection.assert_not_called()

    def test_bad_digest_truncation_overflow_and_redirect_leave_no_artifact(self):
        redirect = _Response()
        redirect.status = 302
        for stream, message in (
            (_Response(b"X" * len(PACKAGE)), "SHA-256"),
            (_Response(PACKAGE[:-1]), "shorter"),
            (_Response(PACKAGE + b"x"), "exceeds"),
            (redirect, "HTTP 302"),
        ):
            with (
                self.subTest(message=message),
                patch("viberr_executor.build_downloads.print", create=True) as progress,
                self.assertRaisesRegex(PackageError, message),
            ):
                self.connection.return_value.getresponse.return_value = stream
                download_packages(self.build, self.directory, PROXY)
            progress.assert_not_called()
            self.assertEqual(list(self.directory.iterdir()), [])

    def test_reports_bounded_progress_for_verified_fresh_and_cached_packages(self):
        packages = [package(target=f"inputs/tool-{number}") for number in range(26)]
        build = parse_build_plan(plan(*packages))
        self.connection.return_value.getresponse.return_value = _Response(PACKAGE)
        for attempt in ("fresh", "cached"):
            with (
                self.subTest(attempt=attempt),
                patch("viberr_executor.build_downloads.print", create=True) as progress,
            ):
                download_packages(build, self.directory, PROXY)
                self.assertEqual(
                    progress.call_args_list,
                    [
                        call("Verified package 1 of 26.", flush=True),
                        call("Verified package 25 of 26.", flush=True),
                    ],
                )
        self.connection.assert_called_once()

    def test_automatic_sha512_mismatch_blocks_cold_and_warm_setup(self):
        original = package()
        wrong = parse_build_plan(
            automatic_plan(
                {**original, "sha512": sha512(b"different bytes").hexdigest()}
            )
        )
        exact = parse_build_plan(
            automatic_plan({**original, "sha512": sha512(PACKAGE).hexdigest()})
        )
        artifact = self.directory / digest(PACKAGE)
        self.connection.return_value.getresponse.return_value = _Response(PACKAGE)
        with self.assertRaisesRegex(PackageError, "SHA-512") as cold:
            download_packages(wrong, self.directory, PROXY)
        self.assertEqual(cold.exception.setup_exit, DownloadExit.INTEGRITY)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.connection.return_value.getresponse.return_value = _Response(PACKAGE)
        download_packages(exact, self.directory, PROXY)
        self.connection.reset_mock()
        with self.assertRaisesRegex(PackageError, "SHA-512") as warm:
            download_packages(wrong, self.directory, PROXY)
        self.assertEqual(warm.exception.setup_exit, DownloadExit.INTEGRITY)
        self.assertEqual(artifact.read_bytes(), PACKAGE)
        self.connection.assert_not_called()

    def test_interruption_cleans_partial_file_and_redacts_grant(self):
        class Interrupted(_Response):
            def read(self, *args):
                result = super().read(1)
                if self.tell() > 1:
                    raise OSError(TOKEN)
                return result

        self.connection.return_value.getresponse.return_value = Interrupted(PACKAGE)
        with self.assertRaisesRegex(PackageError, "interrupted") as failure:
            download_packages(self.build, self.directory, PROXY)
        self.assertNotIn(TOKEN, str(failure.exception))
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_automatic_setup_distinguishes_integrity_availability_and_storage(self):
        environment = {
            "VIBERR_PHASE": "setup",
            "VIBERR_BUILD_PLAN": "unused",
            "VIBERR_BUILD_PACKAGES": str(self.directory),
            "HTTPS_PROXY": PROXY,
        }
        for body, status, code in (
            (b"X" * len(PACKAGE), 200, DownloadExit.INTEGRITY),
            (b"", 503, DownloadExit.UNAVAILABLE),
            (PACKAGE, 200, DownloadExit.WORKSPACE),
        ):
            for version in (1, 2):
                with (
                    self.subTest(version=version, failure=code),
                    patch("viberr_executor.build_task.os.getuid", return_value=1000),
                    patch(
                        "viberr_executor.build_task._plan",
                        return_value=replace(self.build, version=version),
                    ),
                    patch("viberr_executor.build_task._verify_locks"),
                    patch(
                        "viberr_executor.build_downloads.NamedTemporaryFile",
                        wraps=tempfile.NamedTemporaryFile,
                    ) as temporary,
                ):
                    response = _Response(body)
                    response.status = status
                    self.connection.return_value.getresponse.return_value = response
                    if code == DownloadExit.WORKSPACE:
                        temporary.side_effect = OSError(errno.ENOSPC, "workspace full")
                    expected = code if version == 2 else DOWNLOAD_WAIT
                    self.assertEqual(run("download", environment), expected)
                    self.assertEqual(list(self.directory.iterdir()), [])


class BuildMaterializationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.inputs = self.directory / "inputs"
        self.inputs.mkdir()
        self.tools = self.directory / "tools"

    def stage(self, data, **kwargs):
        (self.inputs / digest(data)).write_bytes(data)
        return package(data, **kwargs)

    def test_materializes_direct_and_archive_formats_without_install_scripts(self):
        regular = ("root/lib/tool", tarfile.REGTYPE, b"data")
        link = ("root/bin/tool", tarfile.SYMTYPE, "../lib/tool")
        packages = (
            self.stage(PACKAGE),
            self.stage(tar(regular, link), kind="tar", target="toolchain", strip=1),
            self.stage(
                zip_data("part/app.jar", b"zip"), kind="zip", target="gradle", strip=1
            ),
            self.stage(
                deb(tar(regular, mode="w:xz")), kind="deb", target="sdk", strip=1
            ),
        )
        materialize_packages(parse_build_plan(plan(*packages)), self.inputs, self.tools)
        self.assertEqual((self.tools / "inputs/tool").read_bytes(), PACKAGE)
        self.assertEqual((self.tools / "toolchain/bin/tool").read_bytes(), b"data")
        self.assertTrue((self.tools / "toolchain/bin/tool").is_symlink())
        self.assertEqual(
            stat.S_IMODE((self.tools / "toolchain/lib/tool").stat().st_mode), 0o700
        )
        self.assertEqual((self.tools / "gradle/app.jar").read_bytes(), b"zip")
        self.assertEqual((self.tools / "sdk/lib/tool").read_bytes(), b"data")

    def test_rejects_traversal_and_unsafe_links_before_writing_outside(self):
        self.tools.mkdir()
        for index, member in enumerate(
            (
                ("root/../../outside", tarfile.REGTYPE, b"bad"),
                ("/outside", tarfile.REGTYPE, b"bad"),
                ("root/escape", tarfile.SYMTYPE, "../../outside"),
                ("root/escape", tarfile.SYMTYPE, "/outside"),
                ("root/hard", tarfile.LNKTYPE, "root/tool"),
                ("root/special", tarfile.FIFOTYPE, ""),
            )
        ):
            with self.subTest(member=member), self.assertRaises(PackageError):
                item = self.stage(tar(member), kind="tar", target=".", strip=1)
                materialize_packages(
                    parse_build_plan(plan(item)), self.inputs, self.tools / str(index)
                )
        self.assertFalse((self.directory / "outside").exists())

    def test_refuses_overwrite_and_symlink_parents(self):
        first = self.stage(
            tar(("lib", tarfile.SYMTYPE, "other")), kind="tar", target="."
        )
        second = self.stage(
            tar(("lib/file", tarfile.REGTYPE, b"never")), kind="tar", target="."
        )
        for number, group in enumerate(
            ((first, second), (self.stage(PACKAGE), self.stage(b"new")))
        ):
            with (
                self.subTest(group=number),
                self.assertRaisesRegex(PackageError, "crosses|overwrite"),
            ):
                self.tools.mkdir(exist_ok=True)
                materialize_packages(
                    parse_build_plan(plan(group[0], dict(group[1], name="second"))),
                    self.inputs,
                    self.tools / str(number),
                )

    def test_rechecks_hash_and_bounds_expansion(self):
        item = self.stage(zip_data("big", b"x" * 5000), kind="zip", target=".")
        build = parse_build_plan(plan(item))
        with (
            patch("viberr_executor.build_packages.MAX_EXPANDED_BYTES", 1000),
            self.assertRaisesRegex(PackageError, "expanded byte limit"),
        ):
            materialize_packages(build, self.inputs, self.tools)
        (self.inputs / item["sha256"]).write_bytes(b"x" * item["size"])
        with self.assertRaisesRegex(PackageError, "SHA-256"):
            materialize_packages(build, self.inputs, self.directory / "second")

    def test_xz_supports_a_64_mib_dictionary_with_decoder_overhead(self):
        data = tar(("file", tarfile.REGTYPE, b"locked"), mode="w")
        packed = lzma.compress(
            data,
            filters=[{"id": lzma.FILTER_LZMA2, "dict_size": 64 * MIB, "preset": 0}],
        )
        item = self.stage(packed, kind="tar", target=".")
        materialize_packages(parse_build_plan(plan(item)), self.inputs, self.tools)
        self.assertEqual((self.tools / "file").read_bytes(), b"locked")

    def test_rejects_gnu_sparse_pax_forms(self):
        forms = (
            {
                "GNU.sparse.size": "1",
                "GNU.sparse.offset": "0",
                "GNU.sparse.numbytes": "1",
            },
            {"GNU.sparse.map": "0,1"},
            {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"},
        )
        self.tools.mkdir()
        for number, fields in enumerate(forms):
            output = io.BytesIO()
            with tarfile.open(
                fileobj=output, mode="w", format=tarfile.PAX_FORMAT
            ) as archive:
                entry = tarfile.TarInfo("sparse")
                entry.pax_headers = fields
                entry.size = 2
                archive.addfile(entry, io.BytesIO(b"0\n"))
            item = self.stage(output.getvalue(), kind="tar", target=".")
            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(PackageError, "Sparse package entries"),
            ):
                materialize_packages(
                    parse_build_plan(plan(item)), self.inputs, self.tools / str(number)
                )

    def test_rejects_incomplete_tar_end_and_invalid_compression_trailer(self):
        data = tar(("valid", tarfile.REGTYPE, b"original"), mode="w")
        # The first block is a header and the second contains the file contents.
        end = 2 * tarfile.BLOCKSIZE
        compressed = gzip.compress(data)
        cases = (
            data[:end] + b"corrupt" * 100,
            data[:end] + b"short",
            data[:end],
            data[: end + tarfile.BLOCKSIZE],
            data[: end + 2 * tarfile.BLOCKSIZE] + b"unexpected",
            compressed[:-1],
            compressed[:-1] + bytes([compressed[-1] ^ 1]),
            lzma.compress(data)[:-1],
            lzma.compress(data) + b"unexpected",
        )
        self.tools.mkdir()
        for number, content in enumerate(cases):
            item = self.stage(content, kind="tar", target=".")
            with self.subTest(number=number), self.assertRaises(PackageError):
                materialize_packages(
                    parse_build_plan(plan(item)), self.inputs, self.tools / str(number)
                )

    def test_caps_local_pax_metadata(self):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w") as archive:
            entry = tarfile.TarInfo("file")
            entry.pax_headers = {"comment": "local"}
            archive.addfile(entry)
        item = self.stage(output.getvalue(), kind="tar", target=".")
        with (
            patch("viberr_executor.build_packages.MIB", 1),
            self.assertRaisesRegex(
                PackageError, "Package tar metadata exceeds its bounds"
            ),
        ):
            materialize_packages(parse_build_plan(plan(item)), self.inputs, self.tools)

    def test_rejects_global_pax_metadata(self):
        output = io.BytesIO()
        with tarfile.open(
            fileobj=output, mode="w", pax_headers={"comment": "global"}
        ) as archive:
            archive.addfile(tarfile.TarInfo("file"))
        item = self.stage(output.getvalue(), kind="tar", target=".")
        with self.assertRaisesRegex(PackageError, "Global PAX metadata is unsupported"):
            materialize_packages(parse_build_plan(plan(item)), self.inputs, self.tools)


class BuildTaskTests(unittest.TestCase):
    def test_roots_are_resolved_before_checking_lock_ancestors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            (source / "versions.lock").write_bytes(LOCK)
            work = root / "work"
            work.symlink_to(source, target_is_directory=True)
            build = parse_build_plan(plan())
            _verify_locks(build, work)
            (source / "versions.lock").unlink()
            (root / "versions.lock").write_bytes(LOCK)
            (source / "versions.lock").symlink_to(root / "versions.lock")
            with self.assertRaisesRegex(BuildPlanError, "unreadable"):
                _verify_locks(build, work)

    def test_offline_checks_have_fixed_environment_and_keep_exit_meaning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            check = {
                "cwd": "builds",
                "argv": ["./check", "$" + "{TOOLS}/bin", "literal;argument"],
            }
            build = parse_build_plan(dict(plan(), checks=[check]))
            (root / check["cwd"]).mkdir()
            with (
                patch.dict("os.environ", {"HTTPS_PROXY": PROXY, "SECRET": TOKEN}),
                patch(
                    "viberr_executor.build_task.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 4),
                ) as run,
            ):
                self.assertEqual(
                    _run_checks(build, root, root / "tools", root / "scratch"), 1
                )
            argv = run.call_args.args[0]
            self.assertEqual(
                argv, ["./check", str(root / "tools/bin"), "literal;argument"]
            )
            self.assertEqual(run.call_args.kwargs["cwd"], root / "builds")
            self.assertNotIn("HTTPS_PROXY", run.call_args.kwargs["env"])
            self.assertNotIn("SECRET", run.call_args.kwargs["env"])

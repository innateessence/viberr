from contextlib import nullcontext
from copy import deepcopy
import io
import os
from pathlib import Path
import resource
from struct import pack
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile
from zlib import compress, crc32

from .automatic_evidence import (
    MAX_ARTIFACT_BYTES,
    EvidenceError,
    _android_dex,
    inspect_output,
    native_output,
    parse_report,
    report_for,
    require_absent,
    require_passing,
    validate_report,
    verify_native_png,
)
from .build_plan import BuildPlanError, Evidence, parse_build_plan
from .contracts import Rejected, canonical, digest

GRADLE_JUNIT = b"""<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="FrameBudgetTest" tests="2" skipped="0" failures="0" errors="0">
 <properties/><testcase name="primary" classname="FrameBudgetTest"/>
 <testcase name="secondary" classname="FrameBudgetTest"/>
 <system-out><![CDATA[build diagnostics]]></system-out>
</testsuite>"""
NODE_JUNIT = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites>
 <testcase name="parses watch event" time="0.000530" classname="test" file="/tmp/verify.test.mjs"/>
 <testcase name="renders event" time="0.000063" classname="test" file="/tmp/verify.test.mjs"/>
 <!-- tests 2 -->
 <!-- suites 0 -->
 <!-- pass 2 -->
</testsuites>"""
SOURCE_DIGEST = "a" * 64
LOCK = b"pinned fixture"
JUNIT = {"kind": "junit", "path": "scratch/fresh.xml"}
TEST_ARGV = ["${TOOLS}/fixture/test-runtime", "-I", "${TOOLS}/fixture/run_tests.py"]
NATIVE_CHECK = {
    "cwd": "src",
    "argv": ["python", "-I", "${SOURCE}/src/screen.py"],
    "evidence": [{"kind": "native-x11", "path": "scratch/screen.png"}],
}


def raw_plan():
    return {
        "schema_version": 2,
        "locks": [{"path": "fixture.lock", "sha256": digest(LOCK)}],
        "packages": [],
        "checks": [{"cwd": ".", "argv": list(TEST_ARGV), "evidence": [dict(JUNIT)]}],
    }


def zip_bytes(entries):
    data = io.BytesIO()
    with ZipFile(data, "w", compression=ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return data.getvalue()


def native_png():
    def chunk(kind, content):
        return (
            pack(">I", len(content))
            + kind
            + content
            + pack(">I", crc32(kind + content))
        )

    width, height = 640, 480
    header = pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = (b"\0" + bytes.fromhex("224466") * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", compress(rows))
        + chunk(b"IEND", b"")
    )


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for name in ("source", "scratch"):
            (self.root / name).mkdir()
        self.junit = Evidence(**JUNIT)

    def write(self, entry, content):
        (self.root / entry.path).write_bytes(content)

    def test_version_one_stays_compatible_and_version_two_requires_evidence(self):
        raw = raw_plan()
        raw["schema_version"] = 1
        del raw["checks"][0]["evidence"]
        self.assertEqual(parse_build_plan(raw).checks[0].evidence, ())
        raw["schema_version"] = 2
        with self.assertRaises(BuildPlanError):
            parse_build_plan(raw)
        raw["checks"][0]["evidence"] = [{"kind": "file", "path": "scratch/file"}]
        with self.assertRaisesRegex(BuildPlanError, "JUnit"):
            parse_build_plan(raw)

    def test_unsafe_duplicate_and_excessive_inputs_are_rejected(self):
        for path in (
            "source/../outside",
            "source/*.xml",
            "/tmp/fixture",
            "tools/file",
            "source/./x",
        ):
            raw = raw_plan()
            raw["checks"][0]["evidence"][0]["path"] = path
            with self.subTest(path=path), self.assertRaises(BuildPlanError):
                parse_build_plan(raw)
        raw = raw_plan()
        raw["checks"].append(deepcopy(raw["checks"][0]))
        with self.assertRaisesRegex(BuildPlanError, "unique"):
            parse_build_plan(raw)
        del raw["checks"][1]
        raw["checks"][0]["argv"].extend(["x" * 2048] * 6)
        with self.assertRaisesRegex(BuildPlanError, "byte limit"):
            parse_build_plan(raw)

    def test_every_junit_row_requires_a_direct_pinned_test_tool(self):
        raw = raw_plan()
        raw["checks"].append(
            {
                "cwd": ".",
                "argv": ["./check.sh"],
                "evidence": [{"kind": "file", "path": "scratch/build.done"}],
            }
        )
        self.assertEqual(parse_build_plan(raw).checks[1].argv, ("./check.sh",))
        raw["checks"][1]["evidence"] = [{"kind": "junit", "path": "scratch/second.xml"}]
        for command in (
            ["./check.sh"],
            ["python", "write_xml.py"],
            ["${SOURCE}/write_xml"],
            ["${SCRATCH}/write_xml"],
            ["${TOOLS}/bin/sh", "-c", "./write_xml"],
            ["${TOOLS}/../write_xml"],
            ["${TOOLS}/bin/${SOURCE}"],
        ):
            raw["checks"][1]["argv"] = command
            with self.subTest(command=command), self.assertRaises(BuildPlanError):
                parse_build_plan(raw)

    def test_native_check_uses_a_fixed_read_only_source_entrypoint(self):
        raw = raw_plan()
        raw["checks"].append(deepcopy(NATIVE_CHECK))
        self.assertEqual(
            parse_build_plan(raw).checks[-1].evidence[0].kind, "native-x11"
        )
        for field, value in (
            ("argv", ["${SCRATCH}/renderer"]),
            ("argv", ["python", "-c", "print('screenshot')"]),
            ("argv", ["python", "-I", "${SOURCE}/../screen.py"]),
            ("evidence", [{"kind": "native-x11", "path": "source/committed.png"}]),
            (
                "evidence",
                [*NATIVE_CHECK["evidence"], {"kind": "file", "path": "scratch/other"}],
            ),
        ):
            with self.subTest(value=value), self.assertRaises(BuildPlanError):
                raw["checks"][-1] = {**NATIVE_CHECK, field: value}
                parse_build_plan(raw)
        raw["checks"][-1] = NATIVE_CHECK
        self.write(Evidence("native-x11", "scratch/screen.png"), b"copied frame")
        with self.assertRaisesRegex(EvidenceError, "worker capture"):
            inspect_output(self.root, parse_build_plan(raw).checks[-1].evidence[0])

    def test_gradle_screenshot_cannot_declare_a_protected_native_capture(self):
        raw = raw_plan()
        check = {
            "cwd": ".",
            "argv": ["${TOOLS}/gradle/bin/gradle", "testDebugUnitTest"],
        }
        raw["checks"].append(check)
        for kind, reason in (
            ("android-screenshot", "Unsupported check evidence"),
            ("native-x11", "image-owned Python launch"),
        ):
            check["evidence"] = [{"kind": kind, "path": "scratch/robolectric.png"}]
            with (
                self.subTest(kind=kind),
                self.assertRaisesRegex(BuildPlanError, reason),
            ):
                parse_build_plan(raw)

    def test_junit_accepts_native_suite_names_test_mode_and_pinned_launchers(self):
        for args in (
            [],
            ["api"],
            ["watch"],
            ["--test", "${SOURCE}/suite.test.mjs"],
            [
                "-cp",
                "${TOOLS}/gradle/lib/launcher.jar",
                "org.gradle.launcher.GradleMain",
            ],
        ):
            with self.subTest(args=args):
                raw = raw_plan()
                raw["checks"][0]["argv"] = ["${TOOLS}/bin/tool", *args]
                parse_build_plan(raw)
        for args in (
            ["-c", "inline"],
            ["--eval=inline"],
            ["-m", "source_module"],
            ["${TOOLS}/../source/write_xml.py"],
        ):
            with self.subTest(args=args), self.assertRaises(BuildPlanError):
                raw = raw_plan()
                raw["checks"][0]["argv"] = ["${TOOLS}/bin/tool", *args]
                parse_build_plan(raw)

    def test_junit_counts_actual_gradle_and_node_cases(self):
        for content in (GRADLE_JUNIT, NODE_JUNIT):
            with self.subTest(content=content[:42]):
                self.write(self.junit, content)
                output = inspect_output(self.root, self.junit)
                self.assertEqual(output["tests"], 2)
                self.assertEqual(output["skipped"], 0)
                self.assertEqual(output["sha256"], digest(content))
                require_passing(output)

    def test_junit_must_have_real_cases_and_no_all_skipped_or_failed_result(self):
        for xml, reason in (
            ('<testsuite tests="9"/>', "disagree"),
            (
                '<testsuite tests="1" skipped="1"><testcase name="a"/></testsuite>',
                "disagree",
            ),
            (
                '<testsuite><testcase name="a" status="notrun" result="skipped"/></testsuite>',
                "no tests",
            ),
            (
                '<testsuite><testcase name="a"><skipped/></testcase></testsuite>',
                "no tests",
            ),
            (
                '<testsuite><testcase name="a"><failure/></testcase></testsuite>',
                "failed tests",
            ),
            (
                '<testsuite><testcase name="a"><error/></testcase></testsuite>',
                "failed tests",
            ),
            (
                '<testsuite><testcase name="a" status="pending restart"/></testsuite>',
                "unrecognized",
            ),
            (
                '<testsuite><testcase name="a" status="passed"><skipped/></testcase></testsuite>',
                "conflicting",
            ),
            ('<!DOCTYPE testsuite [<!ENTITY a "a">]><testsuite/>', "declaration"),
        ):
            with (
                self.subTest(reason=reason),
                self.assertRaisesRegex(EvidenceError, reason),
            ):
                self.write(self.junit, xml.encode())
                require_passing(inspect_output(self.root, self.junit))

    def test_unsafe_preexisting_missing_and_large_outputs_are_rejected(self):
        require_absent(self.root, (self.junit,))
        path = self.root / self.junit.path
        with self.assertRaisesRegex(EvidenceError, "not produced"):
            inspect_output(self.root, self.junit)
        self.write(self.junit, NODE_JUNIT)
        with self.assertRaisesRegex(EvidenceError, "existed before"):
            require_absent(self.root, (self.junit,))
        os.link(path, self.root / "scratch" / "linked")
        with self.assertRaisesRegex(EvidenceError, "without links"):
            inspect_output(self.root, self.junit)
        path.unlink()
        path.symlink_to(self.root / "scratch" / "linked")
        with self.assertRaisesRegex(EvidenceError, "without links"):
            inspect_output(self.root, self.junit)
        (self.root / "source" / "alias").symlink_to(
            self.root / "scratch", target_is_directory=True
        )
        link = Evidence("junit", "source/alias/linked")
        with self.assertRaisesRegex(EvidenceError, "crosses a link"):
            require_absent(self.root, (link,))
        path.unlink()
        os.mkfifo(path)
        with self.assertRaisesRegex(EvidenceError, "regular file"):
            inspect_output(self.root, self.junit)
        path.unlink()
        file_limit, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
        limit = MAX_ARTIFACT_BYTES
        if file_limit != resource.RLIM_INFINITY:
            limit = min(limit, file_limit - 1)
        with path.open("wb") as stream:
            stream.truncate(limit + 1)
        with (
            (
                patch("viberr_executor.automatic_evidence.MAX_ARTIFACT_BYTES", limit)
                if limit < MAX_ARTIFACT_BYTES
                else nullcontext()
            ),
            self.assertRaisesRegex(EvidenceError, "bounded regular"),
        ):
            inspect_output(self.root, Evidence("file", self.junit.path))

    def test_lint_and_required_zip_entries_are_checked(self):
        lint = Evidence("lint", "scratch/lint.xml")
        self.write(lint, b"<issues/>")
        require_passing(inspect_output(self.root, lint))
        self.write(lint, b'<issues><issue id="absence"/></issues>')
        with self.assertRaisesRegex(EvidenceError, "reported issues"):
            require_passing(inspect_output(self.root, lint))
        archive = Evidence(
            "zip", "scratch/app.apk", ("classes.dex",), (("classes.dex", b"dex\n"),)
        )
        for entries, error in (
            ({"classes.dex": b"dex\ncontents"}, None),
            ({"classes.dex": b"placeholder"}, "invalid contents"),
            ({"AndroidManifest.xml": b"x"}, "missing required"),
            ({"classes.dex": b"dex\n", "../path": b"x"}, "valid ZIP"),
        ):
            with self.subTest(error=error):
                self.write(archive, zip_bytes(entries))
                if error is None:
                    self.assertEqual(
                        inspect_output(self.root, archive)["required_entries"],
                        ["classes.dex"],
                    )
                else:
                    with self.assertRaisesRegex(EvidenceError, error):
                        inspect_output(self.root, archive)
        self.write(archive, b"not an archive")
        with self.assertRaisesRegex(EvidenceError, "ZIP artifact"):
            inspect_output(self.root, archive)

    def test_zepp_package_requires_its_declared_device_archive_and_app_manifest(self):
        output = Evidence("zip", "scratch/watch.zab", ("manifest.json",))
        manifest = canonical({"configVersion": "1.0", "zpks": [{"name": "watch.zpk"}]})
        app_json = canonical({"app": {"appId": 42, "appName": "Fixture watch"}})
        device = zip_bytes({"app.json": app_json, "app.js": b"App({})"})
        target = zip_bytes({"device.zip": device})
        content = zip_bytes({"manifest.json": manifest, "watch.zpk": target})
        self.write(output, content)
        self.assertEqual(inspect_output(self.root, output)["sha256"], digest(content))

        for bad_manifest, bad_target, reason in (
            (b'{"zpks": [], "metadata": NaN}', target, "invalid manifest.json"),
            (b"{}", target, "must declare device packages"),
            (
                canonical({"zpks": [{"name": "other.zpk"}]}),
                target,
                "declares an invalid device package",
            ),
            (manifest, b"ZIP placeholder", "not a valid ZIP"),
            (manifest, zip_bytes({"app.json": app_json}), "missing device.zip"),
            (
                manifest,
                zip_bytes({"device.zip": zip_bytes({"app.json": b"broken JSON"})}),
                "invalid app.json",
            ),
            (
                manifest,
                zip_bytes({"device.zip": zip_bytes({"app.json": b"{}"})}),
                "invalid app identity",
            ),
            (
                manifest,
                zip_bytes({"device.zip": zip_bytes({"app.json": app_json})}),
                "lacks packaged app code",
            ),
            (
                manifest,
                zip_bytes(
                    {"device.zip": zip_bytes({"app.json": app_json, "../bad": b"x"})}
                ),
                "not a valid ZIP",
            ),
        ):
            with (
                self.subTest(reason=reason),
                self.assertRaisesRegex(EvidenceError, reason),
            ):
                self.write(
                    output,
                    zip_bytes({"manifest.json": bad_manifest, "watch.zpk": bad_target}),
                )
                inspect_output(self.root, output)

    def test_old_zepp_zip_evidence_can_keep_generic_member_validation(self):
        output = Evidence("zip", "scratch/watch.zab", ("watch.js",))
        content = zip_bytes({"watch.js": b"App({})"})
        self.write(output, content)
        self.assertEqual(inspect_output(self.root, output)["sha256"], digest(content))

    def test_apk_evidence_rejects_binary_manifest_and_dex_prefix_placeholders(self):
        manifest, dex = "AndroidManifest.xml", "classes.dex"
        output = Evidence(
            "zip",
            "scratch/app.apk",
            (manifest, dex),
            ((manifest, b"\x03\x00\x08\x00"), (dex, b"dex\n")),
        )
        dex_prefix = b"dex\n035\0" + bytes(240)
        self.write(
            output,
            zip_bytes({manifest: b"\x03\x00\x08\x00" + bytes(64), dex: dex_prefix}),
        )
        with self.assertRaisesRegex(EvidenceError, "compiled binary Android manifest"):
            inspect_output(self.root, output)
        self.assertFalse(_android_dex(io.BytesIO(dex_prefix), len(dex_prefix)))
        with self.assertRaisesRegex(EvidenceError, "unsupported DEX 041"):
            _android_dex(io.BytesIO(b"dex\n041\0" + bytes(240)), 248)

    def test_zepp_package_shares_entry_and_expanded_size_limits_across_archives(self):
        output = Evidence("zip", "scratch/watch.zab", ("manifest.json",))
        device = zip_bytes(
            {
                "app.json": canonical(
                    {"app": {"appId": 42, "appName": "Fixture watch"}}
                ),
                "assets/padded": b"a" * 4096,
            }
        )
        content = zip_bytes(
            {
                "manifest.json": canonical({"zpks": [{"name": "watch.zpk"}]}),
                "watch.zpk": zip_bytes({"device.zip": device}),
            }
        )
        self.write(output, content)
        for limit, value in (("MAX_ZIP_ENTRIES", 4), ("MAX_ZIP_EXPANDED_BYTES", 2048)):
            with (
                self.subTest(limit=limit),
                patch("viberr_executor.automatic_evidence." + limit, value),
                self.assertRaisesRegex(EvidenceError, "inventory exceeds its bounds"),
            ):
                inspect_output(self.root, output)

    def test_protected_report_requires_matching_digests_and_passed_evidence(self):
        plan = parse_build_plan(raw_plan())
        plan_digest = digest(canonical(raw_plan()))
        report = report_for(plan, SOURCE_DIGEST, plan_digest)
        self.write(self.junit, NODE_JUNIT)
        report["checks"].append(
            {
                "cwd": ".",
                "argv": list(TEST_ARGV),
                "state": "passed",
                "exit_code": 0,
                "evidence": [inspect_output(self.root, self.junit)],
            }
        )
        self.assertEqual(
            validate_report(
                report, source_digest=SOURCE_DIGEST, plan_digest=plan_digest
            ),
            report,
        )
        forged = deepcopy(report)
        forged["checks"][0]["argv"] = ["./write_xml"]
        with self.assertRaisesRegex(Rejected, "direct test executable"):
            validate_report(
                forged, source_digest=SOURCE_DIGEST, plan_digest=plan_digest
            )
        for field, value in (
            ("checks", []),
            ("plan_digest", "b" * 64),
            ("tools", [None]),
        ):
            bad = {**report, field: value}
            with self.subTest(field=field), self.assertRaises(Rejected):
                validate_report(
                    bad, source_digest=SOURCE_DIGEST, plan_digest=plan_digest
                )
        report["state"], report["reason"] = "failed", "No verified source export."
        parse_report(report, source_digest=SOURCE_DIGEST, plan_digest=plan_digest)
        with self.assertRaisesRegex(Rejected, "did not pass"):
            validate_report(
                report, source_digest=SOURCE_DIGEST, plan_digest=plan_digest
            )

    def test_archived_native_png_requires_exact_protected_receipt(self):
        content = native_png()
        png = {
            "kind": "file",
            "path": "scratch/screen.png",
            "bytes": len(content),
            "sha256": digest(content),
        }
        native = {
            **png,
            "kind": "native-x11",
            "width": 640,
            "height": 480,
            "repetitions": 2,
        }
        self.assertIsNone(native_output({"checks": [{"evidence": [png]}]}))
        output = native_output({"checks": [{"evidence": [native]}]})
        self.assertIsNotNone(output)
        verify_native_png(content, output)
        for modified in (content[:-1], content[:-1] + b"!", b"!" + content[1:]):
            with (
                self.subTest(length=len(modified)),
                self.assertRaisesRegex(EvidenceError, "protected receipt"),
            ):
                verify_native_png(modified, output)


NATIVE_SCREEN = b"""
import ctypes as c

x11 = c.CDLL('libX11.so.6')

def call(name, result, *arguments):
    fn = getattr(x11, name)
    fn.restype, fn.argtypes = result, arguments
    return fn

p, u, i = c.c_void_p, c.c_ulong, c.c_int
display = call('XOpenDisplay', p, c.c_char_p)(None)
assert display
root = call('XDefaultRootWindow', u, p)(display)
window = call('XCreateSimpleWindow', u, p, u, i, i, c.c_uint, c.c_uint,
              c.c_uint, u, u)(display, root, 30, 30, 580, 420, 0, 0, 0x285C90)
call('XMapWindow', i, p, u)(display, window)
call('XSync', i, p, i)(display, 0)
gc = call('XDefaultGC', p, p, i)(display, 0)
call('XSetForeground', i, p, p, u)(display, gc, 0xFFFFFF)
title = b'Native review fixture'
call('XDrawString', i, p, u, p, i, i, c.c_char_p, i)(display, window, gc, 40, 65, title, len(title))
call('XSync', i, p, i)(display, 0)
"""

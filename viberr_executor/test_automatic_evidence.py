from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import resource
import signal
from struct import unpack_from
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile
from zlib import decompress

from .artifacts import extract, pack
from .automatic_evidence import (
    MAX_ARTIFACT_BYTES,
    NATIVE_ARTIFACT,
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
from .automatic_task import AUTOMATIC_ARGV, _probe_tools
from .build_plan import BuildPlanError, Evidence, parse_build_plan
from .contracts import Rejected, canonical, digest
from .dynamic_build import (
    PREPARATION_LAUNCHER_MISSING,
    VALIDATION_ARGV,
    context_document,
)
from .slot_build_outputs import BuildOutputStore
from .slot_processes import task_states
from .worker import NATIVE_RENDER_UID, kill_task_group, task_pids, terminate_children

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

    def test_non_junit_tool_operands_are_checked_before_filesystem_inspection(self):
        for operand in (
            "${TOOLS}/../source/launcher.js",
            "${TOOLS}//absolute/launcher.js",
            "${TOOLS}/npm/./launcher.js",
            "${TOOLS}/${SOURCE}/launcher.js",
        ):
            raw = raw_plan()
            raw["checks"].insert(
                0,
                {
                    "cwd": ".",
                    "argv": ["node", operand],
                    "evidence": [{"kind": "file", "path": "scratch/output.js"}],
                },
            )
            plan = parse_build_plan(raw)
            with (
                self.subTest(operand=operand),
                patch("viberr_executor.automatic_task.inspect_path") as inspect,
            ):
                with self.assertRaisesRegex(EvidenceError, "canonical path under"):
                    _probe_tools(plan, 0, self.root, 4096)
                inspect.assert_not_called()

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


TEST_RUNNER = b"""
import os
from pathlib import Path
import runpy
import sys
import unittest
from xml.etree import ElementTree

namespace = runpy.run_path(sys.argv[1] if len(sys.argv) > 1 else "check.py")
suite = ElementTree.Element("testsuite")
for test in unittest.defaultTestLoader.loadTestsFromTestCase(namespace["Checks"]):
    result = unittest.TestResult()
    test.run(result)
    case = ElementTree.SubElement(suite, "testcase", name=test._testMethodName)
    if result.failures:
        ElementTree.SubElement(case, "failure")
    if result.errors:
        ElementTree.SubElement(case, "error")
    if result.skipped:
        ElementTree.SubElement(case, "skipped")
output = Path(os.environ["VIBERR_BUILD_DIR"]) / "fresh.xml"
ElementTree.ElementTree(suite).write(output)
"""
SAFE_TEST = """
import unittest

class Checks(unittest.TestCase):
    def test_fixture(self):
        self.assertEqual(sum([2, 3]), 5)
"""

NATIVE_SCREEN = b"""
import ctypes as c
import os
from pathlib import Path
import subprocess
import sys
import time

assert os.getuid() == 10005
assert 'HTTP_PROXY' not in os.environ and 'DATABASE_URL' not in os.environ
assert not os.access(Path(os.environ["VIBERR_VALIDATION_DIR"]).parent.parent / "private", os.R_OK)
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
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
time.sleep(30)
"""


@unittest.skipUnless(
    os.getuid() == 0 and os.getenv("VIBERR_TEST_AUTOMATIC_SUBPROCESS") == "1",
    "requires the disposable Docker worker image and its task UID capabilities",
)
class AutomaticSubprocessTests(unittest.TestCase):
    def execute(
        self,
        script=SAFE_TEST,
        *,
        preplanted=False,
        extra=None,
        argv=None,
        before=(),
        after=(),
        tool=None,
        interrupt="",
        inspect_capture=None,
        extra_evidence=(),
        preparation=False,
        scoped_nodes=(),
        tool_target="fixture",
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o711)
            validation, inputs, private = (
                root / name for name in ("validation", "inputs", "private")
            )
            for path, mode in ((validation, 0o700), (inputs, 0o755), (private, 0o700)):
                path.mkdir(mode=mode)
            files = {
                "check.py": (0o644, script.encode()),
                "fixture.lock": (0o644, LOCK),
                **(extra or {}),
            }
            if preplanted:
                files["fresh.xml"] = (0o644, NODE_JUNIT)
            archive = pack(files)
            source = validation / "source"
            extract(archive, source)
            for path in (validation, source, *source.rglob("*")):
                os.chown(path, 1000, 1000)
            raw = raw_plan()
            raw["checks"][0]["evidence"].extend(extra_evidence)
            if preplanted:
                raw["checks"][0]["evidence"][0]["path"] = "source/fresh.xml"
            if argv:
                raw["checks"][0]["argv"] = argv
            raw["checks"][:0] = before
            raw["checks"].extend(after)
            tool_package = pack(
                {
                    "test-runtime": (
                        0o755,
                        Path(sys.executable).read_bytes() if tool is None else tool,
                    ),
                    "run_tests.py": (0o644, TEST_RUNNER),
                }
            )
            tool_digest = digest(tool_package)
            raw["packages"] = [
                {
                    "name": "fixture-test-runtime",
                    "version": "1",
                    "url": "https://nodejs.org/dist/fixture.tar",
                    "sha256": tool_digest,
                    "size": len(tool_package),
                    "target": tool_target,
                    "format": "tar",
                    "strip_components": 0,
                }
            ]
            plan = inputs / "plan.json"
            plan.write_bytes(canonical(raw))
            (inputs / "source.tar").write_bytes(archive)
            packages = inputs / "packages"
            packages.mkdir()
            (packages / tool_digest).write_bytes(tool_package)
            for project, version in scoped_nodes:
                node = pack(
                    {
                        f"node-v{version}/bin/node": (
                            0o755,
                            f"#!/bin/sh\nprintf '{version}'\n".encode(),
                        )
                    }
                )
                checksum = digest(node)
                (packages / checksum).write_bytes(node)
                raw["packages"].append(
                    {
                        "name": "node",
                        "version": version,
                        "url": f"https://nodejs.org/dist/v{version}/node-v{version}-linux-x64.tar.xz",
                        "sha256": checksum,
                        "size": len(node),
                        "target": f"roots/{project}/node",
                        "format": "tar",
                        "strip_components": 1,
                    }
                )
            if scoped_nodes:
                plan.write_bytes(canonical(raw))
            receipt = private / "result.json"
            arguments = [
                *AUTOMATIC_ARGV,
                str(64 * 1024 * 1024),
                str(receipt),
                digest(archive),
                digest(plan.read_bytes()),
            ]
            environment = {
                "VIBERR_PHASE": "validation",
                "VIBERR_VALIDATION_DIR": str(validation),
                "VIBERR_BUILD_PLAN": str(plan),
                "VIBERR_BUILD_PACKAGES": str(packages),
            }
            if preparation:
                resolution_id = str(uuid4())
                context = context_document(
                    raw,
                    "a" * 64,
                    resolution_id,
                    environment_preparation={
                        "resolution_operation_id": resolution_id,
                        "resolution_receipt_digest": "b" * 64,
                        "policy_digest": "c" * 64,
                        "proposal_digest": "d" * 64,
                        "request_digest": "e" * 64,
                    },
                )
                (inputs / "context.json").write_bytes(canonical(context))
                environment.update(
                    VIBERR_CONTEXT=str(inputs / "context.json"),
                    VIBERR_PREPARE_ENVIRONMENT="1",
                    VIBERR_RESOLVED_TOOL_COUNT="1",
                )
            if scoped_nodes:
                environment["VIBERR_SCOPED_BUILD_TOOLS"] = str(len(raw["packages"]))
            if interrupt:
                with subprocess.Popen(
                    arguments, env=environment, start_new_session=True
                ) as process:
                    try:
                        if interrupt == "render":
                            deadline = time.monotonic() + 10
                            while not list(validation.glob("native-*/scratch/ready")):
                                self.assertIsNone(process.poll())
                                self.assertLess(time.monotonic(), deadline)
                                time.sleep(0.01)
                            self.assertTrue(task_states((NATIVE_RENDER_UID,)))
                    finally:
                        kill_task_group(process.pid)
                        process.wait(timeout=10)
                        terminate_children()
                status = process.returncode
            else:
                status = subprocess.run(
                    arguments, env=environment, check=False, timeout=30
                ).returncode
            capture = private / NATIVE_ARTIFACT
            self.captured_png = capture.read_bytes() if capture.is_file() else None
            report = json.loads(receipt.read_bytes()) if receipt.is_file() else None
            if inspect_capture is not None:
                inspect_capture(root, raw, report)
            return status, report

    def test_preparation_seals_tools_and_checks_the_launcher_without_running_candidate(
        self,
    ):
        def inspect_workspace(root, _plan, report):
            workspace = root / "validation"
            self.assertEqual(report["state"], "prepared")
            launcher = (workspace / "tools" / "fixture" / "test-runtime").stat()
            self.assertEqual((launcher.st_uid, launcher.st_mode & 0o777), (0, 0o555))
            self.assertEqual(
                (workspace / "source" / "check.py").read_bytes(),
                b"raise SystemExit(99)\n",
            )
            self.assertFalse((workspace / "scratch" / "fresh.xml").exists())

        status, _ = self.execute(
            "raise SystemExit(99)\n",
            preparation=True,
            inspect_capture=inspect_workspace,
        )
        self.assertEqual(status, 0)
        self.assertEqual(task_pids(), [])

    def test_preparation_missing_launcher_returns_a_waiting_proof(self):
        status, report = self.execute(
            preparation=True, argv=["${TOOLS}/fixture/missing-runtime", "--test"]
        )
        self.assertEqual(status, 21)
        self.assertEqual(report["state"], "waiting")
        self.assertEqual(report["reason"], PREPARATION_LAUNCHER_MISSING)
        self.assertEqual(task_pids(), [])

    def test_preparation_verifies_a_sealed_launcher_from_a_root_target_archive(self):
        status, report = self.execute(
            "raise SystemExit(99)\n",
            preparation=True,
            tool_target=".",
            argv=["${TOOLS}/test-runtime", "${TOOLS}/run_tests.py"],
        )
        self.assertEqual(status, 0)
        self.assertEqual(report["state"], "prepared")
        self.assertEqual(task_pids(), [])

    def test_preparation_blocks_a_check_when_its_requested_cli_is_missing(self):
        cli = {
            "cwd": ".",
            "argv": ["node", "${TOOLS}/npm/missing/bin/cli.js"],
            "evidence": [{"kind": "file", "path": "scratch/output.js"}],
        }
        status, report = self.execute(preparation=True, before=(cli,))
        self.assertEqual(status, 21)
        self.assertEqual(report["reason"], PREPARATION_LAUNCHER_MISSING)
        self.assertEqual(task_pids(), [])

    def test_normal_automatic_checks_use_the_selected_runtime_for_each_project(self):
        scoped = (("web", "22.14.0"), ("watch", "22.15.0"))
        files, checks = {}, []
        for project, version in scoped:
            files[f"{project}/check.py"] = (
                0o644,
                f"""
import os
from pathlib import Path
import subprocess

assert os.environ['npm_config_offline'] == 'true'
selected = subprocess.check_output(['node'])
assert selected == {version.encode()!r}, selected
Path(os.environ['VIBERR_BUILD_DIR'], '{project}.txt').write_bytes(selected)
""".encode(),
            )
            checks.append(
                {
                    "cwd": project,
                    "argv": ["python", "-I", "check.py"],
                    "evidence": [{"kind": "file", "path": f"scratch/{project}.txt"}],
                }
            )
        status, report = self.execute(extra=files, before=checks, scoped_nodes=scoped)
        self.assertEqual(status, 0, report)
        self.assertEqual(report["state"], "passed")
        self.assertEqual(task_pids(), [])

    def test_task_uid_generates_unsigned_jar_for_private_capture(self):
        from .compact_worker import CompactWorkerRuntime

        selected = "scratch/output.jar"
        binding = "b" * 64
        run_id, operation_id = str(uuid4()), str(uuid4())

        def inspect_capture(root, raw, report):
            store = BuildOutputStore(root / "private" / "outputs")
            context = context_document(
                raw, binding, str(uuid4()), build_outputs=[selected]
            )
            profile = SimpleNamespace(argv=VALIDATION_ARGV)
            runtime = SimpleNamespace(
                context=lambda _record: context,
                cancel=threading.Event(),
                scratch=root,
                build_output_store=store,
            )
            record = {
                "execution_identity": {"binding_digest": binding},
                "manifest": {
                    "deadline": (
                        datetime.now(timezone.utc) + timedelta(seconds=30)
                    ).isoformat(),
                    "run_id": run_id,
                },
            }
            CompactWorkerRuntime.stage_build_outputs(
                runtime, operation_id, profile, record, report
            )
            staged = root / "validation" / selected
            content = staged.read_bytes()
            staged.unlink()
            evidence = report["checks"][0]["evidence"][1]
            self.assertEqual(evidence["sha256"], digest(content))
            self.assertEqual(
                store.read(run_id, operation_id, evidence, 0, 4096), content
            )

        status, report = self.execute(
            SAFE_TEST + """
    def test_produce_package(self):
        import os
        from pathlib import Path
        from zipfile import ZIP_DEFLATED, ZipFile

        self.assertEqual(os.getuid(), 1000)
        output = Path(os.environ["VIBERR_BUILD_DIR"]) / "output.jar"
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\\n")
            archive.writestr("payload.txt", "unsigned fixture")
""",
            inspect_capture=inspect_capture,
            extra_evidence=({"kind": "file", "path": selected, "prefix": "504b0304"},),
        )
        self.assertEqual(status, 0, report)

    def test_task_uid_generates_fresh_evidence_for_root_receipt(self):
        status, report = self.execute(SAFE_TEST + """
    def test_unprivileged_and_receipt_protected(self):
        import os
        from pathlib import Path
        import subprocess

        self.assertEqual(os.getuid(), 1000)
        self.assertNotIn("VIBERR_BUILD_PLAN", os.environ)
        private = Path(os.environ["VIBERR_VALIDATION_DIR"]).parent / "private"
        with self.assertRaises(PermissionError):
            (private / "result.json").write_text("forged")
        subprocess.Popen(["python", "-c", "import time; time.sleep(30)"], start_new_session=True)
""")
        self.assertEqual(status, 0)
        self.assertEqual(report["checks"][0]["evidence"][0]["tests"], 2)

    def test_automatic_worker_rejects_zepp_zip_placeholders(self):
        package = zip_bytes(
            {
                "manifest.json": canonical({"zpks": [{"name": "watch.zpk"}]}),
                "watch.zpk": zip_bytes({"device.zip": b"placeholder"}),
            }
        )
        status, report = self.execute(
            SAFE_TEST + f"""
    def test_build_package(self):
        import os
        from pathlib import Path

        package = Path(os.environ["VIBERR_BUILD_DIR"]) / "watch.zab"
        package.write_bytes({package!r})
""",
            extra_evidence=(
                {
                    "kind": "zip",
                    "path": "scratch/watch.zab",
                    "required_entries": ["manifest.json"],
                },
            ),
        )
        self.assertEqual(status, 1)
        self.assertIn("not a valid ZIP", report["reason"])
        self.assertEqual(report["checks"][0]["evidence"][0]["tests"], 2)
        self.assertEqual(len(report["checks"][0]["evidence"]), 1)

    def test_real_native_screen_is_captured_twice_from_fresh_worker_source(self):
        status, report = self.execute(
            extra={"src/screen.py": (0o644, NATIVE_SCREEN)}, after=(NATIVE_CHECK,)
        )
        self.assertEqual(status, 0, report)
        (output,) = report["checks"][-1]["evidence"]
        self.assertEqual(output["repetitions"], 2)
        self.assertEqual((output["width"], output["height"]), (640, 480))
        captured = self.captured_png
        self.assertIsNotNone(captured)
        verify_native_png(captured, output)
        length, kind = unpack_from(">I4s", captured, 33)
        self.assertEqual(kind, b"IDAT")
        pixels = decompress(captured[41 : 41 + length])
        offset = 40 * (640 * 3 + 1) + 1 + 40 * 3
        self.assertEqual(pixels[offset : offset + 3], bytes.fromhex("285c90"))
        self.assertEqual(task_pids(), [])

    def test_native_png_copied_by_candidate_cannot_replace_a_visible_window(self):
        from .native_render_task import _png

        saved = _png(bytes.fromhex("285c9000") * (640 * 480))
        status, report = self.execute(
            extra={
                "src/screen.py": (
                    0o644,
                    b"""
import os
from pathlib import Path
import time

(Path(os.environ["VIBERR_BUILD_DIR"]) / "screen.png").write_bytes(Path("saved.png").read_bytes())
time.sleep(30)
""",
                ),
                "src/saved.png": (0o644, saved),
            },
            after=(NATIVE_CHECK,),
        )
        self.assertEqual(status, 1)
        self.assertIn("no stable, visible window", report["reason"])
        self.assertIsNone(self.captured_png)
        self.assertEqual(task_pids(), [])

    def test_ordinary_test_screenshot_does_not_create_protected_native_evidence(self):
        from .native_render_task import _png

        content = _png(bytes.fromhex("285c900010387000") * (640 * 240))
        status, report = self.execute(
            SAFE_TEST + f"""
    def test_save_screenshot(self):
        import os
        from pathlib import Path

        screenshot = Path(os.environ["VIBERR_BUILD_DIR"]) / "robolectric.png"
        screenshot.write_bytes({content!r})
""",
            extra_evidence=(
                {
                    "kind": "file",
                    "path": "scratch/robolectric.png",
                    "prefix": "89504e47",
                },
            ),
        )
        self.assertEqual(status, 0, report)
        junit, screenshot = report["checks"][0]["evidence"]
        self.assertEqual(junit["tests"], 2)
        self.assertEqual(screenshot["sha256"], digest(content))
        self.assertIsNone(native_output(report))
        self.assertIsNone(self.captured_png)
        self.assertEqual(task_pids(), [])

    def test_native_screen_must_match_across_independent_launches(self):
        toggled = NATIVE_SCREEN.replace(b"0x285C90)", b"os.getpid())")
        status, report = self.execute(
            extra={"src/screen.py": (0o644, toggled)}, after=(NATIVE_CHECK,)
        )
        self.assertEqual(status, 1)
        self.assertIn("differed between isolated runs", report["reason"])
        self.assertIsNone(self.captured_png)
        self.assertEqual(task_pids(), [])

    def test_native_screen_cannot_read_or_write_shared_files(self):
        with tempfile.NamedTemporaryFile() as shared:
            shared.write(b"shared")
            shared.flush()
            os.fchmod(shared.fileno(), 0o666)
            proof = (
                f"shared = Path({shared.name!r})\n"
                "for operation in (shared.read_bytes, lambda: shared.write_bytes(b'changed')):\n"
                "    try:\n"
                "        operation()\n"
                "    except PermissionError:\n"
                "        pass\n"
                "    else:\n"
                "        raise AssertionError('shared task state is reachable')\n"
                "local = Path(os.environ['VIBERR_BUILD_DIR']) / 'local'\n"
                "assert not local.exists()\n"
                "local.write_text('private')\n"
            ).encode()
            screen = NATIVE_SCREEN.replace(b"x11 = c.CDLL", proof + b"x11 = c.CDLL")
            status, report = self.execute(
                extra={"src/screen.py": (0o644, screen)}, after=(NATIVE_CHECK,)
            )
            self.assertEqual(status, 0, report)
            shared.seek(0)
            self.assertEqual(shared.read(), b"shared")
        self.assertEqual(task_pids(), [])

    def test_native_interruption_reaps_candidate_and_renderer_without_a_receipt(self):
        screen = NATIVE_SCREEN.removesuffix(b"time.sleep(30)\n") + b"""
(Path(os.environ["VIBERR_BUILD_DIR"]) / "ready").touch()
time.sleep(30)
"""
        for stage in ("early", "render"):
            with self.subTest(stage=stage):
                status, report = self.execute(
                    extra={"src/screen.py": (0o644, screen)},
                    after=(NATIVE_CHECK,),
                    interrupt=stage,
                )
                self.assertEqual(status, -signal.SIGKILL)
                self.assertIsNone(report)
                self.assertIsNone(self.captured_png)
                self.assertEqual(task_pids(), [])

    def shell_step(self, script):
        files = {"check.sh": (0o755, b"#!/bin/sh\nset -eu\n" + script)}
        step = {
            "cwd": ".",
            "argv": ["./check.sh"],
            "evidence": [{"kind": "file", "path": "scratch/done"}],
        }
        return files, step

    def test_literal_source_report_is_rejected_as_a_test_launcher(self):
        files, step = self.shell_step(
            b"""printf '<testsuite><testcase name="fabricated"/></testsuite>' > "$VIBERR_BUILD_DIR/fresh.xml"\n"""
        )
        status, report = self.execute(extra=files, argv=step["argv"])
        self.assertEqual(status, 1)
        self.assertIsNone(report)

    def test_pinned_interpreter_cannot_use_a_source_script_as_the_test_launcher(self):
        status, report = self.execute(
            "import os\nfrom pathlib import Path\n"
            "output = Path(os.environ['VIBERR_BUILD_DIR']) / 'fresh.xml'\n"
            f"output.write_bytes({NODE_JUNIT!r})\n",
            argv=[TEST_ARGV[0], "-I", "--", "check.py"],
        )
        self.assertEqual(status, 1)
        self.assertIn(
            "cannot directly launch a candidate or generated file", report["reason"]
        )
        self.assertIsNone(report["checks"][0]["exit_code"])

    def test_earlier_shell_step_cannot_forge_a_report_for_a_later_step(self):
        files, step = self.shell_step(
            b"""printf '<testsuite><testcase name="fabricated"/></testsuite>' > "$VIBERR_BUILD_DIR/fresh.xml"
printf verified > "$VIBERR_BUILD_DIR/done"
"""
        )
        status, report = self.execute(extra=files, before=(step,))
        self.assertEqual(status, 1)
        self.assertIn("existed before", report["reason"])
        self.assertEqual(report["checks"][0]["state"], "passed")
        self.assertIsNone(report["checks"][1]["exit_code"])

    def test_check_cannot_swap_the_pinned_test_harness(self):
        files, step = self.shell_step(
            b"""if cp check.py "$VIBERR_DEPENDENCY_DIR/fixture/run_tests.py"; then
    printf replaced > "$VIBERR_BUILD_DIR/done"
    exit 0
fi
if mv "$VIBERR_DEPENDENCY_DIR" "$VIBERR_BUILD_DIR/replaced"; then
    printf replaced > "$VIBERR_BUILD_DIR/done"
    exit 0
fi
exit 31
"""
        )
        status, report = self.execute(extra=files, before=(step,))
        self.assertEqual(status, 1)
        self.assertEqual(len(report["checks"]), 1)
        self.assertEqual(report["checks"][0]["exit_code"], 31)

    def test_source_edit_cannot_influence_a_later_test(self):
        files, step = self.shell_step(b"""printf 'pass\n' > check.py
printf changed > "$VIBERR_BUILD_DIR/done"
""")
        status, report = self.execute(extra=files, before=(step,))
        self.assertEqual(status, 1)
        self.assertIn("original candidate source", report["reason"])
        self.assertEqual(len(report["checks"]), 1)
        self.assertEqual(report["checks"][0]["exit_code"], 0)

    def test_earlier_command_cannot_add_a_missing_suite_to_source(self):
        for create in (
            b"cp check.py ./source-input/.generated.py\n",
            b"ln -s ../check.py ./source-input/.generated.py\n",
            b"mkdir source-input/.generated\n",
        ):
            with self.subTest(create=create):
                files, step = self.shell_step(
                    b'test "$(id -u)" = 1000\n'
                    + create
                    + b'printf generated > "$VIBERR_BUILD_DIR/done"\n'
                )
                files["source-input/README"] = (0o644, b"existing directory")
                status, report = self.execute(
                    extra=files,
                    before=(step,),
                    argv=[*TEST_ARGV, "source-input/.generated.py"],
                )
                self.assertEqual(status, 1)
                self.assertIn(
                    "JUnit requires the original source tree", report["reason"]
                )
                self.assertEqual(report["checks"][0]["state"], "passed")
                self.assertIsNone(report["checks"][1]["exit_code"])

    def test_earlier_command_can_prepare_scratch_inputs_for_a_later_test(self):
        files, step = self.shell_step(b"""mkdir "$VIBERR_BUILD_DIR/deps"
printf input > "$VIBERR_BUILD_DIR/deps/data"
printf done > "$VIBERR_BUILD_DIR/done"
""")
        status, report = self.execute(
            SAFE_TEST + """
    def test_generated_dependency(self):
        import os
        from pathlib import Path

        dependency = Path(os.environ["VIBERR_BUILD_DIR"]) / "deps/data"
        self.assertEqual(dependency.read_text(), "input")
""",
            extra=files,
            before=(step,),
        )
        self.assertEqual(status, 0)
        self.assertEqual(report["checks"][0]["state"], "passed")
        self.assertEqual(report["checks"][1]["evidence"][0]["tests"], 2)

    def test_pinned_executable_script_is_not_a_test_harness(self):
        status, report = self.execute(tool=b"#!/bin/sh\nexit 0\n")
        self.assertEqual(status, 1)
        self.assertIn("sealed native tool executable", report["reason"])
        self.assertIsNone(report["checks"][0]["exit_code"])

    def test_passing_stdout_nonzero_failed_tests_and_preplanted_outputs_fail(self):
        for script, preplanted, reason in (
            (
                'print("{\\"state\\": \\"passed\\"}")\nraise SystemExit(0)',
                False,
                "not produced",
            ),
            ("raise SystemExit(21)", False, "exit status 21"),
            (SAFE_TEST.replace(", 5)", ", 6)"), False, "reported failed tests"),
            (SAFE_TEST, True, "existed before"),
        ):
            with self.subTest(reason=reason):
                status, report = self.execute(script, preplanted=preplanted)
                self.assertEqual(status, 1)
                self.assertIn(reason, report["reason"])

    def test_output_matching_original_report_fails(self):
        status, report = self.execute(
            extra={
                "saved.xml": (
                    0o644,
                    b'<testsuite><testcase name="test_fixture" /></testsuite>',
                )
            }
        )
        self.assertEqual(status, 1)
        self.assertIn("duplicates an original source file", report["reason"])

    def test_missing_tool_waits_and_missing_referenced_script_fails(self):
        status, report = self.execute(argv=["${TOOLS}/missing-tool"])
        self.assertEqual(status, 21)
        self.assertEqual(report["state"], "waiting")
        _, step = self.shell_step(b"")
        step["argv"] = ["./missing-script"]
        status, report = self.execute(before=(step,))
        self.assertEqual(status, 1)
        self.assertEqual(report["state"], "failed")

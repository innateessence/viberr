from functools import lru_cache
import json
import random
import struct
import zlib
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from vibearr_runner.browser_receipts import (
    APP_RECEIPT_SCHEMA,
    VIEWPORTS,
    adopt_capture,
    capture_app_receipt,
    capture_receipt,
    collect_report,
    validate_binding,
    validate_receipt,
    validate_capture_receipts,
)


@lru_cache(maxsize=2)
def fixture_png(*, reverse=False, width=1440, height=1000):
    def chunk(kind, payload):
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload))
        )

    pixels = random.Random(3 if reverse else 2).randbytes(width * 3 * 16)
    rows = [
        b"\x00" + pixels[index * width * 3 : (index + 1) * width * 3]
        for index in range(16)
    ]
    raw = b"".join(rows[index % 16] for index in range(height))
    header = chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    return (
        b"\x89PNG\r\n\x1a\n"
        + header
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class DockerBrowserReceiptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.root = self.directory / "screenshots"
        self.capture = self.root / ("capture-" + uuid4().hex)
        self.capture.mkdir(parents=True)
        self.binding = {
            "schema_version": 1,
            "revision": "a" * 40,
            "tree_sha": "b" * 40,
            "source_digest": "c" * 64,
            "application_image": "sha256:" + "d" * 64,
            "browser_image": "sha256:" + "e" * 64,
        }

    def frame(self, name="desktop", theme="light"):
        path = self.capture / f"queue-{name}-{theme}.png"
        path.write_bytes(fixture_png())
        return capture_receipt(
            self.binding,
            path,
            receipt_path=path,
            url="http://vibearr:8000/?theme=" + theme,
            viewport=VIEWPORTS[name],
            theme=theme,
        )

    def validate(self, frame):
        return validate_receipt(
            frame,
            self.binding["revision"],
            expected_tree=self.binding["tree_sha"],
            artifact_root=self.root,
        )

    def report(self):
        frames = [
            self.frame(name, theme) for name in VIEWPORTS for theme in ("light", "dark")
        ]
        path = self.capture / "browser.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "kind": "docker-browser-acceptance",
                    "source_binding": self.binding,
                    "screenshots": frames,
                    "page_errors": [],
                    "failed_requests": [],
                }
            )
        )
        path.chmod(0o600)
        return path

    def test_bound_png_from_the_validated_tree_is_accepted(self):
        self.assertEqual(
            self.validate(self.frame())["tree_sha"], self.binding["tree_sha"]
        )

    def test_other_tree_cannot_substitute_for_the_validated_ui(self):
        frame = self.frame()
        frame["tree_sha"] = "f" * 40
        with self.assertRaisesRegex(ValueError, "validated UI tree"):
            self.validate(frame)

    def test_changed_png_cannot_reuse_its_capture_receipt(self):
        frame = self.frame()
        Path(frame["path"]).write_bytes(fixture_png(reverse=True))
        with self.assertRaisesRegex(ValueError, "differs"):
            self.validate(frame)

    def test_image_tags_cannot_substitute_for_inspected_image_ids(self):
        with self.assertRaisesRegex(ValueError, "immutable image IDs"):
            validate_binding(
                {**self.binding, "application_image": "vibearr-app:latest"}
            )

    def test_host_browser_receipts_cannot_qualify_docker_acceptance(self):
        with self.assertRaisesRegex(ValueError, "Docker browser"):
            self.validate({"schema_version": 1, "browser": "/opt/google/chrome/chrome"})

    def test_receipt_cannot_read_an_arbitrary_file_outside_browser_artifacts(self):
        frame = self.frame()
        frame["path"] = str(self.directory / "outside.png")
        with self.assertRaisesRegex(ValueError, "artifact volume"):
            self.validate(frame)

    def test_linked_png_is_rejected_without_reading_its_target(self):
        frame = self.frame()
        path = Path(frame["path"])
        path.unlink()
        path.symlink_to(self.directory / "private-sentinel")
        with self.assertRaises(OSError):
            self.validate(frame)

    def test_complete_report_is_collected_into_private_run_state(self):
        run = str(uuid4())
        state = self.directory / "runner-state"
        output = collect_report(self.report(), run, state, artifact_root=self.root)
        records = json.loads(Path(output["path"]).read_bytes())
        self.assertEqual(len(records[run]), 4)
        self.assertEqual(Path(output["path"]).stat().st_mode & 0o777, 0o600)

    def test_failed_browser_requests_prevent_report_collection(self):
        path = self.report()
        report = json.loads(path.read_bytes())
        report["failed_requests"] = ["http://vibearr:8000/missing"]
        path.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "Browser errors"):
            collect_report(
                path, str(uuid4()), self.directory / "state", artifact_root=self.root
            )

    def test_duplicate_capture_modes_do_not_satisfy_complete_report_coverage(self):
        path = self.report()
        report = json.loads(path.read_bytes())
        report["screenshots"][3] = report["screenshots"][0]
        path.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "coverage"):
            collect_report(
                path, str(uuid4()), self.directory / "state", artifact_root=self.root
            )

    def test_import_normalizes_only_the_selected_complete_capture(self):
        path = self.report()
        adopt_capture(self.capture.name, artifact_root=self.root, uid=os.getuid())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.capture.stat().st_mode & 0o777, 0o700)

    def test_capture_receipt_set_requires_all_four_capture_modes(self):
        with self.assertRaisesRegex(ValueError, "all desktop/mobile"):
            validate_capture_receipts(
                [self.frame()], self.binding["revision"], artifact_root=self.root
            )

    def test_capture_receipt_set_rejects_mixed_application_images(self):
        frames = json.loads(self.report().read_bytes())["screenshots"]
        frames[3]["application_image"] = "sha256:" + "f" * 64
        with self.assertRaisesRegex(ValueError, "one source/image binding"):
            validate_capture_receipts(
                frames, self.binding["revision"], artifact_root=self.root
            )

    def test_capture_receipt_set_accepts_one_complete_bound_capture(self):
        frames = json.loads(self.report().read_bytes())["screenshots"]
        self.assertEqual(
            validate_capture_receipts(
                frames,
                self.binding["revision"],
                expected_tree=self.binding["tree_sha"],
                artifact_root=self.root,
            ),
            frames,
        )

    def test_import_rejects_extra_files_without_changing_the_capture(self):
        self.report()
        unexpected = self.capture / "unexpected.txt"
        unexpected.write_text("untrusted extra file")
        unexpected.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "exactly one complete"):
            adopt_capture(self.capture.name, artifact_root=self.root, uid=os.getuid())
        self.assertEqual(unexpected.stat().st_mode & 0o777, 0o644)

    def dark_app_frames(self):
        frames = []
        for name, viewport in VIEWPORTS.items():
            pixels = fixture_png(width=viewport["width"], height=viewport["height"])
            for preference in ("light", "dark"):
                path = self.capture / f"queue-{name}-{preference}.png"
                path.write_bytes(pixels)
                frames.append(
                    capture_app_receipt(
                        self.binding,
                        path,
                        receipt_path=path,
                        url="http://vibearr:8000/queue/?theme=light",
                        viewport=viewport,
                        theme="dark",
                        color_preference=preference,
                    )
                )
        return frames

    def test_dark_app_report_covers_each_viewport_and_preference(self):
        frames = self.dark_app_frames()
        report = self.capture / "browser.json"
        report.write_text(
            json.dumps(
                {
                    "schema_version": APP_RECEIPT_SCHEMA,
                    "kind": "docker-browser-acceptance",
                    "source_binding": self.binding,
                    "screenshots": frames,
                    "page_errors": [],
                    "failed_requests": [],
                }
            )
        )
        adopt_capture(self.capture.name, artifact_root=self.root, uid=os.getuid())
        state = self.directory / "runner-state"
        run = str(uuid4())
        output = collect_report(report, run, state, artifact_root=self.root)
        self.assertEqual(json.loads(Path(output["path"]).read_bytes())[run], frames)

    def test_dark_app_receipts_reject_invalid_preference_rendering_and_coverage(self):
        frames = self.dark_app_frames()
        frame = frames[0]
        for invalid, error in (
            ({"theme": "light"}, "render dark"),
            ({"color_preference": "dark"}, "viewport or theme"),
            ({"url": "http://vibearr:8000/?theme=light"}, "application Queue"),
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, error):
                    self.validate({**frame, **invalid})
        for incomplete in (frames[:-1], [*frames[:-1], frames[0]]):
            with self.subTest(incomplete=len(incomplete)):
                with self.assertRaisesRegex(ValueError, "captures|coverage"):
                    validate_capture_receipts(
                        incomplete, self.binding["revision"], artifact_root=self.root
                    )

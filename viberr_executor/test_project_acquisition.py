"""Acquisition authorizes exact public reads before accepting payload bytes."""

from contextlib import contextmanager
import errno
from hashlib import sha512
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from .build_downloads import PackageError
from .build_plan import MAX_PLAN_BYTES
from .contracts import MAX_CONTEXT, canonical, digest
from .project_acquisition import AcquisitionHold, PublisherInputs, acquisition_hosts
from .project_setup import parse_downloads
from .project_setup_task import ACQUISITION_REPORT, _acquire
from .slot_project_setup import ProjectSetup

HOST = "repo.maven.apache.org"
ROOT = "/maven2/"
DIRECTORY = ROOT + "example/"
ASSET = DIRECTORY + "release.bin"
METADATA = DIRECTORY + "sha256sum.txt"
BODY = b"the exact bytes of the public artifact"


def url(path):
    return f"https://{HOST}{path}"


class Response(BytesIO):
    framed = True

    def getheader(self, name, default=None):
        if self.framed and name == "Content-Length":
            return str(len(self.getbuffer()))
        return default


class ProjectAcquisitionTests(unittest.TestCase):
    def setUp(self):
        storage = TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.directory = Path(storage.name)
        self.download = parse_downloads(
            [
                {
                    "url": url(ASSET),
                    "metadata_url": url(METADATA),
                    "target": "opaque path/release",
                }
            ]
        )[0]
        self.requests = []
        self.unframed = set()
        self.responses = {
            ROOT: b'<a href="example/">example</a>',
            DIRECTORY: b'<a href="release.bin">asset</a><a href="sha256sum.txt">metadata</a>',
            METADATA: f"{digest(BODY)}  release.bin\n".encode(),
            ASSET: BODY,
        }

    @contextmanager
    def respond(self, _proxy, host, path):
        self.assertEqual(host, HOST)
        self.requests.append(path)
        with Response(self.responses[path]) as response:
            response.framed = path not in self.unframed
            yield response

    def publisher(self, limit=8192):
        return PublisherInputs(
            ("fixture", "token"), [HOST], limit, respond=self.respond
        )

    def test_exact_artifact_and_manifest_are_verified(self):
        publisher = self.publisher()
        row, proof = publisher.fetch(self.download, self.directory)
        self.assertEqual(row["provenance_digest"], digest(canonical(proof)))
        self.assertEqual((self.directory / row["sha256"]).read_bytes(), BODY)
        self.assertEqual(self.requests, [ROOT, DIRECTORY, METADATA, ASSET])
        self.assertGreater(publisher.transferred, len(BODY))

    def candidate(self, content=BODY):
        path = self.directory / "cached" / "0"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)
        return path

    def test_warm_bytes_are_reverified_against_fresh_sha512_evidence(self):
        self.responses[METADATA] = f"{sha512(BODY).hexdigest()}  release.bin\n".encode()
        publisher = self.publisher()
        row, proof = publisher.fetch(self.download, self.directory, self.candidate())
        self.assertEqual(self.requests, [ROOT, DIRECTORY, METADATA])
        self.assertEqual(row["provenance_digest"], digest(canonical(proof)))
        self.assertEqual(row["sha256"], digest(BODY))
        self.assertEqual(publisher.reused_inputs, 1)
        self.assertEqual(publisher.reused_bytes, len(BODY))
        self.assertEqual(
            publisher.transferred,
            sum(len(self.responses[path]) for path in self.requests),
        )

    def test_changed_dependency_or_corruption_falls_back_to_authorized_download(self):
        changed = b"next exact bytes for an unfamiliar dependency"
        asset = DIRECTORY + "component-2.unfamiliar"
        self.responses[DIRECTORY] += b'<a href="component-2.unfamiliar">asset</a>'
        self.responses[
            METADATA
        ] += f"{digest(changed)}  component-2.unfamiliar\n".encode()
        self.responses[asset] = changed
        for path, candidate, expected in (
            (asset, BODY, changed),
            (ASSET, b"!" * len(BODY), BODY),
        ):
            with self.subTest(path=path):
                self.requests.clear()
                publisher = self.publisher()
                entry = {**self.download, "url": url(path)}
                row, _ = publisher.fetch(
                    entry, self.directory, self.candidate(candidate)
                )
                self.assertEqual(self.requests, [ROOT, DIRECTORY, METADATA, path])
                self.assertEqual(
                    (self.directory / row["sha256"]).read_bytes(), expected
                )
                self.assertEqual(publisher.reused_inputs, 0)

    def test_cached_bytes_cannot_replace_current_grant_or_publisher_link(self):
        candidate = self.candidate()
        self.publisher().fetch(self.download, self.directory, candidate)
        (self.directory / digest(BODY)).unlink()
        self.requests.clear()
        publisher = self.publisher()
        publisher.hosts = []
        with self.assertRaisesRegex(AcquisitionHold, "approved public paths"):
            publisher.fetch(self.download, self.directory, candidate)
        self.assertEqual(self.requests, [])
        self.responses[DIRECTORY] = b'<a href="sha256sum.txt">metadata</a>'
        with self.assertRaisesRegex(
            AcquisitionHold, "did not link to the requested artifact"
        ):
            self.publisher().fetch(self.download, self.directory, candidate)
        self.assertEqual(self.requests, [ROOT, DIRECTORY])
        self.assertFalse((self.directory / digest(BODY)).exists())

    def test_warm_bytes_still_use_the_cumulative_input_limit(self):
        publisher = self.publisher()
        publisher.input_bytes = len(BODY)
        candidate = self.candidate()
        publisher.fetch(self.download, self.directory, candidate)
        with self.assertRaisesRegex(AcquisitionHold, "input byte limit"):
            publisher.fetch(self.download, self.directory, candidate)
        self.assertNotIn(ASSET, self.requests)

    def test_exact_checksum_sidecar_is_discovered(self):
        sidecar = ASSET + ".sha256"
        self.responses[DIRECTORY] = (
            b'<a href="release.bin">asset</a><a href="release.bin.sha256">hash</a>'
        )
        self.responses[sidecar] = digest(BODY).encode()
        self.download.pop("metadata_url")
        _, proof = self.publisher().fetch(self.download, self.directory)
        self.assertEqual(proof["metadata_url"], url(sidecar))

    def test_hashed_exact_url_must_be_linked_as_an_artifact(self):
        self.responses[DIRECTORY] = b'<a href="sha256sum.txt">metadata</a>'
        self.responses[METADATA] = canonical(
            [{"url": url(ASSET), "sha256": digest(BODY)}]
        )
        with self.assertRaisesRegex(
            AcquisitionHold, "did not link to the requested artifact"
        ):
            self.publisher().fetch(self.download, self.directory)
        self.assertEqual(self.requests, [ROOT, DIRECTORY])

    def test_missing_directory_link_never_requests_guessed_path(self):
        self.responses[ROOT] = b'<a href="elsewhere/">elsewhere</a>'
        with self.assertRaisesRegex(AcquisitionHold, "did not link"):
            self.publisher().fetch(self.download, self.directory)
        self.assertEqual(self.requests, [ROOT])

    def test_unapproved_path_and_cross_publisher_checksum_do_not_fetch(self):
        with self.assertRaises(AcquisitionHold):
            acquisition_hosts([{"url": url("/outside/index"), "target": "raw"}], [HOST])
        self.download["metadata_url"] = "https://nodejs.org/dist/checksums.txt"
        with self.assertRaisesRegex(AcquisitionHold, "same published directory"):
            self.publisher().fetch(self.download, self.directory)
        self.assertEqual(self.requests, [])

    def test_artifact_alias_cannot_be_read_as_metadata(self):
        self.download["metadata_url"] = url(ASSET.replace(".", "%2e"))
        with self.assertRaisesRegex(AcquisitionHold, "its own integrity metadata"):
            self.publisher().fetch(self.download, self.directory)
        self.assertEqual(self.requests, [])

    def test_duplicate_json_checksum_rejects_before_download(self):
        self.responses[METADATA] = (
            f'{{"url":"{url(ASSET)}","sha256":"{"0" * 64}","sha256":"{digest(BODY)}"}}'.encode()
        )
        with self.assertRaisesRegex(AcquisitionHold, "invalid"):
            self.publisher().fetch(self.download, self.directory)
        self.assertNotIn(ASSET, self.requests)

    def test_publisher_tampering_cannot_stage_any_bytes(self):
        self.responses[ASSET] = b"substituted"
        with self.assertRaisesRegex(PackageError, "integrity"):
            self.publisher().fetch(self.download, self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_metadata_and_payload_share_transfer_budget(self):
        self.responses[METADATA] = f"{digest(BODY)} {len(BODY)} release.bin\n".encode()
        metadata = sum(
            len(self.responses[path]) for path in (ROOT, DIRECTORY, METADATA)
        )
        publisher = self.publisher(metadata + len(BODY) - 1)
        with self.assertRaisesRegex(PackageError, "bound"):
            publisher.fetch(self.download, self.directory)
        self.assertEqual(publisher.transferred, metadata)
        self.assertEqual(self.requests, [ROOT, DIRECTORY, METADATA])
        self.assertEqual(list(self.directory.iterdir()), [])
        candidate = self.candidate()
        for remaining in (0, len(BODY) - 1):
            with self.subTest(remaining=remaining):
                self.requests.clear()
                publisher = self.publisher(metadata + remaining)
                row, _ = publisher.fetch(self.download, self.directory, candidate)
                self.assertEqual(self.requests, [ROOT, DIRECTORY, METADATA])
                self.assertEqual(publisher.transferred, metadata)
                self.assertEqual(publisher.reused_bytes, len(BODY))
                self.assertEqual((self.directory / row["sha256"]).read_bytes(), BODY)

    def test_corrupt_candidate_cannot_exceed_transfer_with_unframed_fallback(self):
        self.unframed.add(ASSET)
        budget = sum(map(len, self.responses.values())) - 1
        publisher = self.publisher(budget)
        candidate = self.candidate(b"!" * len(BODY))
        with self.assertRaisesRegex(AcquisitionHold, "cumulative download limit"):
            publisher.fetch(self.download, self.directory, candidate)
        self.assertEqual(self.requests, [ROOT, DIRECTORY, METADATA, ASSET])
        self.assertEqual(publisher.transferred, budget)
        self.assertEqual(list(self.directory.iterdir()), [candidate.parent])

    def test_unframed_metadata_cannot_read_past_the_transfer_limit(self):
        self.unframed.add(METADATA)
        budget = sum(len(self.responses[path]) for path in (ROOT, DIRECTORY, METADATA))
        publisher = self.publisher(budget - 1)
        candidate = self.candidate()
        with self.assertRaisesRegex(AcquisitionHold, "metadata is incomplete"):
            publisher.fetch(self.download, self.directory, candidate)
        self.assertEqual(self.requests, [ROOT, DIRECTORY, METADATA])
        self.assertEqual(publisher.transferred, budget - 1)
        self.assertEqual(list(self.directory.iterdir()), [candidate.parent])

    def test_cache_materialization_leaves_no_partial_file_on_storage_failure(self):
        candidate = self.candidate()

        def exhausted(_source, *, output, **_limits):
            output.write(b"partial")
            raise OSError(errno.ENOSPC, "full")

        with (
            patch(
                "viberr_executor.project_acquisition.verify_package_bytes",
                side_effect=exhausted,
            ),
            self.assertRaises(OSError) as raised,
        ):
            self.publisher().fetch(self.download, self.directory, candidate)
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        self.assertEqual(self.requests, [ROOT, DIRECTORY, METADATA])
        self.assertEqual(list(self.directory.iterdir()), [candidate.parent])

    def test_largest_batch_can_wrap_requests_and_repeated_provenance_urls(self):
        rows = [
            {
                "url": url(f"{DIRECTORY}{index}/" + "a" * 1900),
                "target": f"input/{index}",
            }
            for index in range(128)
        ]
        left = MAX_PLAN_BYTES - len(canonical(rows))
        for row in rows:
            padding = min(left, 2048 - len(row["url"]))
            row["url"] += "a" * padding
            left -= padding
        self.assertEqual(len(canonical(rows)), MAX_PLAN_BYTES)
        config = self.directory / "config.json"
        config.write_bytes(
            canonical(
                {
                    "batch": rows,
                    "hosts": [HOST],
                    "remaining": 4096,
                    "input_bytes": 4096,
                    "candidates": [None] * len(rows),
                }
            )
        )
        self.assertGreater(config.stat().st_size, MAX_PLAN_BYTES)

        class Published:
            transferred = 128
            reused_inputs = 0
            reused_bytes = 0

            def fetch(self, entry, directory, candidate):
                proof = {
                    "url": entry["url"],
                    "metadata_url": entry["url"] + ".sha256",
                    "metadata_sha256": "c" * 64,
                    "checksum": "d" * 64,
                    "size": None,
                }
                return {
                    **entry,
                    "sha256": "d" * 64,
                    "size": 1,
                    "provenance_digest": digest(canonical(proof)),
                }, proof

        with (
            patch("viberr_executor.project_setup_task.os.getuid", return_value=1000),
            patch(
                "viberr_executor.project_setup_task.PublisherInputs",
                return_value=Published(),
            ),
            patch.dict(
                os.environ,
                {
                    "VIBERR_PROJECT_CONFIG": str(config),
                    "VIBERR_PROJECT_DIRECTORY": str(self.directory),
                    "HTTPS_PROXY": f"http://grant:{'a' * 40}@172.20.0.2:3128",
                },
            ),
        ):
            self.assertEqual(_acquire(), 0)
        report = self.directory / ACQUISITION_REPORT
        self.assertGreater(report.stat().st_size, 2 * MAX_PLAN_BYTES)
        result = json.loads(ProjectSetup.read(report, MAX_CONTEXT))
        self.assertEqual(len(result["inputs"]), 128)
        self.assertEqual(len(result["proofs"]), 128)

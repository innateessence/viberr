"""Scoped acquisition safety applies to every publisher and artifact format."""

from base64 import b64encode
from http.client import HTTPResponse, IncompleteRead
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from .build_downloads import PackageError, PublisherRedirect, _proxy, publisher_response
from .contracts import digest
from .project_acquisition import PublisherInputs

HOST = "repo.maven.apache.org"
ROOT = "/maven2/"
METADATA = ROOT + "checksums.txt"
ASSET = ROOT + "release.bin"
TOKEN = "grant_" + "a" * 48
ENDPOINT = ("172.22.0.2", TOKEN)
BODY = b"exact public bytes"


def publisher_url(path):
    return f"https://{HOST}{path}"


def http_response(body, *, status="200 OK", headers=None):
    headers = {"Content-Length": str(len(body))} if headers is None else headers
    lines = "\r\n".join(f"{name}: {value}" for name, value in headers.items())
    wire = f"HTTP/1.1 {status}\r\n{lines}\r\n\r\n".encode("ascii") + body
    response = HTTPResponse(SimpleNamespace(makefile=lambda *_: BytesIO(wire)))
    response.begin()
    return response


def chunked_response(body, ending):
    wire = f"{len(body):x}\r\n".encode("ascii") + body + ending
    return http_response(wire, headers={"Transfer-Encoding": "chunked"})


class BuildDownloadsTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        mock = patch("viberr_executor.build_downloads.HTTPSConnection")
        self.connect = mock.start()
        self.addCleanup(mock.stop)
        self.connection = self.connect.return_value
        self.publisher = PublisherInputs(ENDPOINT, [HOST], 8192)
        self.entry = {
            "url": publisher_url(ASSET),
            "metadata_url": publisher_url(METADATA),
            "target": "release payload",
        }
        self.links = (
            b'<a href="release.bin">asset</a><a href="checksums.txt">checksums</a>'
        )
        self.checksum = f"{digest(BODY)}  release.bin\n".encode("ascii")

    def test_proxy_credential_is_sent_only_to_the_scoped_connect_tunnel(self):
        self.connection.getresponse.return_value = http_response(BODY)
        with publisher_response(
            _proxy(f"http://grant:{TOKEN}@{ENDPOINT[0]}:3128"), HOST, ASSET
        ) as response:
            self.assertEqual(response.read(), BODY)
        encoded = b64encode(f"grant:{TOKEN}".encode()).decode()
        self.connect.assert_called_once_with(ENDPOINT[0], 3128, timeout=45)
        self.connection.set_tunnel.assert_called_once_with(
            HOST, 443, headers={"Proxy-Authorization": f"Basic {encoded}"}
        )
        self.connection.request.assert_called_once_with(
            "GET", ASSET, headers={"Host": HOST, "Accept-Encoding": "identity"}
        )
        self.connection.close.assert_called_once_with()

    def test_redirect_and_ambiguous_framing_are_refused(self):
        for status, headers, error in (
            ("302 Found", {"Location": "/another"}, PublisherRedirect),
            ("200 OK", {"Content-Range": "bytes 0-0/1"}, PackageError),
            (
                "200 OK",
                {"Transfer-Encoding": "chunked", "Content-Length": "1"},
                PackageError,
            ),
        ):
            self.connection.getresponse.return_value = http_response(
                b"x", status=status, headers=headers
            )
            with self.subTest(status=status, headers=headers):
                with (
                    self.assertRaises(error),
                    publisher_response(ENDPOINT, HOST, ASSET),
                ):
                    self.fail("Unsafe publisher response was opened.")
        self.assertEqual(self.connection.close.call_count, 3)

    def test_complete_checksum_text_without_chunk_terminator_authorizes_no_read(self):
        self.connection.getresponse.side_effect = (
            http_response(self.links),
            chunked_response(self.checksum, b"\r\n"),
        )
        with self.assertRaises(IncompleteRead):
            self.publisher.fetch(self.entry, self.directory)
        self.assertEqual(self.connection.request.call_count, 2)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_incomplete_chunk_payload_does_not_publish_verified_bytes(self):
        for ending in (b"", b"\r\n", b"\r\n0\r\n\r\n"):
            with self.subTest(ending=ending):
                publisher = PublisherInputs(ENDPOINT, [HOST], 8192)
                self.connection.getresponse.side_effect = (
                    http_response(self.links),
                    http_response(self.checksum),
                    chunked_response(BODY, ending),
                )
                if ending != b"\r\n0\r\n\r\n":
                    with self.assertRaises(IncompleteRead):
                        publisher.fetch(self.entry, self.directory)
                    self.assertEqual(list(self.directory.iterdir()), [])
                else:
                    row, _ = publisher.fetch(self.entry, self.directory)
                    self.assertEqual(
                        (self.directory / row["sha256"]).read_bytes(), BODY
                    )

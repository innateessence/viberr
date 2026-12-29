from errno import EACCES, EAFNOSUPPORT, EMFILE
import hashlib
import io
import os
import socket
import ssl
from threading import Event
import unittest
from unittest.mock import call, patch

from viberr_runner import reference_docs as docs

HOST = "docs.example.com"
URL = f"https://{HOST}/devices/Device_v1.0-guide.html"
PUBLIC_IPV4 = "93.184.216.34"
PUBLIC_IPV6 = "2606:4700::1111"


def dns_answer(address=PUBLIC_IPV4):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    endpoint = (address, 443, 0, 0) if family == socket.AF_INET6 else (address, 443)
    return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", endpoint


def response(body=b"Device channel: HDMI", content_type=b"text/plain", extra=b""):
    return (
        b"HTTP/1.1 200 OK\r\nContent-Type: "
        + content_type
        + b"\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\n"
        + extra
        + b"\r\n"
        + body
    )


class ReferenceCatalogTests(unittest.TestCase):
    def test_issue_links_require_complete_literals_in_the_approved_scope(self):
        base = "https://docs.zepp.com/docs/reference/"
        page = base + "related-resources/device-list/"
        another = base + "developer/Guide_v2.html"
        excluded = (
            page + "?query=data",
            page + "#fragment",
            page + "%2Fhidden",
            page + "//private",
            base + "partial/<hidden>",
            base + "../private/page",
            base + "0123456789abcdef0123456789abcdef/read",
            base + "1d1d1d1d-1212-3434-5656-1d1d1d1d1d1d/read",
            base + "123456789/read",
            base + "ghp_synthenticCredentialExample1234/read",
            base.rstrip("/") + "-private/page",
            "https://docs.zepp.com.unapproved.net/docs/reference/page",
            "https://docs.zepp.com@unapproved.net/docs/reference/page",
            "https://docs.zepp.com:443/docs/reference/page",
            "http://docs.zepp.com/docs/reference/page",
        )
        body = "\n".join((*excluded, f"[Device list]({page})", f"<{another}>", page))
        self.assertEqual(docs.scoped_issue_urls(body, [base]), [page, another])
        self.assertEqual(
            docs.scoped_issue_urls(page, ["https://docs.zepp.com/"]), [page]
        )
        self.assertEqual(docs.scoped_issue_urls(body, []), [])
        self.assertEqual(docs.scoped_issue_urls(" " * (128 * 1024) + page, [base]), [])

    def test_scope_requires_a_canonical_public_origin_or_slash_terminated_prefix(self):
        origin = "https://docs.zepp.com/"
        self.assertEqual(docs.validate_documentation_scopes([origin]), [origin])
        for scopes in (
            [origin, origin],
            [origin + "docs"],
            [origin + "docs/*"],
            [origin + "docs/?token=opaque"],
            [origin + "a" * 65 + "/"],
            [origin + "0123456789abcdef0123456789abcdef/"],
            ["https://doc.local/"],
            ["https://localhost/"],
            ["https://public.example.org@127.0.0.1/"],
        ):
            with self.subTest(scopes=scopes), self.assertRaises(docs.ReferenceError):
                docs.validate_documentation_scopes(scopes)

    def test_keeps_exact_urls_and_resolves_only_approved_numeric_ids(self):
        urls = [
            URL,
            "https://reader.example.org/",
            "https://docs.example.com/specs/Guide~2/",
        ]
        approved = docs.validate_catalog(urls)
        self.assertEqual(approved, urls)
        self.assertIsNot(approved, urls)
        self.assertEqual(docs.validate_selection(urls, [3, 1]), [urls[2], URL])
        self.assertEqual(docs.validate_selection([], []), [])
        self.assertEqual(docs.validate_selection(urls, []), [])
        self.assertEqual(
            len(docs.validate_catalog([f"{URL}/{i}" for i in range(6)])), 6
        )
        for value in (
            [URL, URL],
            [f"{URL}/{i}" for i in range(7)],
            (URL,),
            "unknown",
            [7],
        ):
            with self.subTest(value=value), self.assertRaises(docs.ReferenceError):
                docs.validate_catalog(value)
        for value in (
            [True],
            [1.0],
            ["1"],
            [URL],
            [0],
            [-1],
            [4],
            [1, 1],
            [1, 2, 3, 4],
            (1,),
            None,
        ):
            with self.subTest(value=value), self.assertRaises(docs.ReferenceError):
                docs.validate_selection(urls, value)

    def test_rejects_noncanonical_and_data_bearing_urls_without_echoing_input(self):
        invalid = (
            URL.replace("https", "http"),
            URL.replace(HOST, HOST.upper()),
            URL + "?",
            URL + "#",
            URL + "?secret=synthetic-data",
            URL + "#synthetic-data",
            URL + "/%73ynthetic-data",
            URL + "/%252e%252e",
            URL + "/%2f",
            URL + "/%0d%0a",
            URL + "/./page",
            URL + "/../page",
            URL + "/.git/config",
            URL + "/.env",
            URL + "//page",
            URL + "/x;y",
            URL + "/x=y",
            URL + "\r\n",
            URL + "\\page",
            URL + "/é",
            URL.replace(HOST, "user:synthetic-data@docs.example.com"),
            URL.replace(HOST, HOST + ":443"),
            URL.replace(HOST, HOST + "."),
            URL.replace(HOST, "docs..example.com"),
            URL.replace(HOST, "docs.foo_bar.com"),
            URL.replace(HOST, "xn--bcher-kva.example.com"),
            URL.replace(HOST, "bücher.example.com"),
            URL.replace(HOST, "service"),
            URL.replace(HOST, "docs.local"),
            URL.replace(HOST, "metadata.google.internal"),
            URL.replace(HOST, "127.0.0.1"),
            URL.replace(HOST, "2130706433"),
            URL.replace(HOST, "0x7f.1"),
            URL.replace(HOST, "[::1]"),
            URL.replace(HOST, PUBLIC_IPV4),
            f"https://{HOST}",
            " " + URL,
            URL + "x" * docs.MAX_URL_LENGTH,
        )
        for url in invalid:
            with self.subTest(url=url), self.assertRaises(docs.ReferenceError) as error:
                docs.validate_catalog([url])
            self.assertNotIn("synthetic-data", str(error.exception))


class ReferenceFetchTests(unittest.TestCase):
    def setUp(self):
        self.lookup = self.enterContext(
            patch.object(socket, "getaddrinfo", return_value=[dns_answer()])
        )
        self.open_socket = self.enterContext(patch.object(socket, "socket"))
        self.peer = self.open_socket.return_value.__enter__.return_value
        self.peer.getpeername.return_value = dns_answer()[4]
        self.trust = self.enterContext(
            patch.object(ssl.SSLContext, "load_verify_locations", autospec=True)
        )
        self.wrap = self.enterContext(
            patch.object(ssl.SSLContext, "wrap_socket", autospec=True)
        )
        self.connection = self.wrap.return_value.__enter__.return_value

    def install_response(self, wire, *, chunk_size=None):
        incoming = io.BytesIO(wire)

        def recv_into(buffer, length):
            data = incoming.read(min(chunk_size, length) if chunk_size else length)
            buffer[: len(data)] = data
            return len(data)

        self.connection.recv_into.side_effect = recv_into

    def assert_unavailable(self):
        with self.assertRaises(docs.ReferenceError) as error:
            docs.fetch_reference(URL)
        self.assertEqual(
            str(error.exception),
            "Approved documentation could not be retrieved as a bounded public text document.",
        )
        self.assertTrue(error.exception.__suppress_context__)

    def test_anonymous_get_pins_dns_peer_and_verifies_tls_hostname(self):
        body = b"Device guide\r\n\r\n  channel: HDMI\r\n"
        self.install_response(
            response(body, extra=b"Set-Cookie: session=synthetic-data\r\n"),
            chunk_size=4,
        )
        with patch.dict(
            os.environ,
            {
                "https_proxy": "http://user:synthetic-data@proxy.example.net:8080",
                "ALL_PROXY": "http://proxy.example.net:8080",
                "NETRC": "/synthetic/credentials",
                "SSL_CERT_FILE": "/synthetic/ca.pem",
                "SSL_CERT_DIR": "/synthetic",
                "SSLKEYLOGFILE": "/synthetic/log",
            },
        ):
            result = docs.fetch_reference(URL)
        self.lookup.assert_called_once_with(
            HOST + ".", 443, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP
        )
        self.open_socket.assert_called_once_with(
            socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP
        )
        self.peer.connect.assert_called_once_with((PUBLIC_IPV4, 443))
        self.peer.getpeername.assert_called_once_with()
        context, peer = self.wrap.call_args.args
        self.wrap.assert_called_once_with(context, self.peer, server_hostname=HOST)
        self.assertIs(peer, self.peer)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertIsNone(context.keylog_filename)
        self.trust.assert_called_once_with(cafile="/etc/ssl/certs/ca-certificates.crt")
        self.connection.sendall.assert_called_once_with(
            b"GET /devices/Device_v1.0-guide.html HTTP/1.1\r\nHost: docs.example.com\r\n"
            b"Accept: text/plain, text/html\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
        )
        plain = "Device guide\n\n  channel: HDMI"
        self.assertEqual(
            result,
            {
                "url": URL,
                "sha256": hashlib.sha256(body).hexdigest(),
                "text": plain,
                "text_sha256": hashlib.sha256(plain.encode()).hexdigest(),
            },
        )

    def test_credential_shaped_hosts_and_paths_are_rejected_before_lookup(self):
        for token, url in (
            ("ghp_" + "A" * 36, URL + "/{}"),
            ("npm_" + "0" * 36, URL + "/{}.txt"),
            ("sk-" + "b" * 32, "https://{}.example.com/docs/"),
        ):
            with self.assertRaises(docs.ReferenceError) as error:
                docs.fetch_reference(url.format(token))
            self.assertNotIn(token, str(error.exception))
        self.lookup.assert_not_called()
        self.open_socket.assert_not_called()
        self.connection.sendall.assert_not_called()

    def test_supports_a_public_ipv6_peer(self):
        answer = dns_answer(PUBLIC_IPV6)
        self.lookup.return_value = [answer, dns_answer()]
        self.peer.getpeername.return_value = answer[4]
        self.install_response(response())
        self.assertEqual(docs.fetch_reference(URL)["text"], "Device channel: HDMI")
        self.peer.connect.assert_called_once_with(answer[4])
        self.open_socket.assert_called_once_with(
            socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP
        )

    def test_tcp_failure_prefers_a_fallback_in_the_other_family(self):
        primary = dns_answer(PUBLIC_IPV6)
        fallback = dns_answer()
        self.lookup.return_value = [primary, dns_answer("2606:4700::1001"), fallback]
        self.peer.connect.side_effect = [TimeoutError(), None]
        self.peer.getpeername.return_value = fallback[4]
        self.install_response(response())
        self.assertEqual(docs.fetch_reference(URL)["text"], "Device channel: HDMI")
        self.lookup.assert_called_once()
        self.assertEqual(
            self.open_socket.call_args_list,
            [
                call(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP),
                call(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP),
            ],
        )
        self.assertEqual(
            self.peer.connect.call_args_list, [call(primary[4]), call(fallback[4])]
        )
        self.assertEqual(
            self.peer.settimeout.call_args_list[:2], [call(docs._CONNECT_TIMEOUT)] * 2
        )
        self.wrap.assert_called_once()
        self.connection.sendall.assert_called_once()

    def test_two_tcp_failures_stop_without_tls_even_with_more_dns_answers(self):
        primary = dns_answer()
        fallback = dns_answer("1.1.1.1")
        self.lookup.return_value = [primary, primary, fallback, dns_answer("1.0.0.1")]
        self.peer.connect.side_effect = [ConnectionRefusedError(), TimeoutError()]
        self.assert_unavailable()
        self.lookup.assert_called_once()
        self.assertEqual(
            self.peer.connect.call_args_list, [call(primary[4]), call(fallback[4])]
        )
        self.wrap.assert_not_called()
        self.connection.sendall.assert_not_called()

    def test_socket_creation_fallback_requires_an_unsupported_family_and_other_family(
        self,
    ):
        primary = dns_answer(PUBLIC_IPV6)
        fallback = dns_answer()
        for number, alternate in (
            (EACCES, fallback),
            (EMFILE, fallback),
            (EAFNOSUPPORT, dns_answer("2606:4700::1001")),
        ):
            with self.subTest(number=number, family=alternate[0]):
                self.lookup.return_value = [primary, alternate]
                self.open_socket.reset_mock()
                self.open_socket.side_effect = OSError(number, "synthetic-data")
                self.assert_unavailable()
                self.open_socket.assert_called_once()
                self.wrap.assert_not_called()
        self.lookup.reset_mock()
        self.lookup.return_value = [primary, fallback]
        self.open_socket.reset_mock()
        self.open_socket.side_effect = [
            OSError(EAFNOSUPPORT, "synthetic-data"),
            self.open_socket.return_value,
        ]
        self.install_response(response())
        self.assertEqual(docs.fetch_reference(URL)["text"], "Device channel: HDMI")
        self.lookup.assert_called_once()
        self.assertEqual(
            self.open_socket.call_args_list,
            [
                call(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP),
                call(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP),
            ],
        )
        self.peer.connect.assert_called_once_with(fallback[4])
        self.wrap.assert_called_once()
        self.connection.sendall.assert_called_once()

    def test_tcp_connect_respects_remaining_deadline_before_trying_fallback(self):
        self.lookup.return_value = [dns_answer(), dns_answer(PUBLIC_IPV6)]
        now = 0.0

        def connect(endpoint):
            nonlocal now
            now = 1.0
            raise TimeoutError

        self.peer.connect.side_effect = connect
        with (
            patch.object(docs, "monotonic", lambda: now),
            patch.object(docs, "_TIMEOUT", 1),
        ):
            self.assert_unavailable()
        self.open_socket.assert_called_once()
        self.peer.settimeout.assert_called_once_with(1.0)
        self.wrap.assert_not_called()

    def test_tcp_permission_failure_does_not_retry(self):
        self.lookup.return_value = [dns_answer(), dns_answer(PUBLIC_IPV6)]
        self.peer.connect.side_effect = PermissionError
        self.assert_unavailable()
        self.open_socket.assert_called_once()
        self.wrap.assert_not_called()

    def test_does_not_connect_to_nonpublic_or_mixed_dns(self):
        for address in (
            "0.0.0.0",
            "10.0.0.1",
            "100.64.0.2",
            "127.0.0.1",
            "169.254.169.254",
            "172.16.0.1",
            "192.0.0.9",
            "192.0.2.1",
            "192.88.99.1",
            "192.168.1.1",
            "198.18.0.1",
            "224.0.0.1",
            "255.255.255.255",
            "::",
            "::1",
            "::ffff:127.0.0.1",
            "::ffff:93.184.216.34",
            "64:ff9b::7f00:1",
            "2001:db8::1",
            "2002:7f00:1::1",
            "3fff::1",
            "fc00::1",
            "fe80::1",
            "ff0e::1",
        ):
            with self.subTest(address=address):
                self.lookup.return_value = [dns_answer(address)]
                self.assert_unavailable()
                self.lookup.return_value.insert(0, dns_answer())
                self.assert_unavailable()
        self.open_socket.assert_not_called()

    def test_peer_mismatch_and_certificate_failure_stop_before_request(self):
        self.lookup.return_value = [dns_answer(), dns_answer(PUBLIC_IPV6)]
        self.peer.getpeername.return_value = ("127.0.0.1", 443)
        self.assert_unavailable()
        self.wrap.assert_not_called()
        self.open_socket.assert_called_once()
        self.open_socket.reset_mock()
        self.peer.getpeername.return_value = dns_answer()[4]
        self.wrap.side_effect = ssl.SSLCertVerificationError("synthetic-data")
        self.assert_unavailable()
        self.open_socket.assert_called_once()
        self.connection.sendall.assert_not_called()

    def test_does_not_follow_redirects_or_accept_partial_responses(self):
        self.lookup.return_value = [dns_answer(), dns_answer(PUBLIC_IPV6)]
        for status in (
            b"101 Switching Protocols",
            b"206 Partial Content",
            b"301 Moved",
            b"302 Found",
            b"307 Temporary",
        ):
            with self.subTest(status=status):
                self.lookup.reset_mock()
                self.open_socket.reset_mock()
                self.install_response(
                    b"HTTP/1.1 "
                    + status
                    + b"\r\nLocation: https://other.example.org/file\r\n\r\n"
                )
                self.assert_unavailable()
                self.lookup.assert_called_once()
                self.open_socket.assert_called_once()

    def test_extracts_html_as_plain_text_without_loads_or_hidden_markup(self):
        body = (
            b"<!doctype html><html><head><title>hidden title</title></head><body>"
            b'<h2 id="private">Device &amp; connector</h2><!-- hidden comment -->'
            b'<script src="https://other.example.org/load">hidden script</script><style>hidden style</style>'
            b"<template><svg><text>hidden nested template</text></svg></template><iframe>hidden frame</iframe>"
            b'<p>Use <a href="https://other.example.org/path">HDMI</a>&#x202e;.</p></body></html>'
        )
        self.install_response(response(body, b'Text/HTML; charset="UTF-8"'))
        result = docs.fetch_reference(URL)
        self.assertEqual(result["text"], "Device & connector\n\nUse HDMI.")
        self.assertEqual(result["sha256"], hashlib.sha256(body).hexdigest())
        self.lookup.assert_called_once()
        self.connection.sendall.assert_called_once()

    def test_html_limits_incomplete_markup_and_keeps_large_ignored_raw_text_inert(self):
        body = (
            b"<h2>Device</h2><script/>" + b"hidden " * 10000 + b"</script><p>HDMI</p>"
        )
        self.install_response(response(body, b"text/html"))
        self.assertEqual(docs.fetch_reference(URL)["text"], "Device\n\nHDMI")
        for prefix in (b"<!--", b'<div attribute="', b"<?"):
            with self.subTest(prefix=prefix):
                body = (
                    b"<h2>Device</h2>"
                    + prefix
                    + b"x" * (2 * docs._MAX_HTML_TOKEN_CHARS)
                )
                self.install_response(response(body, b"text/html"))
                self.assert_unavailable()

    def test_accepts_unambiguous_bounded_chunks_and_hashes_only_entity_bytes(self):
        self.install_response(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=us-ascii\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"6\r\nDevice\r\n5\r\n HDMI\r\n0\r\n\r\n",
            chunk_size=3,
        )
        result = docs.fetch_reference(URL)
        self.assertEqual(result["text"], "Device HDMI")
        self.assertEqual(result["sha256"], hashlib.sha256(b"Device HDMI").hexdigest())

    def test_rejects_oversized_ambiguous_or_non_document_responses(self):
        raw = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
        chunks = raw + b"Transfer-Encoding: chunked\r\n\r\n"
        invalid = {
            "header bound": response(
                extra=b"X-Padding: " + b"p" * docs._MAX_HEADER_BYTES + b"\r\n"
            ),
            "body bound": raw + b"Content-Length: 262145\r\n\r\n",
            "text bound": response("é".encode() * (docs.MAX_TEXT_BYTES // 2 + 1)),
            "short body": raw + b"Content-Length: 6\r\n\r\nHDMI",
            "no framing": raw + b"\r\nHDMI",
            "duplicate length": response(extra=b"content-length: 1\r\n"),
            "duplicate media": response(
                extra=b"content-type: application/octet-stream\r\n"
            ),
            "transfer and length": response(extra=b"Transfer-Encoding: chunked\r\n"),
            "transfer coding": raw + b"Transfer-Encoding: gzip, chunked\r\n\r\n",
            "chunk size": chunks + b"40001\r\n",
            "chunk extension": chunks + b"1;private=value\r\nA\r\n0\r\n\r\n",
            "chunk delimiter": chunks + b"1\r\nA\n\n0\r\n\r\n",
            "chunk trailer": chunks + b"1\r\nA\r\n0\r\nTemplate: ignore\r\n\r\n",
            "chunk wire bound": chunks
            + b"1\r\nA\r\n" * (docs._MAX_WIRE_BYTES // 6 + 1)
            + b"0\r\n\r\n",
            "obs fold": response(extra=b"X-Test: field\r\n continuation\r\n"),
            "malformed header": response(extra=b"Content-Type : text/html\r\n"),
            "gzip": response(extra=b"Content-Encoding: gzip\r\n"),
            "attachment": response(extra=b"Content-Disposition: attachment\r\n"),
            "partial body": response(extra=b"Content-Range: bytes 0-4/9\r\n"),
            "non-text": response(content_type=b"application/zip"),
            "binary": response(body=b"A\x00\x00B"),
            "pdf": response(body=b"%PDF-1.4 This is a mislabelled PDF"),
            "unsupported charset": response(content_type=b"text/plain; charset=latin1"),
            "invalid UTF-8": response(body=b"\xff\xfe"),
            "invalid ASCII": response(
                body="é".encode(), content_type=b"text/plain; charset=us-ascii"
            ),
            "empty HTML": response(
                body=b"<script>only hidden content</script>", content_type=b"text/html"
            ),
        }
        for case, wire in invalid.items():
            with self.subTest(case=case):
                self.install_response(wire)
                self.assert_unavailable()

    def test_dns_wait_has_a_deadline_and_cannot_start_a_connection_later(self):
        entered, release, finished = Event(), Event(), Event()

        def stalled_lookup(*args):
            entered.set()
            try:
                release.wait(1)
                return [dns_answer()]
            finally:
                finished.set()

        self.lookup.side_effect = stalled_lookup
        try:
            with patch.object(docs, "_TIMEOUT", 0.05):
                self.assert_unavailable()
            self.assertTrue(entered.wait(1))
            self.open_socket.assert_not_called()
        finally:
            release.set()
        self.assertTrue(finished.wait(1))
        self.open_socket.assert_not_called()

    def test_slow_progress_does_not_extend_request_deadline(self):
        self.install_response(response(), chunk_size=1)
        read = self.connection.recv_into.side_effect
        now = 0.0

        def recv_into(buffer, length):
            nonlocal now
            now += 0.25
            return read(buffer, length)

        self.connection.recv_into.side_effect = recv_into
        with (
            patch.object(docs, "monotonic", lambda: now),
            patch.object(docs, "_TIMEOUT", 1),
        ):
            self.assert_unavailable()
        self.assertEqual(self.connection.recv_into.call_count, 4)

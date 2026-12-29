"""Validate documentation approvals and fetch selected public text in the runner."""

from errno import EAFNOSUPPORT
import hashlib
from html.parser import HTMLParser
import io
import ipaddress
from queue import Empty, Queue
import re
import socket
import ssl
from threading import BoundedSemaphore, Thread
from time import monotonic
from unicodedata import category

from .finding_metadata import CREDENTIAL, SOURCE_CREDENTIAL

MAX_CATALOG_URLS = 6
MAX_DOCUMENTATION_SCOPES = 6
MAX_URL_LENGTH = 2048
MAX_TEXT_BYTES = 24 * 1024
ISSUE_REFERENCE_BINDING = "documentation_issue_reference"
PUBLIC_ISSUE_REQUIRED = "Issue documentation requires a current public GitHub repository. Queue the issue again."
_MAX_BODY_BYTES = 256 * 1024
_MAX_HEADER_BYTES = 16 * 1024
_MAX_WIRE_BYTES = _MAX_BODY_BYTES + 2 * _MAX_HEADER_BYTES
_MAX_HTML_TOKEN_CHARS = 8 * 1024
_MAX_ISSUE_URLS = 32
_TIMEOUT = 10.0
_CONNECT_TIMEOUT = 2.0
_PORT = 443
_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
_DNS_SLOTS = BoundedSemaphore(2)
_URL = re.compile(r"https://([^/]{1,253})(/[a-zA-Z0-9._~/-]*)")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ISSUE_URL = re.compile(
    r"(?<!\S)(https://[^\s<>]+)(?=\s|\Z)|(?<=\]\()(https://[^\s()<>]+)(?=\))|(?<=<)(https://[^\s<>]+)(?=>)"
)
_PAGE_SEGMENT = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9._~-]{0,62}[a-zA-Z0-9])?")
_PAGE_IDENTIFIER = re.compile(
    r"(?i)(?:[a-f0-9]{16,}|[0-9]{8,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})(?:\.|/|$)"
)
_LOCAL_SUFFIXES = frozenset(
    (
        "alt",
        "arpa",
        "corp",
        "example",
        "home",
        "internal",
        "intranet",
        "invalid",
        "lan",
        "local",
        "localhost",
        "onion",
        "test",
    )
)
_IPV4_EXCLUDED = tuple(map(ipaddress.IPv4Network, ("192.0.0.0/24", "192.88.99.0/24")))
_IPV6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
_IPV6_EXCLUDED = tuple(
    map(ipaddress.IPv6Network, ("2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20"))
)
_HEADER = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):([\t\x20-\x7e\x80-\xff]*)\r\n")
_CONTENT_TYPE = re.compile(
    rb'text/(plain|html)(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*("?)(utf-8|us-ascii)\2)?',
    re.I,
)
_RESPONSE_FIELDS = frozenset(
    (
        b"content-type",
        b"content-length",
        b"content-encoding",
        b"content-disposition",
        b"content-range",
        b"content-transfer-encoding",
        b"transfer-encoding",
        b"trailer",
    )
)
_FETCH_ERROR = (
    "Approved documentation could not be retrieved as a bounded public text document."
)


class ReferenceError(ValueError):
    pass


def _parse_url(url: str) -> tuple[str, str]:
    match = (
        _URL.fullmatch(url) if type(url) is str and len(url) <= MAX_URL_LENGTH else None
    )
    if match:
        host, path = match.groups()
        labels = host.split(".")
        if (
            len(labels) > 1
            and re.fullmatch(r"[a-z]{2,63}", labels[-1])
            and labels[-1] not in _LOCAL_SUFFIXES
            and all(
                _LABEL.fullmatch(label) and not label.startswith("xn--")
                for label in labels
            )
            and "//" not in path
            and not any(part.startswith(".") for part in path.split("/"))
            and not CREDENTIAL.search(url)
            and not SOURCE_CREDENTIAL.search(url)
        ):
            return host, path
    raise ReferenceError(
        "Use an exact public HTTPS documentation URL with a canonical host and path."
    )


def validate_catalog(urls: list[str]) -> list[str]:
    if type(urls) is not list or len(urls) > MAX_CATALOG_URLS:
        raise ReferenceError("Approve at most six distinct documentation URLs.")
    for url in urls:
        _parse_url(url)
    if len(set(urls)) != len(urls):
        raise ReferenceError("Approve at most six distinct documentation URLs.")
    return urls.copy()


def _is_documentation_path(path: str) -> bool:
    segments = path.strip("/").split("/") if path != "/" else []
    return len(segments) <= 16 and all(
        _PAGE_SEGMENT.fullmatch(segment) and not _PAGE_IDENTIFIER.match(segment)
        for segment in segments
    )


def validate_documentation_scopes(scopes: list[str]) -> list[str]:
    error = "Enter up to six distinct public HTTPS origins or path prefixes ending in a slash."
    if type(scopes) is not list or len(scopes) > MAX_DOCUMENTATION_SCOPES:
        raise ReferenceError(error)
    for scope in scopes:
        try:
            _, path = _parse_url(scope)
        except ReferenceError:
            raise ReferenceError(error) from None
        if not path.endswith("/") or not _is_documentation_path(path):
            raise ReferenceError(error)
    if len(set(scopes)) != len(scopes):
        raise ReferenceError(error)
    return scopes.copy()


def scoped_issue_urls(body: str, scopes: list[str]) -> list[str]:
    """Extract complete URL literals. The caller verifies public issue provenance."""
    approved = tuple(validate_documentation_scopes(scopes))
    if not approved or not isinstance(body, str) or len(body) > 128 * 1024:
        return []
    urls: dict[str, None] = {}
    for match in _ISSUE_URL.finditer(body):
        url = next(value for value in match.groups() if value is not None)
        if not url.startswith(approved):
            continue
        try:
            _, path = _parse_url(url)
        except ReferenceError:
            continue
        if not _is_documentation_path(path):
            continue
        urls[url] = None
        if len(urls) == _MAX_ISSUE_URLS:
            break
    return list(urls)


def frozen_instruction_texts(snapshot: dict) -> tuple[str, ...]:
    effective = snapshot.get("effective")
    if not isinstance(effective, dict):
        return ()
    instructions = [
        value for key, value in effective.items() if key.endswith("_instructions")
    ]
    factory = effective.get("factory")
    roles = factory.get("roles") if isinstance(factory, dict) else None
    if isinstance(roles, dict):
        instructions.extend(
            role.get("instructions")
            for role in roles.values()
            if isinstance(role, dict)
        )
    return tuple(value for value in instructions if isinstance(value, str) and value)


def withheld_catalog_snapshot(snapshot: dict) -> dict:
    """Project a fenced run snapshot for reporting and reconciliation."""
    safe = {
        key: value
        for key, value in snapshot.items()
        if key not in {"documentation_urls", ISSUE_REFERENCE_BINDING}
    }
    effective = safe.get("effective")
    if not isinstance(effective, dict):
        return safe
    effective = {
        key: "" if key.endswith("_instructions") else value
        for key, value in effective.items()
    }
    factory = effective.get("factory")
    roles = factory.get("roles") if isinstance(factory, dict) else None
    if isinstance(factory, dict) and isinstance(roles, dict):
        effective["factory"] = {
            **factory,
            "roles": {
                role: (
                    {**value, "instructions": ""}
                    if isinstance(value, dict) and "instructions" in value
                    else value
                )
                for role, value in roles.items()
            },
        }
    safe["effective"] = effective
    return safe


def validate_selection(urls: list[str], ids: list[int]) -> list[str]:
    approved = validate_catalog(urls)
    if (
        type(ids) is not list
        or len(ids) > 3
        or any(
            type(index) is not int or not 1 <= index <= len(approved) for index in ids
        )
        or len(set(ids)) != len(ids)
    ):
        raise ReferenceError(
            "Choose up to three distinct approved documentation reference IDs."
        )
    return [approved[index - 1] for index in ids]


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if not address.is_global or address.is_reserved or address.is_multicast:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return not any(address in network for network in _IPV4_EXCLUDED)
    return (
        address in _IPV6_GLOBAL_UNICAST
        and not address.scope_id
        and not any(address in network for network in _IPV6_EXCLUDED)
    )


def _resolve(
    host: str, deadline: float
) -> list[tuple[int, tuple[str, int] | tuple[str, int, int, int]]]:
    result: Queue = Queue(maxsize=1)

    def lookup():
        try:
            result.put(
                socket.getaddrinfo(
                    host + ".",
                    _PORT,
                    socket.AF_UNSPEC,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                )
            )
        except Exception:
            result.put([])
        finally:
            _DNS_SLOTS.release()

    # Bound outstanding libc lookups even if the resolver has not returned by the request deadline.
    if not _DNS_SLOTS.acquire(timeout=_remaining(deadline)):
        raise TimeoutError
    try:
        Thread(target=lookup, daemon=True).start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise ReferenceError(_FETCH_ERROR) from None
    answers = result.get(timeout=_remaining(deadline))
    if not answers or len(answers) > 32:
        raise ReferenceError(_FETCH_ERROR)
    for family, _, _, _, endpoint in answers:
        address = ipaddress.ip_address(endpoint[0])
        if not _is_public(address) or endpoint[1] != _PORT:
            raise ReferenceError(_FETCH_ERROR)
        if family == socket.AF_INET and address.version == 4 and len(endpoint) == 2:
            continue
        if family != socket.AF_INET6 or address.version != 6 or endpoint[2:] != (0, 0):
            raise ReferenceError(_FETCH_ERROR)
    addresses = [(family, endpoint) for family, _, _, _, endpoint in answers]
    first = addresses[0]
    alternatives = [address for address in addresses[1:] if address != first]
    if not alternatives:
        return [first]
    fallback = next(
        (address for address in alternatives if address[0] != first[0]), alternatives[0]
    )
    return [first, fallback]


class _BoundedReader(io.RawIOBase):
    def __init__(self, peer: ssl.SSLSocket, deadline: float):
        super().__init__()
        self.peer = peer
        self.deadline = deadline
        self.remaining = _MAX_WIRE_BYTES

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        self.peer.settimeout(_remaining(self.deadline))
        count = (
            self.peer.recv_into(buffer, min(len(buffer), self.remaining))
            if self.remaining
            else 0
        )
        self.remaining -= count
        return count


def _response_headers(stream: io.BufferedReader) -> tuple[bytes, dict[bytes, bytes]]:
    status = stream.readline(_MAX_HEADER_BYTES)
    if not re.fullmatch(rb"HTTP/1\.[01] 200(?: [\x20-\x7e]*)?\r\n", status):
        raise ReferenceError(_FETCH_ERROR)
    remaining = _MAX_HEADER_BYTES - len(status)
    headers: dict[bytes, bytes] = {}
    while remaining >= 2:
        line = stream.readline(remaining)
        if line == b"\r\n":
            return status[:8], headers
        match = _HEADER.fullmatch(line)
        if not match:
            break
        remaining -= len(line)
        name, value = match.groups()
        name = name.lower()
        if name in _RESPONSE_FIELDS:
            if name in headers:
                break
            headers[name] = value.strip(b" \t")
    raise ReferenceError(_FETCH_ERROR)


def _response_body(stream: io.BufferedReader) -> tuple[bytes, bytes, str]:
    version, headers = _response_headers(stream)
    media = _CONTENT_TYPE.fullmatch(headers.get(b"content-type", b""))
    if (
        not media
        or headers.get(b"content-encoding", b"identity").lower() != b"identity"
        or headers.get(b"content-disposition", b"inline").lower() != b"inline"
        or headers.keys() & {b"content-range", b"content-transfer-encoding", b"trailer"}
    ):
        raise ReferenceError(_FETCH_ERROR)
    encoding = "ascii" if (media[3] or b"").lower() == b"us-ascii" else "utf-8-sig"
    size = headers.get(b"content-length")
    if b"transfer-encoding" in headers:
        if (
            size is not None
            or version != b"HTTP/1.1"
            or headers[b"transfer-encoding"].lower() != b"chunked"
        ):
            raise ReferenceError(_FETCH_ERROR)
        body = bytearray()
        while True:
            line = stream.readline(10)
            if not re.fullmatch(rb"[0-9a-fA-F]{1,8}\r\n", line):
                raise ReferenceError(_FETCH_ERROR)
            length = int(line, 16)
            if length + len(body) > _MAX_BODY_BYTES:
                raise ReferenceError(_FETCH_ERROR)
            chunk = stream.read(length)
            if len(chunk) != length or stream.read(2) != b"\r\n":
                raise ReferenceError(_FETCH_ERROR)
            if not length:
                return bytes(body), media[1].lower(), encoding
            body.extend(chunk)
    if size is None or not re.fullmatch(rb"[0-9]{1,8}", size):
        raise ReferenceError(_FETCH_ERROR)
    length = int(size)
    if not 0 < length <= _MAX_BODY_BYTES:
        raise ReferenceError(_FETCH_ERROR)
    data = stream.read(length)
    if len(data) != length:
        raise ReferenceError(_FETCH_ERROR)
    return data, media[1].lower(), encoding


class _DocumentText(HTMLParser):
    _HIDDEN = frozenset(
        (
            "head",
            "script",
            "style",
            "title",
            "template",
            "noscript",
            "svg",
            "math",
            "iframe",
            "object",
            "textarea",
        )
    )
    _BREAKS = frozenset(
        (
            "article",
            "br",
            "div",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "li",
            "main",
            "p",
            "pre",
            "section",
            "td",
            "th",
            "tr",
        )
    )

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._HIDDEN:
            self.hidden.append(tag)
        elif not self.hidden and tag in self._BREAKS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag not in {"svg", "math"}:
            self.handle_starttag(tag, attrs)
            if tag in self.CDATA_CONTENT_ELEMENTS:
                self.set_cdata_mode(tag)

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def extract(self, source: str, deadline: float) -> str:
        for offset in range(0, len(source), 2048):
            _remaining(deadline)
            self.feed(source[offset : offset + 2048])
            if self.cdata_elem in self._HIDDEN and len(self.rawdata) > 32:
                # Discard ignored raw text while preserving a partial closing tag across chunks.
                closing = self.interesting.search(self.rawdata)
                self.rawdata = (
                    self.rawdata[closing.start() :] if closing else self.rawdata[-32:]
                )
            if len(self.rawdata) > _MAX_HTML_TOKEN_CHARS:
                raise ReferenceError(_FETCH_ERROR)
        self.close()
        return "".join(self.parts)


def _document_text(body: bytes, media: bytes, encoding: str, deadline: float) -> str:
    source = body.decode(encoding)
    if body.startswith(b"%PDF-") or any(
        category(char) == "Cc" and char not in "\t\r\n" for char in source
    ):
        raise ReferenceError(_FETCH_ERROR)
    if media == b"html":
        source = _DocumentText().extract(source, deadline)
    source = "".join(
        char
        for char in source
        if category(char) not in {"Cc", "Cf", "Cs"} or char in "\t\r\n"
    )
    plain = "\n".join(line.rstrip() for line in source.splitlines()).strip()
    plain = re.sub(r"\n{3,}", "\n\n", plain)
    if not plain or len(plain.encode("utf-8")) > MAX_TEXT_BYTES:
        raise ReferenceError(_FETCH_ERROR)
    return plain


def fetch_reference(url: str) -> dict[str, str]:
    host, path = _parse_url(url)
    deadline = monotonic() + _TIMEOUT
    try:
        addresses = _resolve(host, deadline)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(cafile=_CA_BUNDLE)
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\nAccept: text/plain, text/html\r\n"
            "Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        for family, endpoint in addresses:
            timeout = min(_CONNECT_TIMEOUT, _remaining(deadline))
            try:
                peer_socket = socket.socket(
                    family, socket.SOCK_STREAM, socket.IPPROTO_TCP
                )
            except OSError as error:
                if error.errno != EAFNOSUPPORT or family == addresses[-1][0]:
                    raise
                continue
            with peer_socket as peer:
                peer.settimeout(timeout)
                try:
                    peer.connect(endpoint)
                except PermissionError:
                    raise
                except OSError:
                    continue
                if peer.getpeername() != endpoint:
                    raise ReferenceError(_FETCH_ERROR)
                peer.settimeout(_remaining(deadline))
                with tls.wrap_socket(peer, server_hostname=host) as connection:
                    connection.settimeout(_remaining(deadline))
                    connection.sendall(request)
                    with io.BufferedReader(
                        _BoundedReader(connection, deadline)
                    ) as stream:
                        body, media, encoding = _response_body(stream)
            break
        else:
            raise ReferenceError(_FETCH_ERROR)
        plain = _document_text(body, media, encoding, deadline)
        _remaining(deadline)
        return {
            "url": url,
            "sha256": hashlib.sha256(body).hexdigest(),
            "text": plain,
            "text_sha256": hashlib.sha256(plain.encode("utf-8")).hexdigest(),
        }
    except (OSError, ValueError, AssertionError, EOFError, Empty):
        raise ReferenceError(_FETCH_ERROR) from None

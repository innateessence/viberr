"""Read exact public artifacts through the existing scoped HTTPS downloader."""

from dataclasses import dataclass
from html.parser import HTMLParser
from http.client import IncompleteRead
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from .build_downloads import (
    DownloadExit,
    PackageError,
    STORAGE_ERRORS,
    publisher_response,
    read_package,
    response_length,
    verify_package_bytes,
)
from .build_plan import MAX_DOWNLOAD_BYTES, MAX_PACKAGE_BYTES, PACKAGE_ORIGINS
from .contracts import Rejected, canonical, digest

MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_TOTAL_METADATA_BYTES = 32 * 1024 * 1024
MAX_METADATA_READS = 512
CHECKSUM = r"[0-9a-fA-F]{64}(?:[0-9a-fA-F]{64})?"
CHECKSUM_ROW = re.compile(rf"({CHECKSUM})(?:  | \*)(.+)")
SIZED_CHECKSUM_ROW = re.compile(rf"\s*({CHECKSUM})[ \t]+([0-9]{{1,10}})[ \t]+(.+)")


class AcquisitionHold(Rejected):
    """A public reference did not establish authority for the requested bytes."""


def _origin_root(url, hosts):
    parsed = urlsplit(url)
    roots = (
        PACKAGE_ORIGINS.get(parsed.netloc, ())
        if parsed.scheme == "https"
        and parsed.netloc in hosts
        and not (parsed.query or parsed.fragment)
        else ()
    )
    for prefix in roots:
        if parsed.path.startswith(prefix):
            return urlunsplit(("https", parsed.netloc, prefix, "", ""))
    raise AcquisitionHold("The project input URL is outside the approved public paths.")


def acquisition_hosts(batch, allowed):
    hosts = set()
    for entry in batch:
        reject_artifact_alias(entry)
        for field in ("url", "metadata_url"):
            if field in entry:
                hosts.add(urlsplit(_origin_root(entry[field], allowed)).netloc)
    return sorted(hosts)


def reject_artifact_alias(entry):
    if metadata := entry.get("metadata_url"):
        artifact = urlsplit(entry["url"])
        checked = urlsplit(metadata)
        if artifact.netloc == checked.netloc and unquote(artifact.path) == unquote(
            checked.path
        ):
            raise AcquisitionHold(
                "An artifact cannot serve as its own integrity metadata."
            )


class Links(HTMLParser):
    def __init__(self, url):
        super().__init__()
        self.url = url
        self.references = set()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for name, value in attrs:
                if name == "href" and value:
                    try:
                        self.references.add(urljoin(self.url, value))
                    except ValueError:
                        continue


@dataclass(frozen=True)
class Integrity:
    checksum: str
    size: int | None = None

    @property
    def sha256(self):
        return self.checksum if len(self.checksum) == 64 else ""

    @property
    def sha512(self):
        return self.checksum if len(self.checksum) == 128 else ""


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("A checksum record includes duplicate fields.")
    return fields


def _integrity(content, metadata_url, artifact_url):
    """Only a checksum explicitly associated with this URL can authorize it."""
    try:
        document = content.decode("utf-8")
    except UnicodeError:
        raise AcquisitionHold(
            "Publisher metadata is not readable checksum evidence."
        ) from None

    candidates = []
    if document.lstrip().startswith(("[", "{")):
        try:
            rows = json.loads(document, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            raise AcquisitionHold("Publisher checksum metadata is invalid.") from None
        if isinstance(rows, dict):
            rows = rows.get("artifacts", [rows])
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict) or row.get("url") != artifact_url:
                    continue
                checksum, size = row.get("sha256"), row.get("size")
                if (
                    isinstance(checksum, str)
                    and re.fullmatch(r"[0-9a-fA-F]{64}", checksum)
                    and (
                        size is None
                        or type(size) is int
                        and 0 < size <= MAX_PACKAGE_BYTES
                    )
                ):
                    candidates.append(Integrity(checksum.lower(), size))

    for algorithm, width in (("sha256", 64), ("sha512", 128)):
        if metadata_url == f"{artifact_url}.{algorithm}" and re.fullmatch(
            rf"[0-9a-fA-F]{{{width}}}", document.strip()
        ):
            candidates.append(Integrity(document.strip().lower()))
    name = unquote(artifact_url.rpartition("/")[2])
    for line in document.splitlines():
        sized = SIZED_CHECKSUM_ROW.fullmatch(line)
        if sized and sized[3] == name and 0 < int(sized[2]) <= MAX_PACKAGE_BYTES:
            candidates.append(Integrity(sized[1].lower(), int(sized[2])))
            continue
        row = CHECKSUM_ROW.fullmatch(line)
        if row and row[2] == name:
            candidates.append(Integrity(row[1].lower()))

    if len(candidates) != 1:
        raise AcquisitionHold(
            "Publisher metadata did not verify one exact artifact checksum."
        )
    return candidates.pop()


class PublisherInputs:
    def __init__(
        self,
        endpoint,
        hosts,
        remaining,
        *,
        respond=publisher_response,
        input_bytes=MAX_DOWNLOAD_BYTES,
    ):
        self.endpoint, self.hosts, self.remaining = endpoint, hosts, remaining
        self.respond = respond
        self.indexes = {}
        self.metadata = {}
        self.metadata_bytes = 0
        self.reads = 0
        self.transferred = 0
        self.input_bytes = input_bytes
        self.reused_inputs = 0
        self.reused_bytes = 0

    def response(self, url):
        _origin_root(url, self.hosts)
        parts = urlsplit(url)
        return self.respond(self.endpoint, parts.netloc, parts.path)

    def spend(self, size):
        self.remaining -= size
        self.transferred += size
        if self.remaining < 0:
            raise AcquisitionHold(
                "Project acquisition reached its cumulative download limit."
            )

    def counted(self, response, length):
        owner = self

        class Reader:
            unread = length

            def read(self, size):
                if self.unread == 0:
                    return b""
                if not owner.remaining:
                    raise AcquisitionHold(
                        "Project acquisition reached its cumulative download limit."
                    )
                size = min(size, owner.remaining)
                if self.unread is not None:
                    size = min(size, self.unread)
                try:
                    block = response.read(size)
                except IncompleteRead as error:
                    owner.spend(len(error.partial))
                    raise
                owner.spend(len(block))
                if self.unread is not None:
                    self.unread -= len(block)
                return block

        return Reader()

    def read_metadata(self, url):
        if url not in self.metadata:
            limit = min(
                MAX_METADATA_BYTES,
                self.remaining,
                MAX_TOTAL_METADATA_BYTES - self.metadata_bytes,
            )
            if self.reads >= MAX_METADATA_READS or limit <= 0:
                raise AcquisitionHold("Project acquisition reached its metadata limit.")
            self.reads += 1
            with self.response(url) as response:
                expected = response_length(response)
                if expected is not None and not 0 < expected <= limit:
                    raise AcquisitionHold("Publisher metadata exceeds its byte limit.")
                content = self.counted(response, expected).read(limit + 1)
            self.metadata_bytes += len(content)
            # Without Content-Length a read at the transfer limit cannot prove EOF.
            may_have_more = (
                expected is None and len(content) == limit and not self.remaining
            )
            if (
                not content
                or len(content) > limit
                or may_have_more
                or expected not in (None, len(content))
            ):
                raise AcquisitionHold(
                    "Publisher metadata is incomplete or exceeds its byte limit."
                )
            self.metadata[url] = content
        return self.metadata[url]

    def links(self, url):
        if url not in self.indexes:
            index = Links(url)
            index.feed(self.read_metadata(url).decode("utf-8", errors="replace"))
            index.close()
            self.indexes[url] = index.references
        return self.indexes[url]

    def directory_links(self, url):
        root = _origin_root(url, self.hosts)
        directory = url.rpartition("/")[0] + "/"
        if not directory.startswith(root):
            raise AcquisitionHold(
                "The publisher must link to an exact artifact or metadata file."
            )
        parent = root
        for name in (
            directory[len(root) :].strip("/").split("/") if directory != root else ()
        ):
            child = f"{parent}{name}/"
            if child not in self.links(parent):
                raise AcquisitionHold(
                    "The publisher did not link to the requested public path."
                )
            parent = child
        return self.links(directory)

    def evidence(self, entry):
        reject_artifact_alias(entry)
        url = entry["url"]
        metadata_url = entry.get("metadata_url")
        if (
            metadata_url is not None
            and metadata_url.rpartition("/")[0] != url.rpartition("/")[0]
        ):
            raise AcquisitionHold(
                "Integrity metadata must be in the same published directory as its artifact."
            )
        links = self.directory_links(url)
        if url not in links:
            raise AcquisitionHold(
                "The publisher did not link to the requested artifact."
            )
        if metadata_url is None:
            metadata_url = next(
                (
                    f"{url}.{algorithm}"
                    for algorithm in ("sha256", "sha512")
                    if f"{url}.{algorithm}" in links
                ),
                None,
            )
        if metadata_url is None or metadata_url not in links:
            raise AcquisitionHold(
                "The publisher did not link to independent integrity metadata."
            )
        content = self.read_metadata(metadata_url)
        integrity = _integrity(content, metadata_url, url)
        proof = {
            "url": url,
            "metadata_url": metadata_url,
            "metadata_sha256": digest(content),
            "checksum": integrity.checksum,
            "size": integrity.size,
        }
        return integrity, proof

    @staticmethod
    def materialize(source, directory, integrity, limit, size):
        with NamedTemporaryFile(dir=directory, delete=False) as output:
            temporary = Path(output.name)
            try:
                checksum, actual_size = verify_package_bytes(
                    source,
                    limit=limit,
                    size=size,
                    sha256=integrity.sha256,
                    sha512=integrity.sha512,
                    output=output,
                )
                output.close()
                temporary.replace(directory / checksum)
            finally:
                temporary.unlink(missing_ok=True)
        return checksum, actual_size

    def reuse(self, path, directory, integrity, limit):
        if path is None:
            return None
        try:
            with read_package(path) as stream:
                return self.materialize(
                    stream, directory, integrity, limit, integrity.size
                )
        except PackageError:
            return None
        except OSError as error:
            if error.errno in STORAGE_ERRORS:
                raise
            return None

    def download(self, url, directory, integrity, limit):
        limit = min(limit, self.remaining)
        if limit <= 0:
            raise AcquisitionHold(
                "Project acquisition reached its cumulative download limit."
            )
        if integrity.size is not None and integrity.size > limit:
            raise PackageError(
                "The input size differs from its verified bound.",
                setup_exit=DownloadExit.INTEGRITY,
            )
        with self.response(url) as response:
            length = response_length(response)
            if length is not None and (
                not 0 < length <= limit or integrity.size not in (None, length)
            ):
                raise PackageError(
                    "The input size differs from its verified bound.",
                    setup_exit=DownloadExit.INTEGRITY,
                )
            return self.materialize(
                self.counted(response, length),
                directory,
                integrity,
                limit,
                integrity.size or length,
            )

    def fetch(self, entry, directory, candidate=None):
        integrity, proof = self.evidence(entry)
        limit = min(MAX_PACKAGE_BYTES, self.input_bytes)
        if limit <= 0 or (integrity.size is not None and integrity.size > limit):
            raise AcquisitionHold("Project acquisition reached its input byte limit.")
        reused = self.reuse(candidate, directory, integrity, limit)
        if reused is None:
            checksum, size = self.download(entry["url"], directory, integrity, limit)
        else:
            checksum, size = reused
            self.reused_inputs += 1
            self.reused_bytes += size
        self.input_bytes -= size
        return {
            "url": entry["url"],
            "target": entry["target"],
            "sha256": checksum,
            "size": size,
            "provenance_digest": digest(canonical(proof)),
        }, proof

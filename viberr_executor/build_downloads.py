"""Fetch only locked package bytes through the worker's scoped HTTPS tunnel."""

from base64 import b64encode
from contextlib import contextmanager
from enum import IntEnum
import errno
import hashlib
from http.client import HTTPException, HTTPSConnection
from ipaddress import IPv4Address
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from typing import BinaryIO, Protocol

from .build_plan import BuildPlan, Package, package_host

CHUNK = 1024 * 1024
STORAGE_ERRORS = {errno.ENOSPC, errno.EDQUOT, errno.EFBIG}


class PackageError(ValueError):
    """A bounded, safe explanation of a package failure."""

    def __init__(self, message: str, *, setup_exit: int = 0):
        super().__init__(message)
        self.setup_exit = setup_exit


class PublisherNotFound(PackageError):
    """The approved origin responded with a missing resource."""


class PublisherRedirect(PackageError):
    """The scoped publisher did not serve the exact requested URL."""


class DownloadExit(IntEnum):
    INTEGRITY = 22
    UNAVAILABLE = 23
    WORKSPACE = 24


SETUP_WAIT_REASONS = {
    DownloadExit.INTEGRITY: "A pinned package failed size or digest verification.",
    DownloadExit.UNAVAILABLE: "A pinned package could not be downloaded through the runner.",
    DownloadExit.WORKSPACE: "Package downloads exhausted the bounded worker workspace.",
}


class ReadBytes(Protocol):
    def read(self, size: int, /) -> bytes: ...


class WriteBytes(Protocol):
    def write(self, content: bytes, /) -> int: ...


def read_package(path: Path) -> BinaryIO:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PackageError(
                "Package bytes must be a regular file.",
                setup_exit=DownloadExit.INTEGRITY,
            )
        return os.fdopen(os.dup(stream.fileno()), "rb")


def transfer(
    source: ReadBytes, package: Package, output: WriteBytes | None = None
) -> None:
    verify_package_bytes(
        source,
        limit=package.size,
        size=package.size,
        sha256=package.sha256,
        sha512=package.sha512,
        output=output,
    )


def verify_package_bytes(
    source: ReadBytes,
    *,
    limit: int,
    size: int | None,
    sha512: str,
    sha256: str = "",
    output: WriteBytes | None = None,
) -> tuple[str, int]:
    hasher = hashlib.sha256()
    integrity = hashlib.sha512() if sha512 else None
    budget = limit if size is None else min(size, limit)
    received = 0
    while data := source.read(min(CHUNK, budget - received + 1)):
        received += len(data)
        if received > budget:
            raise PackageError(
                (
                    "Package body exceeds its byte limit."
                    if size is None or budget != size
                    else "Package body exceeds its declared byte count."
                ),
                setup_exit=DownloadExit.INTEGRITY,
            )
        hasher.update(data)
        if integrity is not None:
            integrity.update(data)
        if output is not None:
            output.write(data)
    if not received or (size is not None and received != size):
        raise PackageError(
            (
                "Package body is empty."
                if size is None
                else "Package body is shorter than its declared byte count."
            ),
            setup_exit=DownloadExit.INTEGRITY,
        )
    checksum = hasher.hexdigest()
    if sha256 and checksum != sha256:
        raise PackageError(
            "Package failed its SHA-256 integrity check.",
            setup_exit=DownloadExit.INTEGRITY,
        )
    if integrity is not None and integrity.hexdigest() != sha512:
        raise PackageError(
            "Package failed its SHA-512 integrity check.",
            setup_exit=DownloadExit.INTEGRITY,
        )
    return checksum, received


def _proxy(value: str) -> tuple[str, str]:
    match = re.fullmatch(r"http://grant:([A-Za-z0-9_-]{32,128})@([0-9.]+):3128", value)
    if match:
        try:
            address = IPv4Address(match[2])
        except ValueError:
            pass
        else:
            if address.is_private and not (
                address.is_loopback or address.is_link_local or address.is_unspecified
            ):
                return str(address), match[1]
    raise PackageError(
        "Package setup requires its scoped HTTPS mediation endpoint.",
        setup_exit=DownloadExit.UNAVAILABLE,
    )


@contextmanager
def publisher_response(
    endpoint: tuple[str, str],
    host: str,
    url_path: str,
    method: str = "GET",
    *,
    accept: str | None = None,
):
    proxy, token = endpoint
    authorization = b64encode(f"grant:{token}".encode("ascii")).decode("ascii")
    connection = HTTPSConnection(proxy, 3128, timeout=45)
    connection.set_tunnel(
        host, 443, headers={"Proxy-Authorization": f"Basic {authorization}"}
    )
    try:
        headers = {"Host": host, "Accept-Encoding": "identity"}
        if accept is not None:
            headers["Accept"] = accept
        connection.request(method, url_path, headers=headers)
        with connection.getresponse() as response:
            if 300 <= response.status < 400:
                raise PublisherRedirect(
                    f"Package source refused the download (HTTP {response.status}).",
                    setup_exit=DownloadExit.UNAVAILABLE,
                )
            if response.status != 200:
                error = PublisherNotFound if response.status == 404 else PackageError
                raise error(
                    f"Package source refused the download (HTTP {response.status}).",
                    setup_exit=DownloadExit.UNAVAILABLE,
                )
            encoding = response.getheader("Content-Encoding", "identity")
            if encoding != "identity":
                raise PackageError(
                    "Package source returned an unsupported content encoding.",
                    setup_exit=DownloadExit.INTEGRITY,
                )
            framing = response.getheader("Transfer-Encoding")
            if response.getheader("Content-Range") is not None or (
                framing is not None
                and (
                    framing.lower() != "chunked"
                    or response.getheader("Content-Length") is not None
                )
            ):
                raise PackageError(
                    "Package source returned unsupported response framing.",
                    setup_exit=DownloadExit.INTEGRITY,
                )
            yield response
    finally:
        connection.close()


def response_length(response) -> int | None:
    length = response.getheader("Content-Length")
    if length is None:
        return None
    if len(length) > 10 or not length.isascii() or not length.isdecimal():
        raise PackageError(
            "Package source returned an invalid content length.",
            setup_exit=DownloadExit.INTEGRITY,
        )
    return int(length)


def _download(package: Package, path: Path, endpoint: tuple[str, str]) -> None:
    host = package_host(package)
    url_path = package.url.removeprefix(f"https://{host}")
    temporary = None
    try:
        with publisher_response(endpoint, host, url_path) as response:
            length = response_length(response)
            if length is not None and length != package.size:
                raise PackageError(
                    "Package source returned an unexpected content length.",
                    setup_exit=DownloadExit.INTEGRITY,
                )
            with NamedTemporaryFile(
                dir=path.parent, prefix=".download-", delete=False
            ) as output:
                temporary = Path(output.name)
                transfer(response, package, output)
            temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def download_packages(plan: BuildPlan, directory: Path, proxy: str) -> None:
    endpoint = _proxy(proxy)
    total = len(plan.packages)
    for number, package in enumerate(plan.packages, start=1):
        path = directory / package.sha256
        try:
            try:
                content = read_package(path)
            except FileNotFoundError:
                _download(package, path, endpoint)
            else:
                with content:
                    transfer(content, package)
        except PackageError as exc:
            raise PackageError(
                f"{package.name} {package.version}: {exc}", setup_exit=exc.setup_exit
            ) from None
        except OSError as exc:
            if exc.errno in STORAGE_ERRORS:
                raise PackageError(
                    "Package downloads exhausted the bounded workspace.",
                    setup_exit=DownloadExit.WORKSPACE,
                ) from None
            if str(exc).startswith("Tunnel connection failed:"):
                raise PackageError(
                    f"{package.name} {package.version}: HTTPS mediation refused the download.",
                    setup_exit=DownloadExit.UNAVAILABLE,
                ) from None
            raise PackageError(
                f"{package.name} {package.version}: package download or staging was interrupted.",
                setup_exit=DownloadExit.UNAVAILABLE,
            ) from None
        except HTTPException:
            raise PackageError(
                f"{package.name} {package.version}: package download was interrupted.",
                setup_exit=DownloadExit.UNAVAILABLE,
            ) from None
        if number == 1 or number % 25 == 0:
            print(f"Verified package {number} of {total}.", flush=True)

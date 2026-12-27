"""Fetch only locked package bytes through the worker's scoped HTTPS tunnel."""

from base64 import b64encode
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


class ReadBytes(Protocol):
    def read(self, size: int, /) -> bytes: ...


class WriteBytes(Protocol):
    def write(self, content: bytes, /) -> int: ...


def read_package(path: Path) -> BinaryIO:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PackageError("Package bytes must be a regular file.")
        return os.fdopen(os.dup(stream.fileno()), "rb")


def transfer(
    source: ReadBytes, package: Package, output: WriteBytes | None = None
) -> None:
    hasher = hashlib.sha256()
    remaining = package.size
    while remaining:
        data = source.read(min(CHUNK, remaining))
        if not data:
            raise PackageError("Package body is shorter than its declared byte count.")
        hasher.update(data)
        if output is not None:
            output.write(data)
        remaining -= len(data)
    if source.read(1):
        raise PackageError("Package body exceeds its declared byte count.")
    if hasher.hexdigest() != package.sha256:
        raise PackageError("Package failed its SHA-256 integrity check.")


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
    raise PackageError("Package setup requires its scoped HTTPS mediation endpoint.")


def _download(package: Package, path: Path, endpoint: tuple[str, str]) -> None:
    host = package_host(package)
    url_path = package.url.removeprefix(f"https://{host}")
    proxy, token = endpoint
    authorization = b64encode(f"grant:{token}".encode("ascii")).decode("ascii")
    connection = HTTPSConnection(proxy, 3128, timeout=45)
    connection.set_tunnel(
        host, 443, headers={"Proxy-Authorization": f"Basic {authorization}"}
    )
    temporary = None
    try:
        connection.request(
            "GET", url_path, headers={"Host": host, "Accept-Encoding": "identity"}
        )
        with connection.getresponse() as response:
            if response.status != 200:
                raise PackageError(
                    f"Package source refused the download (HTTP {response.status})."
                )
            encoding = response.getheader("Content-Encoding", "identity")
            if encoding != "identity":
                raise PackageError(
                    "Package source returned an unsupported content encoding."
                )
            length = response.getheader("Content-Length")
            if length is not None and (
                len(length) > 10
                or not length.isascii()
                or not length.isdecimal()
                or int(length) != package.size
            ):
                raise PackageError(
                    "Package source returned an unexpected content length."
                )
            with NamedTemporaryFile(
                dir=path.parent, prefix=".download-", delete=False
            ) as output:
                temporary = Path(output.name)
                transfer(response, package, output)
            temporary.replace(path)
    finally:
        connection.close()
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
            raise PackageError(f"{package.name} {package.version}: {exc}") from None
        except OSError as exc:
            if exc.errno in STORAGE_ERRORS:
                raise PackageError(
                    "Package downloads exhausted the bounded workspace."
                ) from None
            if str(exc).startswith("Tunnel connection failed:"):
                raise PackageError(
                    f"{package.name} {package.version}: HTTPS mediation refused the download."
                ) from None
            raise PackageError(
                f"{package.name} {package.version}: package download or staging was interrupted."
            ) from None
        except HTTPException:
            raise PackageError(
                f"{package.name} {package.version}: package download was interrupted."
            ) from None
        if number == 1 or number % 25 == 0:
            print(f"Verified package {number} of {total}.", flush=True)

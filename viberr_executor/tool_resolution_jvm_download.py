"""Acquire exact JVM artifacts through the image-owned publisher client."""

from contextlib import AbstractContextManager
from dataclasses import replace
from http.client import HTTPResponse
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Callable
from urllib.parse import urlsplit

from .build_downloads import (
    DownloadExit,
    PackageError,
    PublisherNotFound,
    publisher_response,
    read_package,
    response_length,
    transfer,
    verify_package_bytes,
)
from .build_plan import MAX_PACKAGE_BYTES, Package, parse_packages, relative_path
from .gradle_environment import GradleDistribution, JvmWaiting, corretto_url
from .tool_resolution import (
    maven_package_pins,
    package_pin,
    reviewed_packages,
    reviewed_tool_pins,
)
from .tool_resolution_jvm import MavenArtifact

PublisherReader = Callable[[str, str, str], AbstractContextManager[HTTPResponse]]
CHECKSUM_BYTES = 512
MAX_MAVEN_METADATA = 1024 * 1024


def scoped_reader(endpoint: tuple[str, str]) -> PublisherReader:
    return lambda host, path, method: publisher_response(endpoint, host, path, method)


def _checksum(reader: PublisherReader, host: str, path: str, algorithm: str) -> str:
    width = 64 if algorithm == "sha256" else 128
    with reader(host, f"{path}.{algorithm}", "GET") as response:
        length = response_length(response)
        if length is not None and not width <= length <= CHECKSUM_BYTES:
            raise PackageError(
                "Publisher checksum exceeds its expected bounds.",
                setup_exit=DownloadExit.INTEGRITY,
            )
        data = response.read(CHECKSUM_BYTES + 1)
    if len(data) > CHECKSUM_BYTES or length is not None and len(data) != length:
        raise PackageError(
            "Publisher checksum is incomplete or oversized.",
            setup_exit=DownloadExit.INTEGRITY,
        )
    if not re.fullmatch(rb"[0-9a-fA-F]{%d}\s*" % width, data):
        raise PackageError(
            "Publisher checksum has an invalid digest.",
            setup_exit=DownloadExit.INTEGRITY,
        )
    return data.strip().decode("ascii").lower()


def _verified_artifact(
    template: dict[str, str | int],
    directory: Path,
    reader: PublisherReader,
    *,
    limit: int,
    required_sha256: str = "",
) -> Package:
    url = urlsplit(str(template["url"]))
    name = f"{template['name']} {template['version']}"
    with reader(url.hostname or "", url.path, "HEAD") as response:
        expected_size = response_length(response)
    if (
        not 0 < limit <= MAX_PACKAGE_BYTES
        or expected_size is not None
        and not 0 < expected_size <= limit
    ):
        raise JvmWaiting(
            f"The published {name} artifact exceeds the remaining package budget."
        )
    sha256 = sha512 = ""
    try:
        sha256 = _checksum(reader, url.hostname or "", url.path, "sha256")
    except PublisherNotFound:
        try:
            sha512 = _checksum(reader, url.hostname or "", url.path, "sha512")
        except PublisherNotFound:
            raise JvmWaiting(
                f"The publisher has no approved integrity metadata for {name}."
            ) from None
    if sha256 and required_sha256 and sha256 != required_sha256:
        raise JvmWaiting(
            f"The wrapper SHA-256 conflicts with the publisher checksum for {name}."
        )
    sha256 = sha256 or required_sha256
    if sha256 and expected_size is not None:
        pin = parse_packages(
            [
                {
                    **template,
                    "sha256": sha256,
                    "size": expected_size,
                    **({"sha512": sha512} if sha512 else {}),
                }
            ]
        )[0]
        try:
            with read_package(directory / sha256) as stream:
                transfer(stream, pin)
        except FileNotFoundError:
            pass
        else:
            return pin

    temporary = None
    try:
        with reader(url.hostname or "", url.path, "GET") as response:
            received_size = response_length(response)
            if (
                expected_size is not None
                and received_size is not None
                and expected_size != received_size
            ):
                raise PackageError(
                    "Publisher archive size changed during acquisition.",
                    setup_exit=DownloadExit.INTEGRITY,
                )
            with NamedTemporaryFile(
                dir=directory, prefix=".jvm-download-", delete=False
            ) as output:
                temporary = Path(output.name)
                checksum, size = verify_package_bytes(
                    response,
                    limit=limit,
                    size=expected_size if received_size is None else received_size,
                    sha256=sha256,
                    sha512=sha512,
                    output=output,
                )
        pin = parse_packages(
            [
                {
                    **template,
                    "sha256": checksum,
                    "size": size,
                    **({"sha512": sha512} if sha512 else {}),
                }
            ]
        )[0]
        temporary.replace(directory / checksum)
        return pin
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _target(root: str, path: str) -> str:
    return relative_path(path if root == "." else f"roots/{relative_path(root)}/{path}")


def gradle_package(
    distribution: GradleDistribution,
    directory: Path,
    reader: PublisherReader,
    *,
    root: str = ".",
    limit: int,
) -> Package:
    reviewed = next(
        (
            package
            for bundle in reviewed_packages().values()
            for package in bundle
            if package.name == "gradle" and package.url == distribution.url
        ),
        None,
    )
    if reviewed is not None:
        if distribution.wrapper_sha256 not in {"", reviewed.sha256}:
            raise JvmWaiting(
                "The wrapper SHA-256 conflicts with the reviewed Gradle archive."
            )
        return _pinned_artifact(
            package_pin(replace(reviewed, target=_target(root, "gradle"))),
            directory,
            reader,
            limit=limit,
        )
    if not distribution.wrapper_sha256:
        raise JvmWaiting(
            "Gradle requires a reviewed archive pin or the source wrapper's independent SHA-256."
        )
    return _verified_artifact(
        {
            "name": "gradle",
            "version": distribution.version,
            "url": distribution.url,
            "format": "zip",
            "target": _target(root, "gradle"),
            "strip_components": 1,
        },
        directory,
        reader,
        limit=limit,
        required_sha256=distribution.wrapper_sha256,
    )


def corretto_package(
    version: str,
    directory: Path,
    reader: PublisherReader,
    *,
    root: str = ".",
    limit: int,
) -> Package:
    url = corretto_url(version)
    template: dict[str, str | int] = {
        "name": "corretto",
        "version": version,
        "url": url,
        "format": "tar",
        "target": _target(root, "jdk"),
        "strip_components": 1,
    }
    reviewed = reviewed_tool_pins("corretto", version, root)
    if reviewed:
        return _pinned_artifact(reviewed[0], directory, reader, limit=limit)
    return _verified_artifact(template, directory, reader, limit=limit)


def maven_package(
    artifact: MavenArtifact,
    directory: Path,
    reader: PublisherReader,
    *,
    root: str = ".",
    limit: int,
) -> Package:
    target = artifact.target(root)
    for pin in maven_package_pins():
        if pin["url"] == artifact.url:
            return _pinned_artifact(
                {**pin, "target": target}, directory, reader, limit=limit
            )
    if artifact.path.endswith((".pom", ".module")):
        limit = min(limit, MAX_MAVEN_METADATA)
    return _verified_artifact(
        {
            "name": artifact.name,
            "version": artifact.version,
            "target": target,
            "url": artifact.url,
            "format": "file",
            "strip_components": 0,
        },
        directory,
        reader,
        limit=limit,
    )


def _pinned_artifact(
    pin, directory: Path, reader: PublisherReader, *, limit: int
) -> Package:
    package = parse_packages([pin])[0]
    name = f"{package.name} {package.version}"
    if package.size > limit:
        raise JvmWaiting(
            f"The reviewed {name} artifact exceeds the remaining package budget."
        )
    path = directory / package.sha256
    try:
        with read_package(path) as stream:
            transfer(stream, package)
        return package
    except FileNotFoundError:
        pass
    url = urlsplit(package.url)
    temporary = None
    try:
        with reader(url.hostname or "", url.path, "GET") as response:
            size = response_length(response)
            if size is not None and size != package.size:
                raise PackageError(
                    "Reviewed artifact size differs from the publisher response.",
                    setup_exit=DownloadExit.INTEGRITY,
                )
            with NamedTemporaryFile(
                dir=directory, prefix=".jvm-download-", delete=False
            ) as output:
                temporary = Path(output.name)
                transfer(response, package, output)
        temporary.replace(path)
        return package
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def acquire_maven_round(
    rows: object, directory: Path, reader: PublisherReader, *, remaining: int
) -> tuple[Package, ...]:

    from .tool_resolution_jvm import maven_identities

    packages = []
    attempted: dict[MavenArtifact, Package | None] = {}
    for root, artifact in maven_identities(rows, include_module=True):
        if artifact not in attempted:
            try:
                pin = maven_package(
                    artifact, directory, reader, limit=min(remaining, MAX_PACKAGE_BYTES)
                )
            except PublisherNotFound:
                attempted[artifact] = None
            else:
                remaining -= pin.size
                attempted[artifact] = pin
        if (resolved := attempted[artifact]) is not None:
            packages.append(replace(resolved, target=artifact.target(root)))
    return tuple(packages)


def validate_maven_pins(
    rows: object, pins: object, *, remaining: int
) -> tuple[Package, ...]:
    from .tool_resolution_jvm import maven_identities

    expected = {
        artifact.target(root): artifact
        for root, artifact in maven_identities(rows, include_module=True)
    }
    packages = parse_packages(pins)
    sizes = {}
    for package in packages:
        artifact = expected.pop(package.target, None)
        if (
            artifact is None
            or (package.name, package.version, package.url)
            != (artifact.name, artifact.version, artifact.url)
            or (package.format, package.strip_components) != ("file", 0)
        ):
            raise JvmWaiting(
                "Verified Maven pins differ from the original offline requests."
            )
        sizes[package.url] = package.size
    if sum(sizes.values()) > remaining:
        raise JvmWaiting("Verified Maven pins exceed the remaining acquisition budget.")
    return packages

"""Materialize verified package data in a fresh, offline task directory."""

from contextlib import contextmanager
from dataclasses import dataclass
import gzip
import io
import lzma
import os
from pathlib import Path
import posixpath
import stat
import struct
import tarfile
from typing import BinaryIO
import zipfile
import zlib

from .build_downloads import (
    CHUNK,
    STORAGE_ERRORS,
    PackageError,
    ReadBytes,
    read_package,
    transfer,
)
from .build_plan import (
    MIB,
    MAX_EXPANDED_BYTES,
    MAX_PACKAGE_ENTRIES,
    BuildPlan,
    BuildPlanError,
    Package,
    relative_path,
)


@dataclass
class _Budget:
    available: int = MAX_EXPANDED_BYTES
    entries: int = 0
    written: int = 0
    tar_bytes: int = 0

    def entry(self) -> None:
        self.entries += 1
        if self.entries > MAX_PACKAGE_ENTRIES:
            raise PackageError("Package trees exceed the entry limit.")

    def file(self, size: int) -> None:
        self.written += size
        if size < 0 or self.written > MAX_EXPANDED_BYTES:
            raise PackageError("Package trees exceed the expanded byte limit.")
        if self.written > self.available:
            raise PackageError(
                "Package expansion exceeds the remaining bounded workspace."
            )


class _Writer:
    def __init__(self, root: Path, budget: _Budget):
        self.root = root
        self.budget = budget

    def directory(self, path: Path) -> None:
        current = self.root
        for part in path.relative_to(self.root).parts:
            current /= part
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                if not stat.S_ISDIR(current.lstat().st_mode):
                    raise PackageError(
                        "Package path crosses a file or symbolic link."
                    ) from None
            else:
                self.budget.entry()

    def file(self, path: Path, source: ReadBytes, size: int, mode: int) -> None:
        self.budget.file(size)
        self.directory(path.parent)
        descriptor = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "wb") as output:
            remaining = size
            while remaining:
                block = source.read(min(CHUNK, remaining))
                if not block:
                    raise PackageError("Truncated package archive entry.")
                output.write(block)
                remaining -= len(block)
            if source.read(1):
                raise PackageError("Package archive entry exceeds its declared size.")
        if mode & 0o111:
            path.chmod(0o700)

    def link(self, path: Path, target: str, prefix: Path) -> None:
        if not target or len(target) > 512 or target.startswith("/") or "\\" in target:
            raise PackageError("Unsafe package symbolic link.")
        parent = path.parent.relative_to(prefix)
        normalized = posixpath.normpath(posixpath.join(parent.as_posix(), target))
        relative_path(normalized, root=True)
        self.directory(path.parent)
        # Normalize before creating the link so a later link cannot change the
        # meaning of a nested "segment/.." in the original link target.
        path.symlink_to(os.path.relpath(prefix / normalized, path.parent))


class _Section(io.RawIOBase):
    """Keep decompression inside the selected member of a Debian ar archive."""

    def __init__(self, source: BinaryIO, size: int):
        self.source = source
        self.remaining = size

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        data = self.source.read(min(self.remaining, len(buffer)))
        self.remaining -= len(data)
        buffer[: len(data)] = data
        return len(data)


class _XZ(io.RawIOBase):
    def __init__(self, source: BinaryIO):
        self.source = source
        # A 64 MiB XZ dictionary also needs memory for the decoder.
        self.decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=72 * MIB)
        self.finished = False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if not buffer:
            return 0
        while not self.decoder.eof:
            data = b""
            if self.decoder.needs_input:
                data = self.source.read(65536)
                if not data:
                    raise PackageError("Truncated XZ package archive.")
            decoded = self.decoder.decompress(data, max_length=len(buffer))
            if decoded:
                buffer[: len(decoded)] = decoded
                return len(decoded)
        if not self.finished:
            padding = self.decoder.unused_data
            padding_size = 0
            while True:
                if padding.strip(b"\0"):
                    raise PackageError("Unexpected data after the XZ package stream.")
                padding_size += len(padding)
                padding = self.source.read(CHUNK)
                if not padding:
                    break
            if padding_size % 4:
                raise PackageError("Invalid XZ package stream padding.")
            self.finished = True
        return 0


class _TarStream(io.RawIOBase):
    def __init__(self, source: ReadBytes, budget: _Budget):
        self.source = source
        self.budget = budget

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        maximum = MAX_EXPANDED_BYTES + 128 * MIB
        data = self.source.read(min(len(buffer), maximum - self.budget.tar_bytes + 1))
        self.budget.tar_bytes += len(data)
        if self.budget.tar_bytes > maximum:
            raise PackageError("Package tar streams exceed their expanded byte limit.")
        buffer[: len(data)] = data
        return len(data)


class _TarInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive):
        try:
            return super().fromtarfile(archive)
        except tarfile.EOFHeaderError:
            block = b"\0" * tarfile.BLOCKSIZE
            if archive.fileobj.read(tarfile.BLOCKSIZE) != block:
                raise PackageError(
                    "Package tar archive lacks its second end block."
                ) from None
            while padding := archive.fileobj.read(CHUNK):
                if padding.strip(b"\0") or len(padding) % tarfile.BLOCKSIZE:
                    raise PackageError(
                        "Unexpected data after the package tar end blocks."
                    ) from None
            raise
        except (
            tarfile.InvalidHeaderError,
            tarfile.EmptyHeaderError,
            tarfile.TruncatedHeaderError,
        ):
            raise PackageError("Invalid or truncated package tar header.") from None

    @contextmanager
    def _metadata(self, archive):
        depth = getattr(archive, "package_metadata_depth", 0)
        records = getattr(archive, "package_metadata_records", 0) + 1
        total = getattr(archive, "package_metadata_bytes", 0) + self.size
        if (
            not 0 < self.size <= 65536
            or depth >= 8
            or records > MAX_PACKAGE_ENTRIES
            or total > 8 * MIB
        ):
            raise PackageError("Package tar metadata exceeds its bounds.")
        archive.package_metadata_depth = depth + 1
        archive.package_metadata_records = records
        archive.package_metadata_bytes = total
        try:
            yield
        finally:
            archive.package_metadata_depth = depth

    def _proc_pax(self, archive):
        if self.type == tarfile.XGLTYPE:
            raise PackageError("Global PAX metadata is unsupported.")
        with self._metadata(archive):
            return super()._proc_pax(archive)

    def _proc_gnulong(self, archive):
        with self._metadata(archive):
            return super()._proc_gnulong(archive)

    def _reject_sparse(self, *_):
        raise PackageError("Sparse package entries are unsupported.")

    _proc_sparse = _reject_sparse
    _proc_gnusparse_00 = _reject_sparse
    _proc_gnusparse_01 = _reject_sparse
    _proc_gnusparse_10 = _reject_sparse


def _archive_path(name: str, directory: bool, strip: int) -> str | None:
    if directory and name in (".", "./"):
        return None
    name = relative_path(
        name.removeprefix("./").removesuffix("/")
        if directory
        else name.removeprefix("./")
    )
    parts = name.split("/")
    if len(parts) <= strip:
        if not directory:
            raise PackageError("Package strip count removes a file name.")
        return None
    return "/".join(parts[strip:])


def _tar(
    source: BinaryIO, size: int, package: Package, output: _Writer, prefix: Path
) -> int:
    written = 0
    with io.BufferedReader(_Section(source, size)) as section:
        stream: io.BufferedReader | gzip.GzipFile = section
        header = section.peek(6)[:6]
        if header.startswith(b"\x1f\x8b"):
            stream = gzip.GzipFile(fileobj=section, mode="rb")
        elif header == b"\xfd7zXZ\x00":
            stream = io.BufferedReader(_XZ(section))
        with (
            stream,
            io.BufferedReader(_TarStream(stream, output.budget)) as bounded,
            tarfile.open(mode="r|", fileobj=bounded, tarinfo=_TarInfo) as archive,
        ):
            for item in archive:
                output.budget.entry()
                name = _archive_path(item.name, item.isdir(), package.strip_components)
                if name is None:
                    continue
                path = prefix / name
                if item.isdir():
                    output.directory(path)
                elif item.isfile() and not item.issparse():
                    content = archive.extractfile(item)
                    if content is None:
                        raise PackageError("Missing package tar content.")
                    with content:
                        output.file(path, content, item.size, item.mode)
                    written += 1
                elif item.issym() and not item.size:
                    output.link(path, item.linkname, prefix)
                    written += 1
                else:
                    raise PackageError("Unsupported package tar member type.")
    return written


def _deb_payload(source: BinaryIO, size: int) -> tuple[int, int]:
    if source.read(8) != b"!<arch>\n":
        raise PackageError("Invalid Debian package header.")
    payload = None
    version = None
    count = 0
    while source.tell() < size:
        count += 1
        header = source.read(60)
        field = header[48:58].strip()
        if (
            count > 16
            or len(header) != 60
            or header[-2:] != b"\x60\n"
            or not field.isdigit()
        ):
            raise PackageError("Invalid Debian package member.")
        name = header[:16].strip().removesuffix(b"/")
        start, length = source.tell(), int(field)
        end = start + length + length % 2
        if end > size:
            raise PackageError("Truncated Debian package member.")
        if name in (b"data.tar", b"data.tar.gz", b"data.tar.xz"):
            if payload is not None:
                raise PackageError("Debian package has multiple data archives.")
            payload = start, length
        if name == b"debian-binary":
            if version is not None or length != 4:
                raise PackageError("Invalid Debian package version.")
            version = source.read(length)
        source.seek(end)
    if payload is None or version != b"2.0\n":
        raise PackageError("Debian package lacks a supported data archive.")
    return payload


def _zip_end(source: BinaryIO, size: int) -> None:
    tail_size = min(65557, size)
    source.seek(-tail_size, os.SEEK_END)
    tail = source.read(tail_size)
    marker = tail.rfind(b"PK\x05\x06")
    if marker < 0 or len(tail) - marker < 22:
        raise PackageError("ZIP package lacks its central directory.")
    disk, central_disk, local, count, length, offset, comment = struct.unpack_from(
        "<HHHHIIH", tail, marker + 4
    )
    if (
        disk != 0
        or central_disk != 0
        or local != count
        or count > MAX_PACKAGE_ENTRIES
        or length > 12 * MIB
        or offset + length != size - tail_size + marker
        or marker + 22 + comment != tail_size
    ):
        raise PackageError("ZIP package central directory exceeds its bounds.")


def _zip(source: BinaryIO, package: Package, output: _Writer, prefix: Path) -> int:
    _zip_end(source, package.size)
    written = 0
    with zipfile.ZipFile(source) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_PACKAGE_ENTRIES - output.budget.entries:
            raise PackageError("Package trees exceed the entry limit.")
        for item in entries:
            output.budget.entry()
            mode = item.external_attr >> 16
            kind = stat.S_IFMT(mode)
            directory = item.is_dir()
            name = _archive_path(
                item.orig_filename, directory, package.strip_components
            )
            if name is None:
                continue
            path = prefix / name
            if directory and kind in (0, stat.S_IFDIR) and not item.file_size:
                output.directory(path)
                continue
            if item.flag_bits & 1 or item.compress_type not in (
                zipfile.ZIP_STORED,
                zipfile.ZIP_DEFLATED,
            ):
                raise PackageError("Unsupported ZIP package compression.")
            with archive.open(item) as content:
                if kind == stat.S_IFLNK and item.file_size <= 512:
                    output.link(path, content.read(513).decode("utf-8"), prefix)
                elif not directory and kind in (0, stat.S_IFREG):
                    output.file(path, content, item.file_size, mode)
                else:
                    raise PackageError("Unsupported ZIP package member type.")
            written += 1
    return written


def materialize_packages(plan: BuildPlan, packages: Path, directory: Path) -> None:
    directory.mkdir(mode=0o700)
    root = directory.resolve(strict=True)
    filesystem = os.statvfs(root)
    output = _Writer(root, _Budget(available=filesystem.f_frsize * filesystem.f_bavail))
    for package in plan.packages:
        try:
            with read_package(packages / package.sha256) as content:
                transfer(content, package)
                content.seek(0)
                prefix = root / package.target
                if package.format == "file":
                    output.budget.entry()
                    output.file(prefix, content, package.size, 0o600)
                    continue
                output.directory(prefix)
                if package.format == "zip":
                    entries = _zip(content, package, output, prefix)
                elif package.format == "deb":
                    offset, length = _deb_payload(content, package.size)
                    content.seek(offset)
                    entries = _tar(content, length, package, output, prefix)
                else:
                    entries = _tar(content, package.size, package, output, prefix)
                if not entries:
                    raise PackageError("Package archive contains no files.")
        except (BuildPlanError, PackageError) as exc:
            raise PackageError(f"{package.name} {package.version}: {exc}") from None
        except OSError as exc:
            if exc.errno in STORAGE_ERRORS:
                raise PackageError(
                    "Package expansion exhausted the bounded workspace."
                ) from None
            if isinstance(exc, FileExistsError):
                raise PackageError(
                    f"{package.name} {package.version}: package would overwrite a file."
                ) from None
            raise PackageError(
                f"{package.name} {package.version}: package data is missing or unreadable."
            ) from None
        except (
            tarfile.TarError,
            zipfile.BadZipFile,
            ValueError,
            EOFError,
            lzma.LZMAError,
            zlib.error,
            RecursionError,
        ):
            raise PackageError(
                f"{package.name} {package.version}: malformed package archive."
            ) from None

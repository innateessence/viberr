"""Verified, root-private download blobs for the single compact worker slot."""

import hashlib
import os
from pathlib import Path
import re
import shutil
import stat

from .contracts import canonical, digest, identifier
from .dynamic_build import BuildWaiting
from .worker_resources import MIB


MAX_CACHE_BYTES = 2048 * MIB
MAX_CACHE_FILES = 1024
CACHE_DISK_RESERVE = 64 * MIB
CACHE_KEY = re.compile(r"[a-f0-9]{64}")
CACHE_GENERATION = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
CHUNK_BYTES = MIB


class InvalidBlob(ValueError):
    pass


def require_active(cancel):
    if cancel.is_set():
        raise BuildWaiting("Build package preparation stopped or expired.")


def cache_key(package):
    return digest(canonical([package.name, package.version, package.sha256]))


def immutable_blob(info):
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o444
    )


def verified_copy(source, target, package, cancel, *, cached=False):
    """Check a descriptor before reading and verify the bytes being published."""
    try:
        descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise InvalidBlob from None
    except OSError:
        if source.is_symlink():
            raise InvalidBlob from None
        raise
    created = False
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size != package.size
            or cached
            and not immutable_blob(info)
        ):
            raise InvalidBlob
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            checksum = hashlib.sha256()
            size = 0
            with target.open("xb") as output:
                created = True
                while chunk := stream.read(CHUNK_BYTES):
                    require_active(cancel)
                    size += len(chunk)
                    if size > package.size:
                        raise InvalidBlob
                    checksum.update(chunk)
                    output.write(chunk)
                if size != package.size or checksum.hexdigest() != package.sha256:
                    raise InvalidBlob
                os.fchmod(output.fileno(), 0o444)
                output.flush()
                os.fsync(output.fileno())
    except BaseException:
        if created:
            target.unlink(missing_ok=True)
        raise
    finally:
        os.close(descriptor)


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def private_directory(path):
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise BuildWaiting("Worker build cache requires a private storage directory.")


class BuildCache:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(mode=0o700, exist_ok=True)
        private_directory(directory)
        self.pending = directory / ".pending"
        self.discard()

    def generations(self):
        result = []
        for path in sorted(self.directory.iterdir()):
            if CACHE_GENERATION.fullmatch(path.name):
                private_directory(path)
                result.append(path)
        return result

    def prune_unsealed(self, sealed_setup):
        removed = False
        for path in self.generations():
            if not sealed_setup(path.name):
                shutil.rmtree(path)
                removed = True
        if removed:
            sync_directory(self.directory)

    def seed(self, directory, packages, cancel, *, download):
        missing = {}
        seeded = set()
        generations = self.generations()
        try:
            for package in packages:
                require_active(cancel)
                key = cache_key(package)
                entries = [path / key for path in generations]
                if package.sha256 in seeded:
                    if not any(entry.exists() for entry in entries):
                        missing[key] = package
                    continue
                for entry in entries:
                    if not (entry.exists() or entry.is_symlink()):
                        continue
                    try:
                        verified_copy(
                            entry,
                            directory / package.sha256,
                            package,
                            cancel,
                            cached=True,
                        )
                    except InvalidBlob:
                        entry.unlink(missing_ok=True)
                    else:
                        seeded.add(package.sha256)
                        break
                else:
                    missing[key] = package
            for path in generations:
                if not any(path.iterdir()):
                    path.rmdir()
        except OSError:
            raise BuildWaiting(
                "Verified build packages could not fit in the worker workspace."
            ) from None
        requested = {package.sha256 for package in packages}
        if not download and requested != seeded:
            raise BuildWaiting(
                "A verified build package is missing or corrupt. Prepare setup again."
            )
        return missing, seeded

    def make_room(self, missing, protected):
        additions = sum(package.size for package in missing.values())
        files = [
            (entry, entry.lstat())
            for path in self.generations()
            for entry in path.iterdir()
        ]
        count = len(files) + len(missing)
        size = sum(info.st_size for _, info in files) + additions
        free = shutil.disk_usage(self.directory).free
        evictions = []
        for entry, info in sorted(files, key=lambda value: value[1].st_mtime_ns):
            if (
                count <= MAX_CACHE_FILES
                and size <= MAX_CACHE_BYTES
                and free >= additions + CACHE_DISK_RESERVE
            ):
                break
            if (
                entry.name not in protected
                and CACHE_KEY.fullmatch(entry.name)
                and immutable_blob(info)
            ):
                evictions.append(entry)
                count -= 1
                size -= info.st_size
                free += info.st_blocks * 512
        if count > MAX_CACHE_FILES or size > MAX_CACHE_BYTES:
            raise BuildWaiting(
                "The build plan exceeds the worker's verified cache limit."
            )
        if free < additions + CACHE_DISK_RESERVE:
            raise BuildWaiting(
                "The worker lacks disk space for verified build packages."
            )
        for entry in evictions:
            entry.unlink()
            if not any(entry.parent.iterdir()):
                entry.parent.rmdir()

    def stage(self, source, missing, protected, cancel):
        if not missing:
            return
        try:
            require_active(cancel)
            self.make_room(missing, protected)
            self.pending.mkdir(mode=0o700)
            for key, package in missing.items():
                verified_copy(
                    source / package.sha256, self.pending / key, package, cancel
                )
            sync_directory(self.pending)
        except InvalidBlob:
            self.discard()
            raise BuildWaiting(
                "A setup download did not match its pinned size and digest."
            ) from None
        except OSError:
            self.discard()
            raise BuildWaiting(
                "The worker could not store the verified build packages."
            ) from None
        except BuildWaiting:
            self.discard()
            raise

    def publish(self, operation_id):
        if self.pending.exists():
            path = self.directory / identifier(operation_id)
            self.pending.rename(path)
            try:
                sync_directory(self.directory)
            except OSError:
                shutil.rmtree(path)
                raise

    def discard(self):
        if self.pending.is_symlink():
            self.pending.unlink()
        elif self.pending.exists():
            shutil.rmtree(self.pending)

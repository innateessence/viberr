"""Short-lived, worker-private staging for successful Automatic package evidence."""

from hashlib import sha256
import os
from pathlib import Path
import shutil
import stat
from tempfile import NamedTemporaryFile
import threading
import time
from typing import Callable

from .automatic_evidence import inspect_path
from .build_downloads import PackageError, read_package
from .build_outputs import (
    BUILD_OUTPUT_CHUNK_BYTES,
    MAX_BUILD_OUTPUT_BYTES,
    BuildOutputError,
    parse_build_outputs,
    validate_build_output,
)
from .contracts import ArtifactRemoved, NotFound, Rejected, digest

MAX_STAGING_BYTES = 4 * MAX_BUILD_OUTPUT_BYTES
STAGING_SECONDS = 3600
SWEEP_INTERVAL = 60


def _file_state(info: os.stat_result) -> tuple[int, ...]:
    # Reads may update atime. Compare the change and modification times at full precision.
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_uid,
        info.st_gid,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def build_output_range(path: str, offset: int, limit: int) -> None:
    try:
        parse_build_outputs([path])
    except BuildOutputError as exc:
        raise Rejected(str(exc)) from None
    if (
        type(offset) is not int
        or type(limit) is not int
        or not 0 <= offset < MAX_BUILD_OUTPUT_BYTES
        or not 1 <= limit <= BUILD_OUTPUT_CHUNK_BYTES
    ):
        raise Rejected("Invalid build package byte range.")


class BuildOutputStore:
    def __init__(self, directory: Path):
        self.directory = directory
        self.lock = threading.Lock()
        self.next_sweep = 0.0
        # A prepared operation cannot transfer bytes on a different worker boot.
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass

    def operation_path(self, run_id: str, operation_id: str) -> Path:
        return self.directory / f"{run_id}.{operation_id}"

    def discard(self, run_id: str, operation_id: str) -> None:
        with self.lock:
            try:
                shutil.rmtree(self.operation_path(run_id, operation_id))
            except FileNotFoundError:
                pass

    def sweep(self) -> None:
        if time.monotonic() < self.next_sweep or not self.lock.acquire(blocking=False):
            return
        try:
            self.next_sweep = time.monotonic() + SWEEP_INTERVAL
            if self.directory.is_dir():
                self._sweep(time.time() - STAGING_SECONDS)
        finally:
            self.lock.release()

    def _sweep(
        self, cutoff: float, run_id: str = "", keep: Path | None = None
    ) -> tuple[int, int]:
        used = run_used = 0
        for operation in self.directory.iterdir():
            same_run = operation.name.startswith(run_id + ".")
            if same_run and keep is not None and operation != keep:
                shutil.rmtree(operation)
                continue
            for path in operation.iterdir():
                info = path.lstat()
                if info.st_mtime <= cutoff or path.name.startswith("."):
                    path.unlink()
                else:
                    used += info.st_size
                    if same_run:
                        run_used += info.st_size
            if not any(operation.iterdir()):
                operation.rmdir()
        return used, run_used

    def stage(
        self,
        run_id: str,
        operation_id: str,
        validation: Path,
        output: dict,
        check: Callable[[], None],
    ) -> None:
        path, size = output["path"], output["bytes"]
        check()
        info = inspect_path(validation, path)
        if (
            info is None
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size != size
        ):
            raise BuildOutputError("Verified build package is unavailable.")
        expected_state = _file_state(info)
        try:
            source = read_package(validation / path)
        except PackageError:
            raise BuildOutputError("Verified build package is unavailable.") from None
        with source:
            descriptor = source.fileno()
            if _file_state(os.fstat(descriptor)) != expected_state:
                raise BuildOutputError("Verified build package changed.")
            validate_build_output(path, source, size, check=check)
            source.seek(0)
            verified = sha256()
            remaining = size
            while remaining:
                check()
                chunk = source.read(min(remaining, BUILD_OUTPUT_CHUNK_BYTES))
                if not chunk:
                    raise BuildOutputError("Verified build package changed.")
                verified.update(chunk)
                remaining -= len(chunk)
            if (
                source.read(1)
                or _file_state(os.fstat(descriptor)) != expected_state
                or verified.hexdigest() != output["sha256"]
            ):
                raise BuildOutputError("Verified build package changed.")
            source.seek(0)
            with self.lock:
                check()
                self.directory.mkdir(mode=0o700, exist_ok=True)
                operation = self.operation_path(run_id, operation_id)
                used, run_used = self._sweep(
                    time.time() - STAGING_SECONDS, run_id, operation
                )
                if (
                    used + size > MAX_STAGING_BYTES
                    or run_used + size > MAX_BUILD_OUTPUT_BYTES
                ):
                    raise BuildOutputError("Worker build package storage is full.")
                operation.mkdir(mode=0o700, exist_ok=True)
                fingerprint = sha256()
                remaining = size
                with NamedTemporaryFile(
                    dir=operation, prefix=".package-", delete_on_close=False
                ) as target:
                    while remaining:
                        check()
                        chunk = source.read(min(remaining, BUILD_OUTPUT_CHUNK_BYTES))
                        if not chunk:
                            raise BuildOutputError("Verified build package changed.")
                        target.write(chunk)
                        fingerprint.update(chunk)
                        remaining -= len(chunk)
                    if (
                        source.read(1)
                        or _file_state(os.fstat(descriptor)) != expected_state
                        or fingerprint.hexdigest() != output["sha256"]
                    ):
                        raise BuildOutputError("Verified build package changed.")
                    target.flush()
                    Path(target.name).replace(operation / digest(path.encode("ascii")))

    def read(
        self, run_id: str, operation_id: str, output: dict, offset: int, limit: int
    ) -> bytes:
        size = output["bytes"]
        if offset >= size:
            raise Rejected("Invalid build package byte range.")
        path = self.operation_path(run_id, operation_id) / digest(
            output["path"].encode("ascii")
        )
        with self.lock:
            try:
                with read_package(path) as source:
                    descriptor = source.fileno()
                    info = os.fstat(descriptor)
                    if info.st_mtime <= time.time() - STAGING_SECONDS:
                        raise ArtifactRemoved("Worker build package has expired.")
                    if (
                        info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != 0o600
                        or not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or info.st_size != size
                    ):
                        raise NotFound("Verified build package is unavailable.")
                    source.seek(offset)
                    length = min(limit, size - offset)
                    content = source.read(length)
                    if len(content) != length or _file_state(
                        os.fstat(descriptor)
                    ) != _file_state(info):
                        raise NotFound("Verified build package is unavailable.")
                    if info.st_mtime <= time.time() - STAGING_SECONDS:
                        raise ArtifactRemoved("Worker build package has expired.")
                    return content
            except (OSError, PackageError):
                raise NotFound("Verified build package is unavailable.") from None

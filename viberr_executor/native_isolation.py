"""Limit a native candidate to its own fresh filesystem inputs."""

import ctypes
import errno
import os
from pathlib import Path
from struct import pack


CREATE_RULESET = 444
ADD_RULE = 445
RESTRICT_SELF = 446
PATH_BENEATH = 1
RULESET_VERSION = 1
TRUNCATE_ABI = 3
READ_FILE = 1 << 2
READ_TREE = READ_FILE | (1 << 3)
EXECUTE = 1 << 0
WRITE_FILE = 1 << 1
# ABI 3 includes execute, read, creation, removal, rename/link and truncation.
FILESYSTEM_ACCESS = (1 << 15) - 1


def _syscall():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc.syscall


def available() -> bool:
    return (
        os.uname().machine in {"x86_64", "aarch64"}
        and _syscall()(CREATE_RULESET, None, 0, RULESET_VERSION) >= TRUNCATE_ABI
    )


def restrict(source: Path, tools: Path, scratch: Path, authority: Path) -> None:
    if not available():
        raise OSError(errno.ENOTSUP, "Native rendering requires Linux Landlock ABI 3.")
    syscall = _syscall()

    def invoke(*arguments) -> int:
        result = syscall(*arguments)
        if result < 0:
            code = ctypes.get_errno()
            raise OSError(code, "Cannot install the native render filesystem boundary.")
        return int(result)

    attributes = pack("=Q", FILESYSTEM_ACCESS)
    ruleset = invoke(CREATE_RULESET, attributes, len(attributes), 0)
    try:
        paths = [
            (Path("/usr"), READ_TREE | EXECUTE),
            (Path("/etc"), READ_TREE),
            (Path("/dev/null"), READ_FILE | WRITE_FILE),
            (Path("/dev/urandom"), READ_FILE),
            (source, READ_TREE),
            (tools, READ_TREE | EXECUTE),
            (scratch, FILESYSTEM_ACCESS & ~EXECUTE),
            (authority, READ_FILE),
        ]
        for path, rights in paths:
            parent = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                invoke(ADD_RULE, ruleset, PATH_BENEATH, pack("=Qi", rights, parent), 0)
            finally:
                os.close(parent)
        invoke(RESTRICT_SELF, ruleset, 0)
    finally:
        os.close(ruleset)

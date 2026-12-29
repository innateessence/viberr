"""Drop all task authority before loading any candidate code."""

import ctypes
import errno
import os
from pathlib import Path
import resource
import sys

from .dynamic_build import VALIDATION_ARGV
from .worker import NATIVE_APP_UID


def descriptor_limit(argv):
    # Gradle's offline Android build needs more files than the other fixed recipes.
    return 512 if tuple(argv) == VALIDATION_ARGV else 128


def main():
    if os.getuid() != 0:
        raise SystemExit("Task initialization must run as the trusted worker user.")
    libc = ctypes.CDLL(None, use_errno=True)
    for capability in range(64):
        if (
            libc.prctl(24, capability, 0, 0, 0) != 0
            and ctypes.get_errno() != errno.EINVAL
        ):
            raise OSError(
                ctypes.get_errno(), "Cannot clear task capability bounding set."
            )
    if libc.prctl(38, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Cannot prohibit task privilege escalation.")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    args = sys.argv[1:]
    native = args[0] == "--native-render"
    automatic = native or args[0] == "--automatic"
    error_descriptor = None
    if automatic:
        error_descriptor = int(args[1])
        os.set_inheritable(error_descriptor, False)
        args = args[2:]
    file_size, directory, *argv = args
    descriptors = 512 if automatic else descriptor_limit(argv)
    resource.setrlimit(resource.RLIMIT_NOFILE, (descriptors, descriptors))
    file_limit = int(file_size)
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))
    os.setgroups([])
    uid = NATIVE_APP_UID if native else 1000
    os.setgid(uid)
    os.setuid(uid)
    os.umask(0o077)
    try:
        os.chdir(directory)
        if native:
            from .native_isolation import restrict

            restrict(
                Path(os.environ["VIBERR_VALIDATION_DIR"]) / "source",
                Path(os.environ["VIBERR_DEPENDENCY_DIR"]),
                Path(os.environ["VIBERR_BUILD_DIR"]),
                Path(os.environ["XAUTHORITY"]),
            )
        if automatic:
            os.execvpe(argv[0], argv, dict(os.environ))
        os.execve(argv[0], argv, dict(os.environ))
    except OSError as error:
        if error_descriptor is None or error.errno is None:
            raise
        os.write(error_descriptor, str(error.errno).encode("ascii"))
        raise SystemExit(126) from None


if __name__ == "__main__":
    main()

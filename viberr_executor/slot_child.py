"""Drop all task authority before loading any candidate code."""

import ctypes
import errno
import os
import resource
import sys

from .dynamic_build import VALIDATION_ARGV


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
    descriptors = descriptor_limit(sys.argv[3:])
    resource.setrlimit(resource.RLIMIT_NOFILE, (descriptors, descriptors))
    file_limit = int(sys.argv[1])
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))
    os.setgroups([])
    os.setgid(1000)
    os.setuid(1000)
    os.chdir(sys.argv[2])
    os.umask(0o077)
    os.execve(sys.argv[3], sys.argv[3:], dict(os.environ))


if __name__ == "__main__":
    main()

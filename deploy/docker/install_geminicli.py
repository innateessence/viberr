"""Install the pinned GeminiCLI binary and check its offline interfaces."""

import argparse
from pathlib import Path
import platform
import subprocess

from deploy.docker.install_agents import install


GEMINICLI_VERSION = "1.6.3"
GEMINICLI_RELEASE = f"{GEMINICLI_VERSION}-6436761342181376"
GEMINICLI_ARTIFACTS = {
    "x86_64": (
        "linux-x64/cli_linux_x64.tar.gz",
        "1797962784098415",
        "f54007ef7aaafea36535459780c4450f86bf37c402503a87d880363645400eab63f"
        "da19fcf2deb55e451bbf901968ece1590e648a91e43be3ac072314ce1104f",
    ),
    "aarch64": (
        "linux-arm/cli_linux_arm64.tar.gz",
        "1797962781323863",
        "2dfabab22d081f94d9b6abfddd2a06dc2afacbd64fc13889d128f644c1cdc1742d"
        "b510351c38925a12d1f5da2c7c9bab5ce88f938df62517d8205e4e25b741a6",
    ),
}


def install_geminicli():
    # The official installer publishes SHA-512 in its per-platform release manifest.
    archive, generation, checksum = GEMINICLI_ARTIFACTS[platform.machine()]
    base = "https://storage.googleapis.com/antigravity-public/antigravity-cli"
    install(
        f"{base}/{GEMINICLI_RELEASE}/{archive}?generation={generation}",
        "antigravity",
        "agy",
        checksum,
        algorithm="sha512",
    )
    Path("/opt/geminicli-version").write_text(
        f"{GEMINICLI_VERSION}\n", encoding="ascii"
    )


def geminicli_output(*arguments):
    result = subprocess.run(
        ["/usr/local/bin/agy", *arguments],
        check=True,
        cwd="/tmp",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=15,
    )
    return result.stdout.strip()


def verify_geminicli():
    from vibearr_executor.geminicli_task import _arguments

    if geminicli_output("--version") != GEMINICLI_VERSION:
        raise RuntimeError("GeminiCLI binary does not match the pinned release.")
    # Ask for help with the worker's proposed arguments and no prompt or input.
    headless = geminicli_output(*_arguments("offline-check")[1:], "--help")
    streaming_flags = {
        line.split()[0]
        for line in headless.splitlines()
        if line.lstrip().startswith("--") and "stream-json" in line
    }
    if not {"--input-format", "--output-format"}.issubset(streaming_flags):
        raise RuntimeError("GeminiCLI help does not advertise stream-json support.")
    commands = {
        "login": ("--no-browser", "--status"),
        "logout": (),
        "models": (),
        "usage": ("--json",),
    }
    for command, flags in commands.items():
        output = geminicli_output(command, "--help")
        if f"Usage: agy {command} " not in output or not set(flags).issubset(
            output.split()
        ):
            raise RuntimeError(
                f"GeminiCLI help does not advertise the required {command} interface."
            )
    print(f"Verified GeminiCLI {GEMINICLI_VERSION} CLI interfaces offline.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=("install", "verify"),
    )
    if parser.parse_args().operation == "install":
        install_geminicli()
    else:
        verify_geminicli()


if __name__ == "__main__":
    main()

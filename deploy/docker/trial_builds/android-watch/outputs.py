"""Check the reports and debug APK produced by the fixture."""

from hashlib import sha256
from pathlib import Path
import sys
from xml.etree import ElementTree
from zipfile import ZipFile


def main(build: Path) -> None:
    suites = sorted((build / "test-results").glob("TEST-*.xml"))
    cases = [
        case
        for suite in suites
        for case in ElementTree.parse(suite).getroot().findall("testcase")
    ]
    if len(cases) != 2 or any(
        case.find(tag) is not None
        for case in cases
        for tag in ("failure", "error", "skipped")
    ):
        raise ValueError("Expected both Kotlin unit tests to pass.")
    print(f"Kotlin unit tests passed: {len(cases)}")

    lint = ElementTree.parse(build / "lint-results-debug.xml").getroot()
    if lint.tag != "issues" or lint.findall("issue"):
        raise ValueError("Expected an Android Lint report without issues.")
    print("Android Lint report verified")

    apk = build / "outputs" / "app-debug.apk"
    with ZipFile(apk) as archive:
        if (
            not archive.read("AndroidManifest.xml").startswith(b"\x03\x00\x08\x00")
            or not archive.read("classes.dex").startswith(b"dex\n")
            or not archive.read("resources.arsc")
            or not any(
                name.startswith("META-INF/") and name.endswith(".RSA")
                for name in archive.namelist()
            )
        ):
            raise ValueError(
                "Expected Android resources, DEX and a signature in the debug APK."
            )
    print(
        f"Debug APK verified: {apk.stat().st_size} bytes; SHA-256 {sha256(apk.read_bytes()).hexdigest()}"
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))

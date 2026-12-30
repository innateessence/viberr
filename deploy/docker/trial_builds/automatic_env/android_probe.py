"""Inspect Android publisher metadata without consuming a licensed SDK."""

from os import R_OK, W_OK, access
from pathlib import Path
from xml.etree import ElementTree

from .probe import LIMITS
from .zepp import request

REPOSITORY = "https://dl.google.com/android/repository/"
PACKAGES = {
    "repository2-3.xml": (
        "platforms;android-36",
        "build-tools;35.0.0",
        "platform-tools",
        "emulator",
    ),
    "sys-img/android/sys-img2-3.xml": ("system-images;android-36;default;x86_64",),
}


def package_metadata(feed: str, names: tuple[str, ...]) -> dict[str, dict[str, object]]:
    with request(REPOSITORY + feed) as response:
        data = response.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError(f"Metadata feed too large: {feed}")
    root = ElementTree.fromstring(data)
    selected = {}
    for package in root.findall("remotePackage"):
        name = package.attrib["path"]
        channel = package.find("channelRef")
        if (
            name not in names
            or channel is not None
            and channel.attrib["ref"] != "channel-0"
        ):
            continue
        license_ref = package.find("uses-license")
        for archive in package.findall("./archives/archive"):
            host = archive.findtext("host-os")
            arch = archive.findtext("host-arch")
            if host not in (None, "linux") or arch not in (None, "x64", "x86_64"):
                continue
            size = int(archive.findtext("complete/size", "0"))
            path = archive.findtext("complete/url")
            if name in selected or not size or not path or license_ref is None:
                raise ValueError(f"Ambiguous or incomplete archive metadata for {name}")
            selected[name] = {
                "archive": path,
                "archive_bytes": size,
                "checksum": archive.findtext("complete/checksum"),
                "license": license_ref.attrib["ref"],
            }
    if set(selected) != set(names):
        raise ValueError(
            f"Missing published Linux x86_64 archive: {sorted(set(names) - selected.keys())}"
        )
    return selected


def probe(out: dict[str, object]) -> None:
    packages = {}
    for feed, names in PACKAGES.items():
        packages.update(package_metadata(feed, names))
    path = "/dev/kvm"

    build = PACKAGES["repository2-3.xml"][:3]
    renderer = (
        "emulator",
        *PACKAGES["sys-img/android/sys-img2-3.xml"],
        "platform-tools",
    )
    out.update(
        status="blocked",
        first_blocker="Android SDK license has not been accepted for this probe",
        sdk_packages=packages,
        build_sdk_archive_bytes=sum(
            int(str(packages[name]["archive_bytes"])) for name in build
        ),
        renderer_archive_bytes=sum(
            int(str(packages[name]["archive_bytes"])) for name in renderer
        ),
        archives_over_single_plan_package_limit=[
            name
            for name, package in packages.items()
            if int(str(package["archive_bytes"])) > LIMITS["package_bytes"]
        ],
        kvm_device_present=Path(path).exists(),
        kvm_device_accessible=access(path, R_OK | W_OK),
    )

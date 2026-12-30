"""Fetch a locked Zeus closure and exercise it with a clean, offline home."""

import base64
import hashlib
import json
import re
import shutil
import subprocess
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from itertools import batched
from pathlib import Path
from threading import Event, Lock
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zipfile import ZipFile

from .probe import BLOCK, LIMITS, command

NODE = "node-v22.14.0-linux-x64"
NODE_URL = f"https://nodejs.org/dist/v22.14.0/{NODE}.tar.xz"
NODE_SHA256 = "69b09dba5c8dcb05c4e4273a4340db1005abeafe3927efda2bc5b249e80437ec"
ZEUS_VERSION = "1.10.3"
BALANCE_DEVICE_SOURCE = 8519937
DEVICE_CATALOG_URL = "https://upload-cdn.zepp.com/zeppos/devkit/zeus/v1/devices.json"
DEVICE_CATALOG_SHA256 = (
    "2d5a7edb45caf71e2f7b4f64558a3b248a78fd9b78ef691352dd8152d9b7a1fe"
)
SIMULATOR_URL = (
    "https://upload-cdn.zepp.com/zepp-applet-and-wechat-applet/"
    "20261229/simulator_2.1.4_linux_amd64.deb"
)
SIMULATOR_SHA256 = "02e3ccffdd23342fabcdce7e235c41d1f214495cc857d391ddc8cff7b72d17f5"
NPM_NAME = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
NPM_VERSION = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?"
)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(url: str, method: str = "GET"):
    opener = build_opener(ProxyHandler({}), NoRedirects())
    return opener.open(Request(url, method=method), timeout=15)


@dataclass(frozen=True)
class Blob:
    url: str
    algorithm: str
    digest: str

    @property
    def filename(self) -> str:
        suffix = (
            Path(urlsplit(self.url).path).suffix if self.url != NODE_URL else ".tar.xz"
        )
        return self.digest + suffix


class DownloadBudget:
    def __init__(self, maximum: int):
        self.remaining = maximum
        self.cancelled = Event()
        self.lock = Lock()

    def reserve(self, size: int) -> None:
        with self.lock:
            if size > self.remaining:
                self.cancelled.set()
                raise ValueError("Downloaded bytes exceed the plan ceiling")
            self.remaining -= size


def allows(values: list[str], platform: str) -> bool:
    if f"!{platform}" in values:
        return False
    positive = [value for value in values if not value.startswith("!")]
    return not positive or platform in positive or "any" in positive


def blobs(fixture: Path, out: dict[str, object]) -> list[Blob]:
    lock = json.loads((fixture / "package-lock.json").read_text())
    packages = {name: package for name, package in lock["packages"].items() if name}
    archives: dict[str, Blob] = {}
    paths = 0
    for path, package in packages.items():
        if not all(
            allows(package.get(key, []), value)
            for key, value in (("os", "linux"), ("cpu", "x64"), ("libc", "glibc"))
        ):
            continue
        parent, separator, name = path.rpartition("node_modules/")
        version = package["version"]
        if (
            not separator
            or parent
            and not parent.endswith("/")
            or not NPM_NAME.fullmatch(name)
            or not NPM_VERSION.fullmatch(version)
        ):
            raise ValueError(f"Expected a locked npm registry release at {path}")
        filename = name.rsplit("/", 1)[-1]
        url = f"https://registry.npmjs.org/{name}/-/{filename}-{version}.tgz"
        if package["resolved"] != url:
            raise ValueError(f"Unexpected npm artifact URL for {name} {version}")
        algorithm, encoded = package["integrity"].split("-", 1)
        digest = base64.b64decode(encoded, validate=True)
        if algorithm != "sha512" or len(digest) != 64:
            raise ValueError(f"No exact SHA-512 integrity for {url}")
        blob = Blob(url, algorithm, digest.hex())
        if archives.setdefault(url, blob) != blob:
            raise ValueError(f"Conflicting digest for {url}")
        paths += 1
    result = [
        Blob(NODE_URL, "sha256", NODE_SHA256),
        Blob(DEVICE_CATALOG_URL, "sha256", DEVICE_CATALOG_SHA256),
        *archives.values(),
    ]
    out.update(
        npm_lock_paths_all=len(packages),
        npm_lock_paths_linux=paths,
        package_count=len(result),
        first_plan_limit=(
            "package_count" if len(result) > LIMITS["package_count"] else None
        ),
    )
    return result


def retrieve(blob: Blob, cache: Path, budget: DownloadBudget) -> int:
    file = cache / blob.filename
    digest = hashlib.new(blob.algorithm)
    with request(blob.url) as response:
        sizes = response.headers.get_all("Content-Length", [])
        if (
            len(sizes) != 1
            or not sizes[0].isascii()
            or not sizes[0].isdecimal()
            or response.headers.get("Transfer-Encoding")
        ):
            raise ValueError(f"Expected a bounded response length for {blob.url}")
        size = int(sizes[0])
        if not 0 < size <= LIMITS["package_bytes"]:
            raise ValueError(f"Single package exceeds trial limit: {blob.url}")
        budget.reserve(size)
        remaining = size
        with file.open("xb") as stream:
            while remaining and not budget.cancelled.is_set():
                data = response.read(min(BLOCK, remaining))
                if not data:
                    raise ValueError(f"Truncated package for {blob.url}")
                digest.update(data)
                stream.write(data)
                remaining -= len(data)
        if remaining:
            # The batch reports the original rejection that stopped the transfer.
            return 0
    if digest.hexdigest() != blob.digest:
        raise ValueError(f"Digest mismatch for {blob.url}")
    return size


def fetch(fixture: Path, scratch: Path, out: dict[str, object]) -> None:
    # Count limits are reported before the research run proceeds to measure actual bytes.
    artifacts = blobs(fixture, out)
    cache = scratch / "cache"
    cache.mkdir()
    budget = DownloadBudget(LIMITS["downloaded_bytes"])
    downloaded = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for batch in batched(artifacts, 8):
            downloaded += sum(
                pool.map(lambda blob: retrieve(blob, cache, budget), batch)
            )
    out.update(downloaded_bytes=downloaded, cache_bytes=downloaded, cache_hits=0)


def verify_cache(cache: Path, artifacts: list[Blob]) -> tuple[int, int]:
    compressed = expanded = 0
    for blob in artifacts:
        path = cache / blob.filename
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, blob.algorithm).hexdigest() != blob.digest:
                raise ValueError(f"Cache integrity mismatch for {blob.url}")
        compressed += path.stat().st_size
        if blob.url == DEVICE_CATALOG_URL:
            expanded += path.stat().st_size
            continue
        with tarfile.open(path) as archive:
            for member in archive:
                expanded += member.size
                if expanded > LIMITS["expanded_bytes"]:
                    raise ValueError("Expanded bytes exceed the plan ceiling")
    return compressed, expanded


def inspect_zab(path: Path) -> dict[str, object]:
    """Read the actual compiler output and require the demo page in a device archive."""
    page = "page/index.bin"
    version = {"code": 1, "name": "1.0.0"}
    with ZipFile(path) as package:
        manifest = json.loads(package.read("manifest.json"))
        if not isinstance(manifest, dict):
            raise ValueError("Zeus manifest must contain an object")
        packages = [name for name in package.namelist() if name.endswith(".zpk")]
        targets = manifest.get("zpks", [])
        if (
            len(packages) != 1
            or "/" in packages[0]
            or not isinstance(targets, list)
            or len(targets) != 1
            or not isinstance(targets[0], dict)
            or targets[0].get("name") != packages[0]
        ):
            raise ValueError(
                "Zeus manifest must declare the sole packaged device archive"
            )
        target = targets[0]
        if target.get("platforms") != [{"deviceSource": BALANCE_DEVICE_SOURCE}]:
            raise ValueError("Zeus manifest must target the Balance fixture device")
        filename = packages[0]
        with (
            ZipFile(BytesIO(package.read(filename))) as device_container,
            ZipFile(BytesIO(device_container.read("device.zip"))) as device,
        ):
            app = json.loads(device.read("app.json"))["app"]
            if (
                app.get("appId"),
                app.get("appName"),
                app.get("version"),
                target.get("version"),
            ) != (
                1000000,
                "Viberr DEMO",
                version,
                version,
            ):
                raise ValueError(
                    "Zeus device package identity does not match the fixture"
                )
            if device.namelist().count(page) != 1 or not (
                page_bytes := len(device.read(page))
            ):
                raise ValueError("Zeus output lacks a nonempty compiled device page")
    return {
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "size_bytes": path.stat().st_size,
        "manifest": manifest,
        "device_packages": [
            {"package": filename, "page": page, "page_bytes": page_bytes}
        ],
    }


def stage_device_catalog(source: Path, home: Path) -> None:
    devices = json.loads(source.read_bytes())
    if not isinstance(devices, list) or not any(
        device.get("deviceSource") == BALANCE_DEVICE_SOURCE for device in devices
    ):
        raise ValueError("Verified device catalog lacks the fixture target")
    cache = home / ".zepp"
    cache.mkdir()
    # Match the cache initialized by Zeus 1.10.3 in this fresh home.
    # The expiry is only for the lifetime of this disposable off-network process.
    (cache / ".zeus_version").write_text(ZEUS_VERSION)
    (cache / ".zeus_devices").write_text(
        json.dumps(
            {
                "devices": devices,
                "version": ZEUS_VERSION,
                "expiredTime": int(time.time() * 1000) + 30 * 60 * 1000,
            }
        )
    )


def build(fixture: Path, scratch: Path, out: dict[str, object]) -> None:
    artifacts = blobs(fixture, out)
    cache = scratch / "cache"
    compressed, expanded = verify_cache(cache, artifacts)
    out.update(
        downloaded_bytes=0,
        cache_bytes=compressed,
        cache_hits=len(artifacts),
        expanded_bytes=expanded,
    )
    with tarfile.open(cache / artifacts[0].filename) as archive:
        archive.extractall(scratch, filter="data")
    project = scratch / "project"
    shutil.copytree(fixture, project)
    home = scratch / "home"
    home.mkdir()
    stage_device_catalog(cache / artifacts[1].filename, home)
    npm_cache = scratch / "npm-cache"
    env = {
        "CI": "1",
        "HOME": str(home),
        "PATH": f"{scratch / NODE / 'bin'}:/usr/bin:/bin",
        "TMPDIR": str(scratch),
        "NPM_CONFIG_CACHE": str(npm_cache),
        "NPM_CONFIG_USERCONFIG": "/dev/null",
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
    }
    command(["node", "--version"], project, env)
    for batch in batched(artifacts[2:], 32):
        paths = [str(cache / blob.filename) for blob in batch]
        command(
            ["npm", "cache", "add", "--offline", "--ignore-scripts", *paths],
            project,
            env,
        )
    command(
        ["npm", "ci", "--offline", "--ignore-scripts", "--no-audit", "--no-fund"],
        project,
        env,
        timeout=240,
    )
    command(["node", "--test", "demo.test.mjs"], project, env)
    command(["./node_modules/.bin/zeus", "--version"], project, env)
    if (project / "dist").exists():
        raise ValueError("Zeus build fixture contains an existing dist directory")
    command(["./node_modules/.bin/zeus", "build"], project, env)
    outputs = list((project / "dist").glob("*.zab"))
    if len(outputs) != 1:
        raise ValueError(f"Expected one .zab in dist, observed {len(outputs)}")
    out["zab"] = inspect_zab(outputs[0])


def renderer(scratch: Path, out: dict[str, object]) -> None:
    blob = Blob(SIMULATOR_URL, "sha256", SIMULATOR_SHA256)
    with request(blob.url, "HEAD") as response:
        checksum = response.headers["x-cos-meta-sha256"]
        if checksum != blob.digest:
            raise ValueError("Unexpected published simulator digest")
        published_size = int(response.headers["Content-Length"])
    size = retrieve(blob, scratch, DownloadBudget(LIMITS["downloaded_bytes"]))
    if size != published_size:
        raise ValueError("Simulator archive size differs from publisher headers")
    installer = scratch / blob.filename
    env = {"PATH": "/usr/bin:/bin", "TMPDIR": "/tmp"}
    control = subprocess.check_output(
        ["dpkg-deb", "--field", str(installer)], text=True, env=env, timeout=30
    )
    fields = dict(line.split(": ", 1) for line in control.splitlines() if ": " in line)
    expanded = 0
    firmware_members = []
    process = subprocess.Popen(
        ["dpkg-deb", "--fsys-tarfile", str(installer)], stdout=subprocess.PIPE, env=env
    )
    try:
        assert process.stdout is not None
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                expanded += member.size
                if member.isfile() and member.name.startswith(
                    "./opt/simulator/resources/firmware/"
                ):
                    firmware_members.append(member.name.rsplit("/firmware/", 1)[-1])
    finally:
        if process.stdout is not None:
            process.stdout.close()
        if process.wait(timeout=30):
            raise ValueError("Could not read the Debian simulator payload")
    out.update(
        status="blocked",
        package_count=1,
        downloaded_bytes=size,
        expanded_bytes=expanded,
        cache_bytes=0,
        installer_sha256=checksum,
        installer_version=fields["Version"],
        installer_architecture=fields["Architecture"],
        installer_license=fields["License"],
        firmware_members=firmware_members,
        first_blocker="vendor-installed target-device runtime is absent from the simulator package",
    )

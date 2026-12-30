"""Exercise the npm workspace implementation in disposable Docker jobs."""

from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPSConnection
from pathlib import Path, PurePosixPath
import json
import re
import shutil
import subprocess
import sys
import tarfile
from unittest.mock import patch

from deploy.docker.trial_builds.automatic_env import zepp
from viberr_executor.automatic_evidence import inspect_output, require_passing
from viberr_executor.build_downloads import DownloadExit, PackageError
from viberr_executor.build_packages import materialize_packages
from viberr_executor.build_plan import BuildPlan, BuildPlanError, Evidence, Package
from viberr_executor.npm_locks import npm_closure
from viberr_executor.npm_workspace import (
    current_platform,
    install_project,
    resolve_lock,
)

TRIALS = Path(__file__).resolve().parents[1]
TEMPLATE = TRIALS / "npm_environments" / "terser"


def restore_cache(work: Path, *, external: bool) -> None:
    seen = set()
    total = 0
    with tarfile.open(
        fileobj=sys.stdin.buffer, mode="r|", ignore_zeros=True
    ) as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if (
                not path.parts
                or path.parts[0] != "cache"
                or ".." in path.parts
                or path in seen
                or not (member.isfile() or member.isdir())
                or (len(path.parts) == 1 and not member.isdir())
                or external
                and len(path.parts) > 1
                and (
                    len(path.parts) != 2
                    or not member.isfile()
                    or not re.fullmatch(
                        r"(?:[0-9a-f]{64}\.(?:json|tar\.xz)|[0-9a-f]{128}\.tgz)",
                        path.name,
                    )
                )
            ):
                raise ValueError("Invalid npm fixture cache entry.")
            seen.add(path)
            total += member.size
            if len(seen) > 1500 or total > zepp.LIMITS["downloaded_bytes"]:
                raise ValueError("The npm fixture cache exceeds its bounds.")
            archive.extract(member, work, filter="data")


def unpack_node(cache: Path, work: Path) -> Path:
    pin = Package(
        "node",
        "22.14.0",
        zepp.NODE_URL,
        zepp.NODE_SHA256,
        (cache / f"{zepp.NODE_SHA256}.tar.xz").stat().st_size,
        "tar",
        "node",
        1,
    )
    # The materializer expects the generic SHA-256 filename and a regular file.
    shutil.copyfile(cache / f"{pin.sha256}.tar.xz", work / pin.sha256)
    materialize_packages(BuildPlan((), (pin,), ()), work, work / "tools")
    return work / "tools/node"


def selected_cache(cache: Path, closure) -> dict:
    return {row.url: cache / f"{row.sha512}.tgz" for row in closure.archives}


def zeus_build(cache: Path, work: Path) -> None:
    source = work / "source"
    shutil.copytree(TRIALS / "automatic_env/zepp", source)
    node = unpack_node(cache, work)
    scratch = work / "scratch"
    scratch.mkdir()
    closure = npm_closure(
        (source / "package.json").read_bytes(),
        (source / "package-lock.json").read_bytes(),
        current_platform(),
    )
    env = install_project(
        source, node, scratch, closure, selected_cache(cache, closure), run_hooks=True
    )
    catalog = cache / f"{zepp.DEVICE_CATALOG_SHA256}.json"
    if sha256(catalog.read_bytes()).hexdigest() != zepp.DEVICE_CATALOG_SHA256:
        raise ValueError("Invalid device catalog fixture digest")
    devices = json.loads(catalog.read_bytes())
    device_catalog = source / "devices.json"
    device_catalog.write_text(
        json.dumps(
            [
                device
                for device in devices
                if device.get("deviceSource") == zepp.BALANCE_DEVICE_SOURCE
            ]
        )
    )
    zepp.stage_device_catalog(device_catalog, Path(env["HOME"]))
    result_dir = source / "results"
    result_dir.mkdir()
    for argv in (
        [
            "node",
            "--test",
            "--test-reporter=junit",
            "--test-reporter-destination=results/watch.xml",
            "demo.test.mjs",
        ],
        ["./node_modules/.bin/zeus", "build"],
    ):
        subprocess.run(argv, cwd=source, env=env, stdin=subprocess.DEVNULL, check=True)
    junit = inspect_output(work, Evidence("junit", "source/results/watch.xml"))
    require_passing(junit)
    if not junit["tests"] or junit["skipped"]:
        raise ValueError("Zeus must execute the intended JUnit test without skips.")
    print(junit)
    [output] = (source / "dist").glob("*.zab")
    report = inspect_output(
        work, Evidence("zip", output.relative_to(work).as_posix(), ("manifest.json",))
    )
    watch = zepp.inspect_zab(output)
    devices = watch["device_packages"]
    assert isinstance(devices, list) and all(
        device["page"] == "page/index.bin" for device in devices
    )
    print(
        json.dumps(
            {"npm_archives": len(closure.archives), "zab": report, "watch": watch},
            sort_keys=True,
        )
    )


@contextmanager
def public_registry(_endpoint, host, path, *, accept="*/*"):
    if host != "registry.npmjs.org":
        raise ValueError("Public npm fixture requires the canonical registry.")
    for attempt in range(2):
        connection = HTTPSConnection(host, timeout=45)
        try:
            try:
                connection.request(
                    "GET",
                    path,
                    headers={"Accept": accept, "Accept-Encoding": "identity"},
                )
                response = connection.getresponse()
            except OSError:
                if not attempt:
                    continue
                raise PackageError(
                    "The fixture npm registry connection failed.",
                    setup_exit=DownloadExit.UNAVAILABLE,
                ) from None
            with response:
                if response.status in {429, 502, 503, 504} and not attempt:
                    continue
                if response.status != 200:
                    raise PackageError(
                        f"The fixture npm registry returned HTTP {response.status}.",
                        setup_exit=DownloadExit.UNAVAILABLE,
                    )
                if response.getheader("Content-Encoding", "identity") != "identity":
                    raise PackageError(
                        "The fixture npm registry did not return an identity response.",
                        setup_exit=DownloadExit.INTEGRITY,
                    )
                yield response
                return
        finally:
            connection.close()


def acquire_metadata(names: list[str], destination: Path, tally: Path) -> None:
    from viberr_executor.npm_acquisition import MAX_METADATA_TOTAL, fetch_packuments

    received = int(tally.read_text()) if tally.exists() else 0
    with patch(
        "viberr_executor.tool_resolution_npm.publisher_response", public_registry
    ):
        records, size = fetch_packuments(
            names, None, remaining=MAX_METADATA_TOTAL - received
        )
    for name, data in records.items():
        with (destination / sha256(name.encode()).hexdigest()).open("xb") as stream:
            stream.write(data)
    tally.write_text(str(received + size))


def acquire_cli(cache: Path, work: Path, variant: str) -> None:
    from viberr_executor.npm_acquisition import (
        require_publisher_lock,
        stage_npm_archive,
    )

    manifest = cli_manifest(variant)
    closure = npm_closure(
        manifest, (cache / (variant + ".json")).read_bytes(), current_platform()
    )
    records = {
        record["name"]: record
        for path in (cache / "packuments").iterdir()
        if isinstance(record := json.loads(path.read_bytes()), dict)
    }
    require_publisher_lock(closure, records)
    remaining = 768 * 1024 * 1024
    with patch(
        "viberr_executor.tool_resolution_npm.publisher_response", public_registry
    ):
        for archive in closure.archives:
            if (cache / f"{archive.sha512}.tgz").exists():
                continue
            sha, size = stage_npm_archive(archive, work, None, remaining=remaining)
            (work / sha).rename(cache / f"{archive.sha512}.tgz")
            remaining -= size


def cli_manifest(variant: str) -> bytes:
    original = (TEMPLATE / "package.json").read_bytes()
    if variant == "changed":
        return original.replace(b"5.39.0", b"5.40.0")
    return original


def resolve_cli(cache: Path, work: Path, variant: str) -> None:
    node = unpack_node(cache, work)
    lock, missing = resolve_lock(
        cli_manifest(variant), node, work, cache / "packuments"
    )
    if lock is not None:
        (cache / (variant + ".json")).write_bytes(lock)
    else:
        (cache / "needed.json").write_text(json.dumps(missing))
        print(
            f"{variant} resolution needs publisher metadata for {', '.join(missing)}",
            file=sys.stderr,
        )


def cli_build(cache: Path, work: Path, variant: str) -> None:
    node = unpack_node(cache, work)
    source = work / "source"
    shutil.copytree(TEMPLATE, source)
    manifest = cli_manifest(variant)
    lock = (cache / (variant + ".json")).read_bytes()
    (source / "package.json").write_bytes(manifest)
    (source / "package-lock.json").write_bytes(lock)
    scratch = work / "scratch"
    scratch.mkdir()
    closure = npm_closure(manifest, lock, current_platform())
    assert len(closure.archives) > 1
    blobs = selected_cache(cache, closure)
    if variant == "initial":
        missing = dict(blobs)
        missing.pop(next(iter(missing)))
        expect_install_hold(
            "Missing npm dependency", source, node, scratch, closure, missing
        )
        tampered = dict(blobs)
        tampered[next(iter(tampered))] = source / "package.json"
        expect_install_hold(
            "integrity verification failed", source, node, scratch, closure, tampered
        )
    else:
        original = npm_closure(
            cli_manifest("initial"),
            (cache / "initial.json").read_bytes(),
            current_platform(),
        )
        assert original.lock_sha256 != closure.lock_sha256
        assert {row.url for row in original.archives} != set(blobs)
    env = install_project(source, node, scratch, closure, blobs, run_hooks=True)
    subprocess.run(
        ["node", "--test", "check.mjs"],
        cwd=source,
        env=env,
        stdin=subprocess.DEVNULL,
        check=True,
    )
    print(
        json.dumps(
            {"archives": len(blobs), "lock": closure.lock_sha256, "variant": variant}
        )
    )


def expect_install_hold(message, source, node, scratch, closure, blobs):
    try:
        install_project(source, node, scratch, closure, blobs, run_hooks=True)
    except BuildPlanError as error:
        assert message in str(error), str(error)
    else:
        raise AssertionError(f"Expected npm to stop for {message}")
    assert not (source / "node_modules").exists()
    assert not (scratch / "tmp/npm-install-proof").exists()


def main() -> None:
    mode, input_cache, directory, *arguments = sys.argv[1:]
    cache, work = Path(input_cache), Path(directory)
    if mode == "restore-cache":
        restore_cache(work, external=arguments == ["external"])
        return
    work.mkdir()
    if mode == "zeus":
        zeus_build(cache, work)
    elif mode == "node":
        zepp.retrieve(
            zepp.Blob(zepp.NODE_URL, "sha256", zepp.NODE_SHA256),
            cache,
            zepp.DownloadBudget(zepp.LIMITS["downloaded_bytes"]),
        )
    elif mode == "resolve":
        resolve_cli(cache, work, arguments[0])
    elif mode == "archives":
        acquire_cli(cache, work, arguments[0])
    elif mode == "build":
        cli_build(cache, work, arguments[0])
    elif mode == "metadata":
        requested = cache / "needed.json"
        names = json.loads(requested.read_bytes())
        existing = cache / "packuments"
        from viberr_executor.npm_acquisition import MAX_PACKUMENTS

        if len(list(existing.iterdir())) + len(names) > MAX_PACKUMENTS:
            raise BuildPlanError(
                "The fixture exceeded the allowed metadata identities."
            )
        acquire_metadata(names, existing, cache / "metadata-bytes")
        requested.unlink()
    else:
        raise ValueError("Unknown npm fixture operation")


if __name__ == "__main__":
    main()

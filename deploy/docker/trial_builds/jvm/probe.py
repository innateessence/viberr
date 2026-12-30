"""Exercise verified JVM artifact acquisition and Gradle in separate containers."""

from contextlib import contextmanager
from dataclasses import asdict
from http.client import HTTPSConnection
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from viberr_executor.automatic_evidence import inspect_output, require_passing
from viberr_executor.build_downloads import (
    DownloadExit,
    PackageError,
    PublisherNotFound,
)
from viberr_executor.build_packages import materialize_packages
from viberr_executor.build_plan import (
    MAX_DOWNLOAD_BYTES,
    MAX_PACKAGE_BYTES,
    BuildPlan,
    Evidence,
    parse_packages,
)
from viberr_executor.build_task import project_environment
from viberr_executor.gradle_environment import (
    GRADLE_INIT_NAME,
    GradleDistribution,
    JvmWaiting,
    check_jdk_version,
    gradle_arguments,
    read_gradle_wrapper,
    stage_gradle_init,
)
from viberr_executor.tool_resolution_jvm import (
    maven_identities,
    maven_requests,
    MAX_RESOLUTION_DIAGNOSTIC,
    MavenArtifact,
    missing_maven_artifacts,
)
from viberr_executor.tool_resolution_jvm_inputs import authorized_maven_misses
from viberr_executor.tool_resolution_jvm_download import (
    corretto_package,
    gradle_package,
    acquire_maven_round,
)

BLOBS = Path("/tmp/jvm-blobs")
PINS = BLOBS / "pins.json"
FIXTURE_GRADLE = "8.14.3"
FIXTURE_JDK = "11.0.28.6.1"
FIXTURE_GRADLE_SHA256 = (
    "bd71102213493060956ec229d946beee57158dbd89d0e62b91bca0fa2c5f3531"
)
REPORT = "scratch/gradle-output/test-results/test/TEST-fixture.TariffTest.xml"


@contextmanager
def publisher_reader(host, path, method):
    """Direct TLS for this disposable fetch container. Worker code uses its scoped tunnel."""
    connection = HTTPSConnection(host, timeout=40)
    try:
        connection.request(method, path, headers={"Accept-Encoding": "identity"})
        with connection.getresponse() as response:
            if response.status == 404:
                raise PublisherNotFound(
                    "The approved publisher resource does not exist."
                )
            if response.status != 200:
                raise PackageError(
                    f"Approved publisher returned HTTP {response.status}."
                )
            if (
                response.getheader("Content-Encoding", "identity") != "identity"
                or response.getheader("Content-Range") is not None
                or response.getheader("Transfer-Encoding") is not None
                and response.getheader("Content-Length") is not None
            ):
                raise PackageError(
                    "Unexpected publisher framing.", setup_exit=DownloadExit.INTEGRITY
                )
            yield response
    finally:
        connection.close()


def state():
    if not PINS.exists():
        return {"pins": [], "missing": []}
    return json.loads(PINS.read_bytes())


def acquire(initial):
    BLOBS.mkdir(mode=0o700, exist_ok=True)
    saved = state()
    budgets = {pin["sha256"]: pin["size"] for pin in saved["pins"]}
    known = {pin["url"] for pin in saved["pins"]}
    absent = {MavenArtifact(**row) for row in saved["missing"]}
    discovered = []
    if initial:
        distribution = GradleDistribution(FIXTURE_GRADLE, "bin", FIXTURE_GRADLE_SHA256)
        discovered = [
            gradle_package(
                distribution, BLOBS, publisher_reader, limit=MAX_PACKAGE_BYTES
            )
        ]
        remaining = MAX_DOWNLOAD_BYTES - discovered[0].size
        discovered.append(
            corretto_package(
                FIXTURE_JDK,
                BLOBS,
                publisher_reader,
                limit=min(remaining, MAX_PACKAGE_BYTES),
            )
        )
    else:
        request = maven_requests(json.loads(sys.stdin.buffer.read(64 * 1024 + 1)))
        discovered = acquire_maven_round(
            request,
            BLOBS,
            publisher_reader,
            remaining=MAX_DOWNLOAD_BYTES - sum(budgets.values()),
        )
        available = known | {package.url for package in discovered}
        absent.update(
            item
            for _, item in maven_identities(request, include_module=True)
            if item.url not in available
        )
        discovered = [package for package in discovered if package.url not in known]
    for package in discovered:
        pin = asdict(package)
        if not pin["sha512"]:
            del pin["sha512"]
        saved["pins"].append(pin)
        print(
            f"Verified {package.name} {package.version} {package.target}",
            file=sys.stderr,
        )
    saved["missing"] = [asdict(item) for item in sorted(absent)]
    parse_packages(saved["pins"])
    pending = PINS.with_suffix(".new")
    pending.write_text(json.dumps(saved), encoding="utf-8")
    pending.replace(PINS)


def build(candidate):
    workspace = Path.cwd() / "validation"
    workspace.mkdir()
    scratch = workspace / "scratch"
    tools = workspace / "tools"
    for part in (scratch, scratch / "home", scratch / "tmp"):
        part.mkdir(mode=0o700)
    fixture = Path(__file__).with_name("fixture")
    source = workspace / "source"

    shutil.copytree(fixture, source)
    if candidate:
        build_script = source / "build.gradle"
        text = build_script.read_text()
        text, count = re.subn(r"(?<=org.junit:junit-bom:)5\.12\.2(?=')", "5.13.4", text)
        if count != 1:
            raise JvmWaiting(
                "The candidate requires exactly one changed JUnit dependency version."
            )
        build_script.write_text(text)
    distribution = read_gradle_wrapper(source, FIXTURE_GRADLE)
    saved = state()
    packages = parse_packages(saved["pins"])
    materialize_packages(BuildPlan((), packages, (), 2), BLOBS, tools)
    init = tools / "gradle" / GRADLE_INIT_NAME
    stage_gradle_init(
        source, tools, packages, [["${TOOLS}/gradle/" + GRADLE_INIT_NAME]]
    )
    jdk = check_jdk_version(source, tools / "jdk")
    environment = project_environment(source, tools, scratch, ".", packages)
    command = [*gradle_arguments(distribution, tools, scratch, init), "test"]
    with (scratch / "gradle.log").open("w+b") as log:
        result = subprocess.run(
            command,
            cwd=source,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=45,
            check=False,
        )
        log.seek(0)
        output = log.read(MAX_RESOLUTION_DIAGNOSTIC + 1)
    if result.returncode == 0:
        evidence = inspect_output(workspace, Evidence("junit", REPORT))
        require_passing(evidence)
        if evidence["tests"] != 2 or evidence["skipped"] != 0:
            raise JvmWaiting("The fixture must execute both expected JUnit tests.")
        print(
            json.dumps(
                {
                    "gradle": distribution.version,
                    "jdk": jdk,
                    "candidate": candidate,
                    "evidence": evidence,
                }
            )
        )
        return 0
    missing = missing_maven_artifacts(output, tools)
    files = {
        path.relative_to(source).as_posix(): (0o644, path.read_bytes())
        for path in source.glob("*.gradle")
        if path.is_file()
    }
    missing = authorized_maven_misses(missing, files, ".", tools, packages)
    staged = {package.url for package in packages}
    absent = {MavenArtifact(**row) for row in saved["missing"]}
    requests = [
        item for item in missing if item not in absent and item.url not in staged
    ]
    if requests:
        print(
            json.dumps(
                maven_requests([{"root": ".", **asdict(item)} for item in requests])
            )
        )
        return 10
    if missing:
        print(
            "Unavailable Maven artifacts: "
            + ", ".join(f"{item.name} {item.version}" for item in missing),
            file=sys.stderr,
        )
    else:
        sys.stderr.buffer.write(output)
    return 1


if __name__ == "__main__":
    (phase,) = sys.argv[1:]
    if phase.startswith("acquire-"):
        acquire(phase == "acquire-toolchain")
    else:
        sys.exit(build(phase == "candidate"))

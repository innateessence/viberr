"""Stage the local Gradle view used by credential-free offline build checks."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Mapping, Sequence

from .build_downloads import read_package
from .build_plan import Package
from .dynamic_build import BuildWaiting

CORRETTO_VERSION = re.compile(r"[1-9][0-9]?(?:\.[0-9]{1,4}){4}")
GRADLE_VERSION = r"[1-9][0-9]?\.[0-9]{1,3}(?:\.[0-9]{1,3})?"
GRADLE_WRAPPER = "gradle/wrapper/gradle-wrapper.properties"
GRADLE_MIRROR = "https://mirrors.huaweicloud.com/gradle/"
GRADLE_INIT_NAME = "viberr-offline.init.gradle"
GRADLE_DISTRIBUTION = re.compile(
    r"https://(?:services\.gradle\.org/distributions/|downloads\.gradle\.org/distributions/|"
    rf"mirrors\.huaweicloud\.com/gradle/)gradle-({GRADLE_VERSION})-(bin|all)\.zip"
)
MAX_SELECTOR_BYTES = 16 * 1024
MIN_GRADLE = 7

# Gradle configures repositories before settings plugins and project build scripts run.
# Retain declared repository order and metadata sources while substituting approved origins.
GRADLE_INIT = """\
import org.gradle.api.artifacts.repositories.MavenArtifactRepository

def nativeTools = new File(System.getenv('VIBERR_GRADLE_TOOLS'))
def candidateSource = new File(System.getenv('VIBERR_GRADLE_SOURCE')).toPath().toAbsolutePath().normalize()
def outputRoot = new File(System.getenv('VIBERR_GRADLE_OUTPUT'))

def useMirrors = { repositories ->
    repositories.all { repo ->
        if (!(repo instanceof MavenArtifactRepository) || repo.url == null) {
            return
        }
        def url = repo.url.toString().replaceAll('/+$', '')
        def mirror = [
            'https://repo.maven.apache.org/maven2': 'central',
            'https://repo1.maven.org/maven2': 'central',
            'https://dl.google.com/dl/android/maven2': 'google',
            'https://maven.google.com': 'google',
        ][url]
        if (mirror != null) {
            repo.url = new File(nativeTools, "maven/${mirror}").toURI()
        }
    }
}

gradle.beforeSettings { settings ->
    useMirrors(settings.pluginManagement.repositories)
    useMirrors(settings.dependencyResolutionManagement.repositories)
    useMirrors(settings.buildscript.repositories)
}

gradle.beforeProject { project ->
    useMirrors(project.repositories)
    useMirrors(project.buildscript.repositories)
    def projectPath = project.projectDir.toPath().toAbsolutePath().normalize()
    if (!projectPath.startsWith(candidateSource)) {
        throw new GradleException('Gradle project records must stay inside the candidate source.')
    }
    project.layout.buildDirectory.set(new File(outputRoot, candidateSource.relativize(projectPath).toString()))
}
"""


class JvmWaiting(BuildWaiting):
    """A required Gradle, JDK, or SDK input cannot be staged safely."""


@dataclass(frozen=True)
class GradleDistribution:
    version: str
    kind: str = "bin"
    wrapper_sha256: str = ""

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(GRADLE_VERSION, self.version)
            or int(self.version.split(".", 1)[0]) < MIN_GRADLE
            or self.kind not in {"all", "bin"}
            or self.wrapper_sha256
            and not re.fullmatch(r"[a-f0-9]{64}", self.wrapper_sha256)
        ):
            raise JvmWaiting(
                "Gradle requires a supported exact distribution and SHA-256 wrapper integrity."
            )

    @property
    def filename(self) -> str:
        return f"gradle-{self.version}-{self.kind}.zip"

    @property
    def url(self) -> str:
        return GRADLE_MIRROR + self.filename


def corretto_url(version: str) -> str:
    if not CORRETTO_VERSION.fullmatch(version):
        raise JvmWaiting("Corretto requires one exact Linux x64 release.")
    return f"https://corretto.aws/downloads/resources/{version}/amazon-corretto-{version}-linux-x64.tar.gz"


def package_distribution(package: Package) -> GradleDistribution | None:
    if package.name != "gradle" or not package.url.startswith(GRADLE_MIRROR):
        return None
    match = GRADLE_DISTRIBUTION.fullmatch(package.url)
    if (
        match is None
        or package.version != match[1]
        or package.format != "zip"
        or package.strip_components != 1
    ):
        raise JvmWaiting(
            "The Gradle archive differs from its verified release identity."
        )
    return GradleDistribution(match[1], match[2])


def gradle_package_root(package: Package) -> str | None:
    if package_distribution(package) is None:
        return None
    target = package.target
    if target == "gradle":
        return "."
    if target.startswith("roots/") and target.endswith("/gradle"):
        return target.removeprefix("roots/").removesuffix("/gradle")
    return None


def _selector(path: Path) -> str:
    with read_package(path) as source:
        data = source.read(MAX_SELECTOR_BYTES + 1)
    if len(data) > MAX_SELECTOR_BYTES:
        raise JvmWaiting("A JVM version selector exceeds the worker's bounds.")
    try:
        return data.decode("ascii")
    except UnicodeDecodeError:
        raise JvmWaiting(
            "JVM version selectors require ASCII release identities."
        ) from None


def read_gradle_wrapper(
    source: Path, requested_version: str = ""
) -> GradleDistribution:
    try:
        content = _selector(source / GRADLE_WRAPPER)
    except FileNotFoundError:
        return GradleDistribution(requested_version)
    fields = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "!")):
            continue
        if "\\" in line.replace(r"\:", ":"):
            raise JvmWaiting(
                "Gradle wrapper properties use an unsupported escape or continuation."
            )
        assignment = re.fullmatch(r"([^=:\s]+)\s*(?:[=:]\s*)?(.*)", line)
        if assignment is None:
            continue
        key, value = assignment.groups()
        if key in {"distributionUrl", "distributionSha256Sum"}:
            if key in fields:
                raise JvmWaiting(
                    "Gradle wrapper properties contain conflicting release selectors."
                )
            fields[key] = value.lstrip(" \t=:").replace(r"\:", ":")
    match = GRADLE_DISTRIBUTION.fullmatch(fields.get("distributionUrl", ""))
    if match is None:
        raise JvmWaiting(
            "The Gradle wrapper requires an unavailable distribution origin or release."
        )
    version, kind = match.groups()
    if requested_version and requested_version != version:
        raise JvmWaiting(
            "The requested Gradle release conflicts with the source wrapper."
        )
    return GradleDistribution(version, kind, fields.get("distributionSha256Sum", ""))


def check_jdk_version(source: Path, jdk: Path) -> str:
    if not (jdk / "release").is_file() or not os.access(jdk / "bin/java", os.X_OK):
        raise JvmWaiting("The staged Java JDK is unavailable.")
    properties = dict(
        line.split("=", 1)
        for line in _selector(jdk / "release").splitlines()
        if "=" in line
    )
    version = properties.get("JAVA_VERSION", "").strip('"')
    if not re.fullmatch(r"[1-9][0-9]*(?:\.[0-9]+){0,3}", version):
        raise JvmWaiting("The staged JDK has no supported Java release identity.")
    try:
        requested = _selector(source / ".java-version").strip()
    except FileNotFoundError:
        return version
    if requested != version and not (
        requested.isdecimal() and version.split(".", 1)[0] == requested
    ):
        raise JvmWaiting(
            "The staged JDK conflicts with the source .java-version requirement."
        )
    return version


def require_android_sdk(
    components: Sequence[str], *, license_approved: bool = False
) -> None:
    if not components:
        return
    if not license_approved:
        raise JvmWaiting(
            "Android SDK license approval is required for the requested components."
        )
    raise JvmWaiting(
        "The requested Android SDK components have no approved verified package source."
    )


def gradle_environment(
    environment: Mapping[str, str], source: Path, tools: Path, scratch: Path
) -> dict[str, str]:
    if any(
        environment.get(name)
        for name in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "http_proxy",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
        )
    ):
        raise JvmWaiting("Gradle preparation requires the offline build phase.")
    return {
        **environment,
        "JAVA_HOME": str(tools / "jdk"),
        "GRADLE_USER_HOME": str(scratch / "gradle-home"),
        "VIBERR_GRADLE_TOOLS": str(tools),
        "VIBERR_GRADLE_SOURCE": str(source),
        "VIBERR_GRADLE_OUTPUT": str(scratch / "gradle-output"),
    }


def gradle_arguments(
    distribution: GradleDistribution, tools: Path, scratch: Path, init_script: Path
) -> list[str]:
    jdk = tools / "jdk"
    lib = tools / "gradle" / "lib"
    launchers = [
        lib / f"{name}-{distribution.version}.jar"
        for name in ("gradle-gradle-cli-main", "gradle-launcher")
    ]
    launcher = next((path for path in launchers if path.is_file()), None)
    if launcher is None or not os.access(jdk / "bin/java", os.X_OK):
        raise JvmWaiting("The staged Gradle or JDK launcher is unavailable.")
    return [
        str(jdk / "bin/java"),
        "-XX:ActiveProcessorCount=2",
        "-classpath",
        str(launcher),
        "org.gradle.launcher.GradleMain",
        "--offline",
        "--no-daemon",
        "--no-watch-fs",
        "--no-build-cache",
        "--console=plain",
        "--max-workers=2",
        "--project-cache-dir",
        str(scratch / "gradle-project-cache"),
        "--init-script",
        str(init_script),
        "-Porg.gradle.java.installations.auto-detect=false",
        "-Porg.gradle.java.installations.auto-download=false",
        f"-Porg.gradle.java.installations.paths={jdk}",
    ]


def stage_gradle_init(
    source: Path,
    tools: Path,
    packages: Sequence[Package],
    checks: Sequence[Sequence[str]],
) -> None:
    for package in packages:
        root = gradle_package_root(package)
        if root is None:
            continue
        init_target = f"{package.target}/{GRADLE_INIT_NAME}"
        if not any("${TOOLS}/" + init_target in argv for argv in checks):
            continue
        distribution = package_distribution(package)
        if distribution is None:
            continue
        project = source / root
        if (project / GRADLE_WRAPPER).is_file():
            wrapper = read_gradle_wrapper(project, distribution.version)
            if distribution.kind != wrapper.kind or wrapper.wrapper_sha256 not in {
                "",
                package.sha256,
            }:
                raise JvmWaiting(
                    "The source Gradle wrapper conflicts with the verified build archive."
                )
        root_tools = (tools / package.target).parent
        check_jdk_version(project, root_tools / "jdk")
        with (tools / init_target).open("x", encoding="ascii") as script:
            script.write(GRADLE_INIT)


def checked_gradle_roots(
    packages: Sequence[Package], checks: Sequence[Sequence[str]]
) -> list[str]:
    roots = []
    for package in packages:
        root = gradle_package_root(package)
        init = f"${{TOOLS}}/{package.target}/{GRADLE_INIT_NAME}"
        if root is not None and any(init in argv for argv in checks):
            roots.append(root)
    return roots

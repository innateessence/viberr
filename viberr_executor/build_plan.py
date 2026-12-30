"""Parse a supplied, source-bound build plan without examining project code."""

from dataclasses import dataclass
import re
from typing import Any, Iterable, Mapping

from .artifacts import safe_path
from .contracts import Rejected, canonical, digest, sha256

MIB = 1024 * 1024
MAX_PLAN_BYTES = 256 * 1024
MAX_PACKAGE_BYTES = 384 * MIB
MAX_DOWNLOAD_BYTES = 768 * MIB
MAX_EXPANDED_BYTES = 1200 * MIB
MAX_PACKAGE_ENTRIES = 50000
MAX_AUTOMATIC_EVIDENCE = 32
MAX_AUTOMATIC_CHECK_INPUT = 10 * 1024
NATIVE_EVIDENCE = "native-x11"
NATIVE_WIDTH = 640
NATIVE_HEIGHT = 480
NATIVE_REPETITIONS = 2
MAX_NATIVE_BYTES = MIB

# The image and runner own network policy. A plan only selects package paths.
PACKAGE_ORIGINS = {
    "corretto.aws": ("/downloads/resources/",),
    "deb.debian.org": ("/debian/pool/main/",),
    "dl.google.com": ("/go/", "/dl/android/maven2/"),
    "mirrors.huaweicloud.com": ("/gradle/",),
    "nodejs.org": ("/dist/",),
    "proxy.golang.org": ("/",),
    "registry.npmjs.org": ("/",),
    "repo.maven.apache.org": ("/maven2/",),
}
PACKAGE_HOSTS = tuple(sorted(PACKAGE_ORIGINS))
PATH_VARIABLE = re.compile(r"\$\{(TOOLS|SOURCE|SCRATCH)\}")
PACKAGE_URL = re.compile(r"https://([a-z0-9.-]+)(/[A-Za-z0-9_.!+@/-]+)")


class BuildPlanError(Rejected):
    """A supplied plan or its source bindings fail the build contract."""


@dataclass(frozen=True)
class Lock:
    path: str
    sha256: str


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    url: str
    sha256: str
    size: int
    format: str
    target: str
    strip_components: int
    sha512: str = ""


@dataclass(frozen=True)
class Evidence:
    kind: str
    path: str
    required_entries: tuple[str, ...] = ()
    entry_prefixes: tuple[tuple[str, bytes], ...] = ()
    prefix: bytes = b""


@dataclass(frozen=True)
class Check:
    cwd: str
    argv: tuple[str, ...]
    evidence: tuple[Evidence, ...] = ()


@dataclass(frozen=True)
class NpmProject:
    root: str
    manifest: str
    lock: str
    node: str


@dataclass(frozen=True)
class BuildPlan:
    locks: tuple[Lock, ...]
    packages: tuple[Package, ...]
    checks: tuple[Check, ...]
    version: int = 1
    npm_projects: tuple[NpmProject, ...] = ()


def relative_path(value: Any, *, root: bool = False) -> str:
    if root and value == ".":
        return "."
    if (
        not isinstance(value, str)
        or value == "."
        or len(value) > 512
        or any(
            ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
            for char in value
        )
        or len(value.split("/")) > 32
        or any(len(part.encode()) > 255 for part in value.split("/"))
    ):
        raise BuildPlanError("Invalid bounded relative build path.")
    try:
        return safe_path(value)
    except Rejected:
        raise BuildPlanError("Invalid bounded relative build path.") from None


def package_host(package: Package) -> str:
    match = PACKAGE_URL.fullmatch(package.url)
    if not match or len(package.url) > 2048:
        raise BuildPlanError("Package URLs must use approved HTTPS artifact paths.")
    host, path = match.groups()
    if (
        not any(
            path.startswith(prefix) and path != prefix
            for prefix in PACKAGE_ORIGINS.get(host, ())
        )
        or any(part in {"", ".", ".."} for part in path[1:].split("/"))
        or (
            host == "proxy.golang.org"
            and not re.search(r"/@v/[^/]+\.(?:mod|info|zip)$", path)
        )
        or (host == "registry.npmjs.org" and not re.search(r"/-/[^/]+\.tgz$", path))
    ):
        raise BuildPlanError("Package URL is outside the approved artifact paths.")
    return host


def _fields(value: Any, keys: set[str]) -> Mapping[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise BuildPlanError("Supply the complete versioned build plan fields.")
    return value


def _items(value: Any, minimum: int, maximum: int) -> list[Any]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise BuildPlanError("Build plan list exceeds its configured bounds.")
    return value


def _sha256(value: Any) -> str:
    try:
        return sha256(value)
    except Rejected:
        raise BuildPlanError("Build inputs require exact SHA-256 digests.") from None


def _package(value: Any, version: int) -> Package:
    keys = set(Package.__dataclass_fields__) - {"sha512"}
    if version == 2 and isinstance(value, dict) and "sha512" in value:
        keys.add("sha512")
    data = _fields(value, keys)
    checksum = data.get("sha512", "")
    if "sha512" in data and (
        not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{128}", checksum)
    ):
        raise BuildPlanError(
            "Packages require exact SHA-512 integrity digests when supplied."
        )
    for key in ("name", "version"):
        item = data[key]
        if not isinstance(item, str) or not re.fullmatch(
            r"[A-Za-z0-9@][A-Za-z0-9._+@:/~-]{0,127}", item
        ):
            raise BuildPlanError(
                "Packages require a bounded name and resolved version."
            )
    size, strip = data["size"], data["strip_components"]
    if (
        type(size) is not int
        or not 0 < size <= MAX_PACKAGE_BYTES
        or type(strip) is not int
        or not 0 <= strip <= 4
    ):
        raise BuildPlanError("Package exceeds the configured size or strip limit.")
    kind = data["format"]
    if kind not in ("tar", "zip", "deb", "file") or (kind == "file" and strip):
        raise BuildPlanError("Unsupported package format or strip value.")
    target = relative_path(data["target"], root=kind != "file")
    if not isinstance(data["url"], str):
        raise BuildPlanError("Package URLs must use approved HTTPS artifact paths.")
    package = Package(
        data["name"],
        data["version"],
        data["url"],
        _sha256(data["sha256"]),
        size,
        kind,
        target,
        strip,
        checksum,
    )
    package_host(package)
    return package


def evidence_path(value: Any) -> str:
    path = relative_path(value)
    if not path.startswith(("source/", "scratch/")) or any(
        char in path for char in "*?[]"
    ):
        raise BuildPlanError("Evidence requires an exact path under source or scratch.")
    return path


def android_apk_evidence(kind: str, path: str, required_entries: Iterable[str]) -> bool:
    return (
        kind == "zip"
        and path.lower().endswith(".apk")
        and {"AndroidManifest.xml", "classes.dex"} <= set(required_entries)
    )


def zepp_zab_evidence(kind: str, path: str, required_entries: Iterable[str]) -> bool:
    return (
        kind == "zip" and path.endswith(".zab") and "manifest.json" in required_entries
    )


def native_evidence_path(value: Any) -> str:
    path = evidence_path(value)
    if not re.fullmatch(r"scratch/[A-Za-z0-9][A-Za-z0-9_.-]*\.png", path):
        raise BuildPlanError("Native X11 evidence requires a PNG name under scratch.")
    return path


def native_entrypoint(argv: tuple[str, ...]) -> str:
    if (
        len(argv) != 3
        or argv[:2] != ("python", "-I")
        or not argv[2].startswith("${SOURCE}/")
        or not argv[2].endswith(".py")
    ):
        raise BuildPlanError(
            "Native X11 evidence requires an image-owned Python launch of an exact source entrypoint."
        )
    path = relative_path(argv[2].removeprefix("${SOURCE}/"))
    if PATH_VARIABLE.search(path):
        raise BuildPlanError("Native X11 evidence requires one original source file.")
    return path


def _prefix(value: Any) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-f]{2}){1,32}", value):
        raise BuildPlanError("Artifact prefixes require 1–32 hexadecimal bytes.")
    return bytes.fromhex(value)


def _evidence(value: Any) -> Evidence:
    required = {"kind", "path"}
    if not isinstance(value, dict) or not required <= value.keys():
        raise BuildPlanError("Supply an evidence type and exact file path.")
    kind, path = value["kind"], evidence_path(value["path"])
    if kind == "zip":
        allowed = required | {"required_entries", "entry_prefixes"}
        if not value.keys() <= allowed:
            raise BuildPlanError("Unsupported ZIP evidence fields.")
        entries = tuple(
            relative_path(entry)
            for entry in _items(value.get("required_entries"), 1, 16)
        )
        prefixes = value.get("entry_prefixes", {})
        if (
            len(set(entries)) != len(entries)
            or not isinstance(prefixes, dict)
            or not prefixes.keys() <= set(entries)
        ):
            raise BuildPlanError(
                "ZIP evidence requires unique entries with optional content prefixes."
            )
        return Evidence(
            kind,
            path,
            entries,
            tuple((name, _prefix(content)) for name, content in prefixes.items()),
        )
    if kind == "file":
        if not value.keys() <= required | {"prefix"}:
            raise BuildPlanError("Unsupported file evidence fields.")
        return Evidence(
            kind, path, prefix=_prefix(value["prefix"]) if "prefix" in value else b""
        )
    if kind == NATIVE_EVIDENCE and value.keys() == required:
        return Evidence(kind, native_evidence_path(path))
    if kind not in ("junit", "lint") or value.keys() != required:
        raise BuildPlanError("Unsupported check evidence.")
    return Evidence(kind, path)


def check_command(value: Any) -> Check:
    data = _fields(value, {"cwd", "argv"})
    args = _items(data["argv"], 1, 64)
    for arg in args:
        if (
            not isinstance(arg, str)
            or len(arg) > 2048
            or any(
                ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
                for char in arg
            )
            or "${" in PATH_VARIABLE.sub("", arg)
        ):
            raise BuildPlanError("Invalid bounded build argument or path substitution.")
    executable = args[0]
    variable = PATH_VARIABLE.match(executable)
    if variable:
        rest = executable[variable.end() :]
        if not rest.startswith("/") or PATH_VARIABLE.search(rest):
            raise BuildPlanError(
                "Build executable must be a command or a file within a task path."
            )
        relative_path(rest[1:])
    else:
        relative_path(executable.removeprefix("./"))
    return Check(relative_path(data["cwd"], root=True), tuple(args))


def junit_tool_path(executable: str) -> str:
    prefix = "${TOOLS}/"
    if not executable.startswith(prefix):
        raise BuildPlanError(
            "JUnit evidence requires a direct test executable under ${TOOLS}."
        )
    path = relative_path(executable.removeprefix(prefix))
    if PATH_VARIABLE.search(path) or path.rsplit("/", 1)[-1] in {
        "ash",
        "bash",
        "busybox",
        "csh",
        "dash",
        "env",
        "fish",
        "ksh",
        "sh",
        "tcsh",
        "zsh",
    }:
        raise BuildPlanError(
            "JUnit evidence requires a direct test executable under ${TOOLS}."
        )
    return path


def junit_entrypoint(argv: tuple[str, ...]) -> str | None:
    for index, argument in enumerate(argv[1:], start=1):
        if argument == "--test":
            return None
        if argument.startswith("${TOOLS}/"):
            path = relative_path(argument.removeprefix("${TOOLS}/"))
            if PATH_VARIABLE.search(path):
                raise BuildPlanError(
                    "Use a path within the pinned tool tree for the JUnit launcher."
                )
            return None
        if argument.partition("=")[0] in {
            "-c",
            "-e",
            "-m",
            "--command",
            "--eval",
            "--module",
            "--print",
        }:
            raise BuildPlanError(
                "JUnit requires a test invocation without inline code or a module launcher."
            )
        if argument == "--":
            return argv[index + 1] if index + 1 < len(argv) else None
        if not argument.startswith("-"):
            return argument
    return None


def _check(value: Any, version: int) -> Check:
    if version == 1:
        return check_command(value)
    data = _fields(value, {"cwd", "argv", "evidence"})
    command = check_command({"cwd": data["cwd"], "argv": data["argv"]})
    evidence = tuple(
        _evidence(item) for item in _items(data["evidence"], 1, MAX_AUTOMATIC_EVIDENCE)
    )
    if any(entry.kind == "junit" for entry in evidence):
        junit_tool_path(command.argv[0])
        junit_entrypoint(command.argv)
    if any(entry.kind == NATIVE_EVIDENCE for entry in evidence):
        if len(evidence) != 1:
            raise BuildPlanError("Native X11 rendering requires its own check.")
        native_entrypoint(command.argv)
    return Check(command.cwd, command.argv, evidence)


def parse_packages(values: Any, version: int = 2) -> tuple[Package, ...]:
    packages = tuple(_package(value, version) for value in _items(values, 0, 512))
    sizes: dict[str, int] = {}
    seen_packages = set()
    for package in packages:
        key = (package.name, package.version, package.target)
        if (
            key in seen_packages
            or sizes.setdefault(package.sha256, package.size) != package.size
        ):
            raise BuildPlanError(
                "Duplicate package or conflicting byte counts for one digest."
            )
        seen_packages.add(key)
    if sum(sizes.values()) > MAX_DOWNLOAD_BYTES:
        raise BuildPlanError("Plan exceeds the total package download limit.")
    return packages


def require_separate_tool_targets(packages: tuple[Package, ...], count: int) -> None:
    tool_targets = tuple(package.target for package in packages[:count])
    for package in packages[count:]:
        if any(
            target == "."
            or package.target == "."
            or package.target == target
            or package.target.startswith(target + "/")
            or target.startswith(package.target + "/")
            for target in tool_targets
        ):
            raise BuildPlanError(
                "Dependency packages cannot overlap verified tool targets."
            )


def parse_build_plan(data: Any, *, preparation: bool = False) -> BuildPlan:
    fields = {"schema_version", "locks", "packages", "checks"}
    if isinstance(data, dict) and "npm_projects" in data:
        fields.add("npm_projects")
    data = _fields(data, fields)
    version = data["schema_version"]
    if type(version) is not int or version not in (1, 2):
        raise BuildPlanError("Unsupported build plan version.")
    locks = []
    seen_locks = set()
    for value in _items(data["locks"], 0 if preparation else 1, 128):
        lock = _fields(value, set(Lock.__dataclass_fields__))
        path = relative_path(lock["path"])
        if path in seen_locks:
            raise BuildPlanError("Duplicate build lock path.")
        seen_locks.add(path)
        locks.append(Lock(path, _sha256(lock["sha256"])))
    packages = parse_packages(data["packages"], version)
    npm_projects = ()
    if "npm_projects" in data:
        if version != 2:
            raise BuildPlanError("npm projects require an Automatic build plan.")
        npm_projects = parse_npm_projects(data["npm_projects"], seen_locks, packages)
    checks = tuple(_check(value, version) for value in _items(data["checks"], 1, 32))
    if version == 2:
        evidence = [entry for check in checks for entry in check.evidence]
        if not any(entry.kind == "junit" for entry in evidence):
            raise BuildPlanError("Automatic checks require at least one JUnit suite.")
        if sum(entry.kind == NATIVE_EVIDENCE for entry in evidence) > 1:
            raise BuildPlanError("Automatic checks accept one native X11 capture.")
        if len(evidence) > MAX_AUTOMATIC_EVIDENCE or len(
            {entry.path for entry in evidence}
        ) != len(evidence):
            raise BuildPlanError(
                "Automatic checks require bounded, unique evidence paths."
            )
        if len(canonical(data["checks"])) > MAX_AUTOMATIC_CHECK_INPUT:
            raise BuildPlanError(
                "Automatic check commands and evidence exceed their byte limit."
            )
    if len(canonical(data)) > MAX_PLAN_BYTES:
        raise BuildPlanError("Build plan exceeds its byte limit.")
    return BuildPlan(tuple(locks), packages, checks, version, npm_projects)


def parse_npm_projects(values, paths, packages):
    from .npm_locks import NPM_LOCKS

    targets = {
        package.target
        for package in packages
        if package.name == "node"
        and package.format == "tar"
        and package_host(package) == "nodejs.org"
    }
    projects = {}
    for value in _items(values, 1, 16):
        row = _fields(value, set(NpmProject.__dataclass_fields__))
        root = relative_path(row["root"], root=True)
        manifest = relative_path(row["manifest"])
        lock = relative_path(row["lock"])
        node = relative_path(row["node"])
        prefix = "" if root == "." else root + "/"
        approved = {"node"}
        if prefix:
            approved.add(f"roots/{prefix}node")
        if (
            root in projects
            or manifest != prefix + "package.json"
            or lock not in {prefix + name for name in NPM_LOCKS}
            or not {manifest, lock} <= paths
            or node not in targets & approved
            or ":" in node
        ):
            raise BuildPlanError(
                "Each npm project must bind its own manifest, lock and verified Node tool."
            )
        if any(prefix + name in paths for name in NPM_LOCKS if prefix + name != lock):
            raise BuildPlanError("Bind one npm lock per Automatic project root.")
        projects[root] = NpmProject(root, manifest, lock, node)
    return tuple(projects[root] for root in sorted(projects))


def validate_locks(plan: BuildPlan, files: Mapping[str, tuple[int, bytes]]) -> None:
    for lock in plan.locks:
        if lock.path not in files or digest(files[lock.path][1]) != lock.sha256:
            raise BuildPlanError(f"Build lock is missing or changed: {lock.path}")

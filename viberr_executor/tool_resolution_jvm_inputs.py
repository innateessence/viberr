"""Authorize exact outbound Maven paths independently of Gradle diagnostics."""

import json
from pathlib import Path
import re
from typing import Mapping, Sequence
from xml.etree import ElementTree

from .build_downloads import read_package
from .build_plan import Package
from .gradle_environment import JvmWaiting
from .tool_resolution_jvm import MavenArtifact

MAX_METADATA_BYTES = 1024 * 1024
MAX_SCOPE_BYTES = 16 * MAX_METADATA_BYTES
MAX_MAVEN_IDENTITIES = 4096
GAV = r"([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+):([0-9][A-Za-z0-9_.+-]*)"
LOCK_DEPENDENCY = re.compile(GAV + r"=[^\r\n]+")
GRADLE_DEPENDENCY = re.compile(
    r"(?:implementation|api|compileOnly|runtimeOnly|classpath|annotationProcessor|"
    r"[A-Za-z0-9_]+(?:Implementation|Api|CompileOnly|RuntimeOnly|AnnotationProcessor))"
    r"[ \t]*\(?[ \t]*(?:(?:platform|enforcedPlatform|testFixtures)\([ \t]*)?"
    rf"['\"]{GAV}['\"][ \t]*\)?[ \t]*\)?[ \t]*;?"
)
GRADLE_PLUGIN = re.compile(
    r"id[ \t]*\(?[ \t]*['\"]([A-Za-z0-9_.-]+)['\"][ \t]*\)?[ \t]+"
    r"version[ \t]+['\"]([0-9][A-Za-z0-9_.+-]*)['\"][ \t]*;?"
)
BLOCK_COMMENTS = re.compile(r"/\*.*?\*/|'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"", re.DOTALL)


def _paths(
    group: str, name: str, version: str, *, packaging: str = "jar", classifier: str = ""
) -> set[str]:
    if not group or not name or not version or version.endswith("+"):
        return set()
    root = f"{group.replace('.', '/')}/{name}/{version}/{name}-{version}"
    paths = {root + ".pom", root + ".module"}
    if packaging and packaging != "pom":
        paths.add(f"{root}{'-' + classifier if classifier else ''}.{packaging}")
    accepted = set()
    for path in paths:
        try:
            accepted.add(MavenArtifact("central", path).path)
        except JvmWaiting:
            continue
    return accepted


def _declared_paths(text: str, name: str) -> set[str]:
    allowed = set()
    if name.endswith(".lockfile"):
        for line in text.splitlines():
            if match := LOCK_DEPENDENCY.fullmatch(line.strip()):
                allowed.update(_paths(*match.groups()))
        return allowed
    depth = 0
    block = ""
    for line in BLOCK_COMMENTS.sub("", text).splitlines():
        line = line.strip()
        if line in {"dependencies {", "plugins {"}:
            block = line.split()[0]
            depth = 1
            continue
        if (
            depth == 1
            and block == "dependencies"
            and (match := GRADLE_DEPENDENCY.fullmatch(line))
        ):
            allowed.update(_paths(*match.groups()))
        elif (
            depth == 1
            and block == "plugins"
            and (match := GRADLE_PLUGIN.fullmatch(line))
        ):
            plugin, version = match.groups()
            allowed.update(
                _paths(plugin, plugin + ".gradle.plugin", version, packaging="pom")
            )
        if depth:
            depth = max(0, depth + line.count("{") - line.count("}"))
    return allowed


def _declared_origins(text: str) -> set[str]:
    recognized = {"mavenCentral()": "central", "google()": "google"}
    origins = set()
    depth = 0
    for line in BLOCK_COMMENTS.sub("", text).splitlines():
        line = line.strip()
        if re.match(r"repositories\s*\{", line):
            depth = 1
            line = line.partition("{")[2].strip()
        if depth == 1:
            for declaration in line.removesuffix("}").split(";"):
                if origin := recognized.get(declaration.strip()):
                    origins.add(origin)
        if depth:
            depth = max(0, depth + line.count("{") - line.count("}"))
    return origins


def _pom_paths(content: bytes, artifact: MavenArtifact) -> set[str]:
    text = content.decode("utf-8")
    if re.search(r"<!\s*(?:doctype|entity)\b", text, re.IGNORECASE):
        raise JvmWaiting(
            "Maven dependency metadata contains an unsupported XML declaration."
        )
    root = ElementTree.fromstring(text)
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    if root.tag != "project":
        raise JvmWaiting("Maven metadata does not contain a project descriptor.")
    properties = {
        element.tag: element.text or "" for element in root.findall("./properties/*")
    }
    for key in ("groupId", "artifactId", "version"):
        value = root.findtext(key) or root.findtext(f"parent/{key}") or ""
        properties[f"project.{key}"] = properties[f"pom.{key}"] = value

    def resolve(value: str) -> str:
        for _ in range(8):
            if not value.startswith("${") or not value.endswith("}"):
                return value
            value = properties.get(value[2:-1], "")
        return ""

    allowed = set()
    packaging = root.findtext("packaging", "jar")
    if packaging == "bundle":
        packaging = "jar"
    own_paths = _paths(
        properties["project.groupId"],
        properties["project.artifactId"],
        properties["project.version"],
        packaging=packaging,
    )
    if artifact.path in own_paths:
        allowed.update(own_paths)
    dependencies = [
        *root.findall("./dependencies/dependency"),
        *root.findall("./dependencyManagement/dependencies/dependency"),
    ]
    parent = root.find("parent")
    if parent is not None:
        dependencies.append(parent)
    for dependency in dependencies:
        allowed.update(
            _paths(
                resolve(dependency.findtext("groupId", "")),
                resolve(dependency.findtext("artifactId", "")),
                resolve(dependency.findtext("version", "")),
                packaging=(
                    "pom"
                    if dependency is parent
                    else resolve(dependency.findtext("type", "jar"))
                ),
                classifier=resolve(dependency.findtext("classifier", "")),
            )
        )
    return allowed


def _module_paths(content: bytes, artifact: MavenArtifact) -> set[str]:
    document = json.loads(content)
    if not isinstance(document, dict) or not isinstance(document.get("variants"), list):
        raise JvmWaiting("Published Gradle module metadata does not contain variants.")
    allowed = set()
    parent, filename = artifact.path.rsplit("/", 1)
    for variant in document["variants"]:
        if not isinstance(variant, dict):
            continue
        for key in ("dependencies", "dependencyConstraints", "available-at"):
            references = variant.get(key, [])
            if isinstance(references, dict):
                references = [references]
            if not isinstance(references, list):
                continue
            for item in references:
                if not isinstance(item, dict):
                    continue
                group, name, version = (
                    item.get(field) for field in ("group", "module", "version")
                )
                if isinstance(version, dict):
                    version = (
                        version.get("strictly")
                        or version.get("requires")
                        or version.get("prefers")
                    )
                if all(isinstance(value, str) for value in (group, name, version)):
                    allowed.update(_paths(str(group), str(name), str(version)))
        files = variant.get("files", [])
        if not isinstance(files, list):
            raise JvmWaiting(
                "Published Gradle module metadata contains invalid variant files."
            )
        for entry in files:
            url = entry.get("url") if isinstance(entry, dict) else None
            if (
                isinstance(url, str)
                and "/" not in url
                and url.startswith(filename.removesuffix(".module"))
            ):
                try:
                    allowed.add(MavenArtifact(artifact.origin, f"{parent}/{url}").path)
                except JvmWaiting:
                    continue
    return allowed


def authorized_maven_misses(
    requested: Sequence[MavenArtifact],
    source_files: Mapping[str, tuple[int, bytes]],
    root: str,
    tools: Path,
    packages: Sequence[Package],
) -> list[MavenArtifact]:
    allowed: set[str] = set()
    origins = set()
    remaining = MAX_SCOPE_BYTES
    scope = "" if root == "." else root + "/"
    for path, (_, content) in source_files.items():
        if not path.startswith(scope):
            continue
        name = path.rsplit("/", 1)[-1]
        in_lock_directory = "/gradle/dependency-locks/" in "/" + path
        if in_lock_directory:
            if not re.search(r"(?:^|/)gradle/dependency-locks/[^/]+\.lockfile$", path):
                continue
        elif name not in {
            "build.gradle",
            "build.gradle.kts",
            "settings.gradle",
            "settings.gradle.kts",
            "gradle.lockfile",
        }:
            continue
        remaining -= len(content)
        if remaining < 0 or len(content) > MAX_METADATA_BYTES:
            raise JvmWaiting(
                "Gradle dependency declarations exceed the worker's verification budget."
            )
        try:
            text = content.decode("utf-8")
            allowed.update(_declared_paths(text, name))
            if name.endswith((".gradle", ".gradle.kts")):
                origins.update(_declared_origins(text))
            if len(allowed) > MAX_MAVEN_IDENTITIES:
                raise JvmWaiting(
                    "Gradle declarations exceed the dependency identity limit."
                )
        except UnicodeDecodeError:
            raise JvmWaiting("A Gradle dependency input is unreadable.") from None
    prefix = "maven/" if root == "." else f"roots/{root}/maven/"
    for package in packages:
        if not package.target.startswith(prefix) or not package.target.endswith(
            (".pom", ".module")
        ):
            continue
        origin, _, path = package.target.removeprefix(prefix).partition("/")
        identity = MavenArtifact(origin, path)
        if package.url != identity.url:
            raise JvmWaiting(
                "Staged Maven metadata differs from its publisher identity."
            )
        remaining -= package.size
        if remaining < 0 or package.size > MAX_METADATA_BYTES:
            raise JvmWaiting("Staged Maven metadata exceeds its verification budget.")
        with read_package(tools / package.target) as stream:
            content = stream.read(MAX_METADATA_BYTES + 1)
        if len(content) != package.size:
            raise JvmWaiting("Staged Maven metadata differs from its verified size.")
        try:
            allowed.update(
                _pom_paths(content, identity)
                if path.endswith(".pom")
                else _module_paths(content, identity)
            )
        except (
            ElementTree.ParseError,
            UnicodeError,
            ValueError,
            RecursionError,
        ) as exc:
            if isinstance(exc, JvmWaiting):
                raise
            raise JvmWaiting(
                "The staged publisher dependency metadata is unreadable."
            ) from None
        if len(allowed) > MAX_MAVEN_IDENTITIES:
            raise JvmWaiting(
                "Published JVM metadata exceeds its dependency identity limit."
            )
    return [
        item for item in requested if item.origin in origins and item.path in allowed
    ]

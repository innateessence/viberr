"""Translate offline Gradle resource requests into bounded publisher identities."""

from dataclasses import dataclass
from pathlib import Path
from typing import Sequence
import re
from urllib.parse import urlsplit

from .build_plan import relative_path
from .gradle_environment import JvmWaiting

MAVEN_PUBLISHERS = {
    "central": ("repo.maven.apache.org", "/maven2/"),
    "google": ("dl.google.com", "/dl/android/maven2/"),
}
MAVEN_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,127}")
MAVEN_ARTIFACT_EXTENSIONS = {"aar", "jar", "klib", "module", "pom", "war", "zip"}
MAX_MAVEN_ROUND = 64
MAX_MAVEN_ROUNDS = 12
MAX_RESOLUTION_DIAGNOSTIC = 1024 * 1024
PLUGIN_MARKER = re.compile(
    r"^- Plugin Repositories \(could not resolve plugin artifact '([^:']+):([^:']+):([^:']+)'\)$"
)
PLUGIN_REPOSITORY = re.compile(r"^.+\((file:[^)]+)\)$")


@dataclass(frozen=True, order=True)
class MavenArtifact:
    origin: str
    path: str

    def __post_init__(self) -> None:
        if self.origin not in MAVEN_PUBLISHERS or len(self.path) > 290:
            raise JvmWaiting(
                "Maven acquisition requires a bounded approved publisher and path."
            )
        parts = self.path.split("/")
        if len(parts) < 4 or any(not MAVEN_SEGMENT.fullmatch(part) for part in parts):
            raise JvmWaiting(
                "Maven acquisition requires concrete release artifact coordinates."
            )
        _, artifact, version, filename = self.path.rsplit("/", 3)
        base, _, suffix = filename.rpartition(".")
        expected = f"{artifact}-{version}"
        if (
            version.upper().endswith("-SNAPSHOT")
            or len(self.name) > 128
            or suffix not in MAVEN_ARTIFACT_EXTENSIONS
            or (base != expected and not base.startswith(expected + "-"))
        ):
            raise JvmWaiting(
                "Maven acquisition requires an exact released artifact or supported classifier."
            )

    @property
    def name(self) -> str:
        group, artifact, _, _ = self.path.rsplit("/", 3)
        return f"{group.replace('/', '.')}:{artifact}"

    @property
    def version(self) -> str:
        return self.path.rsplit("/", 2)[1]

    @property
    def publisher(self) -> tuple[str, str]:
        host, prefix = MAVEN_PUBLISHERS[self.origin]
        return host, prefix + self.path

    @property
    def url(self) -> str:
        host, path = self.publisher
        return f"https://{host}{path}"

    def target(self, root: str = ".") -> str:
        path = f"maven/{self.origin}/{self.path}"
        return relative_path(
            path if root == "." else f"roots/{relative_path(root)}/{path}"
        )

    def module_metadata(self) -> "MavenArtifact | None":
        if self.path.endswith(".pom"):
            return MavenArtifact(
                self.origin, self.path.removesuffix(".pom") + ".module"
            )
        return None


def missing_maven_artifacts(log: bytes, tools: Path) -> tuple[MavenArtifact, ...]:
    if len(log) > MAX_RESOLUTION_DIAGNOSTIC:
        raise JvmWaiting(
            "The offline Gradle dependency diagnostic exceeds its byte limit."
        )
    directory = (tools / "maven").absolute()
    artifacts = set()
    marker = None
    for line in log.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if match := PLUGIN_MARKER.fullmatch(line):
            marker = match.groups()
            continue
        if line.startswith("*"):
            marker = None
        if marker and (repository := PLUGIN_REPOSITORY.fullmatch(line)) is not None:
            path = Path(urlsplit(repository[1]).path)
            if path.parent == directory and path.name in MAVEN_PUBLISHERS:
                group, artifact, version = marker
                artifacts.add(
                    MavenArtifact(
                        path.name,
                        f"{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom",
                    )
                )
                if len(artifacts) > MAX_MAVEN_ROUND:
                    raise JvmWaiting(
                        "The offline Gradle dependency request exceeds its round limit."
                    )
            continue
        line = line.removeprefix("- ")
        if not line.startswith("file:"):
            continue
        url = urlsplit(line)
        path = Path(url.path)
        if (
            url.netloc
            or url.query
            or url.fragment
            or not path.is_relative_to(directory)
        ):
            continue
        parts = path.relative_to(directory).parts
        if len(parts) < 2 or parts[0] not in MAVEN_PUBLISHERS:
            continue
        artifacts.add(MavenArtifact(parts[0], "/".join(parts[1:])))
        if len(artifacts) > MAX_MAVEN_ROUND:
            raise JvmWaiting(
                "The offline Gradle dependency request exceeds its round limit."
            )
    return tuple(sorted(artifacts))


def maven_requests(rows: object) -> list[dict[str, str]]:
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_MAVEN_ROUND:
        raise JvmWaiting("Maven acquisition requires a bounded offline request.")
    normalized = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or row.keys() != {"root", "origin", "path"}
            or not all(isinstance(value, str) for value in row.values())
        ):
            raise JvmWaiting(
                "Maven acquisition requires exact offline artifact identities."
            )
        root = relative_path(row["root"], root=True)
        artifact = MavenArtifact(row["origin"], row["path"])
        artifact.target(root)
        normalized.append((root, artifact))
    if len(normalized) != len(set(normalized)):
        raise JvmWaiting("Maven acquisition received duplicate artifact identities.")
    return [
        {"root": root, "origin": item.origin, "path": item.path}
        for root, item in sorted(normalized)
    ]


def maven_identities(rows: object, *, include_module: bool = False):
    identities = set()
    for row in maven_requests(rows):
        artifact = MavenArtifact(row["origin"], row["path"])
        identities.add((row["root"], artifact))
        if include_module and (module := artifact.module_metadata()) is not None:
            identities.add((row["root"], module))
    return sorted(identities)


def maven_repository_overlap(target: str, roots: Sequence[str]) -> bool:
    for root in roots:
        prefix = "maven" if root == "." else f"roots/{root}/maven"
        for origin in MAVEN_PUBLISHERS:
            repository = f"{prefix}/{origin}"
            if (
                target == "."
                or target == repository
                or target.startswith(repository + "/")
                or repository.startswith(target + "/")
            ):
                return True
    return False

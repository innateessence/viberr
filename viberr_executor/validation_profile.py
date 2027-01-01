"""Image-owned validation commands; candidate files never select coverage."""

from dataclasses import dataclass
from functools import cache
from pathlib import Path

from .contracts import Profile, Rejected, canonical, digest
from .build_plan import PACKAGE_HOSTS as ARCHIVED_SETUP_HOSTS
from .worker_resources import worker_limits

PROFILE_ID = "viberr-python312-v1"
STDLIB_PROFILE_ID = "python312-unittest-v1"
AUTOMATIC_PROFILE_ID = "automatic-v1"
STDLIB_DEPENDENCY_DIGEST = digest(b"python312-unittest-v1\0stdlib-only")
AUTOMATIC_DEPENDENCY_DIGEST = digest(b"automatic-v1\0dependencies-bound-by-plan")
PROJECT_SETUP_DEPENDENCY_DIGEST = digest(b"automatic-v1\0verified-project-setup-v1")
CHECK_IDS = (
    "black",
    "ruff",
    "mypy",
    "migrations",
    "system",
    "django",
    "runner",
    "git-acceptance",
)
TASK_ARGV = (
    "/usr/local/bin/python3.12",
    "-I",
    "-B",
    "-m",
    "viberr_executor.validation_task",
)
STDLIB_ARGV = (
    "/usr/local/bin/python3.12",
    "-I",
    "-S",
    "-B",
    "/opt/executor/viberr_executor/validation_unittest.py",
)
BUILD_ARGV = (
    "/usr/local/bin/python3.12",
    "-I",
    "-m",
    "viberr_executor.dependency_task",
)
PACKAGE_HOSTS = ("pypi.org", "files.pythonhosted.org")
V1_RECIPE_DIGESTS = {
    PROFILE_ID: "5f2bc4f5282b9b44430bdcdc5b79f5bd0a29e0d15bd05ea2251e49d1b8a66bdd",
    STDLIB_PROFILE_ID: "85b3364f86b91c5528a2f4cea13de637f487f7717f13c68445a4ca2b0e079203",
    AUTOMATIC_PROFILE_ID: "fe2601dff4da9107aab2b96af782c514603c6c3ff5661252e76ed6d89eaeea2b",
}


def uses_validation_copy(argv: tuple[str, ...]) -> bool:
    return argv == STDLIB_ARGV or (argv[:-1] == TASK_ARGV and argv[-1] in CHECK_IDS)


@cache
def recipe_digest(profile_id: str = PROFILE_ID, version: int = 1) -> str:
    if version == 1:
        return V1_RECIPE_DIGESTS[profile_id]
    root = Path(__file__).parent
    files = (
        "validation_profile.py",
        "compact_profiles.py",
        "project_setup.py",
        "project_setup_task.py",
        "project_verification.py",
        "project_acquisition.py",
        "slot_project_setup.py",
        "build_cache.py",
        "build_downloads.py",
        "automatic_evidence.py",
        "slot_child.py",
        "native_isolation.py",
        "worker_resources.py",
    )
    return digest(
        b"".join(name.encode() + b"\0" + (root / name).read_bytes() for name in files)
    )


@dataclass(frozen=True)
class ValidationProfile:
    image: str
    database_image: str
    dependency_digest: str
    profile_id: str = PROFILE_ID
    version: int = 1

    def __post_init__(self):
        from .contracts import sha256

        if (
            self.profile_id not in (PROFILE_ID, STDLIB_PROFILE_ID, AUTOMATIC_PROFILE_ID)
            or type(self.version) is not int
            or self.version not in ((1, 2) if self.is_automatic else (1,))
        ):
            raise Rejected("Unsupported trusted validation profile.")
        sha256(self.dependency_digest)
        if self.requires_dependencies:
            if not isinstance(
                self.database_image, str
            ) or not self.database_image.startswith("sha256:"):
                raise Rejected(
                    "Trusted validation requires a pinned disposable PostgreSQL image."
                )
            sha256(self.database_image[7:])
        elif self.is_automatic:
            expected = (
                PROJECT_SETUP_DEPENDENCY_DIGEST
                if self.version == 2
                else AUTOMATIC_DEPENDENCY_DIGEST
            )
            if self.database_image != "" or self.dependency_digest != expected:
                raise Rejected(
                    "Automatic validation dependencies must be bound by the build plan."
                )
        elif (
            self.database_image != ""
            or self.dependency_digest != STDLIB_DEPENDENCY_DIGEST
        ):
            raise Rejected(
                "Standard-library validation requires the installed dependency-free recipe."
            )
        self.executor_profiles()

    def for_recipe(self, profile_id: str) -> "ValidationProfile":
        if profile_id == self.profile_id:
            return self
        if self.profile_id == PROFILE_ID and profile_id == STDLIB_PROFILE_ID:
            return ValidationProfile(
                self.image, "", STDLIB_DEPENDENCY_DIGEST, STDLIB_PROFILE_ID
            )
        if self.profile_id == PROFILE_ID and profile_id == AUTOMATIC_PROFILE_ID:
            return ValidationProfile(
                self.image,
                "",
                PROJECT_SETUP_DEPENDENCY_DIGEST,
                AUTOMATIC_PROFILE_ID,
                version=2,
            )
        raise Rejected("The selected validation recipe is not installed.")

    @property
    def check_ids(self) -> tuple[str, ...]:
        if self.is_automatic:
            return ("project-verify",) if self.version == 2 else ("setup", "automatic")
        return CHECK_IDS if self.requires_dependencies else ("unittest",)

    @property
    def is_automatic(self) -> bool:
        return self.profile_id == AUTOMATIC_PROFILE_ID

    @property
    def requires_dependencies(self) -> bool:
        return self.profile_id == PROFILE_ID

    def data(self) -> dict:
        return {
            "schema_version": 1,
            "profile_id": self.profile_id,
            "version": self.version,
            "recipe_digest": recipe_digest(self.profile_id, self.version),
            "image": self.image,
            "database_image": self.database_image,
            "dependency_digest": self.dependency_digest,
            "required_checks": list(self.check_ids),
            "executor_profiles": [
                profile.data() for profile in self.executor_profiles()
            ],
        }

    @property
    def digest(self) -> str:
        return digest(canonical(self.data()))

    @classmethod
    def parse(cls, data: dict) -> "ValidationProfile":
        if not isinstance(data, dict):
            raise Rejected("Supply the complete trusted validation profile.")
        try:
            profile = cls(
                image=data["image"],
                database_image=data["database_image"],
                dependency_digest=data["dependency_digest"],
                profile_id=data["profile_id"],
                version=data["version"],
            )
        except (KeyError, TypeError):
            raise Rejected("Supply the complete trusted validation profile.") from None
        if canonical(data) != canonical(profile.data()):
            raise Rejected(
                "Validation profile differs from the installed trusted recipe."
            )
        return profile

    def executor_profiles(self) -> list[Profile]:
        limits = worker_limits()
        if self.is_automatic:
            if self.version == 2:
                from .compact_profiles import project_verify_profile

                return [project_verify_profile(self.image, limits)]
            # The old profile references remain decodable without installing their commands.
            archived = (
                "/usr/local/bin/python",
                "-I",
                "-m",
                "viberr_executor.build_task",
            )
            return [
                Profile(
                    "dynamic-build-setup",
                    1,
                    self.image,
                    "setup",
                    (*archived, "download"),
                    limits,
                    ARCHIVED_SETUP_HOSTS,
                ),
                Profile(
                    "dynamic-build-validation",
                    1,
                    self.image,
                    "validation",
                    (*archived, "validate"),
                    limits,
                ),
            ]
        profiles = []
        for check_id in self.check_ids:
            database = (
                self.database_image
                if check_id in {"migrations", "system", "django", "mypy"}
                else ""
            )
            profiles.append(
                Profile.parse(
                    {
                        "profile_id": f"{self.profile_id}.{self.image[7:23]}.{check_id}",
                        "version": self.version,
                        "image": self.image,
                        "phase": "validation",
                        "argv": (
                            [*TASK_ARGV, check_id]
                            if self.requires_dependencies
                            else list(STDLIB_ARGV)
                        ),
                        "limits": limits.__dict__,
                        "network_hosts": [],
                        "backend_secret_env": "",
                        "database_image": database,
                    }
                )
            )
        return profiles

    def setup_profile(self) -> Profile:
        if not self.requires_dependencies:
            raise Rejected("Standard-library validation has no dependency setup.")
        return Profile.parse(
            {
                "profile_id": f"{self.profile_id}.dependencies",
                "version": self.version,
                "image": self.image,
                "phase": "setup",
                "argv": list(BUILD_ARGV),
                "limits": worker_limits().__dict__,
                "network_hosts": list(PACKAGE_HOSTS),
                "backend_secret_env": "",
                "database_image": "",
            }
        )


def validate_dependency_provenance(
    value: dict,
    profile: ValidationProfile,
    *,
    parent: ValidationProfile | None = None,
    run_id: str | None = None,
) -> dict:
    from .slot_provenance import validate

    if not isinstance(value, dict):
        raise Rejected("Supply complete protected dependency-artifact provenance.")
    return validate(value, profile, parent=parent, run_id=run_id)


def main():
    import argparse
    import os

    parser = argparse.ArgumentParser(
        description="Write a private immutable validation profile from reviewed image IDs."
    )
    parser.add_argument("--image", required=True)
    parser.add_argument("--database-image", required=True)
    parser.add_argument("--requirements", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    profile = ValidationProfile(
        args.image, args.database_image, digest(args.requirements.read_bytes())
    )
    descriptor = os.open(
        args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(canonical(profile.data()) + b"\n")


if __name__ == "__main__":
    main()

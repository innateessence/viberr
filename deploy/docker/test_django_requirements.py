from importlib.metadata import version
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]


def pinned_versions(path: Path) -> dict[str, str]:
    versions = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, pin = line.partition("==")
        if separator:
            versions[name.strip().lower()] = pin.strip()
    return versions


class DjangoRequirementsTests(unittest.TestCase):
    def test_application_and_validation_keep_distinct_dependency_sets(self):
        application = pinned_versions(ROOT / "requirements.txt")
        validation = pinned_versions(
            ROOT / "viberr_executor" / "validation-requirements.txt"
        )
        self.assertIn("django", application)
        self.assertTrue(
            {"black", "ruff", "mypy", "django-stubs", "django-stubs-ext"}
            <= validation.keys()
        )
        self.assertFalse(application.keys() & validation.keys())

    def test_installed_django_matches_application_pin(self):
        application = pinned_versions(ROOT / "requirements.txt")
        self.assertEqual(version("Django"), application["django"])

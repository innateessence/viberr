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
    def test_application_and_validation_use_matching_django_pins(self):
        application = pinned_versions(ROOT / "requirements.txt")
        validation = pinned_versions(
            ROOT / "viberr_executor" / "validation-requirements.txt"
        )
        for package in ("django", "django-stubs", "django-stubs-ext"):
            with self.subTest(package=package):
                self.assertIn(package, application)
                self.assertIn(package, validation)
                self.assertEqual(application[package], validation[package])

    def test_installed_django_matches_application_pin(self):
        application = pinned_versions(ROOT / "requirements.txt")
        self.assertEqual(version("Django"), application["django"])

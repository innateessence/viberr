from importlib.metadata import version
from pathlib import Path
import unittest

from deploy.docker.resolve_requirements import lock_pins


ROOT = Path(__file__).resolve().parents[2]


def pinned_versions(path: Path) -> dict[str, str]:
    versions = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, pin = line.partition("==")
        if separator:
            versions[name.strip().lower()] = pin.strip()
    return versions


class DjangoRequirementsTests(unittest.TestCase):
    def test_compiler_sections_preserve_all_pins_and_duplicates(self):
        content = "wheel==1\n\n# Build dependencies\nsetuptools==2\nwheel==1\n"
        self.assertEqual(lock_pins(content), ["setuptools==2", "wheel==1", "wheel==1"])

    def test_validation_compiler_uses_the_runtime_lock(self):
        manifest = ROOT / "viberr_executor" / "validation-requirements.in"
        self.assertIn("-c ../requirements.txt", manifest.read_text().splitlines())

    def test_tools_stay_out_of_runtime_and_shared_pins_match(self):
        application = pinned_versions(ROOT / "requirements.txt")
        validation = pinned_versions(
            ROOT / "viberr_executor" / "validation-requirements.txt"
        )
        self.assertIn("django", application)
        tools = {"black", "ruff", "mypy", "django-stubs", "django-stubs-ext"}
        self.assertTrue(tools <= validation.keys())
        self.assertTrue(tools.isdisjoint(application))
        self.assertEqual(validation["django"], application["django"])
        development = pinned_versions(ROOT / "requirements-dev.txt")
        for pins in (validation, development):
            for name in application.keys() & pins.keys():
                self.assertEqual(application[name], pins[name], name)
        for name in validation.keys() & development.keys():
            self.assertEqual(validation[name], development[name], name)

    def test_installed_django_matches_application_pin(self):
        application = pinned_versions(ROOT / "requirements.txt")
        self.assertEqual(version("Django"), application["django"])

import importlib.util
from copy import deepcopy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from viberr_runner.factory_routing import (
    FactoryRoutingError,
    PLATFORM_TEST_PATHS,
    REVIEWERS,
    default_configuration,
    content_visual_kinds,
    normalize_configuration,
    require_factory_capabilities,
    require_route_capabilities,
    route,
)
from viberr_runner.native_sessions import NativeSessionError

SDK_AVAILABLE = importlib.util.find_spec("viberr_executor") is not None


class FactoryRoutingTests(unittest.TestCase):
    def setUp(self):
        self.configuration = default_configuration()
        self.intake = {"risk": "low", "surfaces": []}

    def test_existing_project_defaults_do_not_enable_factory(self):
        self.assertFalse(normalize_configuration({})["enabled"])

    def test_disabled_defaults_have_no_qualified_capability_dependency(self):
        self.assertEqual(require_factory_capabilities(self.configuration, {}), {})

    def test_missing_capabilities_cannot_enable_factory(self):
        self.configuration["enabled"] = True
        with self.assertRaises((NativeSessionError, ValueError)):
            require_factory_capabilities(self.configuration, {})

    def test_project_setup_capability_checks_require_qualified_project_roles(self):
        self.configuration["enabled"] = True
        capabilities = {"project_roles": {}}
        reviewers = ["reviewer-code", "reviewer-ui"]
        routing = {"required_reviewers": reviewers, "visual_requirements": ["web"]}
        with patch("viberr_runner.factory_routing.capability_checker") as checker:
            require = checker.return_value
            require_factory_capabilities(
                self.configuration, capabilities, project_setup=True
            )
            require.assert_called_once_with(
                capabilities,
                ("intake", "specification", "build", "reviewer-code", "decision"),
                project_setup=True,
            )
            require.reset_mock()
            require_route_capabilities(routing, capabilities, project_setup=True)
            require.assert_called_once_with(
                capabilities, reviewers, browser=True, project_setup=True
            )

    def test_code_review_is_always_required(self):
        result = route(self.configuration, self.intake, ["work_queue/models.py"])
        self.assertEqual(result["required_reviewers"], ["reviewer-code"])

    def test_root_authentication_module_requires_security_review(self):
        result = route(self.configuration, self.intake, ["auth.py"])
        self.assertIn("reviewer-security", result["required_reviewers"])

    def test_root_credential_module_requires_security_review(self):
        result = route(self.configuration, self.intake, ["credentials.py"])
        self.assertIn("reviewer-security", result["required_reviewers"])

    def test_root_security_module_requires_security_review(self):
        result = route(self.configuration, self.intake, ["security.py"])
        self.assertIn("reviewer-security", result["required_reviewers"])

    def test_authority_boundaries_override_low_risk_intake(self):
        paths = [
            "runner_control/native_services.py",
            "runner_control/delivery.py",
            "viberr_runner/native_preflight.py",
            "viberr_runner/factory_routing.py",
            "viberr_runner/policy.py",
            "viberr_app/settings.py",
            "work_queue/services.py",
        ]
        for path in paths:
            with self.subTest(path=path):
                result = route(self.configuration, self.intake, [path])
                self.assertIn("reviewer-security", result["required_reviewers"])

    def test_dependency_manifests_require_security_review(self):
        for path in ("requirements.txt", "pyproject.toml", "web/package.json"):
            with self.subTest(path=path):
                result = route(self.configuration, self.intake, [path])
                self.assertIn("reviewer-security", result["required_reviewers"])

    def test_custom_rules_cannot_downgrade_authority_boundaries(self):
        self.configuration["path_rules"] = []
        self.configuration["known_paths"] = ["*"]
        result = route(
            self.configuration, self.intake, ["runner_control/native_services.py"]
        )
        self.assertIn("reviewer-security", result["required_reviewers"])

    def test_template_paths_add_both_ui_reviewers(self):
        result = route(
            self.configuration,
            self.intake,
            ["work_queue/templates/work_queue/index.html"],
        )
        self.assertEqual(
            result["required_reviewers"],
            ["reviewer-code", "reviewer-ui", "reviewer-ux"],
        )
        self.assertEqual(result["visual_requirements"], ["web"])

    def test_kotlin_codec_and_javascript_unit_tests_do_not_require_visual_proof(self):
        result = route(
            self.configuration,
            self.intake,
            ["android/app/src/main/kotlin/Codec.kt", "extension/test/codec.test.js"],
        )
        self.assertEqual(result["required_reviewers"], ["reviewer-code"])
        self.assertEqual(result["visual_requirements"], [])

    def test_gradle_and_javascript_build_configuration_keep_security_review(self):
        paths = [
            "android/build.gradle.kts",
            "gradle/libs.versions.toml",
            "extension/vite.config.js",
        ]
        result = route(self.configuration, self.intake, paths)
        self.assertEqual(
            result["required_reviewers"], ["reviewer-code", "reviewer-security"]
        )
        self.assertEqual(result["visual_requirements"], [])

    def test_fixed_workflow_preserves_existing_configuration_security_review(self):
        self.configuration["known_paths"] = ["*"]
        for path in (
            "inputs/deno.jsonc",
            "inputs/resolved.lock.yaml",
            "constraints/release list.txt",
            "tools/gradlew",
        ):
            with self.subTest(path=path):
                result = route(self.configuration, self.intake, [path])
                self.assertEqual(
                    result["required_reviewers"], ["reviewer-code", "reviewer-security"]
                )

    def test_fixed_workflow_preserves_holds_for_unmatched_paths(self):
        for path in ("undocumented-command", "lib/unknown.jar"):
            with self.subTest(path=path):
                result = route(self.configuration, self.intake, [path])
                self.assertEqual(result["risk"], "high")
                self.assertEqual(result["required_reviewers"], sorted(REVIEWERS))
                self.assertEqual(result["visual_requirements"], ["unknown"])

    def test_native_code_intake_and_renamed_web_path_are_additive(self):
        paths = [
            {
                "path": "extension/test/renamed.test.js",
                "old_path": "extension/static/ui.js",
            },
            "android/app/src/main/kotlin/Codec.kt",
            "android/app/src/main/kotlin/Auth.kt",
        ]
        native = "android/app/src/main/kotlin/Codec.kt"
        inspected = content_visual_kinds(
            [native],
            {native: (0o644, b"import androidx.compose.runtime.Composable")},
            {native: (0o644, b"class Codec")},
        )
        result = route(self.configuration, self.intake, paths, visual_paths=inspected)
        self.assertEqual(set(result["required_reviewers"]), set(REVIEWERS))
        self.assertEqual(result["visual_requirements"], ["native", "web"])
        repaired = route(self.configuration, self.intake, ["Codec.kt"], previous=result)
        self.assertEqual(repaired["visual_requirements"], result["visual_requirements"])

    def test_native_path_and_intake_cannot_substitute_for_each_other(self):
        result = route(
            self.configuration,
            {"surfaces": ["web-ui"], "risk": "low"},
            ["android/app/src/main/res/layout/view.xml", "src/MainActivity.kt"],
        )
        self.assertEqual(result["visual_requirements"], ["native", "web"])

    def test_bootstrap_inventory_routes_native_and_security_without_a_browser(self):
        paths = [
            "android/build.gradle",
            "android/gradle.properties",
            "android/settings.gradle",
            "android/src/main/AndroidManifest.xml",
            "android/src/main/kotlin/viberr/trial/MainActivity.kt",
            "android/src/main/res/layout/frame_budget.xml",
            "android/src/main/res/values/strings.xml",
            "android/src/test/kotlin/viberr/trial/FrameBudgetTest.kt",
            "check.sh",
            "outputs.py",
            "watch/package.json",
            "watch/package-lock.json",
            "watch/watch.mjs",
            "watch/watch.test.mjs",
        ]
        result = route(self.configuration, self.intake, paths)
        self.assertEqual(result["visual_requirements"], ["native"])
        self.assertEqual(set(result["required_reviewers"]), set(REVIEWERS))

    def test_plain_script_logic_and_explicit_project_ui_rules(self):
        paths = [
            "src/components/Codec.test.js",
            "watch/watch.mjs",
            "watch/api.js",
            "watch/watch.test.js",
        ]
        result = route(self.configuration, self.intake, paths)
        self.assertEqual(result["visual_requirements"], [])
        self.configuration["path_rules"].append({"pattern": "*.js", "surfaces": ["ui"]})
        result = route(self.configuration, self.intake, paths)
        self.assertEqual(result["visual_requirements"], ["web"])

    def test_other_code_suffixes_keep_security_and_detect_ui_content(self):
        paths = ["auth/session.go", "src/App.js", "src/screen.py"]
        inspected = content_visual_kinds(
            paths,
            {},
            {
                "src/App.js": (
                    0o644,
                    b"export default () => React.createElement('main');",
                ),
                "src/screen.py": (0o644, b"import tkinter\nroot = tkinter.Tk()"),
            },
        )
        result = route(self.configuration, self.intake, paths, visual_paths=inspected)
        self.assertEqual(result["visual_requirements"], ["native", "web"])
        self.assertEqual(set(result["required_reviewers"]), set(REVIEWERS))

    def test_ctypes_x11_window_routes_native_without_an_intake_hint(self):
        path = "src/screen.py"
        code = (
            b'import ctypes\nx11 = ctypes.CDLL("libX11.so.6")\nx11.XOpenDisplay(None)\n'
        )
        visual = content_visual_kinds([path], {}, {path: (0o644, code)})
        routed = route(self.configuration, self.intake, [path], visual_paths=visual)
        self.assertEqual(routed["visual_requirements"], ["native"])
        self.assertEqual(
            routed["required_reviewers"],
            ["reviewer-code", "reviewer-ui", "reviewer-ux"],
        )

    @unittest.skipUnless(
        SDK_AVAILABLE, "Install the native-runtime extra for the worker fixture"
    )
    def test_worker_screen_fixture_routes_native_with_quoted_x11_symbols(self):
        from viberr_executor.test_automatic_evidence import NATIVE_SCREEN

        path = "src/screen.py"
        inspected = content_visual_kinds([path], {}, {path: (0o644, NATIVE_SCREEN)})
        result = route(self.configuration, self.intake, [path], visual_paths=inspected)
        self.assertEqual(inspected, {"native": [path]})
        self.assertEqual(result["visual_requirements"], ["native"])
        self.assertEqual(
            result["required_reviewers"],
            ["reviewer-code", "reviewer-ui", "reviewer-ux"],
        )

    def test_legacy_security_and_browser_routes_survive_a_new_candidate(self):
        old = route(
            self.configuration, self.intake, ["legacy.js", "auth.py"], legacy=True
        )
        current = route(
            self.configuration,
            self.intake,
            ["lib/Codec.kt"],
            previous=old,
            visual_paths={},
        )
        self.assertEqual(current["visual_requirements"], ["web"])
        self.assertEqual(set(current["required_reviewers"]), set(REVIEWERS))

    def test_dom_usage_and_changed_android_manifest_activities_add_visual_proof(self):
        web = "test/module.test.js"
        native = "android/AndroidManifest.xml"
        manifest = b'<manifest><application><activity android:name=".Screen"/></application></manifest>'
        inspected = content_visual_kinds(
            [web, native],
            {
                web: (0o644, b"window.document.body.appendChild(node);"),
                native: (0o644, manifest),
            },
            {
                web: (0o644, b"const value = 1;"),
                native: (0o644, manifest.replace(b".Screen", b".Other")),
            },
        )
        self.assertEqual(inspected, {"android": [native], "web": [web]})
        result = route(
            self.configuration, self.intake, [web, native], visual_paths=inspected
        )
        self.assertEqual(result["visual_requirements"], ["android", "web"])

    def test_unknown_and_generic_ui_intake_require_conservative_coverage(self):
        for intake, path in (
            (self.intake, "first.bin"),
            ({"surfaces": ["ui"]}, "Codec.kt"),
        ):
            with self.subTest(path=path):
                result = route(self.configuration, intake, [path])
                self.assertEqual(result["visual_requirements"], ["unknown"])
                self.assertEqual(set(result["required_reviewers"]), set(REVIEWERS))

    def test_project_setup_requires_full_review_for_inspected_nonvisual_text(self):
        for path in ("src/operation.py", "src/operation.weft", "command"):
            with self.subTest(path=path):
                inspected = content_visual_kinds(
                    [path], {}, {path: (0o644, b"ordinary text\n")}, project_setup=True
                )
                routing = route(
                    self.configuration,
                    self.intake,
                    [path],
                    visual_paths=inspected,
                    project_setup=True,
                )
                self.assertEqual(routing["risk"], "high")
                self.assertEqual(routing["required_reviewers"], sorted(REVIEWERS))
                self.assertEqual(routing["visual_requirements"], [])
                self.assertTrue(routing["confirm_no_visual_impact"])

    def test_project_setup_visual_path_requirements_survive_suffix_changes(self):
        paths = (
            ("client/components/Panel.js", "web"),
            ("client/components/Panel", "web"),
            ("client/pages/test/panel.weft", "web"),
            ("client/views/panel.weft.generated", "web"),
            ("device/LoginActivity.kt", "native"),
            ("device/LoginActivity", "native"),
            ("device/custom.LoginActivity.weft.generated", "native"),
            ("device/MainScreen.weft", "native"),
        )
        for path, required in paths:
            with self.subTest(path=path):
                inspected = content_visual_kinds(
                    [path], {}, {path: (0o644, b"ordinary text")}, project_setup=True
                )
                routing = route(
                    self.configuration,
                    self.intake,
                    [path],
                    visual_paths=inspected,
                    project_setup=True,
                )
                self.assertEqual(routing["visual_requirements"], [required])
                self.assertNotIn("confirm_no_visual_impact", routing)

    def test_project_setup_requires_authenticated_visual_inventory(self):
        for inventory in (None, {PLATFORM_TEST_PATHS: ["command"]}):
            with self.subTest(inventory=inventory):
                with self.assertRaisesRegex(
                    FactoryRoutingError, "visual path inventory"
                ):
                    route(
                        self.configuration,
                        self.intake,
                        ["command"],
                        visual_paths=inventory,
                        project_setup=True,
                    )

    def test_project_setup_holds_when_any_changed_version_is_uninspectable(self):
        self.configuration["known_paths"] = ["*"]
        paths = ["a.txt", "b.py", "c"]
        before = {"a.txt": (0o644, b"this includes\x1bcontrol data")}
        after = {"a.txt": (0o644, b"text"), "b.py": (0o644, b"\xff")}
        inspected = content_visual_kinds(paths, before, after, project_setup=True)
        self.assertEqual(inspected, {"unknown": paths})
        routing = route(
            self.configuration,
            self.intake,
            paths,
            visual_paths=inspected,
            project_setup=True,
        )
        self.assertEqual(routing["visual_requirements"], ["unknown"])
        self.assertNotIn("confirm_no_visual_impact", routing)

    def test_project_setup_routes_removed_visual_content_even_under_an_unfamiliar_path(
        self,
    ):
        path = "screens/test/retired surface"
        before = {path: (0o644, b"window.document.createElement('canvas');")}
        inspected = content_visual_kinds([path], before, {}, project_setup=True)
        routing = route(
            self.configuration,
            self.intake,
            [path],
            visual_paths=inspected,
            project_setup=True,
        )
        self.assertEqual(routing["visual_requirements"], ["web"])
        self.assertNotIn("confirm_no_visual_impact", routing)

    def test_project_setup_path_signal_cannot_resolve_generic_ui_intake(self):
        path = "templates/base.html"
        inspected = content_visual_kinds(
            [path], {}, {path: (0o644, b"<main></main>")}, project_setup=True
        )
        routing = route(
            self.configuration,
            {"surfaces": ["ui"]},
            [path],
            visual_paths=inspected,
            project_setup=True,
        )
        self.assertEqual(routing["visual_requirements"], ["unknown", "web"])

    def test_project_setup_protected_paths_still_require_human_approval(self):
        path = ".github/workflows/verify"
        routing = route(
            self.configuration,
            self.intake,
            [path],
            visual_paths={},
            project_setup=True,
        )
        self.assertIn("security", routing["surfaces"])
        self.assertEqual(routing["protected_paths"], [path])

    def test_security_paths_override_low_risk_intake(self):
        result = route(self.configuration, self.intake, ["credentials/models.py"])
        self.assertIn("reviewer-security", result["required_reviewers"])

    def test_intake_and_changed_path_surfaces_are_combined(self):
        self.intake["surfaces"] = ["security"]
        result = route(self.configuration, self.intake, ["templates/base.html"])
        self.assertEqual(set(result["required_reviewers"]), set(REVIEWERS))

    def test_unknown_path_requires_every_reviewer(self):
        result = route(self.configuration, self.intake, ["unrecognized/program.bin"])
        self.assertEqual(set(result["required_reviewers"]), set(REVIEWERS))
        self.assertEqual(result["risk"], "high")

    def test_unknown_surface_uses_registered_conservative_route(self):
        self.intake["surfaces"] = ["new-surface"]
        result = route(self.configuration, self.intake, ["README.md"])
        self.assertEqual(result["surfaces"], ["security", "ui"])
        self.assertEqual(set(result["required_reviewers"]), set(REVIEWERS))

    def test_renamed_old_path_cannot_hide_ui_change(self):
        paths = [
            {
                "path": "work_queue/services.py",
                "old_path": "templates/old.html",
                "status": "renamed",
            }
        ]
        result = route(self.configuration, self.intake, paths)
        self.assertIn("reviewer-ui", result["required_reviewers"])

    def test_deleted_security_path_is_still_reviewed(self):
        result = route(
            self.configuration,
            self.intake,
            [{"path": "credentials/auth.py", "status": "deleted"}],
        )
        self.assertIn("reviewer-security", result["required_reviewers"])

    def test_candidate_change_invalidates_path_digest(self):
        first = route(self.configuration, self.intake, ["work_queue/services.py"])
        second = route(self.configuration, self.intake, ["templates/base.html"])
        self.assertNotEqual(first["paths_digest"], second["paths_digest"])

    def test_prior_required_reviewers_survive_candidate_edits(self):
        first = route(self.configuration, self.intake, ["templates/base.html"])
        second = route(
            self.configuration, self.intake, ["work_queue/models.py"], previous=first
        )
        self.assertEqual(second["required_reviewers"], first["required_reviewers"])

    def test_previous_route_cannot_cross_configuration_versions(self):
        first = route(self.configuration, self.intake, ["templates/base.html"])
        self.configuration["max_repairs"] = 1
        with self.assertRaisesRegex(FactoryRoutingError, "different factory settings"):
            route(
                self.configuration,
                self.intake,
                ["work_queue/services.py"],
                previous=first,
            )

    def test_protected_validation_change_routes_security_at_high_risk(self):
        result = route(self.configuration, self.intake, [".github/workflows/test.yml"])
        self.assertEqual(result["protected_paths"], [".github/workflows/test.yml"])
        self.assertEqual(result["risk"], "high")
        self.assertIn("reviewer-security", result["required_reviewers"])

    def test_custom_rules_cannot_remove_builtin_security_route(self):
        self.configuration["path_rules"] = []
        result = route(self.configuration, self.intake, ["credentials/models.py"])
        self.assertIn("reviewer-security", result["required_reviewers"])

    def test_unknown_path_reviewers_cannot_be_downgraded(self):
        self.configuration["unknown_path_reviewers"] = ["reviewer-code"]
        result = route(self.configuration, self.intake, ["unknown.bin"])
        self.assertEqual(set(result["required_reviewers"]), set(REVIEWERS))

    def test_role_configuration_cannot_select_credentials_or_tools(self):
        self.configuration["roles"] = {"build": {"credential_id": 7}}
        with self.assertRaises(FactoryRoutingError):
            normalize_configuration(self.configuration)

    def test_path_traversal_cannot_be_routed_as_trusted_diff(self):
        with self.assertRaises(FactoryRoutingError):
            route(self.configuration, self.intake, ["../credentials/models.py"])

    def test_bool_cannot_be_a_repair_budget(self):
        self.configuration["max_repairs"] = True
        with self.assertRaises(FactoryRoutingError):
            normalize_configuration(self.configuration)

    def test_normalization_does_not_mutate_saved_settings(self):
        original = deepcopy(self.configuration)
        normalize_configuration(self.configuration)
        self.assertEqual(self.configuration, original)

    def test_custom_rules_cannot_overflow_normalized_rule_budget(self):
        self.configuration["path_rules"] = [
            {"pattern": f"custom/{index}", "surfaces": ["security"]}
            for index in range(100)
        ]
        with self.assertRaisesRegex(FactoryRoutingError, "including required routes"):
            normalize_configuration(self.configuration)

    def test_custom_protected_paths_cannot_overflow_normalized_budget(self):
        self.configuration["protected_paths"] = [
            f"custom/{index}" for index in range(100)
        ]
        with self.assertRaisesRegex(FactoryRoutingError, "including required paths"):
            normalize_configuration(self.configuration)

    def test_maximum_normalized_rules_remain_idempotent(self):
        available = 100 - len(self.configuration["path_rules"])
        self.configuration["path_rules"] += [
            {"pattern": f"custom/{index}", "surfaces": ["security"]}
            for index in range(available)
        ]
        normalized = normalize_configuration(self.configuration)
        self.assertEqual(normalize_configuration(normalized), normalized)

    def test_routing_is_independent_of_changed_path_order(self):
        first = route(
            self.configuration,
            self.intake,
            ["credentials/models.py", "templates/base.html"],
        )
        second = route(
            self.configuration,
            self.intake,
            ["templates/base.html", "credentials/models.py"],
        )
        self.assertEqual(first, second)

    def test_routed_capability_gate_cannot_skip_code_review(self):
        with self.assertRaisesRegex(FactoryRoutingError, "Code review"):
            require_route_capabilities({"required_reviewers": []}, {})


class FactoryGitRoutingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repository = Path(directory.name)
        self.git("init", "-q")

    def git(self, *arguments):
        command = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Factory routing tests",
            "-c",
            "user.email=factory-routing@invalid",
            "-C",
            str(self.repository),
            *arguments,
        ]
        environment = dict(
            os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null"
        )
        return subprocess.check_output(command, env=environment)

    def rename_inventory(self, original, destination):
        source = self.repository / original
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("unchanged source retained across an exact rename\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Original source")
        base = self.git("rev-parse", "HEAD").decode().strip()
        target = self.repository / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        self.git("add", "-A")
        self.git("commit", "-qm", "Rename source")
        collapsed = self.git("diff", "--name-only", "-M", "-z", base, "HEAD", "--")
        self.assertEqual(collapsed.decode().split("\x00")[:-1], [destination])
        inventory = self.git(
            "diff", "--name-only", "--no-renames", "-z", base, "HEAD", "--"
        )
        paths = inventory.decode().split("\x00")[:-1]
        self.assertEqual(set(paths), {original, destination})
        return paths

    def test_real_git_inventory_preserves_security_rename(self):
        paths = self.rename_inventory("credentials/auth.py", "work_queue/models.py")
        result = route({}, {"risk": "low", "surfaces": []}, paths)
        self.assertIn("reviewer-security", result["required_reviewers"])

    def test_real_git_inventory_preserves_ui_rename(self):
        paths = self.rename_inventory("templates/base.html", "work_queue/models.py")
        result = route({}, {"risk": "low", "surfaces": []}, paths)
        self.assertIn("reviewer-ui", result["required_reviewers"])
        self.assertIn("reviewer-ux", result["required_reviewers"])

    @unittest.skipUnless(
        SDK_AVAILABLE, "Install the native-runtime extra for Git source capture"
    )
    def test_deleted_native_content_routes_ui_even_with_logic_filename(self):
        from viberr_runner.factory_reviews import (
            collect_factory_paths,
            collect_visual_paths,
        )
        from viberr_runner.native_validation import CandidateSource

        (self.repository / "Codec.kt").write_text(
            "import androidx.compose.runtime.Composable\n"
        )
        (self.repository / "test.test.js").write_text("const expected = 1;\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Original source")
        base = self.git("rev-parse", "HEAD").decode().strip()
        (self.repository / "Codec.kt").unlink()
        (self.repository / "test.test.js").write_text("const expected = 2;\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "Remove the native surface")
        head = self.git("rev-parse", "HEAD").decode().strip()
        paths = collect_factory_paths(self.repository, base, head)
        source = CandidateSource.from_git(self.repository, head)
        inspected = collect_visual_paths(self.repository, base, source, paths)
        self.assertEqual(inspected, {"native": ["Codec.kt"]})
        result = route(
            {}, {"surfaces": [], "risk": "low"}, paths, visual_paths=inspected
        )
        self.assertEqual(result["visual_requirements"], ["native"])

    def test_real_git_inventory_preserves_protected_rename(self):
        original = ".github/workflows/test.yml"
        paths = self.rename_inventory(original, "work_queue/models.py")
        result = route({}, {"risk": "low", "surfaces": []}, paths)
        self.assertEqual(result["protected_paths"], [original])
        self.assertEqual(result["risk"], "high")
        self.assertIn("reviewer-security", result["required_reviewers"])


@unittest.skipUnless(
    SDK_AVAILABLE, "Install the native-runtime extra for native executor tests"
)
class FactoryPreflightTests(unittest.TestCase):
    def setUp(self):
        from .test_native_preflight import NativePreflightTests

        self.fixture = NativePreflightTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_enabled_factory_blocks_missing_roles_before_credentials_or_paid_probe(
        self,
    ):
        for project in self.fixture.configuration["projects"]:
            project["effective"]["factory"] = {"enabled": True}
        self.assertEqual(
            self.fixture.select(),
            [],
        )
        self.assertEqual(self.fixture.adapter.prepared, [])
        self.assertFalse(
            any(path.endswith("/secrets/") for _, path, _ in self.fixture.queue.calls)
        )
        self.assertIn(
            "factory",
            self.fixture.state["native_preflight"]["projects"]["1"]["reason"].lower(),
        )

    def test_disabled_factory_keeps_existing_native_readiness_path(self):
        for project in self.fixture.configuration["projects"]:
            project["effective"]["factory"] = {"enabled": False}
        self.fixture.select()
        self.assertEqual(len(self.fixture.adapter.starts), 1)
        self.fixture.adapter.state = "exited"
        self.assertEqual(
            self.fixture.select(),
            [1, 2],
        )


if __name__ == "__main__":
    unittest.main()

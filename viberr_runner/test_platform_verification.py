from copy import deepcopy
import unittest

from viberr_runner.factory_routing import (
    PLATFORM_TEST_PATHS,
    add_platform_path_rules,
    content_visual_kinds,
    route,
)
from viberr_runner.factory_visual import (
    PlatformRendererUnavailable,
    VisualEvidenceError,
    require_visual_record,
    require_workspace_platform_verification,
)
from viberr_runner.platform_verification import (
    PlatformVerificationError,
    changed_platforms,
    require_platform_checks,
    require_qualified_platform_evidence,
    verified_platforms,
)
from viberr_runner.publication_description import requires_physical_verification


def file(content):
    return 0o644, content


ANDROID_MANIFEST = "handset/src/main/AndroidManifest.xml"
WATCH_MANIFEST = "watch/app.json"
ANDROID_PACKAGE_PREFIXES = {
    "AndroidManifest.xml": "03000800",
    "classes.dex": "6465780a",
}
PLATFORM_FILES = {
    ANDROID_MANIFEST: file(
        b'<manifest xmlns:android="http://schemas.android.com/apk/res/android"><application android:label="App"/></manifest>'
    ),
    WATCH_MANIFEST: file(b'{"app":{"appId":1},"runtime":{},"targets":{}}'),
}
ANDROID_CHECKS = [
    {
        "cwd": "handset",
        "argv": [
            "${TOOLS}/jdk/bin/java",
            "-jar",
            "${TOOLS}/junit-platform-console.jar",
        ],
        "evidence": [{"kind": "junit", "path": "scratch/handset-tests.xml"}],
    },
    {
        "cwd": "handset",
        "argv": ["./check.sh"],
        "evidence": [
            {"kind": "lint", "path": "scratch/lint.xml"},
            {
                "kind": "zip",
                "path": "scratch/handset.apk",
                "required_entries": list(ANDROID_PACKAGE_PREFIXES),
                "entry_prefixes": ANDROID_PACKAGE_PREFIXES,
            },
        ],
    },
]
ZEPP_CHECKS = [
    {
        "cwd": "watch",
        "argv": ["${TOOLS}/node/bin/node", "--test"],
        "evidence": [{"kind": "junit", "path": "scratch/watch-tests.xml"}],
    },
    {
        "cwd": "watch",
        "argv": ["${TOOLS}/node/bin/node", "${TOOLS}/zeus/index.js", "build"],
        "evidence": [
            {
                "kind": "zip",
                "path": "scratch/watch.zab",
                "required_entries": ["manifest.json"],
            }
        ],
    },
]


class PlatformVerificationTests(unittest.TestCase):
    def test_logic_and_tests_keep_their_platform_checks_without_visual_review(self):
        changed = {
            "handset/src/main/kotlin/Codec.kt": file(b"fun parse(value: Int) = value"),
            "handset/src/main/kotlin/BackgroundJob.kt": file(
                b"import android.app.Service"
            ),
            "handset/src/test/kotlin/CodecTest.kt": file(
                b"import android.app.Activity"
            ),
            "watch/lib/codec.js": file(b"export const parse = value => value;"),
            "watch/test/codec.test.js": file(b"import * as ui from '@zos/ui';"),
        }
        candidate = {**PLATFORM_FILES, **changed}
        visual_paths = content_visual_kinds(changed, PLATFORM_FILES, candidate)
        routed = route({}, {"risk": "low"}, list(changed), visual_paths=visual_paths)
        self.assertEqual(routed["visual_requirements"], [])
        self.assertEqual(routed["required_reviewers"], ["reviewer-code"])
        affected = changed_platforms(changed, PLATFORM_FILES, candidate)
        self.assertEqual(affected, {"android": ["handset"], "zepp-os": ["watch"]})

    def test_scoped_android_and_zepp_proposals_do_not_supply_qualified_evidence(self):
        projects = {"android": ["handset"], "zepp-os": ["watch"]}
        with self.assertRaisesRegex(
            PlatformVerificationError, "Qualified platform evidence is unavailable"
        ) as blocked:
            require_platform_checks(projects, [*ANDROID_CHECKS, *ZEPP_CHECKS])
        for obligation in (
            "executed unit tests with JUnit results",
            "Android lint",
            "compiled APK with a binary manifest and DEX",
            "compiled ZAB with a manifest and target package",
        ):
            self.assertIn(obligation, str(blocked.exception))

    def test_android_main_ui_is_inspected_inside_test_named_projects_and_packages(self):
        manifest = "test/handset/src/main/AndroidManifest.xml"
        screens = [
            "test/handset/src/main/java/com/test/Home.kt",
            "test/handset/src/main/kotlin/com/example/Home.test.kt",
        ]
        test_source = "test/handset/src/androidTestDemoDebug/java/ScreenFixture.kt"
        before = {manifest: PLATFORM_FILES[ANDROID_MANIFEST]}
        changed = {
            path: file(b"import androidx.compose.runtime.Composable")
            for path in [*screens, test_source]
        }
        inspected = content_visual_kinds(changed, before, {**before, **changed})
        self.assertEqual(
            inspected, {"android": sorted(screens), PLATFORM_TEST_PATHS: [test_source]}
        )
        self.assertEqual(
            route({}, {"risk": "low"}, list(changed), visual_paths=inspected)[
                "visual_requirements"
            ],
            ["android"],
        )

    def test_zepp_test_paths_do_not_hide_declared_and_conventional_pages(self):
        manifest = "test/watch/app.json"
        conventional = "test/watch/page/test/home.js"
        declared = "test/watch/test/registered.test.js"
        main = "test/watch/src/main/test/widgets.test.js"
        fixture = "test/watch/test/page/widget_fixture.js"
        before = {
            manifest: file(
                b'{"app":{"appId":1},"runtime":{},"targets":{"round":{"module":{"page":{"pages":["test/registered.test"]}}}}}'
            ),
            declared: file(b"export const title = 'Old';"),
        }
        changed = {
            conventional: file(b"export const title = 'Home';"),
            declared: file(b"export const title = 'New';"),
            main: file(b"import * as ui from '@zos/ui';"),
            fixture: file(b"import * as ui from '@zos/ui';"),
        }
        after = {**changed, manifest: PLATFORM_FILES[WATCH_MANIFEST]}
        inspected = content_visual_kinds(changed, before, after)
        self.assertEqual(
            inspected,
            {
                "zepp-os": sorted([conventional, declared, main]),
                PLATFORM_TEST_PATHS: [fixture],
            },
        )
        self.assertEqual(
            route({}, {"risk": "low"}, list(changed), visual_paths=inspected)[
                "visual_requirements"
            ],
            ["zepp-os"],
        )

    def test_android_test_paths_skip_only_generic_visual_heuristics(self):
        activity = "handset/src/androidTestDemoDebug/java/SampleActivity.kt"
        layout = "handset/src/androidTestDemoDebug/res/layout/sample.xml"
        changed = {
            activity: file(b"import android.app.Activity"),
            layout: file(b"<LinearLayout/>"),
        }
        inspected = content_visual_kinds(
            changed, PLATFORM_FILES, {**PLATFORM_FILES, **changed}
        )
        self.assertEqual(inspected, {PLATFORM_TEST_PATHS: sorted(changed)})
        routed = route({}, {"risk": "low"}, list(changed), visual_paths=inspected)
        self.assertEqual(routed["visual_requirements"], [])
        self.assertEqual(routed["required_reviewers"], ["reviewer-code"])
        configuration = {
            "path_rules": [{"pattern": activity, "surfaces": ["android-ui"]}]
        }
        explicit = route(
            configuration,
            {"surfaces": ["native-ui"]},
            list(changed),
            visual_paths=inspected,
        )
        self.assertEqual(explicit["visual_requirements"], ["android", "native"])

    def test_ui_definitions_in_test_paths_are_positive_visual_markers(self):
        changed = {
            "handset/src/test/kotlin/Scene.kt": file(b"@Composable fun Scene() {}"),
            "watch/test/sample.js": file(b"Page({});"),
        }
        inspected = content_visual_kinds(
            changed, PLATFORM_FILES, {**PLATFORM_FILES, **changed}
        )
        routed = route({}, {"risk": "low"}, list(changed), visual_paths=inspected)
        self.assertEqual(routed["visual_requirements"], ["android", "zepp-os"])

    def test_new_module_root_cannot_reclassify_prechange_production_as_test_only(self):
        activity = "handset/embedded/src/test/java/SampleActivity.kt"
        changed = {activity: file(b"import android.app.Activity")}
        before = {**PLATFORM_FILES, **changed}
        after = {
            **before,
            "handset/embedded/src/main/AndroidManifest.xml": PLATFORM_FILES[
                ANDROID_MANIFEST
            ],
        }
        inspected = content_visual_kinds(changed, before, after)
        self.assertEqual(inspected, {"android": [activity]})

    def test_compose_resources_and_renamed_watch_page_raise_distinct_requirements(self):
        compose = "handset/src/main/kotlin/Home.kt"
        layout = "handset/src/main/res/xml/preferences.xml"
        watch_page = "watch/screens/home.js"
        moved_watch_page = "watch/actions/home.js"
        before = {
            **PLATFORM_FILES,
            WATCH_MANIFEST: file(
                b'{"app":{"appId":1},"runtime":{},"targets":{"round":{"module":{"page":{"pages":["screens/home"]}}}}}'
            ),
            watch_page: file(b"export const title = 'Home';"),
        }
        after = {
            **PLATFORM_FILES,
            compose: file(b"import androidx.compose.runtime.Composable"),
            layout: file(b"<shape/>"),
            moved_watch_page: file(b"import * as ui from '@zos/ui';"),
        }
        paths = [compose, layout, watch_page, moved_watch_page]
        visual_paths = content_visual_kinds(paths, before, after)
        self.assertEqual(
            visual_paths,
            {
                "android": [compose, layout],
                "zepp-os": sorted([watch_page, moved_watch_page]),
            },
        )
        routed = route(
            {}, {"surfaces": ["native-ui"]}, paths, visual_paths=visual_paths
        )
        self.assertEqual(
            routed["visual_requirements"], ["android", "native", "zepp-os"]
        )
        self.assertIn("reviewer-ui", routed["required_reviewers"])
        self.assertIn("reviewer-ux", routed["required_reviewers"])
        with self.assertRaisesRegex(
            VisualEvidenceError, "Android and Zepp OS screen verification"
        ):
            require_visual_record(routed, {"native": {}}, {})

    def test_android_unit_test_apk_and_x11_entrypoint_cannot_clear_renderer_hold(self):
        workspace = {
            "factory_platforms": {"android": ["handset"]},
            "factory_visual_paths": {"android": [ANDROID_MANIFEST]},
        }
        x11 = {
            "cwd": ".",
            "argv": ["python", "-I", "${SOURCE}/render.py"],
            "evidence": [{"kind": "native-x11", "path": "scratch/render.png"}],
        }
        with self.assertRaisesRegex(
            PlatformRendererUnavailable, "Required Android screen"
        ) as error:
            require_workspace_platform_verification(
                workspace, {"checks": [*ANDROID_CHECKS, x11]}
            )
        self.assertIn("before requeuing", str(error.exception))
        self.assertFalse(getattr(error.exception, "environment_blocker", False))

    def test_platforms_cannot_share_an_unrelated_suite_or_package(self):
        cases = [
            ("android", [*ZEPP_CHECKS, ANDROID_CHECKS[1]], "executed unit tests"),
            ("android", ANDROID_CHECKS[:1], "Android lint"),
            ("zepp-os", ANDROID_CHECKS, "executed unit tests"),
        ]
        for platform, checks, reason in cases:
            root = "handset" if platform == "android" else "watch"
            with (
                self.subTest(platform=platform, reason=reason),
                self.assertRaisesRegex(PlatformVerificationError, reason),
            ):
                require_platform_checks({platform: [root]}, checks)
        with self.assertRaises(PlatformVerificationError):
            verified_platforms([{}])

    def test_generic_zip_with_missing_binary_manifest_or_dex_cannot_satisfy_android(
        self,
    ):
        checks = deepcopy(ANDROID_CHECKS)
        del checks[1]["evidence"][1]["entry_prefixes"]["classes.dex"]
        with self.assertRaisesRegex(
            PlatformVerificationError, "binary manifest and DEX"
        ):
            require_platform_checks({"android": ["handset"]}, checks)

    def test_version_probe_and_unrelated_jvm_tests_do_not_verify_android(self):
        for change in (
            {"cwd": "unrelated"},
            {"argv": ["${TOOLS}/jdk/bin/java", "--version"]},
        ):
            checks = [{**ANDROID_CHECKS[0], **change}, ANDROID_CHECKS[1]]
            with self.assertRaisesRegex(
                PlatformVerificationError, "executed unit tests"
            ):
                require_platform_checks({"android": ["handset"]}, checks)

    def test_zepp_proposal_needs_qualified_target_package_evidence(self):
        with self.assertRaisesRegex(PlatformVerificationError, "compiled ZAB"):
            require_platform_checks({"zepp-os": ["watch"]}, ZEPP_CHECKS[:1])
        for change in [
            {"required_entries": ["round.zpk"]},
            {"path": "scratch/watch.zip"},
        ]:
            checks = deepcopy(ZEPP_CHECKS)
            checks[1]["evidence"][0].update(change)
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(PlatformVerificationError, "compiled ZAB"),
            ):
                require_platform_checks({"zepp-os": ["watch"]}, checks)

    def test_project_screen_rule_adds_early_platform_blocker(self):
        paths = ["screen/custom.layout"]
        configuration = {
            "path_rules": [{"pattern": "screen/*.layout", "surfaces": ["zepp-os-ui"]}]
        }
        inspected = {}
        add_platform_path_rules(inspected, paths, configuration)
        with self.assertRaisesRegex(
            PlatformRendererUnavailable, "Zepp OS screen verification"
        ):
            require_workspace_platform_verification(
                {"factory_visual_paths": inspected}, None
            )

    def test_root_launcher_arguments_cannot_qualify_a_platform_module(self):
        gradle = ["${TOOLS}/jdk/bin/java", "org.gradle.launcher.GradleMain"]
        checks = [
            {**ANDROID_CHECKS[0], "argv": [*gradle, ":app:testDebugUnitTest"]},
            {
                **ANDROID_CHECKS[1],
                "argv": [*gradle, ":app:lintDebug", ":app:assembleDebug"],
            },
        ]
        for root in ("handset/app", "handset/other"):
            with (
                self.subTest(root=root),
                self.assertRaisesRegex(
                    PlatformVerificationError,
                    "Qualified platform evidence is unavailable",
                ),
            ):
                require_platform_checks({"android": [root]}, checks)

    def test_removed_project_keeps_its_platform_verification_requirement(self):
        for project_setup in (False, True):
            self.assertEqual(
                changed_platforms(
                    [ANDROID_MANIFEST], PLATFORM_FILES, {}, project_setup=project_setup
                ),
                {"android": ["handset"]},
            )

    def test_project_setup_scopes_platform_obligations_without_filename_filters(self):
        affected = {"android": ["handset"], "zepp-os": ["watch"]}
        scenarios = (
            (["handset/components/New Tool.weft", "watch/src/no extension"], affected),
            (["shared resource"], affected),
            (["unrelated/source.py"], {}),
        )
        for paths, platforms in scenarios:
            with self.subTest(paths=paths):
                self.assertEqual(
                    changed_platforms(
                        paths, PLATFORM_FILES, PLATFORM_FILES, project_setup=True
                    ),
                    platforms,
                )

    def test_qualified_evidence_gate_requires_a_bounded_inventory(self):
        require_qualified_platform_evidence({})
        verified_platforms({"android": [".", "device/a b"]})
        for malformed in (
            {"android": []},
            {"android": ["../handset"]},
            {"android": ["handset/.git/hooks"]},
            {"android": ["handset//nested"]},
            {"android": ["handset\\nested"]},
            {"android": ["control\x03character"]},
            {"android": ["\ud800"]},
            {"android": ["é" * 128]},
            {"android": ["/".join(["a"] * 33)]},
            {"android": ["/".join(["é" * 100] * 3)]},
            {"android": [{"root": "handset"}]},
            {"zepp-os": ["watch", "watch"]},
            {"unknown": ["."]},
            {"android": ["handset"] * 129},
        ):
            with self.subTest(malformed=malformed):
                with self.assertRaises(PlatformVerificationError):
                    require_qualified_platform_evidence(malformed)

    def test_project_setup_test_naming_cannot_remove_platform_visuals(self):
        activity = "handset/src/test/java/Activity.fixture"
        watch = "watch/test/page/Fixture.fixture"
        changed = {
            activity: file(b"import android.app.Activity"),
            watch: file(b"import * as ui from '@zos/ui';"),
        }
        inspected = content_visual_kinds(
            changed,
            {**PLATFORM_FILES, **changed},
            PLATFORM_FILES,
            project_setup=True,
        )
        self.assertNotIn(PLATFORM_TEST_PATHS, inspected)
        self.assertEqual(inspected["android"], [activity])
        self.assertEqual(inspected["zepp-os"], [watch])

    def test_project_setup_zepp_paths_require_visual_proof_across_suffixes(self):
        before = {
            WATCH_MANIFEST: file(
                b'{"app":{"appId":1},"runtime":{},"targets":{"round":{"module":{"page":'
                b'{"pages":["custom/registered","custom/..registered"]}}}}}'
            )
        }
        paths = [
            "watch/page/conventional.js",
            "watch/page/conventional",
            "watch/test/pages/conventional.weft",
            "watch/watchface/conventional.weft.generated",
            "watch/custom/registered.weft.generated",
            "watch/custom/..registered.weft",
        ]
        after = {**before, **{path: file(b"ordinary text") for path in paths}}
        self.assertEqual(
            content_visual_kinds(paths, before, after, project_setup=True),
            {"zepp-os": sorted(paths)},
        )

    def test_physical_verification_comes_from_current_platform_candidate(self):
        native = {
            "candidate": {
                "workspace": {"commit_sha": "head"},
                "source_digest": "source",
                "factory_platforms": {"android": ["handset"]},
            }
        }
        result = {"source_digest": "source"}
        self.assertTrue(
            requires_physical_verification(native, {"commit_sha": "head"}, result)
        )
        self.assertFalse(
            requires_physical_verification(native, {"commit_sha": "other"}, result)
        )

"""Identify platform verification from repository files and accepted intake."""

import json
from pathlib import PurePosixPath
import re

ANDROID = "android"
ZEPP_OS = "zepp-os"
PLATFORM_SURFACES = {"android-ui": ANDROID, "zepp-os-ui": ZEPP_OS}
PLATFORMS = set(PLATFORM_SURFACES.values())
PLATFORM_NAMES = {ANDROID: "Android", ZEPP_OS: "Zepp OS"}
PLATFORM_VERIFICATION_VERSION = 1
ANDROID_MANIFEST = "androidmanifest.xml"
ANDROID_MANIFEST_XML = re.compile(
    rb"<manifest\b[^>]{0,4096}\bhttp://schemas\.android\.com/apk/res/android\b"
)
ZEPP_MANIFEST = "app.json"
ANDROID_SOURCE = re.compile(
    r"\b(?:android\.(?:app\.Activity|view|widget)|androidx\.(?:activity\.compose|fragment\.app)|"
    r"(?:Component|AppCompat|Fragment)Activity|setContentView)\b"
)
COMPOSE_SOURCE = re.compile(r"\bandroidx\.compose\.|@(?:Composable|Preview)\b")
ANDROID_UI_USAGE = re.compile(
    r"@(?:androidx\.compose\.[\w.]+\.)?(?:Composable|Preview)\b"
    r"|\b(?:setContentView|AndroidView|ComposeView)\s*\(|\bsetContent\s*\{"
)
ZEPP_UI_SOURCE = re.compile(r"['\"]@zos/ui(?:/[^'\"]+)?['\"]|\bhmUI\s*\.")
ZEPP_UI_USAGE = re.compile(r"\b(?:Page|WatchFace|AppWidget|createWidget)\s*\(")
ZEPP_UI_MODULES = {"page", "watchface", "app-widget", "setting"}
ZEPP_SOURCE_SUFFIXES = {".js", ".cjs", ".mjs", ".jsx", ".ts", ".tsx", ".cts", ".mts"}
ZEPP_TEST_DIRECTORIES = {"test", "tests", "__tests__"}
ANDROID_PACKAGE_PREFIXES = {
    "AndroidManifest.xml": "03000800",
    "classes.dex": "6465780a",
}


class PlatformVerificationError(ValueError):
    pass


def zepp_manifest(content):
    if len(content) > 256 * 1024:
        return None
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        return None
    if (
        isinstance(data, dict)
        and isinstance(data.get("app"), dict)
        and "appId" in data["app"]
        and isinstance(data.get("runtime"), dict)
        and isinstance(data.get("targets"), dict)
    ):
        return data
    return None


def platform_projects(files):
    projects = {platform: set() for platform in PLATFORMS}
    for path, (_, content) in files.items():
        name = PurePosixPath(path)
        if name.name.lower() == ANDROID_MANIFEST and ANDROID_MANIFEST_XML.search(
            content[:8192]
        ):
            module = name.parent
            if module.parent.name == "src":
                module = module.parent.parent
            projects[ANDROID].add(module)
        elif name.name == ZEPP_MANIFEST and zepp_manifest(content):
            projects[ZEPP_OS].add(name.parent)
    return projects


def platform_relative_path(path, roots):
    root = max(
        (root for root in roots if path.is_relative_to(root)),
        key=lambda root: len(root.parts),
        default=None,
    )
    return path.relative_to(root) if root is not None else None


def platform_test_path(path, platform):
    parts = path.parts
    if platform == ANDROID:
        if len(parts) < 3 or parts[0] != "src":
            return False
        source_set = parts[1]
        return source_set in {
            "testFixtures",
            "commonTest",
            "androidUnitTest",
            "androidInstrumentedTest",
        } or bool(
            re.fullmatch(r"(?:test|androidTest)(?:[A-Z][A-Za-z0-9]*)?", source_set)
        )
    source = parts[1:] if parts[:1] == ("src",) else parts
    if len(source) > 1 and source[0] in ZEPP_TEST_DIRECTORIES:
        return True
    return parts[:2] != ("src", "main") and path.stem.lower().endswith(
        (".test", ".spec", "_test", "_spec")
    )


def zepp_visual_path(path, relative, entries):
    if path.name == ZEPP_MANIFEST or path in entries or path.with_suffix("") in entries:
        return True
    parts = relative.parts
    source = parts[1:] if parts[:1] == ("src",) else parts
    if len(source) < 2 or source[0] in ZEPP_TEST_DIRECTORIES:
        return False
    directories = {part.lower() for part in source[:-1]}
    return "assets" in directories or (
        path.suffix.lower() in ZEPP_SOURCE_SUFFIXES
        and bool(directories & {"page", "pages", "watchface"})
    )


def zepp_entrypoints(files, roots):
    result = set()
    for root in roots:
        manifest = zepp_manifest(
            files.get((root / ZEPP_MANIFEST).as_posix(), (None, b""))[1]
        )
        if manifest is None:
            continue
        pending = []
        for target in manifest["targets"].values():
            module = target.get("module") if isinstance(target, dict) else None
            if isinstance(module, dict):
                pending.extend(module[name] for name in ZEPP_UI_MODULES & module.keys())
        while pending:
            entry = pending.pop()
            if isinstance(entry, dict):
                pending.extend(entry.values())
                path = entry.get("path")
                if isinstance(path, str):
                    result.add(root / path)
                pages = entry.get("pages")
                if isinstance(pages, list):
                    result.update(
                        root / path for path in pages if isinstance(path, str)
                    )
            elif isinstance(entry, list):
                pending.extend(entry)
    return result


def intake_platforms(intake):
    return {
        PLATFORM_SURFACES[surface]
        for surface in intake.get("surfaces", ())
        if surface in PLATFORM_SURFACES
    }


def changed_platforms(paths, before, after):
    old_projects, new_projects = platform_projects(before), platform_projects(after)
    projects = {
        platform: new_projects[platform] | old_projects[platform]
        for platform in PLATFORMS
    }
    affected = {platform: set() for platform in PLATFORMS}
    for path in map(PurePosixPath, paths):
        if (
            path.suffix in {".kt", ".java"}
            or path.name.lower() == ANDROID_MANIFEST
            or "res" in path.parts[:-1]
            or "assets" in path.parts[:-1]
        ):
            affected[ANDROID].update(
                root for root in projects[ANDROID] if path.is_relative_to(root)
            )
        if path.name in {
            "build.gradle",
            "build.gradle.kts",
            "gradle.properties",
            "libs.versions.toml",
            "settings.gradle",
            "settings.gradle.kts",
            "gradlew",
            "gradlew.bat",
            "gradle-wrapper.properties",
            "gradle-wrapper.jar",
        }:
            affected[ANDROID].update(
                root
                for root in projects[ANDROID]
                if path.parent.is_relative_to(root) or root.is_relative_to(path.parent)
            )
        if (
            path.suffix in ZEPP_SOURCE_SUFFIXES
            or "assets" in path.parts[:-1]
            or path.name in {ZEPP_MANIFEST, "package.json", "package-lock.json"}
        ):
            affected[ZEPP_OS].update(
                root for root in projects[ZEPP_OS] if path.is_relative_to(root)
            )
    return {
        platform: sorted(root.as_posix() for root in roots)
        for platform, roots in affected.items()
        if roots
    }


def verified_platforms(value):
    if not isinstance(value, dict) or value.keys() - PLATFORMS:
        raise PlatformVerificationError("Invalid platform verification inventory.")
    from viberr_executor.build_plan import relative_path

    for roots in value.values():
        if (
            not isinstance(roots, list)
            or not 1 <= len(roots) <= 128
            or roots != sorted({relative_path(root, root=True) for root in roots})
        ):
            raise PlatformVerificationError(
                "Platform project roots must be sorted and unique."
            )


def _android_package(output):
    from viberr_executor.build_plan import android_apk_evidence

    if not android_apk_evidence(
        output["kind"], output["path"], output.get("required_entries", ())
    ):
        return False
    prefixes = output.get("entry_prefixes", {})
    return all(
        prefixes.get(name, "").lower().startswith(prefix)
        for name, prefix in ANDROID_PACKAGE_PREFIXES.items()
    )


def _zepp_package(output):
    from viberr_executor.build_plan import zepp_zab_evidence

    return zepp_zab_evidence(
        output["kind"], output["path"], output.get("required_entries", ())
    )


def _junit(check, platform):
    executable, *args = check["argv"]
    if not executable.startswith("${TOOLS}/") or not any(
        output["kind"] == "junit" for output in check["evidence"]
    ):
        return False
    name = PurePosixPath(executable).name
    if platform == ZEPP_OS:
        return name == "node" and (
            "--test" in args
            or any(
                arg.startswith("${TOOLS}/")
                and PurePosixPath(arg).stem in {"jest", "mocha", "vitest"}
                for arg in args
            )
        )
    return name == "java" and (
        any(
            arg
            in {
                "org.junit.runner.JUnitCore",
                "org.junit.platform.console.ConsoleLauncher",
            }
            for arg in args
        )
        or any(
            arg.startswith("${TOOLS}/")
            and PurePosixPath(arg).name.startswith("junit-platform-console")
            for arg in args
        )
        or any(
            arg
            in (
                "org.gradle.launcher.GradleMain",
                "org.gradle.wrapper.GradleWrapperMain",
            )
            for arg in args
        )
        and any(re.fullmatch(r"(?:[\w:-]+:)?test(?:[A-Z]\w*)?", arg) for arg in args)
    )


def _scoped_evidence(check, platform, root):
    cwd = PurePosixPath(check["cwd"])
    module = PurePosixPath(root)
    if cwd == module:
        return check["evidence"]
    if platform != ANDROID or not module.is_relative_to(cwd):
        return []
    prefix = ":" + ":".join(module.relative_to(cwd).parts) + ":"
    tasks = [
        arg.removeprefix(prefix) for arg in check["argv"] if arg.startswith(prefix)
    ]
    requirements = {"junit": "test", "lint": "lint", "zip": "assemble"}
    return [
        output
        for output in check["evidence"]
        if output["kind"] in requirements
        and any(
            re.fullmatch(rf"{requirements[output['kind']]}(?:[A-Z]\w*)?", task)
            for task in tasks
        )
    ]


def require_platform_checks(platforms, checks):
    for platform, roots in sorted(platforms.items()):
        for root in roots:
            scoped = [
                {**check, "evidence": _scoped_evidence(check, platform, root)}
                for check in checks
            ]
            outputs = [output for check in scoped for output in check["evidence"]]
            tested = any(_junit(check, platform) for check in scoped)
            if platform == ANDROID and not (
                tested
                and any(output["kind"] == "lint" for output in outputs)
                and any(_android_package(output) for output in outputs)
            ):
                raise PlatformVerificationError(
                    f"Android project {root} requires JVM unit tests with JUnit results, Android lint, "
                    "and a compiled APK with a binary manifest and DEX."
                )
            if platform == ZEPP_OS and not (
                tested and any(_zepp_package(output) for output in outputs)
            ):
                raise PlatformVerificationError(
                    f"Zepp OS project {root} requires Node unit tests with JUnit results and a compiled ZAB with a manifest and target package."
                )

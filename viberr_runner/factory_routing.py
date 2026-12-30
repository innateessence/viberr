"""Frozen factory settings and trusted, additive reviewer routing."""

from copy import deepcopy
from fnmatch import fnmatchcase
import hashlib
import json
from pathlib import PurePosixPath
import re

from .platform_verification import (
    ANDROID,
    ANDROID_MANIFEST,
    ANDROID_SOURCE,
    ANDROID_UI_USAGE,
    COMPOSE_SOURCE,
    PLATFORM_SURFACES,
    PLATFORMS,
    ZEPP_MANIFEST,
    ZEPP_OS,
    ZEPP_UI_SOURCE,
    ZEPP_UI_USAGE,
    platform_projects,
    platform_relative_path,
    platform_test_path,
    zepp_entrypoints,
    zepp_visual_path,
)

AGENT_ROLES = (
    "intake",
    "specification",
    "build",
    "reviewer-code",
    "reviewer-security",
    "reviewer-ux",
    "reviewer-ui",
    "decision",
)
REVIEWERS = tuple(role for role in AGENT_ROLES if role.startswith("reviewer-"))


def factory_role_stage(role):
    return "review" if role in (*REVIEWERS, "decision") else "implementation"


def factory_progress_stage(role):
    return "review" if role in REVIEWERS else role


SURFACE_REVIEWERS = {
    "security": ("reviewer-security",),
    "ui": ("reviewer-ux", "reviewer-ui"),
}
VISUAL_SURFACES = {"web-ui": "web", "native-ui": "native", **PLATFORM_SURFACES}
VISUAL_KINDS = {"native", "unknown", "web", *PLATFORMS}
PLATFORM_TEST_PATHS = "platform-tests"
SURFACES = {*SURFACE_REVIEWERS, *VISUAL_SURFACES}
PROTECTED_PATHS = (
    ".github/workflows/**",
    "viberr_executor/validation*",
    "viberr_executor/*profiles.py",
    "deploy/docker/*Dockerfile*",
    "test.sh",
)
PATH_RULES = (
    {"pattern": "**/templates/**", "surfaces": ["ui"]},
    {"pattern": "templates/**", "surfaces": ["ui"]},
    {"pattern": "**/static/**", "surfaces": ["ui"]},
    {"pattern": "static/**", "surfaces": ["ui"]},
    {"pattern": "*.html", "surfaces": ["ui"]},
    {"pattern": "*.css", "surfaces": ["ui"]},
    {"pattern": "*.jsx", "surfaces": ["ui"]},
    {"pattern": "*.tsx", "surfaces": ["ui"]},
    {"pattern": "*.vue", "surfaces": ["ui"]},
    {"pattern": "credentials/**", "surfaces": ["security"]},
    {"pattern": "runner_control/**", "surfaces": ["security"]},
    {"pattern": "viberr_runner/**", "surfaces": ["security"]},
    {"pattern": "viberr_app/**", "surfaces": ["security"]},
    {"pattern": "viberr_executor/**", "surfaces": ["security"]},
    {"pattern": "*auth*.py", "surfaces": ["security"]},
    {"pattern": "*credential*.py", "surfaces": ["security"]},
    {"pattern": "*security*.py", "surfaces": ["security"]},
    {"pattern": "*middleware*.py", "surfaces": ["security"]},
    {"pattern": "work_queue/services.py", "surfaces": ["security"]},
    {"pattern": "work_queue/api.py", "surfaces": ["security"]},
    {"pattern": "work_queue/github.py", "surfaces": ["security"]},
    {"pattern": "work_queue/import*.py", "surfaces": ["security"]},
    {"pattern": "requirements*.txt", "surfaces": ["security"]},
    {"pattern": "pyproject.toml", "surfaces": ["security"]},
    {"pattern": "uv.lock", "surfaces": ["security"]},
    {"pattern": "poetry.lock", "surfaces": ["security"]},
    {"pattern": "Pipfile*", "surfaces": ["security"]},
    {"pattern": "package.json", "surfaces": ["security"]},
    {"pattern": "**/package.json", "surfaces": ["security"]},
    {"pattern": "*package-lock.json", "surfaces": ["security"]},
    {"pattern": "*pnpm-lock.yaml", "surfaces": ["security"]},
    {"pattern": "*yarn.lock", "surfaces": ["security"]},
    {"pattern": "Dockerfile*", "surfaces": ["security"]},
    {"pattern": "docker-compose*", "surfaces": ["security"]},
    {"pattern": "deploy/**", "surfaces": ["security"]},
    {"pattern": ".github/**", "surfaces": ["security"]},
)
LEGACY_JS_RULE = {"pattern": "*.js", "surfaces": ["ui"]}
KNOWN_PATHS = (
    "*.py",
    "*.md",
    "*.txt",
    "*.toml",
    "*.ini",
    "*.html",
    "*.css",
    "*.js",
    "*.jsx",
    "*.tsx",
    "*.vue",
    "Dockerfile*",
    "docker-compose*",
    "deploy/**",
    ".github/**",
)
SCRIPT_SUFFIXES = {".js", ".cjs", ".mjs", ".jsx", ".ts", ".tsx", ".cts", ".mts"}
NATIVE_CODE_SUFFIXES = {".kt", ".kts", ".java", ".swift"}
CODE_SUFFIXES = SCRIPT_SUFFIXES | NATIVE_CODE_SUFFIXES | {".go", ".py"}
NATIVE_SOURCE = re.compile(
    r"@(?:androidx\.compose\.[\w.]+\.)?(?:Composable|Preview)\b"
    r"|\b(?:import\s+(?:androidx\.(?:compose|activity|fragment)|android\.(?:app|view|widget)"
    r"|SwiftUI|UIKit)\b|androidx\.compose\.|(?:Component|AppCompat|Fragment)Activity\b)"
    r"|['\"]react-native(?:/[^'\"]+)?['\"]"
    r"|\b(?:setContentView|UIKit\.UIView|SwiftUI\.View)\b"
    r"|\b(?:from|import)\s+(?:tkinter|PyQt[56]|PySide[26]|wx)\b"
)
X11_WINDOW = re.compile(r"\bX(?:OpenDisplay|CreateSimpleWindow)\b")
WEB_SCRIPT = re.compile(
    r"\b(?:document|window|customElements)\s*[.\[]"
    r"|\b(?:HTMLElement|HTMLCanvasElement|createRoot|ReactDOM)\b"
    r"|\bReact\s*\.\s*createElement\s*\("
    r"|['\"](?:react-dom(?:/[^'\"]+)?|vue|svelte)['\"]"
)
ANDROID_VISUAL = re.compile(
    r"<(?:activity|activity-alias)\b[^>]*>|\bandroid:(?:theme|icon|roundIcon|label|banner)\s*=\s*['\"][^'\"]+['\"]"
)
SECURITY_COMPONENT = re.compile(
    r"(?:auth|credential|security|middleware|permission|oauth|secret)"
)
# Keep the version 2 path matches for fixed-workflow routing and readback.
FIXED_BUILD_FILES = {
    ".java-version",
    "build.gradle",
    "build.gradle.kts",
    "cargo.toml",
    "composer.json",
    "deno.json",
    "deno.jsonc",
    "directory.packages.props",
    "gemfile",
    "go.mod",
    "go.sum",
    "go.work",
    "go.work.sum",
    "gradle-daemon-jvm.properties",
    "gradle-wrapper.jar",
    "gradle-wrapper.properties",
    "gradle.properties",
    "gradlew",
    "gradlew.bat",
    "libs.versions.toml",
    "mix.exs",
    "npm-shrinkwrap.json",
    "package.json",
    "package.resolved",
    "pipfile",
    "podfile",
    "pom.xml",
    "pyproject.toml",
    "settings.gradle",
    "settings.gradle.kts",
    "setup.cfg",
    "setup.py",
    "verification-metadata.xml",
}
FIXED_LOCK_NAME = re.compile(
    r"(?:^|[._-])(?:lock|locks|lockfile|lockb)(?:\.(?:json|ya?ml|toml|xml|txt|hcl))?$"
)
NON_TEXT_CONTROL = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f-\x9f]")
NATIVE_RESOURCE_DIRS = {
    "anim",
    "animator",
    "color",
    "drawable",
    "font",
    "layout",
    "menu",
    "mipmap",
    "navigation",
    "transition",
    "values",
}
NATIVE_VISUAL_NAMES = (
    "screen",
    "activity",
    "fragment",
    "view",
    "viewcontroller",
    "composable",
)


class FactoryRoutingError(ValueError):
    pass


def digest(value):
    try:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    except (TypeError, ValueError, UnicodeEncodeError):
        raise FactoryRoutingError(
            "Factory settings must be finite Unicode JSON."
        ) from None
    return hashlib.sha256(encoded).hexdigest()


def default_configuration():
    return {
        "schema_version": 1,
        "enabled": False,
        "roles": {},
        "max_repairs": 2,
        "protected_paths": list(PROTECTED_PATHS),
        "path_rules": deepcopy(list(PATH_RULES)),
        "known_paths": list(KNOWN_PATHS),
        "unknown_path_reviewers": list(REVIEWERS),
    }


def checked_text(value, name, maximum, *, empty=False):
    if (
        not isinstance(value, str)
        or len(value) > maximum
        or (not empty and not value.strip())
        or "\x00" in value
    ):
        raise FactoryRoutingError(f"Invalid factory {name}.")
    try:
        value.encode()
    except UnicodeEncodeError:
        raise FactoryRoutingError(f"Invalid factory {name} Unicode.") from None
    return value


def checked_pattern(value):
    value = checked_text(value, "path pattern", 500)
    parts = value.split("/")
    if (
        value.startswith("/")
        or "\\" in value
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise FactoryRoutingError(
            "Factory path patterns must be relative repository paths."
        )
    return value


def text_list(value, name, allowed=None, maximum=100):
    if not isinstance(value, list) or len(value) > maximum:
        raise FactoryRoutingError(f"Invalid factory {name} list.")
    result = []
    for entry in value:
        entry = checked_text(entry, name, 500)
        if allowed is not None and entry not in allowed:
            raise FactoryRoutingError(f"Unsupported factory {name}: {entry}.")
        if entry not in result:
            result.append(entry)
    return result


def normalize_configuration(value, *, legacy=False):
    defaults = default_configuration()
    if not isinstance(value, dict) or set(value) - set(defaults):
        raise FactoryRoutingError("Enter supported factory configuration fields.")
    result = {**defaults, **deepcopy(value)}
    if type(result["schema_version"]) is not int or result["schema_version"] != 1:
        raise FactoryRoutingError("Unsupported factory configuration version.")
    if type(result["enabled"]) is not bool:
        raise FactoryRoutingError("Factory enabled must be a boolean.")
    if type(result["max_repairs"]) is not int or not 0 <= result["max_repairs"] <= 10:
        raise FactoryRoutingError("Factory repairs must be between zero and ten.")
    roles = result["roles"]
    if not isinstance(roles, dict) or set(roles) - set(AGENT_ROLES):
        raise FactoryRoutingError("Configure supported factory agent roles.")
    for role, settings in roles.items():
        if not isinstance(settings, dict) or set(settings) - {"model", "instructions"}:
            raise FactoryRoutingError("Roles may only override model and instructions.")
        checked_text(settings.get("model", ""), "model", 200, empty=True)
        checked_text(
            settings.get("instructions", ""), "instructions", 20000, empty=True
        )
    protected = text_list(result["protected_paths"], "protected path")
    result["protected_paths"] = sorted(
        set(PROTECTED_PATHS) | set(map(checked_pattern, protected))
    )
    if len(result["protected_paths"]) > 100:
        raise FactoryRoutingError(
            "Configure at most 100 protected paths including required paths."
        )
    known = text_list(result["known_paths"], "known path")
    result["known_paths"] = sorted(set(map(checked_pattern, known)))
    unknown = text_list(result["unknown_path_reviewers"], "reviewer", REVIEWERS)
    result["unknown_path_reviewers"] = sorted(set(unknown) | set(REVIEWERS))
    rules = result["path_rules"]
    if not isinstance(rules, list) or len(rules) > 100:
        raise FactoryRoutingError("Configure at most 100 factory path rules.")
    normalized = {}
    required = (*PATH_RULES, LEGACY_JS_RULE) if legacy else PATH_RULES
    for rule in [*required, *rules]:
        if not isinstance(rule, dict) or set(rule) != {"pattern", "surfaces"}:
            raise FactoryRoutingError("Factory rules need pattern and surfaces.")
        pattern = checked_pattern(rule["pattern"])
        surfaces = text_list(rule["surfaces"], "surface", SURFACES)
        if not surfaces:
            raise FactoryRoutingError("Factory path rules need at least one surface.")
        normalized.setdefault(pattern, set()).update(surfaces)
    result["path_rules"] = [
        {"pattern": pattern, "surfaces": sorted(surfaces)}
        for pattern, surfaces in sorted(normalized.items())
    ]
    if len(result["path_rules"]) > 100:
        raise FactoryRoutingError(
            "Configure at most 100 factory path rules including required routes."
        )
    digest(result)
    return result


def changed_paths(paths):
    if not isinstance(paths, list) or not paths or len(paths) > 10000:
        raise FactoryRoutingError("Record a bounded nonempty changed-path inventory.")
    result = set()
    for entry in paths:
        values = [entry]
        if isinstance(entry, dict):
            if set(entry) - {"path", "old_path", "status"} or not entry.get("path"):
                raise FactoryRoutingError("Invalid changed-path entry.")
            values = [entry["path"]]
            if entry.get("old_path"):
                values.append(entry["old_path"])
        for value in values:
            value = checked_text(value, "changed path", 4096)
            parts = value.split("/")
            if (
                PurePosixPath(value).is_absolute()
                or "\\" in value
                or any(part in ("", ".", "..") for part in parts)
            ):
                raise FactoryRoutingError(
                    "Changed paths must be canonical relative paths."
                )
            result.add(value)
    return sorted(result)


def inspectable_visual_path(path):
    name = PurePosixPath(path.lower())
    return (
        name.name in {ANDROID_MANIFEST, ZEPP_MANIFEST}
        or name.suffix in CODE_SUFFIXES
        or bool({"assets", "res"} & set(name.parts[:-1]))
    )


def _platform_test_in_each_tree(path, platform, versions):
    observed = False
    for files, projects in versions:
        if path.as_posix() in files:
            observed = True
            relative = platform_relative_path(path, projects[platform])
            if relative is None or not platform_test_path(relative, platform):
                return False
    return observed


def content_visual_kinds(
    paths, before, after, *, platform_aware=True, project_setup=False
):
    if project_setup and not platform_aware:
        raise FactoryRoutingError(
            "Automatic requires platform-aware visual inspection."
        )
    result = {}
    if platform_aware:
        old_projects, new_projects = platform_projects(before), platform_projects(after)
        versions = ((before, old_projects), (after, new_projects))
        projects = {
            platform: old_projects[platform] | new_projects[platform]
            for platform in PLATFORMS
        }
        watch_entries = zepp_entrypoints(
            before, old_projects[ZEPP_OS]
        ) | zepp_entrypoints(after, new_projects[ZEPP_OS])
    for path in paths:
        if not project_setup and not inspectable_visual_path(path):
            continue
        if project_setup and path not in before and path not in after:
            result.setdefault("unknown", set()).add(path)
            continue
        name = PurePosixPath(path)
        lowered = PurePosixPath(path.lower())
        android_path = (
            platform_relative_path(name, projects[ANDROID]) if platform_aware else None
        )
        zepp_path = (
            platform_relative_path(name, projects[ZEPP_OS]) if platform_aware else None
        )
        android_test = (
            not project_setup
            and android_path is not None
            and _platform_test_in_each_tree(name, ANDROID, versions)
        )
        watch_surface = zepp_path is not None and any(
            zepp_visual_path(name, relative, watch_entries, project_setup=project_setup)
            for _, projects_in_tree in versions
            if (relative := platform_relative_path(name, projects_in_tree[ZEPP_OS]))
            is not None
        )
        zepp_test = (
            not project_setup
            and zepp_path is not None
            and not watch_surface
            and _platform_test_in_each_tree(name, ZEPP_OS, versions)
        )
        android = android_path is not None and not android_test
        zepp = zepp_path is not None and not zepp_test
        if (android_test or zepp_test) and not (android or zepp):
            result.setdefault(PLATFORM_TEST_PATHS, set()).add(path)
        if android and (
            path_requirements(path, project_setup=project_setup)[1]
            or "assets" in lowered.parts[:-1]
            or "res" in lowered.parts[:-1]
            and any(part.split("-", 1)[0] == "xml" for part in lowered.parts[:-1])
        ):
            result.setdefault(ANDROID, set()).add(path)
        if watch_surface:
            result.setdefault(ZEPP_OS, set()).add(path)
        if (
            not project_setup
            and lowered.name != ANDROID_MANIFEST
            and lowered.suffix not in CODE_SUFFIXES
        ):
            continue
        sources = []
        for files in (before, after):
            try:
                source = files[path][1].decode() if path in files else ""
                if "\x00" in source or (
                    project_setup and NON_TEXT_CONTROL.search(source)
                ):
                    raise ValueError
            except ValueError:
                result.setdefault("unknown", set()).add(path)
            else:
                sources.append(source)
        if lowered.name == ANDROID_MANIFEST:
            if len(sources) == 2 and ANDROID_VISUAL.findall(
                sources[0]
            ) != ANDROID_VISUAL.findall(sources[1]):
                result.setdefault(ANDROID if platform_aware else "native", set()).add(
                    path
                )
            if not project_setup:
                continue
        android_marker = ANDROID_UI_USAGE if android_test else ANDROID_SOURCE
        zepp_marker = ZEPP_UI_USAGE if zepp_test else ZEPP_UI_SOURCE
        android_code = platform_aware and (
            project_setup or lowered.suffix in {".java", ".kt", ".kts"}
        )
        native_code = project_setup or not (android_code and android_path is not None)
        script_code = project_setup or lowered.suffix in SCRIPT_SUFFIXES
        for source in sources:
            compose = android and COMPOSE_SOURCE.search(source)
            android_ui = project_setup and ANDROID_UI_USAGE.search(source)
            android_surface = android_code and (
                android_marker.search(source) or compose or android_ui
            )
            if android_surface:
                result.setdefault(ANDROID, set()).add(path)
            native_ui = native_code and NATIVE_SOURCE.search(source)
            x11 = (
                (project_setup or lowered.suffix == ".py")
                and "libX11" in source
                and X11_WINDOW.search(source)
            )
            if (project_setup or not android_surface) and (native_ui or x11):
                result.setdefault("native", set()).add(path)
            zepp_ui = project_setup and zepp and ZEPP_UI_USAGE.search(source)
            if (
                platform_aware
                and script_code
                and (zepp_marker.search(source) or zepp_ui)
            ):
                result.setdefault(ZEPP_OS, set()).add(path)
            if script_code and WEB_SCRIPT.search(source):
                result.setdefault("web", set()).add(path)
    return {kind: sorted(entries) for kind, entries in result.items()}


def validate_visual_paths(value, paths):
    if not isinstance(value, dict) or set(value) - (
        VISUAL_KINDS | {PLATFORM_TEST_PATHS}
    ):
        raise FactoryRoutingError("Invalid inspected visual path inventory.")
    for entries in value.values():
        if changed_paths(entries) != entries or not set(entries) <= set(paths):
            raise FactoryRoutingError("Visual paths must match the inspected change.")
    return value


def add_platform_path_rules(inspected, paths, configuration):
    for rule in configuration.get("path_rules", ()):
        platforms = {
            PLATFORM_SURFACES[surface]
            for surface in rule["surfaces"]
            if surface in PLATFORM_SURFACES
        }
        if not platforms:
            continue
        matched = {path for path in paths if fnmatchcase(path, rule["pattern"])}
        if matched:
            for platform in platforms:
                inspected[platform] = sorted(matched.union(inspected.get(platform, ())))


def path_requirements(path, *, project_setup=False):
    parts = PurePosixPath(path.lower()).parts
    name = parts[-1]
    suffix = PurePosixPath(name).suffix
    stem = PurePosixPath(name).stem
    build = not project_setup and (
        name in FIXED_BUILD_FILES
        or suffix in {".gradle", ".sh"}
        or (suffix in SCRIPT_SUFFIXES and ".config." in name)
        or FIXED_LOCK_NAME.search(name)
        or (
            name.endswith((".txt", ".in"))
            and (
                name.startswith(("requirements", "constraints"))
                or any(part in {"requirements", "constraints"} for part in parts[:-1])
            )
        )
    )
    script_test = (
        not project_setup
        and suffix in SCRIPT_SUFFIXES
        and (
            stem.endswith((".test", ".spec", "_test", "_spec"))
            or any(part in {"test", "tests", "__tests__"} for part in parts[:-1])
        )
    )
    web = (
        (project_setup or suffix in SCRIPT_SUFFIXES)
        and not script_test
        and any(part in {"components", "pages", "views"} for part in parts[:-1])
    )
    native_names = name.split(".") if project_setup else [stem]
    native = (
        (
            "res" in parts[:-1]
            and any(
                part.split("-", 1)[0] in NATIVE_RESOURCE_DIRS for part in parts[:-1]
            )
        )
        or suffix in {".storyboard", ".xib"}
        or (
            (project_setup or suffix in NATIVE_CODE_SUFFIXES)
            and any(part.endswith(NATIVE_VISUAL_NAMES) for part in native_names)
        )
    )
    security = (
        project_setup
        or build
        or name == ANDROID_MANIFEST
        or (
            suffix in CODE_SUFFIXES
            and any(SECURITY_COMPONENT.search(part) for part in parts)
        )
    )
    return web, native, security


def visual_requirements(routing):
    value = routing.get("visual_requirements")
    if value is None:
        return ["web"] if "ui" in routing.get("surfaces", []) else []
    if value != sorted(set(text_list(value, "visual requirement", VISUAL_KINDS))):
        raise FactoryRoutingError("Visual requirements must be sorted and unique.")
    return value


def private_preview_has_security_signals(configuration, intake, paths):
    if "security" in intake.get("surfaces", []):
        return True
    settings = normalize_configuration(configuration)
    security_patterns = [
        rule["pattern"]
        for rule in settings["path_rules"]
        if "security" in rule["surfaces"]
    ]
    return any(
        any(
            SECURITY_COMPONENT.search(part)
            for part in PurePosixPath(path.lower()).parts
        )
        or any(fnmatchcase(path, pattern) for pattern in security_patterns)
        for path in paths
    )


def route(
    configuration,
    intake,
    paths,
    *,
    previous=None,
    visual_paths=None,
    legacy=False,
    project_setup=False,
):
    if project_setup and (legacy or visual_paths is None):
        raise FactoryRoutingError(
            "Automatic requires an inspected visual path inventory."
        )
    settings = normalize_configuration(configuration, legacy=legacy)
    paths = changed_paths(paths)
    inspected = (
        {} if visual_paths is None else validate_visual_paths(visual_paths, paths)
    )
    if project_setup and PLATFORM_TEST_PATHS in inspected:
        raise FactoryRoutingError("Automatic requires a current visual path inventory.")
    if not isinstance(intake, dict):
        raise FactoryRoutingError("Record the accepted intake assessment.")
    surfaces = set(text_list(intake.get("surfaces", []), "intake surface", maximum=16))
    risk = intake.get("risk", "high")
    if project_setup or risk not in ("low", "medium", "high"):
        risk = "high"
    unknown = bool(surfaces - (set(SURFACE_REVIEWERS) if legacy else SURFACES))
    visual = set(inspected) & VISUAL_KINDS
    platform_tests = (
        set() if project_setup else set(inspected.get(PLATFORM_TEST_PATHS, ()))
    )
    for kind in visual:
        platform_tests.difference_update(inspected[kind])
    generic_ui = "ui" in surfaces
    declared_visual = bool(surfaces & VISUAL_SURFACES.keys())
    reviewers = set(REVIEWERS) if project_setup else {"reviewer-code"}
    if previous is not None:
        candidate_settings = {digest(settings)}
        if (
            not legacy
            and isinstance(previous, dict)
            and "visual_requirements" not in previous
        ):
            candidate_settings.add(
                digest(normalize_configuration(configuration, legacy=True))
            )
        if (
            not isinstance(previous, dict)
            or previous.get("settings_digest") not in candidate_settings
        ):
            raise FactoryRoutingError(
                "Previous routing belongs to different factory settings."
            )
        reviewers.update(
            text_list(previous.get("required_reviewers"), "reviewer", REVIEWERS)
        )
        surfaces.update(
            text_list(previous.get("surfaces"), "surface", SURFACE_REVIEWERS)
        )
        visual.update(visual_requirements(previous))
        if previous.get("risk") == "high":
            risk = "high"
        elif previous.get("risk") == "medium" and risk == "low":
            risk = "medium"
    protected = []
    for path in paths:
        web, native, security = (
            (False, False, False)
            if legacy
            else path_requirements(path, project_setup=project_setup)
        )
        if path in platform_tests:
            web = native = False
        platform_visual = {
            kind for kind in PLATFORMS if path in inspected.get(kind, [])
        }
        security = security or (
            ZEPP_OS in platform_visual and PurePosixPath(path).name == ZEPP_MANIFEST
        )
        native = (native and (project_setup or ANDROID not in platform_visual)) or (
            path in inspected.get("native", [])
        )
        matched = (
            web or native or security or bool(platform_visual) or path in platform_tests
        )
        if web and (project_setup or not platform_visual):
            visual.add("web")
        if native:
            visual.add("native")
        if security:
            surfaces.add("security")
        for rule in settings["path_rules"]:
            if fnmatchcase(path, rule["pattern"]):
                matches = set(rule["surfaces"])
                if "ui" in matches and (project_setup or not platform_visual):
                    visual.add("web")
                surfaces.update(matches)
                matched = matched or bool(matches)
        if (
            not project_setup
            and not matched
            and not (not legacy and PurePosixPath(path.lower()).suffix in CODE_SUFFIXES)
            and not any(
                fnmatchcase(path, pattern) for pattern in settings["known_paths"]
            )
        ):
            unknown = True
        if any(fnmatchcase(path, pattern) for pattern in settings["protected_paths"]):
            protected.append(path)
            surfaces.add("security")
            risk = "high"
    for surface, kind in VISUAL_SURFACES.items():
        if surface in surfaces:
            visual.add(kind)
    if generic_ui and project_setup and not declared_visual:
        visual.add("unknown")
    elif generic_ui and not visual:
        visual.add("web" if legacy else "unknown")
    if unknown or "unknown" in visual:
        reviewers.update(settings["unknown_path_reviewers"])
        surfaces.update(SURFACE_REVIEWERS)
        risk = "high"
        visual.add("unknown")
    if visual:
        surfaces.add("ui")
    for surface in surfaces & set(SURFACE_REVIEWERS):
        reviewers.update(SURFACE_REVIEWERS[surface])
    surfaces.intersection_update(SURFACE_REVIEWERS)
    return {
        "risk": risk,
        "surfaces": sorted(surfaces),
        "required_reviewers": sorted(reviewers),
        "rule_digest": digest(
            {
                **{
                    key: settings[key]
                    for key in (
                        "path_rules",
                        "known_paths",
                        "protected_paths",
                        "unknown_path_reviewers",
                    )
                },
                **(
                    {}
                    if legacy
                    else {"classification_version": 3 if project_setup else 2}
                ),
            }
        ),
        "paths_digest": digest(paths),
        "settings_digest": digest(settings),
        "protected_paths": protected,
        **({} if legacy else {"visual_requirements": sorted(visual)}),
        **({"confirm_no_visual_impact": True} if project_setup and not visual else {}),
    }


def capability_checker():
    from .native_sessions import NativeSessionError

    try:
        from .native_conformance import require_factory_capabilities as require_roles
    except ImportError:
        raise NativeSessionError(
            "Install qualified factory role capabilities before enabling factory execution."
        ) from None
    return require_roles


def require_factory_capabilities(configuration, capabilities, *, project_setup=False):
    if not configuration or not configuration.get("enabled"):
        return {}
    roles = ("intake", "specification", "build", "reviewer-code", "decision")
    return capability_checker()(capabilities, roles, project_setup=project_setup)


def require_route_capabilities(routing, capabilities, *, project_setup=False):
    reviewers = text_list(routing.get("required_reviewers"), "reviewer", REVIEWERS)
    if "reviewer-code" not in reviewers:
        raise FactoryRoutingError("Code review is always required.")
    browser = "web" in visual_requirements(routing)
    return capability_checker()(
        capabilities, reviewers, browser=browser, project_setup=project_setup
    )

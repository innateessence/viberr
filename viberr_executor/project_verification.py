"""Rebuild an exact candidate offline and observe the frozen project checks."""

from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryFile, mkdtemp

from .artifacts import extract, require_original_files, unpack
from .automatic_evidence import (
    EvidenceError,
    inspect_output,
    inspect_path,
    require_passing,
)
from .build_downloads import STORAGE_ERRORS, read_package
from .build_outputs import MAX_BUILD_OUTPUT_BYTES
from .build_plan import (
    MAX_PACKAGE_ENTRIES,
    NATIVE_EVIDENCE,
    _evidence,
    android_apk_evidence,
    zepp_zab_evidence,
)
from .contracts import MAX_CONTEXT, Rejected, canonical, digest
from .native_isolation import available
from .project_setup import (
    CONTROL_REPLACEMENTS,
    MAX_VERIFICATION_PROOF_BYTES,
    subject_operand,
    validate_verification_report,
)
from .project_setup_task import (
    PATH_VARIABLES,
    _executable,
    _file,
    _launch,
    _load,
    _seal_tools,
    _setup,
)
from .runtime import durable
from .slot_ipc_cleanup import cleanup as cleanup_task_ipc
from .worker_resources import limit_events

REPORT = "project-verification.json"
REPLAY = "project-replay.json"
DETAILS = "project-verification-details.json"
OUTPUTS = "project-verification-outputs"
COUNT_KEYS = ("tests", "skipped", "failures", "errors", "issues")


def _source_outputs(replay, files):
    generated = {}
    for launch in replay["launches"]:
        for row in launch["outputs"]:
            relative = row["path"]
            if relative.startswith("source/"):
                path = relative.removeprefix("source/")
                if path not in files:
                    generated[path] = row
    return generated


def _check_scratch(scratch, allowed_roots, limit):
    info = scratch.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise EvidenceError("The prepared verification scratch directory is unsafe.")
    size = entries = 0
    for parent, directories, names in os.walk(scratch):
        for name in directories + names:
            path = Path(parent) / name
            info = path.lstat()
            entries += 1
            if entries > MAX_PACKAGE_ENTRIES:
                raise EvidenceError(
                    "The prepared verification scratch inventory exceeds its bound."
                )
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                size += info.st_size
                if size > limit:
                    raise EvidenceError(
                        "The prepared verification scratch exceeds its byte bound."
                    )
            elif stat.S_ISLNK(info.st_mode):
                resolved = path.resolve(strict=True)
                if not any(resolved.is_relative_to(root) for root in allowed_roots):
                    raise EvidenceError(
                        "A prepared verification scratch link escapes its permitted inputs."
                    )
            elif not stat.S_ISDIR(info.st_mode):
                raise EvidenceError(
                    "The prepared verification scratch contains an unsafe entry."
                )


@contextmanager
def _case(root, original, generated, limit, *, helper=None):
    case = root.parent / "project-verification-case"
    try:
        case.mkdir(mode=0o711)
        case.chmod(0o711)
        source, scratch = case / "source", case / "scratch"
        extract(original, source)
        for path, observed in generated.items():
            if _file(root, observed["path"], observed["size"]) != observed:
                raise EvidenceError(
                    "A generated source input differs from its setup observation."
                )
            source_file = root / "source" / path
            target = source / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with read_package(source_file) as incoming, target.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing)
            target.chmod(0o755 if source_file.stat().st_mode & 0o111 else 0o644)
        _seal_tools(source, limit)
        old_scratch = root / "scratch"
        shared = (root / "tools", root / "inputs")
        _check_scratch(old_scratch, (old_scratch, root / "source", *shared), limit)
        shutil.copytree(
            old_scratch,
            scratch,
            symlinks=True,
            ignore=lambda path, _entries: (
                {"home", "tmp"} if Path(path) == old_scratch else set()
            ),
        )
        _check_scratch(scratch, (scratch, source, *shared), limit)
        for parent, directories, files in os.walk(scratch):
            directory = Path(parent)
            os.chown(directory, 1000, 1000)
            directory.chmod(0o700)
            for name in files:
                path = directory / name
                info = path.lstat()
                if stat.S_ISREG(info.st_mode):
                    os.chown(path, 1000, 1000, follow_symlinks=False)
                    path.chmod(0o755 if info.st_mode & 0o111 else 0o644)
                elif not stat.S_ISLNK(info.st_mode):
                    raise EvidenceError(
                        "The project verification scratch contains an unsafe entry."
                    )
        home = Path(mkdtemp(prefix=".home-", dir=scratch))
        temporary = Path(mkdtemp(prefix=".tmp-", dir=scratch))
        os.chown(home, 1000, 1000)
        os.chown(temporary, 1000, 1000)
        verifiers = case / "verifiers"
        verifiers.mkdir()
        if helper:
            path = verifiers / helper["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(helper["text"].encode())
                os.fchmod(stream.fileno(), 0o555)
        _seal_tools(verifiers, limit)
        yield case, home, temporary
    finally:
        cleanup_task_ipc(1000)
        shutil.rmtree(case, ignore_errors=True)


def _command(root, case, check):
    directories = {
        "SOURCE": case / "source",
        "SCRATCH": case / "scratch",
        "TOOLS": root / "tools",
        "INPUTS": root / "inputs",
        "VERIFIERS": case / "verifiers",
    }
    argv = [
        PATH_VARIABLES.sub(lambda match: str(directories[match[1]]), arg)
        for arg in check["argv"]
    ]
    relative = "source" if check["cwd"] == "." else "source/" + check["cwd"]
    working = inspect_path(case, relative)
    if working is None or not stat.S_ISDIR(working.st_mode):
        raise EvidenceError("The verification working directory is unavailable.")
    return argv, case / relative


def _check_outputs(case, check):
    exact = None
    entries, writable = [], []
    for row in check["evidence"]:
        if row["kind"] == "stdout":
            exact = row["exact"]
            continue
        if row["kind"] == NATIVE_EVIDENCE:
            raise VerificationFailure("platform_unavailable")
        entry = _evidence(row)
        if inspect_path(case, entry.path) is not None:
            raise VerificationFailure("stale_output")
        entries.append(entry)
        if entry.path.startswith("source/"):
            target = case / entry.path
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            for parent in target.parents:
                if not parent.is_relative_to(case / "source"):
                    break
                parent.chmod(0o555)
            with target.open("xb") as stream:
                os.fchown(stream.fileno(), 1000, 1000)
                os.fchmod(stream.fileno(), 0o600)
            writable.append(target)
    return exact, entries, writable


def _invoke(
    root, case, home, temporary, check, limit, *, stdin=None, writable=(), control=False
):
    argv, cwd = _command(root, case, check)
    # The argument may point at either this case's fresh source or the sealed tool root.
    argv[0], executable = _executable(
        argv,
        cwd,
        case / "source",
        case / "scratch",
        case / "verifiers",
        root / "tools",
        root / "inputs",
    )
    environment = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    paths = [
        case / "source",
        root / "tools",
        root / "inputs",
        case / "verifiers",
        case / "scratch",
        *writable,
    ]
    events = limit_events()
    if stdin is None:
        status, stdout = _launch(
            argv,
            cwd,
            environment,
            limit,
            check_paths=[str(path) for path in paths],
            quiet=True,
        )
    else:
        with TemporaryFile(dir=case.parent) as supplied:
            supplied.write(stdin.encode())
            supplied.seek(0)
            status, stdout = _launch(
                argv,
                cwd,
                environment,
                limit,
                stdin=supplied,
                check_paths=[str(path) for path in paths],
                quiet=True,
            )
    if control:
        if (
            status < 0
            or status >= 125
            or limit_events() != events
            or not os.statvfs(case).f_bavail
        ):
            raise VerificationFailure("control_unavailable")
    elif status != 0:
        raise VerificationFailure("command_failed")
    return executable, stdout, status


class VerificationFailure(EvidenceError):
    def __init__(self, kind):
        self.kind = kind
        super().__init__("A frozen project verification obligation failed.")


def requires_platform_evidence(request):
    return any(
        item["kind"] == NATIVE_EVIDENCE
        or item["kind"] == "zip"
        and (
            android_apk_evidence(item["kind"], item["path"], item["required_entries"])
            or zepp_zab_evidence(item["kind"], item["path"], item["required_entries"])
        )
        for check in request["checks"]
        for item in check["evidence"]
    )


def _capture(root, case, evidence, wanted, saved):
    remaining = MAX_BUILD_OUTPUT_BYTES - sum(row["bytes"] for row in saved)
    for output in evidence:
        path = output.get("path")
        if (
            path not in wanted
            or any(row["path"] == path for row in saved)
            or output["bytes"] > remaining
        ):
            continue
        target = root / OUTPUTS / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with read_package(case / path) as stream, target.open("xb") as capture:
            shutil.copyfileobj(stream, capture)
        saved.append({key: output[key] for key in ("path", "bytes", "sha256")})
        remaining -= output["bytes"]


def _subject_digest(subject, replay, files):
    if subject.startswith("source/"):
        original = files.get(subject.removeprefix("source/"))
        if original is not None:
            return digest(original[1])
    else:
        for launch in replay["launches"]:
            for output in launch["outputs"]:
                if output["path"] == subject:
                    return output["sha256"]
    raise VerificationFailure("subject_changed")


def _check_subject(case, subject, expected, limit):
    try:
        if _file(case, subject, limit)["sha256"] == expected:
            return
    except Rejected:
        pass
    raise VerificationFailure("subject_changed")


def _substitute(case, subject, replacement):
    path = case / subject
    mode = stat.S_IMODE(path.lstat().st_mode)
    path.unlink()
    if replacement == "inert":
        with path.open("xb") as stream:
            os.fchmod(stream.fileno(), mode)


def _control_evidence(case, entries):
    observed = []
    passing = False
    for entry in entries:
        if entry.kind not in {"junit", "lint"}:
            continue
        try:
            output = inspect_output(case, entry, platform_checks=False)
            observed.append(output)
            require_passing(output)
        except EvidenceError:
            continue
        passing = True
    return observed, passing


def _controls(
    root,
    original,
    generated,
    check,
    limit,
    subject,
    expected,
    executable,
    *,
    io_case=None,
):
    if expected == digest(b""):
        raise VerificationFailure("control_unavailable")
    controls = []
    for replacement in CONTROL_REPLACEMENTS:
        try:
            with _case(
                root, original, generated, limit, helper=check.get("helper")
            ) as (case, home, temporary):
                _check_subject(case, subject, expected, limit)
                _, entries, writable = _check_outputs(case, check)
                _substitute(case, subject, replacement)
                launched, stdout, status = _invoke(
                    root,
                    case,
                    home,
                    temporary,
                    check,
                    limit,
                    stdin=io_case[1]["stdin"] if io_case else None,
                    writable=writable,
                    control=True,
                )
                if launched != executable:
                    raise VerificationFailure("control_unavailable")
                evidence, passing = _control_evidence(case, entries)
        except VerificationFailure:
            raise
        except (OSError, Rejected, RuntimeError):
            raise VerificationFailure("control_unavailable") from None
        if passing or io_case and stdout == digest(io_case[1]["stdout"].encode()):
            raise VerificationFailure("negative_control_passed")
        controls.append(
            {
                "case": io_case[0] if io_case else None,
                "replacement": replacement,
                "exit_code": status,
                "stdout_sha256": stdout,
                "evidence_digest": digest(canonical(evidence)),
            }
        )
    return controls


def _ordinary(root, original, generated, check, limit, wanted, saved, replay, files):
    subject = check.get("subject")
    expected = _subject_digest(subject, replay, files) if subject else None
    with _case(root, original, generated, limit, helper=check.get("helper")) as (
        case,
        home,
        temporary,
    ):
        if subject:
            _check_subject(case, subject, expected, limit)
        exact, entries, writable = _check_outputs(case, check)
        executable, stdout, _ = _invoke(
            root, case, home, temporary, check, limit, writable=writable
        )
        if subject:
            _check_subject(case, subject, expected, limit)
        evidence = []
        if exact is not None:
            if stdout != digest(exact.encode()):
                raise VerificationFailure("stdout_mismatch")
            evidence.append({"kind": "stdout", "sha256": stdout})
        for entry in entries:
            output = inspect_output(case, entry, platform_checks=False)
            if entry.kind == "junit" and not output["tests"]:
                raise VerificationFailure("no_executed_tests")
            require_passing(output)
            evidence.append(output)
        _capture(root, case, evidence, wanted, saved)
    controls = (
        _controls(
            root, original, generated, check, limit, subject, expected, executable
        )
        if subject
        else []
    )
    return executable, stdout, evidence, expected, controls


def _behavior(root, original, generated, check, limit, replay, files):
    behavior = check["behavior"]
    subject = behavior["subject"]
    expected = _subject_digest(subject, replay, files)
    direct = check["argv"][0] == subject_operand(subject)
    executable, observations, controls = None, [], []
    for index, row in enumerate(behavior["cases"]):
        with _case(root, original, generated, limit, helper=check.get("helper")) as (
            case,
            home,
            temporary,
        ):
            _check_subject(case, subject, expected, limit)
            launched, stdout, _ = _invoke(
                root, case, home, temporary, check, limit, stdin=row["stdin"]
            )
            _check_subject(case, subject, expected, limit)
            if executable not in (None, launched) or direct and expected != launched:
                raise VerificationFailure("subject_changed")
            if stdout != digest(row["stdout"].encode()):
                raise VerificationFailure("behavior_mismatch")
            executable = launched
            observations.append({"exit_code": 0, "stdout_sha256": stdout})
        if not direct:
            controls.extend(
                _controls(
                    root,
                    original,
                    generated,
                    check,
                    limit,
                    subject,
                    expected,
                    executable,
                    io_case=(index, row),
                )
            )
    return (
        executable,
        digest(canonical(observations)),
        {"subject_sha256": expected, "cases": observations},
        controls,
    )


def verify(report, root, context_path, limit):
    document = _load(context_path, limit=MAX_CONTEXT)
    checks = []
    details = []
    outputs = []
    binding = digest(canonical(document["verification"]))
    replay = None
    failure = None
    wait_reason = ""
    index = None
    try:
        if not available():
            wait_reason = (
                "Qualify project verification filesystem isolation on this worker."
            )
            raise VerificationFailure("isolation_unavailable")
        if requires_platform_evidence(document["request"]):
            wait_reason = "This project recipe requires qualified platform evidence."
            raise VerificationFailure("platform_unavailable")
        replay_path = report.parent / REPLAY
        status = _setup(replay_path, root, context_path, limit)
        replay = _load(replay_path, limit=MAX_CONTEXT)
        if status or replay["next_downloads"]:
            wait_reason = (
                replay.get("wait_reason")
                or "The sealed project setup could not be replayed offline."
            )
            raise VerificationFailure("setup_replay")
        original = (context_path.parent / "source.tar").read_bytes()
        files = unpack(original)
        require_original_files(root / "source", original)
        generated = _source_outputs(replay, files)
        for index, check in enumerate(document["request"]["checks"]):
            if "behavior" in check:
                executable, stdout, behavior, controls = _behavior(
                    root, original, generated, check, limit, replay, files
                )
                evidence = []
                suite = None
            else:
                executable, stdout, evidence, suite, controls = _ordinary(
                    root,
                    original,
                    generated,
                    check,
                    limit,
                    document["build_outputs"],
                    outputs,
                    replay,
                    files,
                )
                behavior = None
            details.append(evidence)
            checks.append(
                {
                    "check_digest": digest(canonical(check)),
                    "executable_sha256": executable,
                    "exit_code": 0,
                    "stdout_sha256": stdout,
                    "evidence_digest": digest(canonical(evidence)),
                    "evidence_count": len(evidence),
                    "counts": {
                        key: sum(output.get(key, 0) for output in evidence)
                        for key in COUNT_KEYS
                    },
                    "behavior": behavior,
                    "suite_subject_sha256": suite,
                    "controls": controls,
                }
            )
    except VerificationFailure as error:
        failure = {"kind": error.kind, "check": index}
    except (Rejected, ValueError, RuntimeError):
        failure = {"kind": "evidence_rejected", "check": index}
    except OSError as error:
        failure = {"kind": "evidence_rejected", "check": index}
        if error.errno in STORAGE_ERRORS:
            wait_reason = "Project verification exhausted its bounded workspace."
    proof = {
        "schema_version": 1,
        "state": "failed" if failure else "passed",
        "binding_digest": binding,
        "replay_digest": digest(canonical(replay)),
        "checks": checks,
        "build_outputs": [] if failure else outputs,
    }
    if len(canonical(proof)) > MAX_VERIFICATION_PROOF_BYTES:
        raise Rejected("The project verification proof exceeded its bounded envelope.")
    validate_verification_report(proof, binding_digest=binding)
    durable(report.parent / DETAILS, canonical(details))
    durable(
        report,
        canonical({"proof": proof, "wait_reason": wait_reason, "failure": failure}),
    )
    return int(bool(failure))

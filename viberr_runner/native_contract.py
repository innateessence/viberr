"""Shared native metadata contracts; no execution or permission decisions."""

from datetime import datetime, timedelta, timezone
from functools import wraps
import hashlib
import json
import math
import re
from uuid import UUID


class NativeContractError(ValueError):
    pass


PUBLICATION_WINDOW = timedelta(minutes=15)
MAX_TERMINATION_LOCAL_PROCESSES = 1000
MAX_TERMINATION_LOCAL_PROCESS_BYTES = 256
MAX_TERMINATION_LOCAL_LIST_BYTES = 256 * 1024


def checked(operation):
    @wraps(operation)
    def call(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except NativeContractError:
            raise
        except ModuleNotFoundError as exc:
            if exc.name and exc.name.startswith("viberr_executor"):
                raise NativeContractError(
                    "Install viberr-runner[native-runtime] to use executor-backed native metadata."
                ) from None
            raise
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            OSError,
            RecursionError,
        ):
            raise NativeContractError(
                "Native metadata violates its versioned contract."
            ) from None

    return call


ARTIFACT_KINDS = {
    "native_intent",
    "native_agent",
    "native_validation",
    "native_workspace",
    "native_delivery",
    "native_private_fix",
    "native_termination",
}
FACT_KINDS = ARTIFACT_KINDS - {"native_intent"}
WORKSPACE_FIELDS = {
    "repository_id",
    "repository",
    "branch",
    "base_branch",
    "base_revision",
    "tree_sha",
    "commit_sha",
}
FORK_FIELDS = {"repository", "repository_id", "owner_id"}
PROFILE_FIELDS = {
    "schema_version",
    "profile_id",
    "version",
    "image",
    "database_image",
    "dependency_digest",
    "recipe_digest",
    "required_checks",
    "profile_digest",
}
MANIFEST_FIELDS = {
    "schema_version",
    "run_id",
    "operation_id",
    "profile_id",
    "profile_digest",
    "source_digest",
    "context_digest",
    "phase",
    "limits",
    "deadline",
    "network_hosts",
}


def canonical(value):
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise NativeContractError(
            "Native metadata must be finite Unicode JSON."
        ) from None


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def copied(value, limit=65536):
    encoded = canonical(value)
    if len(encoded) > limit:
        raise NativeContractError("Native metadata exceeds its byte limit.")
    return json.loads(encoded)


def fields(value, expected):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise NativeContractError("Native metadata has missing or unknown fields.")


def text(value, limit=2000, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise NativeContractError("Native metadata requires bounded Unicode text.")
    if not empty and not value.strip():
        raise NativeContractError("Native metadata requires nonempty text.")
    try:
        value.encode()
    except UnicodeError:
        raise NativeContractError("Native metadata requires Unicode text.") from None
    return value


def identifier(value):
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise NativeContractError(
            "Native control identities must be canonical UUIDs."
        ) from None
    return value


def sha(value, *, git=False, image=False, empty=False):
    if empty and value == "":
        return value
    pattern = r"[a-f0-9]{40}|[a-f0-9]{64}" if git else r"[a-f0-9]{64}"
    if image:
        pattern = r"sha256:[a-f0-9]{64}"
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise NativeContractError("Native metadata has an invalid content identity.")
    return value


def positive(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise NativeContractError(
            "Native provider identities must be positive integers."
        )
    return value


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError
    except (ValueError, TypeError):
        raise NativeContractError(
            "Native timestamps must include a timezone."
        ) from None
    return parsed


def branch(value):
    text(value, 200)
    if (
        value.startswith(("-", "/"))
        or value.endswith(("/", "."))
        or value in {"@", "HEAD"}
    ):
        raise NativeContractError("Native work requires a valid named branch.")
    if any(part.startswith(".") or part.endswith(".lock") for part in value.split("/")):
        raise NativeContractError("Native branch has a reserved component.")
    if any(part in value for part in ("..", "@{", "//")) or re.search(
        r"[\x00-\x20\x7f~^:?*\[\\]", value
    ):
        raise NativeContractError("Native branch has invalid characters.")
    return value


def checkout_branch(value):
    name = branch(value)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", name) is None:
        raise NativeContractError("Invalid checkout branch.")
    return name


def repository(value):
    text(value, 201)
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value) is None:
        raise NativeContractError("Native delivery requires a GitHub repository name.")
    if any(part in {".", ".."} for part in value.split("/")):
        raise NativeContractError("Native repository name is invalid.")
    return value


def validate_fork(value, *, upstream_id, upstream_repository, unresolved=False):
    fields(value, FORK_FIELDS)
    name = repository(value["repository"])
    if name.casefold() == upstream_repository.casefold():
        raise NativeContractError("The fork must differ from its upstream repository.")
    if unresolved and value["repository_id"] is None and value["owner_id"] is None:
        return value
    positive(value["repository_id"])
    positive(value["owner_id"])
    if value["repository_id"] == upstream_id:
        raise NativeContractError("The fork must have a distinct repository identity.")
    return value


def criteria(value):
    if not isinstance(value, list) or len(value) > 64:
        raise NativeContractError("Use at most64 acceptance criteria.")
    for entry in value:
        text(entry, 4000)
    if sum(len(entry.encode()) for entry in value) > 65536:
        raise NativeContractError("Acceptance criteria exceed64 KiB.")
    return value


def account(value):
    fields(value, {"backend", "credential_id", "credential_version", "model"})
    text(value["backend"], 100)
    text(value["model"], 200)
    positive(value["credential_id"])
    positive(value["credential_version"])


@checked
def profile_reference(profile):
    data = profile.data()
    value = {key: data[key] for key in PROFILE_FIELDS - {"profile_digest"}}
    value["profile_digest"] = profile.digest
    profile_from_reference(value)
    return copied(value)


@checked
def profile_from_reference(value):
    from viberr_executor.validation_profile import ValidationProfile

    fields(value, PROFILE_FIELDS)
    try:
        profile = ValidationProfile(
            image=value["image"],
            database_image=value["database_image"],
            dependency_digest=value["dependency_digest"],
            profile_id=value["profile_id"],
            version=value["version"],
        )
        data = profile.data()
        expected = {key: data[key] for key in PROFILE_FIELDS - {"profile_digest"}}
        expected["profile_digest"] = profile.digest
        if canonical(expected) != canonical(value):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise NativeContractError(
            "Validation reference differs from the installed trusted recipe."
        ) from None
    return profile


@checked
def validate_context(value):
    expected = {
        "schema_version",
        "execution_kind",
        "run_id",
        "source",
        "repository",
        "source_digest",
        "policy_digest",
        "account",
        "validation_profile",
        "runtime_binding_digest",
        "fetched_at",
        "acceptance_criteria",
    }
    if isinstance(value, dict) and "factory" in value:
        expected.add("factory")
        if "factory_generation" in value:
            expected.add("factory_generation")
    fields(value, expected)
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != 2
        or value["execution_kind"] != "native"
    ):
        raise NativeContractError("Supply a version2 native context.")
    identifier(value["run_id"])
    if not isinstance(value["source"], dict):
        raise NativeContractError("Native context requires a frozen source snapshot.")
    selected = value["repository"]
    expected_repository = {
        "repository_id",
        "repository",
        "repository_url",
        "base_branch",
        "base_revision",
        "base_tree_sha",
        "branch",
    }
    has_fork = isinstance(selected, dict) and "fork" in selected
    fields(selected, expected_repository | ({"fork"} if has_fork else set()))
    positive(selected["repository_id"])
    repository(selected["repository"])
    if has_fork:
        validate_fork(
            selected["fork"],
            upstream_id=selected["repository_id"],
            upstream_repository=selected["repository"],
        )
    if selected["repository_url"] != f"https://github.com/{selected['repository']}.git":
        raise NativeContractError(
            "Native repository URL differs from its canonical name."
        )
    branch(selected["base_branch"])
    branch(selected["branch"])
    if selected["branch"] == selected["base_branch"]:
        raise NativeContractError("Native work cannot update its base directly.")
    sha(selected["base_revision"], git=True)
    sha(selected["base_tree_sha"], git=True)
    for key in ("source_digest", "policy_digest", "runtime_binding_digest"):
        sha(value[key])
    account(value["account"])
    profile_from_reference(value["validation_profile"])
    timestamp(value["fetched_at"])
    criteria(value["acceptance_criteria"])
    if "factory" in value:
        from .factory_roles import validate_context as validate_factory_context

        validate_factory_context(
            value["factory"],
            value["runtime_binding_digest"],
            project_setup=value["factory"].get("project_setup_version") == 1,
        )
    if "factory_generation" in value:
        validate_factory_generation(value["factory_generation"])
    return copied(value, 4 * 1024 * 1024)


@checked
def context_document(
    *,
    run_id,
    source,
    repository,
    source_digest,
    policy_digest,
    account,
    validation_profile,
    runtime_binding_digest,
    acceptance_criteria,
    fetched_at=None,
    factory=None,
    factory_generation=None,
):
    return validate_context(
        {
            "schema_version": 2,
            "execution_kind": "native",
            "run_id": run_id,
            "source": source,
            "repository": repository,
            "source_digest": source_digest,
            "policy_digest": policy_digest,
            "account": account,
            "validation_profile": (
                profile_reference(validation_profile)
                if hasattr(validation_profile, "data")
                else validation_profile
            ),
            "runtime_binding_digest": runtime_binding_digest,
            "fetched_at": fetched_at or datetime.now(timezone.utc).isoformat(),
            "acceptance_criteria": acceptance_criteria,
            **({"factory": factory} if factory is not None else {}),
            **(
                {"factory_generation": factory_generation}
                if factory_generation is not None
                else {}
            ),
        }
    )


def validate_factory_generation(value):
    fields(
        value,
        {
            "previous_context_id",
            "previous_context_digest",
            "previous_workspace_id",
            "attempt",
            "old_base",
            "new_base",
            "reason",
        },
    )
    identifier(value["previous_context_id"])
    identifier(value["previous_workspace_id"])
    sha(value["previous_context_digest"])
    for key in ("old_base", "new_base"):
        sha(value[key], git=True)
    if (
        type(value["attempt"]) is not int
        or not 1 <= value["attempt"] <= 2
        or value["reason"] != "base_update"
        or value["old_base"] == value["new_base"]
    ):
        raise NativeContractError(
            "Factory base refresh requires a bounded new base generation."
        )
    return value


@checked
def validate_plan(value):
    expected = {
        "schema_version",
        "execution_kind",
        "context_id",
        "context_digest",
        "problem",
        "approach",
        "acceptance_criteria",
    }
    if isinstance(value, dict) and "factory_specification_id" in value:
        expected.update({"factory_specification_id", "factory_specification_digest"})
    fields(value, expected)
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != 2
        or value["execution_kind"] != "native"
    ):
        raise NativeContractError("Supply a version2 native plan.")
    identifier(value["context_id"])
    sha(value["context_digest"])
    text(value["problem"], 2000)
    text(value["approach"], 20000)
    criteria(value["acceptance_criteria"])
    if "factory_specification_id" in value:
        identifier(value["factory_specification_id"])
        sha(value["factory_specification_digest"])
    return copied(value, 256 * 1024)


@checked
def plan_document(
    *,
    context_id,
    context_digest,
    problem,
    approach,
    acceptance_criteria,
    factory_specification=None,
):
    return validate_plan(
        {
            "schema_version": 2,
            "execution_kind": "native",
            "context_id": context_id,
            "context_digest": context_digest,
            "problem": problem,
            "approach": approach,
            "acceptance_criteria": acceptance_criteria,
            **(
                {
                    "factory_specification_id": factory_specification["id"],
                    "factory_specification_digest": factory_specification["digest"],
                }
                if factory_specification is not None
                else {}
            ),
        }
    )


@checked
def validate_workspace(value):
    has_fork = isinstance(value, dict) and "fork" in value
    fields(value, WORKSPACE_FIELDS | ({"fork"} if has_fork else set()))
    positive(value["repository_id"])
    repository(value["repository"])
    if has_fork:
        validate_fork(
            value["fork"],
            upstream_id=value["repository_id"],
            upstream_repository=value["repository"],
        )
    branch(value["branch"])
    branch(value["base_branch"])
    if value["branch"] == value["base_branch"]:
        raise NativeContractError("Native work cannot publish to its base.")
    for key in ("base_revision", "tree_sha", "commit_sha"):
        sha(value[key], git=True)
    return value


def workspace_identity(value):
    validate_workspace(value)
    identity = {key: value[key] for key in WORKSPACE_FIELDS - {"repository"}}
    if "fork" in value:
        identity["fork"] = dict(value["fork"])
    return identity


@checked
def manifest(value):
    from viberr_executor.contracts import Limits, VISUAL_REVIEW_PROFILES

    optional = (
        {"visual_inputs_digest"}
        if isinstance(value, dict) and "visual_inputs_digest" in value
        else set()
    )
    fields(value, MANIFEST_FIELDS | optional)
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise NativeContractError("Unsupported native manifest.")
    for key in ("run_id", "operation_id"):
        identifier(value[key])
    for key in ("profile_digest", "source_digest", "context_digest"):
        sha(value[key])
    text(value["profile_id"], 100)
    if value["phase"] not in {"agent", "validation", "setup"}:
        raise NativeContractError("Unknown native execution phase.")
    if "visual_inputs_digest" in value:
        if (
            value["phase"] != "agent"
            or value["profile_id"] not in VISUAL_REVIEW_PROFILES
        ):
            raise NativeContractError(
                "Only factory visual reviewer manifests may bind visual inputs."
            )
        sha(value["visual_inputs_digest"])
    Limits.parse(value["limits"])
    timestamp(value["deadline"])
    hosts = value["network_hosts"]
    if not isinstance(hosts, list) or len(hosts) > 64 or len(set(hosts)) != len(hosts):
        raise NativeContractError("Native network hosts must be a bounded unique list.")
    for host in hosts:
        text(host, 253)
    return value


@checked
def intent_document(kind, *, context_id, context_digest, policy_digest, attempt, data):
    return validate_intent(
        {
            "schema_version": 1,
            "kind": kind,
            "context_id": context_id,
            "context_digest": context_digest,
            "policy_digest": policy_digest,
            "attempt": attempt,
            "data": data,
        }
    )


@checked
def agent_intent(
    *,
    context_id,
    context_digest,
    policy_digest,
    attempt,
    session,
    workspace_id=None,
    factory=None,
):
    data = {
        "session": session.to_data() if hasattr(session, "to_data") else session,
        "workspace_id": workspace_id,
        **({"factory": factory} if factory is not None else {}),
    }
    return intent_document(
        "agent",
        context_id=context_id,
        context_digest=context_digest,
        policy_digest=policy_digest,
        attempt=attempt,
        data=data,
    )


@checked
def validation_intent(
    *,
    context_id,
    context_digest,
    policy_digest,
    attempt,
    session,
    workspace_id,
    provenance=None,
):
    from .native_validation import ValidationRunner

    ValidationRunner.checked(session)
    data = copied(
        {
            key: value
            for key, value in session.items()
            if key
            not in {
                "automatic_plan",
                "build_outputs",
                "scoped_tool_count",
                "project_context",
            }
        }
    )
    data["profile"] = profile_reference(profile_from_data(data["profile"]))
    data["workspace_id"] = workspace_id
    data["provenance"] = provenance
    return intent_document(
        "validation",
        context_id=context_id,
        context_digest=context_digest,
        policy_digest=policy_digest,
        attempt=attempt,
        data=data,
    )


def profile_from_data(value):
    from viberr_executor.validation_profile import ValidationProfile

    return ValidationProfile.parse(value)


@checked
def dependency_intent(
    *, context_id, context_digest, policy_digest, attempt, request, workspace_id
):
    data = copied(request)
    data["validation_profile"] = profile_reference(
        profile_from_data(data["validation_profile"])
    )
    data["workspace_id"] = workspace_id
    return intent_document(
        "dependency",
        context_id=context_id,
        context_digest=context_digest,
        policy_digest=policy_digest,
        attempt=attempt,
        data=data,
    )


@checked
def delivery_intent(
    *,
    context_id,
    context_digest,
    policy_digest,
    attempt,
    publication_id,
    stage,
    workspace_id,
    workspace,
):
    data = {
        "publication_id": publication_id,
        "stage": stage,
        "workspace_id": workspace_id,
        "workspace": workspace,
    }
    return intent_document(
        "delivery",
        context_id=context_id,
        context_digest=context_digest,
        policy_digest=policy_digest,
        attempt=attempt,
        data=data,
    )


def _validate_intent_envelope(value):
    fields(
        value,
        {
            "schema_version",
            "kind",
            "context_id",
            "context_digest",
            "policy_digest",
            "attempt",
            "data",
        },
    )
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise NativeContractError("Unsupported native intent.")
    identifier(value["context_id"])
    sha(value["context_digest"])
    sha(value["policy_digest"])
    if type(value["attempt"]) is not int or not 0 <= value["attempt"] <= 2:
        raise NativeContractError("Native work permits at most2 repairs.")


@checked
def validate_intent(value):
    _validate_intent_envelope(value)
    data = value["data"]
    kind = value["kind"]
    if kind == "agent":
        from .native_sessions import NativeSession

        expected = {"session", "workspace_id"}
        if isinstance(data, dict) and "factory" in data:
            from .factory_contract import validate_role_intent

            validate_role_intent(data["factory"])
            expected.add("factory")
        fields(data, expected)
        session = NativeSession.from_data(data["session"])
        account(session.account)
        if session.account["backend"] != session.adapter:
            raise NativeContractError(
                "Native session backend differs from its account."
            )
        manifest(session.manifest)
        if session.manifest["phase"] != "agent":
            raise NativeContractError("Native agent intent requires the agent phase.")
        role = data.get("factory", {}).get("role", "")
        if "visual_inputs_digest" in session.manifest and session.manifest[
            "profile_id"
        ] not in {f"factory-{role}", f"automatic-{role}"}:
            raise NativeContractError(
                "Visual inputs require an owned factory visual reviewer."
            )
        if data["workspace_id"] is not None:
            identifier(data["workspace_id"])
    elif kind == "validation":
        validate_validation_session(data)
    elif kind == "dependency":
        validate_dependency_request(data)
    elif kind == "delivery":
        fields(data, {"publication_id", "stage", "workspace_id", "workspace"})
        identifier(data["publication_id"])
        identifier(data["workspace_id"])
        if data["stage"] not in {"push", "create_pr"}:
            raise NativeContractError("Unknown native publication stage.")
        validate_workspace(data["workspace"])
    else:
        raise NativeContractError("Unknown native intent kind.")
    return copied(value)


def validate_validation_session(data):
    profile = profile_from_reference(data["profile"])
    automatic_fields = set()
    if profile.is_automatic:
        automatic_fields = (
            {"project_setup", "project_setup_certificate", "purpose"}
            if profile.version == 2
            else {"automatic", "purpose"}
        )
    fields(
        data,
        {
            "schema_version",
            "run_id",
            "attempt_id",
            "profile",
            "profile_digest",
            "tree_sha",
            "source_digest",
            "operations",
            "workspace_id",
            "provenance",
        }
        | automatic_fields,
    )
    identifier(data["workspace_id"])
    complete = {
        key: entry
        for key, entry in data.items()
        if key not in {"workspace_id", "provenance"}
    }
    complete["profile"] = profile.data()
    from .native_validation import ValidationRunner

    entries = ValidationRunner.checked(complete, metadata_only=True)
    deadlines = set()
    for entry in entries:
        manifest(entry["manifest"])
        deadlines.add(entry["manifest"]["deadline"])
    if len(deadlines) != 1:
        raise NativeContractError("Validation commands must share the frozen deadline.")
    if data["provenance"] is not None:
        from viberr_executor.validation_profile import validate_dependency_provenance

        validate_dependency_provenance(
            data["provenance"],
            profile_from_reference(data["profile"]),
            run_id=data["run_id"],
        )


def validate_dependency_request(data):
    from viberr_executor.contracts import Limits
    from viberr_executor.validation_profile import PACKAGE_HOSTS

    fields(
        data,
        {
            "schema_version",
            "run_id",
            "build_id",
            "source_digest",
            "setup_profile_id",
            "validation_profile",
            "limits",
            "deadline",
            "network_hosts",
            "workspace_id",
        },
    )
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise NativeContractError("Unsupported dependency request.")
    for key in ("run_id", "build_id", "workspace_id"):
        identifier(data[key])
    sha(data["source_digest"])
    selected = profile_from_reference(data["validation_profile"])
    if data["setup_profile_id"] != selected.setup_profile().profile_id or data[
        "network_hosts"
    ] != list(PACKAGE_HOSTS):
        raise NativeContractError(
            "Dependency build differs from the fixed setup recipe."
        )
    Limits.parse(data["limits"])
    timestamp(data["deadline"])


def intent_operations(value):
    validate_intent(value)
    data = value["data"]
    if value["kind"] == "agent":
        operations = [data["session"]["manifest"]["operation_id"]]
        correction = data.get("factory", {}).get("setup_correction")
        if correction:
            operations.append(correction["operation_id"])
        return operations
    if value["kind"] == "validation":
        return [entry["manifest"]["operation_id"] for entry in data["operations"]]
    if value["kind"] == "dependency":
        return [data["build_id"]]
    return []


@checked
def validate_execution_identity(value):
    fields(
        value,
        {"runtime", "protocol_version", "instance_id", "worker_boot", "binding_digest"},
    )
    if (
        value["runtime"] not in {"compose-slot-v2", "compact-worker-v1"}
        or type(value["protocol_version"]) is not int
        or value["protocol_version"] != 2
    ):
        raise NativeContractError(
            "Native execution identity requires the Docker worker protocol."
        )
    identifier(value["instance_id"])
    identifier(value["worker_boot"])
    sha(value["binding_digest"])
    return value


@checked
def receipt_summary(observed):
    if (
        observed.get("state") != "exited"
        or observed.get("descendants_terminated") is not True
    ):
        raise NativeContractError("Native termination remains unconfirmed.")
    result = observed.get("result")
    if not isinstance(result, dict):
        raise NativeContractError("Native operation has no protected result.")
    if result.get("terminated") is not True:
        raise NativeContractError("Protected native termination is unconfirmed.")
    identifier(observed.get("operation_id"))
    if result.get("operation_id") != observed["operation_id"]:
        raise NativeContractError("Protected result operation differs from its status.")
    identifier(result.get("run_id"))
    identity = validate_execution_identity(observed.get("execution_identity"))
    if identity != result.get("execution_identity") or identity[
        "worker_boot"
    ] != observed.get("worker_boot"):
        raise NativeContractError(
            "Protected result differs from the observed worker boot."
        )
    artifact = result.get("artifact") or {}
    value = {
        "schema_version": 2,
        "execution_identity": identity,
        "operation_id": observed["operation_id"],
        "run_id": result["run_id"],
        "state": "exited",
        "descendants_terminated": True,
        "receipt_digest": digest(result),
        "exit_code": result.get("exit_code"),
        "timed_out": result.get("timed_out", False),
        "canceled": result.get("canceled", False),
        "log_truncated": result.get("log_truncated", False),
        "started_at": result.get("started_at"),
        "ended_at": result.get("ended_at"),
        "log_digest": result.get("log_digest", ""),
        "source_digest": artifact.get("source_digest", ""),
        "export_digest": artifact.get("result_digest", ""),
        "inventory_digest": digest(artifact) if artifact else "",
        "error": bool(result.get("error") or result.get("export_error")),
    }
    if isinstance(result.get("automatic_checks"), dict):
        value["automatic_checks_digest"] = digest(result["automatic_checks"])
    if isinstance(result.get("project_verification"), dict):
        value["project_verification_digest"] = digest(result["project_verification"])
    if "project_setup_resource_limit" in result:
        value["project_setup_resource_limit"] = result["project_setup_resource_limit"]
    build = result.get("dynamic_build")
    if isinstance(build, dict) and "plan_digest" in build:
        value["build_plan_digest"] = build["plan_digest"]
    validate_receipt(value)
    return value


@checked
def validate_receipt(value, *, project_failure=False):
    resource = {"project_setup_resource_limit"} & value.keys()
    build_fields = {
        "automatic_checks_digest",
        "build_plan_digest",
        "project_verification_digest",
    } & value.keys()
    if project_failure and "project_failure_kind" in value:
        build_fields.add("project_failure_kind")
        text(value["project_failure_kind"], 50)
    fields(
        value,
        {
            "schema_version",
            "execution_identity",
            "operation_id",
            "run_id",
            "state",
            "descendants_terminated",
            "receipt_digest",
            "exit_code",
            "timed_out",
            "canceled",
            "log_truncated",
            "started_at",
            "ended_at",
            "log_digest",
            "source_digest",
            "export_digest",
            "inventory_digest",
            "error",
        }
        | build_fields
        | resource,
    )
    if resource:
        from viberr_executor.project_setup import SETUP_RESOURCE_LIMITS

        if value["project_setup_resource_limit"] not in SETUP_RESOURCE_LIMITS:
            raise NativeContractError(
                "Native receipt has an invalid setup resource limit."
            )
    if type(value["schema_version"]) is not int or value["schema_version"] != 2:
        raise NativeContractError(
            "Native receipts require protected worker identities."
        )
    validate_execution_identity(value["execution_identity"])
    identifier(value["operation_id"])
    identifier(value["run_id"])
    if value["state"] != "exited" or value["descendants_terminated"] is not True:
        raise NativeContractError("Native receipt is not terminal.")
    sha(value["receipt_digest"])
    for key in build_fields - {"project_failure_kind"}:
        sha(value[key])
    for key in ("log_digest", "source_digest", "export_digest", "inventory_digest"):
        sha(value[key], empty=True)
    for key in ("timed_out", "canceled", "log_truncated", "error"):
        if type(value[key]) is not bool:
            raise NativeContractError("Native receipt flags must be booleans.")
    if value["exit_code"] is not None and type(value["exit_code"]) is not int:
        raise NativeContractError("Native exit code must be an actual integer.")
    for key in ("started_at", "ended_at"):
        entry = value[key]
        if entry is not None and (
            type(entry) not in {int, float} or not math.isfinite(entry) or entry <= 0
        ):
            raise NativeContractError(
                "Native receipt timestamps must be finite and positive."
            )
    if (
        value["started_at"] is not None
        and value["ended_at"] is not None
        and value["started_at"] > value["ended_at"]
    ):
        raise NativeContractError("Native receipt timestamps are unordered.")
    return value


def receipt_passed(value):
    validate_receipt(value)
    return (
        value["exit_code"] == 0
        and type(value["exit_code"]) is int
        and not any(
            value[key] for key in ("timed_out", "canceled", "log_truncated", "error")
        )
        and all(
            value[key]
            for key in (
                "started_at",
                "ended_at",
                "log_digest",
                "source_digest",
                "export_digest",
                "inventory_digest",
            )
        )
    )


@checked
def agent_result(
    *,
    intent_id,
    session,
    outcome,
    observed,
    report_digest=None,
    review_report=None,
    project_setup_digest=None,
):
    selected = session.to_data() if hasattr(session, "to_data") else session
    result = outcome["result"]
    if observed.get("operation_id") != selected["manifest"][
        "operation_id"
    ] or canonical(observed.get("result")) != canonical(result):
        raise NativeContractError(
            "Agent outcome differs from its terminal container status."
        )
    receipt = receipt_summary(observed)
    if receipt["execution_identity"] != selected["execution_identity"]:
        raise NativeContractError(
            "Agent result differs from its prepared worker identity."
        )
    artifact = outcome["artifact"]
    if canonical(artifact) != canonical(result.get("artifact")):
        raise NativeContractError("Agent export differs from its protected result.")
    if hashlib.sha256(outcome["source"]).hexdigest() != artifact["result_digest"]:
        raise NativeContractError(
            "Agent export bytes differ from its protected digest."
        )
    usage = [
        {"name": name, "value": amount, "unit": outcome.get("usage_unit", "")}
        for name, amount in outcome.get("usage", {}).items()
    ]
    value = {
        "schema_version": 1,
        "intent_id": intent_id,
        "receipt": receipt,
        "successful": outcome["successful"],
        "session_id": outcome["session_id"],
        "agent_version": outcome["agent_version"],
        "usage": usage,
    }
    if report_digest is not None:
        value["report_digest"] = report_digest
    if review_report is not None:
        value["review_report"] = review_report
    if project_setup_digest is not None:
        value["project_setup_digest"] = project_setup_digest
    return validate_native_artifact("native_agent", value)


@checked
def validation_result(*, intent_id, session, operations, provenance=None, result=None):
    profile = profile_from_data(session["profile"])
    by_id = {value["operation_id"]: value for value in operations}
    checks = [
        {
            "id": entry["id"],
            "receipt": receipt_summary(by_id[entry["manifest"]["operation_id"]]),
        }
        for entry in session["operations"]
    ]
    passed = all(receipt_passed(entry["receipt"]) for entry in checks)
    value = {
        "schema_version": 1,
        "intent_id": intent_id,
        "run_id": session["run_id"],
        "tree_sha": session["tree_sha"],
        "source_digest": session["source_digest"],
        "profile": profile_reference(profile),
        "checks": checks,
        "state": "passed" if passed else "failed",
        "provenance": provenance,
    }
    if profile.is_automatic:
        from .native_validation import ValidationRunner

        ValidationRunner.checked(session)
        if not isinstance(result, dict) or result.get("state") not in {
            "passed",
            "failed",
            "waiting",
        }:
            raise NativeContractError(
                "Automatic validation requires a terminal verified SDK outcome."
            )
        if profile.version == 2:
            value["project_setup"] = session["project_setup"]
            certificate = session["project_setup_certificate"]
            if "project_setup_observation" in certificate:
                value["project_setup_observation"] = certificate[
                    "project_setup_observation"
                ]
            manifest = session["operations"][0]["manifest"]
            observed = by_id[manifest["operation_id"]]
            if "project_verification" in result:
                report = observed["result"].get("project_verification")
                if report != result["project_verification"]:
                    raise NativeContractError(
                        "Project verification differs from its protected worker result."
                    )
                value["project_verification"] = report
            if "project_diagnostic" in result:
                from .project_validation import (
                    FAILURE_REASONS,
                    VERIFICATION_HOLDS,
                    verification_failure_kind,
                    verify_observation,
                )

                if result["state"] != "failed" or "project_verification" not in value:
                    raise NativeContractError(
                        "Project diagnostics require a failed worker verification."
                    )
                report = verify_observation(
                    observed, manifest, session, profile.executor_profiles()[0]
                )
                failure = verification_failure_kind(observed["result"], report)
                if (
                    failure is None
                    or failure in VERIFICATION_HOLDS
                    or observed["result"].get("wait_reason")
                    or result["project_diagnostic"] != FAILURE_REASONS[failure]
                ):
                    raise NativeContractError(
                        "Project diagnostic differs from its protected worker failure."
                    )
                # Existing preparations must reproduce unacknowledged results.
                if "project_setup_observation" in certificate:
                    value["project_diagnostic"] = FAILURE_REASONS[failure]
                    checks[0]["receipt"]["project_failure_kind"] = failure
        else:
            value["automatic"] = session["automatic"]
        value["purpose"] = session["purpose"]
        value["state"] = result["state"]
        passed = value["state"] == "passed"
        if "automatic_checks" in result:
            operation = session["operations"][-1]["manifest"]["operation_id"]
            report = by_id[operation]["result"].get("automatic_checks")
            if report != result["automatic_checks"]:
                raise NativeContractError(
                    "Automatic evidence differs from its protected worker result."
                )
            value["automatic_checks"] = report
        if result.get("automatic_blocker"):
            value["automatic_blocker"] = result["automatic_blocker"]
    if passed and (
        not isinstance(result, dict)
        or result.get("state") != "passed"
        or result.get("validation") != _passing_validation_evidence(value)
    ):
        raise NativeContractError(
            "Passing validation requires the verified SDK outcome."
        )
    return validate_native_artifact("native_validation", value)


def validate_factory_paths(paths):
    if not isinstance(paths, list) or not paths or len(paths) > 10000:
        raise NativeContractError("Record a bounded nonempty factory path inventory.")
    for path in paths:
        text(path, 4096)
        if "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
            raise NativeContractError("Factory paths must be canonical relative paths.")
    if paths != sorted(set(paths)):
        raise NativeContractError("Factory paths must be sorted and unique.")
    return paths


@checked
def workspace_record(
    *,
    context_id,
    context_digest,
    attempt,
    agent_intent_id,
    workspace,
    source_digest,
    export_digest,
    requirements_digest,
    factory_paths=None,
    factory_visual_paths=None,
    factory_platforms=None,
    review_plan=None,
    missing_automatic_inputs=None,
):
    inventory = {} if factory_paths is None else {"factory_paths": factory_paths}
    if factory_visual_paths is not None:
        inventory["factory_visual_paths"] = factory_visual_paths
    if factory_platforms is not None:
        inventory["factory_platforms"] = factory_platforms
    if review_plan is not None:
        inventory["review_plan"] = review_plan
    if missing_automatic_inputs is not None:
        inventory["missing_automatic_inputs"] = missing_automatic_inputs
    return validate_native_artifact(
        "native_workspace",
        {
            "schema_version": 1,
            "context_id": context_id,
            "context_digest": context_digest,
            "attempt": attempt,
            "agent_intent_id": agent_intent_id,
            "workspace": workspace,
            "source_digest": source_digest,
            "export_digest": export_digest,
            "requirements_digest": requirements_digest,
            **inventory,
        },
    )


@checked
def delivery_record(
    *,
    intent_ids,
    workspace_id,
    publication_id,
    workspace,
    pushed_sha,
    pull_request=None,
):
    return validate_native_artifact(
        "native_delivery",
        {
            "schema_version": 1,
            "intent_ids": intent_ids,
            "workspace_id": workspace_id,
            "publication_id": publication_id,
            "workspace": workspace,
            "pushed_sha": pushed_sha,
            "pull_request": pull_request,
        },
    )


def pull(value, workspace=None):
    fields(value, {"repository_id", "number", "url", "base", "head", "head_sha"})
    positive(value["repository_id"])
    positive(value["number"])
    branch(value["base"])
    branch(value["head"])
    sha(value["head_sha"], git=True)
    text(value["url"], 500)
    if workspace is not None:
        expected = {
            "repository_id": workspace["repository_id"],
            "base": workspace["base_branch"],
            "head": workspace["branch"],
            "head_sha": workspace["commit_sha"],
            "url": f"https://github.com/{workspace['repository']}/pull/{value['number']}",
        }
        if any(value[key] != entry for key, entry in expected.items()):
            raise NativeContractError("Native pull request differs from its workspace.")
    return value


def unique_ids(value):
    if not isinstance(value, list) or len(value) > 128:
        raise NativeContractError("Native identity lists must be bounded.")
    for entry in value:
        identifier(entry)
    if len(set(value)) != len(value):
        raise NativeContractError("Native identities must be unique.")


@checked
def termination_record(
    *,
    intent_ids,
    operations,
    local_processes,
    publications,
    builds=(),
    project_setup_blocker=None,
):
    if isinstance(local_processes, dict):
        local_processes = [
            {
                "operation_id": key,
                "boot_id": entry["boot"],
                "pid": entry.get("pid"),
                "start": entry.get("start"),
                "status": entry["status"],
                "returncode": entry.get("returncode"),
            }
            for key, entry in local_processes.items()
        ]
    return validate_native_artifact(
        "native_termination",
        {
            "schema_version": 1,
            "intent_ids": sorted(intent_ids),
            "operations": sorted(
                [receipt_summary(entry) for entry in operations],
                key=lambda entry: entry["operation_id"],
            ),
            "local_processes": local_processes,
            "publications": publications,
            "builds": list(builds),
            **(
                {"project_setup_blocker": project_setup_blocker}
                if project_setup_blocker
                else {}
            ),
        },
    )


@checked
def validate_automatic_result(value):
    from viberr_executor.automatic_evidence import parse_report, validate_report

    from .native_automatic import automatic_binding

    binding = automatic_binding(value["automatic"], value["tree_sha"])
    setup, verification = (entry["receipt"] for entry in value["checks"])
    if any(
        receipt["execution_identity"] != binding["execution_identity"]
        for receipt in (setup, verification)
    ):
        raise NativeContractError("Automatic receipts belong to another worker boot.")
    report = value.get("automatic_checks")
    if report is not None or value["state"] == "passed":
        validator = validate_report if value["state"] == "passed" else parse_report
        validator(
            report,
            source_digest=value["source_digest"],
            plan_digest=binding["plan_digest"],
        )
        if (
            report["state"] != value["state"]
            or verification.get("automatic_checks_digest") != digest(report)
            or setup.get("build_plan_digest") != binding["plan_digest"]
        ):
            raise NativeContractError(
                "Automatic check evidence differs from its protected setup and verification receipts."
            )
    if "automatic_blocker" in value:
        if value["state"] == "passed":
            raise NativeContractError("Passing Automatic checks cannot have a blocker.")
        text(value["automatic_blocker"], 500)


@checked
def validate_project_result(value):
    from viberr_executor.project_setup import (
        validate_verification_report,
        verified_inputs_digest,
    )

    from .project_setup import validate_project_setup_observation
    from .project_validation import (
        FAILURE_REASONS,
        VERIFICATION_FIELDS,
        VERIFICATION_HOLDS,
        verification_binding,
    )

    binding = verification_binding(
        value["project_setup"], tree_sha=value["tree_sha"], purpose=value["purpose"]
    )
    if "project_setup_observation" in value:
        observation = validate_project_setup_observation(
            value["project_setup_observation"]
        )
        if (observation["verified_inputs"] == 0) != (
            binding["inputs_digest"] == verified_inputs_digest([])
        ):
            raise NativeContractError(
                "Project setup counts differ from the verified input binding."
            )
    [check] = value["checks"]
    receipt = check["receipt"]
    if (
        receipt["execution_identity"] != binding["execution_identity"]
        or receipt["operation_id"] == binding["setup_operation_id"]
    ):
        raise NativeContractError(
            "Project verification differs from its worker or setup operation."
        )
    report = value.get("project_verification")
    if report is not None:
        digest_binding = digest({key: binding[key] for key in VERIFICATION_FIELDS})
        validate_verification_report(report, binding_digest=digest_binding)
        if receipt.get("project_verification_digest") != digest(report) or (
            report["build_outputs"] and value["purpose"] != "independent"
        ):
            raise NativeContractError(
                "Project verification is missing its protected report receipt."
            )
    elif "project_verification_digest" in receipt:
        raise NativeContractError("Project verification omitted an observed report.")
    if "project_diagnostic" in value or "project_failure_kind" in receipt:
        failure = receipt.get("project_failure_kind")
        if (
            value["state"] != "failed"
            or not report
            or report["state"] != "failed"
            or type(receipt["exit_code"]) is not int
            or receipt["exit_code"] == 0
            or "automatic_blocker" in value
            or failure not in FAILURE_REASONS
            or failure in VERIFICATION_HOLDS
            or value.get("project_diagnostic") != FAILURE_REASONS[failure]
        ):
            raise NativeContractError(
                "Project diagnostic differs from its protected worker failure."
            )
    if value["state"] == "passed" and (
        not report
        or report["state"] != "passed"
        or not any(check.get("behavior") for check in report["checks"])
        or not receipt_passed(receipt)
    ):
        raise NativeContractError(
            "Project verification requires complete passing worker evidence."
        )
    if "automatic_blocker" in value:
        if value["state"] == "passed":
            raise NativeContractError(
                "Passing project verification cannot have a blocker."
            )
        text(value["automatic_blocker"], 500)


@checked
def validation_evidence(value):
    if not independent_validation(value):
        raise NativeContractError("Builder checks cannot authorize completion.")
    return _passing_validation_evidence(value)


def independent_validation(value):
    from .automatic import is_automatic_profile

    if "purpose" in value or "automatic" in value or "project_setup" in value:
        return value.get("purpose") == "independent"
    return not is_automatic_profile(value.get("profile", {}).get("profile_id"))


def _passing_validation_evidence(value):
    from viberr_executor.validation_profile import AUTOMATIC_PROFILE_ID

    if value["profile"]["profile_id"] == AUTOMATIC_PROFILE_ID:
        if value["profile"]["version"] == 2:
            validate_project_result(value)
        else:
            validate_automatic_result(value)
        if value["state"] != "passed":
            raise NativeContractError(
                "Native delivery requires passing Automatic checks."
            )
    checks = []
    for entry in value["checks"]:
        receipt = entry["receipt"]
        if not receipt_passed(receipt):
            raise NativeContractError("Native delivery requires passing validation.")
        checks.append(
            {
                "id": entry["id"],
                "operation_id": receipt["operation_id"],
                "exit_code": 0,
                "timed_out": False,
                "started_at": datetime.fromtimestamp(
                    receipt["started_at"], timezone.utc
                ).isoformat(),
                "finished_at": datetime.fromtimestamp(
                    receipt["ended_at"], timezone.utc
                ).isoformat(),
                "log_reference": f"executor:{receipt['operation_id']}:logs",
                "log_digest": receipt["log_digest"],
            }
        )
    return {
        "profile_id": value["profile"]["profile_id"],
        "profile_digest": value["profile"]["profile_digest"],
        "image_digest": value["profile"]["image"],
        "tree_sha": value["tree_sha"],
        "checks": checks,
    }


def _validate_validation_result(value, selected):
    automatic_fields = set()
    if selected.is_automatic:
        from .native_validation import automatic_validation_purpose

        if selected.version == 2:
            automatic_fields = {"project_setup", "purpose"} | (
                {
                    "project_setup_observation",
                    "project_verification",
                    "project_diagnostic",
                    "automatic_blocker",
                }
                & value.keys()
            )
        else:
            automatic_fields = {"automatic", "purpose"} | (
                {"automatic_checks", "automatic_blocker"} & value.keys()
            )
        automatic_validation_purpose(value.get("purpose"))
    fields(
        value,
        {
            "schema_version",
            "intent_id",
            "run_id",
            "tree_sha",
            "source_digest",
            "profile",
            "checks",
            "state",
            "provenance",
        }
        | automatic_fields,
    )
    identifier(value["intent_id"])
    identifier(value["run_id"])
    sha(value["tree_sha"], git=True)
    sha(value["source_digest"])
    if not isinstance(value["checks"], list) or [
        entry.get("id") for entry in value["checks"]
    ] != list(selected.check_ids):
        raise NativeContractError(
            "Native validation requires every fixed check in order."
        )
    operations = []
    for entry in value["checks"]:
        fields(entry, {"id", "receipt"})
        validate_receipt(
            entry["receipt"],
            project_failure=selected.is_automatic and selected.version == 2,
        )
        if entry["receipt"]["run_id"] != value["run_id"]:
            raise NativeContractError("Validation receipt belongs to another run.")
        operations.append(entry["receipt"]["operation_id"])
    unique_ids(operations)
    states = (
        {"passed", "failed", "waiting"}
        if selected.is_automatic
        else {"passed", "failed"}
    )
    if value["state"] not in states:
        raise NativeContractError("Native validation must be terminal.")
    if value["state"] == "passed":
        _passing_validation_evidence(value)
    elif selected.is_automatic:
        if selected.version == 2:
            validate_project_result(value)
        else:
            validate_automatic_result(value)


class _RecordedProjectProfile:
    is_automatic = True
    version = 2

    def __init__(self, profile_digest, fixed):
        self.digest = profile_digest
        self.fixed = fixed
        self.check_ids = (fixed.profile_id,)

    def executor_profiles(self):
        return [self.fixed]


def _validate_recorded_project_intent(intent, claimed_profile_digest):
    from viberr_executor.compact_profiles import project_verify_profile
    from viberr_executor.contracts import Limits
    from viberr_executor.validation_profile import (
        AUTOMATIC_PROFILE_ID,
        PROJECT_SETUP_DEPENDENCY_DIGEST,
    )

    from .project_validation import CHECK_ID, checked_session

    _validate_intent_envelope(intent)
    if intent["kind"] != "validation":
        raise NativeContractError("Recorded project intent must be validation.")
    intent_data = intent["data"]
    identifier(intent_data["workspace_id"])
    reference = intent_data["profile"]
    fields(reference, PROFILE_FIELDS)
    archived = {
        "schema_version": 1,
        "profile_id": AUTOMATIC_PROFILE_ID,
        "version": 2,
        "recipe_digest": sha(reference["recipe_digest"]),
        "image": sha(reference["image"], image=True),
        "database_image": "",
        "dependency_digest": PROJECT_SETUP_DEPENDENCY_DIGEST,
        "required_checks": [CHECK_ID],
    }
    [operation] = intent_data["operations"]
    fixed = project_verify_profile(
        archived["image"], Limits.parse(operation["manifest"]["limits"])
    )
    complete = {**archived, "executor_profiles": [fixed.data()]}
    if (
        canonical(reference)
        != canonical({**archived, "profile_digest": claimed_profile_digest})
        or digest(complete) != claimed_profile_digest
        or intent_data["provenance"] is not None
    ):
        raise NativeContractError(
            "Recorded validation differs from its claimed profile."
        )
    profile = _RecordedProjectProfile(claimed_profile_digest, fixed)
    checked_session(
        {
            **{
                key: entry
                for key, entry in intent_data.items()
                if key not in {"workspace_id", "provenance"}
            },
            "profile": complete,
        },
        profile,
        metadata_only=True,
    )
    return profile


@checked
def recorded_project_intent_operations(intent, *, claimed_profile_digest):
    """Read operation IDs from a saved v2 intent for historical termination checks."""
    _validate_recorded_project_intent(intent, claimed_profile_digest)
    return [intent["data"]["operations"][0]["manifest"]["operation_id"]]


@checked
def validate_recorded_project_result(value, *, intent, claimed_profile_digest):
    """Check retained v2 evidence against its original claim and operation limits."""
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise NativeContractError("Supply version1 native metadata.")
    profile = _validate_recorded_project_intent(intent, claimed_profile_digest)
    _validate_validation_result(value, profile)
    certificate = intent["data"]["project_setup_certificate"]
    if value.get("project_setup_observation") != certificate.get(
        "project_setup_observation"
    ):
        raise NativeContractError(
            "Recorded setup counts differ from the setup certificate."
        )
    copied(value)


@checked
def validate_native_artifact(kind, value):
    if kind == "native_intent":
        return validate_intent(value)
    if (
        not isinstance(value, dict)
        or type(value.get("schema_version")) is not int
        or value["schema_version"] != 1
    ):
        raise NativeContractError("Supply version1 native metadata.")
    if kind == "native_private_fix":
        from .private_fix import validate_receipt as validate_private_fix_receipt

        validate_private_fix_receipt(value)
    elif kind == "native_agent":
        fields(
            value,
            {
                "schema_version",
                "intent_id",
                "receipt",
                "successful",
                "session_id",
                "agent_version",
                "usage",
            }
            | (
                {"report_digest", "review_report", "project_setup_digest"}
                & value.keys()
            ),
        )
        identifier(value["intent_id"])
        validate_receipt(value["receipt"])
        if type(value["successful"]) is not bool:
            raise NativeContractError("Native success must be a boolean.")
        text(value["session_id"], empty=not value["successful"])
        text(value["agent_version"], 200)
        if value["successful"] and not receipt_passed(value["receipt"]):
            raise NativeContractError(
                "Agent success requires protected exit/export proof."
            )
        if "report_digest" in value:
            if not value["successful"]:
                raise NativeContractError(
                    "A report digest requires a successful agent result."
                )
            sha(value["report_digest"])
        if "project_setup_digest" in value:
            if (
                not value["successful"]
                or "report_digest" in value
                or "review_report" in value
            ):
                raise NativeContractError(
                    "Project setup requires a successful intake result."
                )
            sha(value["project_setup_digest"])
        if "review_report" in value:
            from .factory_contract import validate_review_report

            report = value["review_report"]
            kind = (
                "batch"
                if isinstance(report, dict) and "summary" in report
                else "synthesis"
            )
            validate_review_report(report, kind)
            if value.get("report_digest") != digest(report):
                raise NativeContractError(
                    "Review report differs from its protected native result."
                )
        if not isinstance(value["usage"], list) or len(value["usage"]) > 64:
            raise NativeContractError("Native usage must be a bounded list.")
        for entry in value["usage"]:
            fields(entry, {"name", "value", "unit"})
            text(entry["name"], 100)
            text(entry["unit"], 100)
            amount = entry["value"]
            if (
                type(amount) not in {int, float}
                or not math.isfinite(amount)
                or amount < 0
            ):
                raise NativeContractError("Native usage requires actual finite values.")
    elif kind == "native_workspace":
        fields(
            value,
            {
                "schema_version",
                "context_id",
                "context_digest",
                "attempt",
                "agent_intent_id",
                "workspace",
                "source_digest",
                "export_digest",
                "requirements_digest",
            }
            | (
                {
                    "factory_paths",
                    "factory_visual_paths",
                    "factory_platforms",
                    "review_plan",
                    "missing_automatic_inputs",
                }
                & value.keys()
            ),
        )
        if "factory_paths" in value:
            validate_factory_paths(value["factory_paths"])
        if "review_plan" in value:
            from .review_batches import validate_review_plan_summary

            summary = value["review_plan"]
            validate_review_plan_summary(summary)
            if "factory_paths" not in value or summary["paths_digest"] != digest(
                value["factory_paths"]
            ):
                raise NativeContractError(
                    "Review plan differs from the inspected workspace path inventory."
                )
        if "factory_visual_paths" in value:
            from .factory_routing import validate_visual_paths

            validate_visual_paths(
                value["factory_visual_paths"], value.get("factory_paths", [])
            )
        if "factory_platforms" in value:
            from .platform_verification import verified_platforms

            verified_platforms(value["factory_platforms"])
            if "factory_visual_paths" not in value:
                raise NativeContractError(
                    "Platform verification requires the inspected factory paths."
                )
        if "missing_automatic_inputs" in value:
            from .automatic import MAX_INPUTS, MAX_PROPOSAL

            paths = validate_factory_paths(value["missing_automatic_inputs"])
            if len(paths) > MAX_INPUTS or len(canonical(paths)) > MAX_PROPOSAL:
                raise NativeContractError(
                    "Bound the missing verification input inventory."
                )
        for key in ("context_id", "agent_intent_id"):
            identifier(value[key])
        for key in (
            "context_digest",
            "source_digest",
            "export_digest",
            "requirements_digest",
        ):
            sha(value[key])
        if type(value["attempt"]) is not int or not 0 <= value["attempt"] <= 2:
            raise NativeContractError("Native work permits at most2 repairs.")
        validate_workspace(value["workspace"])
    elif kind == "native_validation":
        selected = profile_from_reference(value["profile"])
        _validate_validation_result(value, selected)
        if value["provenance"] is not None:
            from viberr_executor.validation_profile import (
                validate_dependency_provenance,
            )

            validate_dependency_provenance(
                value["provenance"], selected, run_id=value["run_id"]
            )
    elif kind == "native_delivery":
        fields(
            value,
            {
                "schema_version",
                "intent_ids",
                "workspace_id",
                "publication_id",
                "workspace",
                "pushed_sha",
                "pull_request",
            },
        )
        unique_ids(value["intent_ids"])
        if not value["intent_ids"]:
            raise NativeContractError("Native delivery requires publication intent.")
        identifier(value["workspace_id"])
        identifier(value["publication_id"])
        validate_workspace(value["workspace"])
        if value["pushed_sha"] != value["workspace"]["commit_sha"]:
            raise NativeContractError(
                "Published ref differs from the inspected commit."
            )
        if value["pull_request"] is not None:
            pull(value["pull_request"], value["workspace"])
    elif kind == "native_termination":
        validate_termination(value)
        result = copied({**value, "local_processes": []})
        result["local_processes"] = copied(
            value["local_processes"], limit=MAX_TERMINATION_LOCAL_LIST_BYTES
        )
        return result
    else:
        raise NativeContractError("Unknown native artifact kind.")
    return copied(value)


@checked
def validate_termination(value):
    fields(
        value,
        {
            "schema_version",
            "intent_ids",
            "operations",
            "local_processes",
            "publications",
            "builds",
        }
        | ({"project_setup_blocker"} if "project_setup_blocker" in value else set()),
    )
    if "project_setup_blocker" in value:
        validate_project_setup_blocker(value["project_setup_blocker"])
    unique_ids(value["intent_ids"])
    if not isinstance(value["operations"], list) or len(value["operations"]) > 128:
        raise NativeContractError("Native termination operations must be bounded.")
    operations = []
    for entry in value["operations"]:
        validate_receipt(entry)
        operations.append(entry["operation_id"])
    unique_ids(operations)
    processes = value["local_processes"]
    if (
        not isinstance(processes, list)
        or len(processes) > MAX_TERMINATION_LOCAL_PROCESSES
    ):
        raise NativeContractError("Native local process list must be bounded.")
    identities = []
    for entry in processes:
        fields(
            entry, {"operation_id", "boot_id", "pid", "start", "status", "returncode"}
        )
        identifier(entry["operation_id"])
        identifier(entry["boot_id"])
        if entry["status"] != "stopped":
            raise NativeContractError(
                "Native local child termination remains unconfirmed."
            )
        for key in ("pid", "start"):
            if entry[key] is not None:
                positive(entry[key])
        if entry["returncode"] is not None and type(entry["returncode"]) is not int:
            raise NativeContractError("Native child exit code must be an integer.")
        if len(canonical(entry)) > MAX_TERMINATION_LOCAL_PROCESS_BYTES:
            raise NativeContractError("Native local child exceeds its byte limit.")
        identities.append(entry["operation_id"])
    if len(set(identities)) != len(identities):
        raise NativeContractError("Native local process identities must be unique.")
    publications = value["publications"]
    if not isinstance(publications, list) or len(publications) > 128:
        raise NativeContractError("Native publication termination must be bounded.")
    for entry in publications:
        fields(
            entry,
            {
                "intent_id",
                "publication_id",
                "stage",
                "state",
                "pushed_sha",
                "pull_request",
            },
        )
        identifier(entry["intent_id"])
        identifier(entry["publication_id"])
        if entry["stage"] not in {"push", "create_pr"} or entry["state"] not in {
            "not_started",
            "known_push",
            "known_pr",
        }:
            raise NativeContractError("Native publication outcome is still ambiguous.")
        sha(entry["pushed_sha"], git=True, empty=True)
        if entry["state"] == "not_started" and (
            entry["pushed_sha"] or entry["pull_request"]
        ):
            raise NativeContractError(
                "Unstarted publication cannot claim external effects."
            )
        if entry["state"] == "known_push" and (
            not entry["pushed_sha"] or entry["pull_request"]
        ):
            raise NativeContractError("Known push requires its observed ref.")
        if entry["state"] == "known_pr":
            pull(entry["pull_request"])
            if entry["pull_request"]["head_sha"] != entry["pushed_sha"]:
                raise NativeContractError("Known PR differs from the observed push.")
    builds = value["builds"]
    if not isinstance(builds, list) or len(builds) > 16:
        raise NativeContractError("Native build termination must be bounded.")
    for entry in builds:
        fields(
            entry,
            {"build_id", "run_id", "state", "resources_terminated", "receipt_digest"},
        )
        identifier(entry["build_id"])
        identifier(entry["run_id"])
        sha(entry["receipt_digest"])
        if (
            entry["state"] not in {"ready", "canceled"}
            or entry["resources_terminated"] is not True
        ):
            raise NativeContractError(
                "Native dependency qualification still owns resources."
            )


@checked
def validate_project_setup_blocker(blocker):
    from viberr_executor.contracts import public_host
    from viberr_executor.project_setup import SETUP_RESOURCE_LIMITS

    if isinstance(blocker, dict) and set(blocker) == {"missing_acquisition_hosts"}:
        hosts = blocker["missing_acquisition_hosts"]
        if (
            not isinstance(hosts, list)
            or not 0 < len(hosts) <= 64
            or not all(map(public_host, hosts))
            or hosts != sorted(set(hosts))
        ):
            raise NativeContractError(
                "An acquisition blocker requires missing public hosts."
            )
        return
    fields(
        blocker,
        {"resource_limit", "operation_id", "receipt_digest", "result_digest", "proof"},
    )
    if blocker["resource_limit"] not in SETUP_RESOURCE_LIMITS:
        raise NativeContractError(
            "A setup resource blocker requires an observed worker limit."
        )
    identifier(blocker["operation_id"])
    sha(blocker["receipt_digest"])
    sha(blocker["result_digest"])
    proof = blocker["proof"]
    fields(proof, {"manifest", "receipt", "presence", "binding"})
    setup = manifest(proof["manifest"])
    receipt = validate_receipt(proof["receipt"])
    presence = proof["presence"]
    binding = proof["binding"]
    fields(binding, {"request_digest", "policy_digest", "context_digest"})
    for checksum in binding.values():
        sha(checksum)
    # Presence seals the worker envelope. The summary digests its result alone.
    expected_presence = {
        "schema_version": 1,
        "operation_id": blocker["operation_id"],
        "run_id": setup["run_id"],
        "instance_id": receipt["execution_identity"]["instance_id"],
        "manifest_digest": digest(setup),
        "state": "exited",
        "resources_terminated": True,
        "receipt_digest": blocker["receipt_digest"],
    }
    if (
        canonical(presence) != canonical(expected_presence)
        or setup["operation_id"] != blocker["operation_id"]
        or receipt["operation_id"] != blocker["operation_id"]
        or receipt["run_id"] != setup["run_id"]
        or receipt["receipt_digest"] != blocker["result_digest"]
        or receipt.get("project_setup_resource_limit") != blocker["resource_limit"]
        or not receipt["exit_code"]
        or any(
            receipt[key] for key in ("timed_out", "canceled", "log_truncated", "error")
        )
        or not receipt["log_digest"]
        or not receipt["started_at"]
        or not receipt["ended_at"]
        or receipt["ended_at"] >= timestamp(setup["deadline"]).timestamp()
        or setup["context_digest"] != binding["context_digest"]
    ):
        raise NativeContractError(
            "Resource hold differs from its failed setup operation receipt."
        )


@checked
def status_document(
    *,
    sequence,
    stage,
    wait_reason="",
    detail="",
    repair_count=0,
    validation_status="not_started",
    session_id="",
    factory_role="",
):
    value = {
        "sequence": sequence,
        "stage": stage,
        "wait_reason": wait_reason,
        "detail": detail,
        "repair_count": repair_count,
        "validation_status": validation_status,
        "session_id": session_id,
    }
    if type(sequence) is not int or not 0 < sequence < 2**63:
        raise NativeContractError("Native status requires a positive sequence.")
    if stage not in {
        "claimed",
        "context",
        "research",
        "planning",
        "implementation",
        "validation",
        "delivery",
        "waiting",
        "intake",
        "specification",
        "build",
        "checks",
        "review",
        "decision",
    }:
        raise NativeContractError("Native status stage is invalid.")
    if factory_role != "":
        from .factory_routing import AGENT_ROLES, factory_progress_stage

        if (
            factory_role not in AGENT_ROLES
            or factory_progress_stage(factory_role) != stage
        ):
            raise NativeContractError(
                "Native status factory role does not match its stage."
            )
        value["factory_role"] = factory_role
    if type(repair_count) is not int or not 0 <= repair_count <= 2:
        raise NativeContractError("Native status repair count exceeds its bound.")
    if validation_status not in {
        "not_started",
        "running",
        "passed",
        "failed",
        "canceled",
        "waiting",
    }:
        raise NativeContractError("Native validation status is invalid.")
    text(wait_reason, 2000, empty=True)
    text(detail, 4000, empty=True)
    text(session_id, 2000, empty=True)
    return copied(value, 8192)

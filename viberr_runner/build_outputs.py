"""Relay optional packages from an acknowledged independent validation."""

from hashlib import sha256
import time

from viberr_executor.build_outputs import (
    BUILD_OUTPUT_CHUNK_BYTES,
    MAX_BUILD_OUTPUT_BYTES,
    BuildOutputError,
    build_output_evidence,
    parse_build_outputs,
)
from viberr_executor.client import (
    ExecutorArtifactRemoved,
    ExecutorNotFound,
    ExecutorUnavailable,
)

from .client import APIError, AmbiguousRequest, AuthenticationError, ConflictError

RELAY_SECONDS = 15


def selected_build_outputs(value, purpose):
    if purpose != "independent" or value is None:
        return ()
    try:
        return parse_build_outputs(value)
    except BuildOutputError:
        return ()


def _read_output(worker, receipt, output, remaining):
    size = output["bytes"]
    signature = output["sha256"]
    content = bytearray()
    for offset in range(0, size, BUILD_OUTPUT_CHUNK_BYTES):
        timeout = remaining()
        if timeout <= 0:
            return None, offset
        limit = min(BUILD_OUTPUT_CHUNK_BYTES, size - offset)
        try:
            chunk = worker.build_output_chunk(
                receipt["operation_id"],
                receipt["run_id"],
                output["path"],
                offset,
                limit,
                timeout=timeout,
            )
        except (ExecutorArtifactRemoved, ExecutorNotFound):
            return None, offset
        except ExecutorUnavailable:
            return None, offset + limit
        data = chunk.get("content")
        if (
            not isinstance(data, bytes)
            or len(data) != limit
            or type(chunk.get("offset")) is not int
            or chunk["offset"] != offset
            or type(chunk.get("next_offset")) is not int
            or chunk["next_offset"] != offset + limit
            or type(chunk.get("size")) is not int
            or chunk["size"] != size
            or chunk.get("sha256") != signature
            or chunk.get("path") != output["path"]
            or any(
                chunk.get(key) != receipt[key]
                for key in ("operation_id", "run_id", "execution_identity")
            )
        ):
            return None, offset + limit
        content.extend(data)
    if sha256(content).hexdigest() == signature:
        return bytes(content), size
    return None, size


def retain_build_outputs(host, session, payload, validation_id, commit_sha):
    binding_key = "project_setup" if "project_setup" in session else "automatic"
    binding = session[binding_key]
    authorized = selected_build_outputs(
        host.snapshot.get("build_outputs"), session.get("purpose")
    )
    paths = selected_build_outputs(session.get("build_outputs"), session.get("purpose"))
    if (
        not paths
        or not set(paths) <= set(authorized)
        or payload["state"] != "passed"
        or payload.get("purpose") != "independent"
        or session["run_id"] != host.run_id
        or payload["run_id"] != host.run_id
        or payload["source_digest"] != session["source_digest"]
        or payload[binding_key] != binding
        or binding["commit_sha"] != commit_sha
    ):
        return
    check = payload["checks"][-1]
    receipt = check["receipt"]
    manifest = session["operations"][-1]["manifest"]
    if (
        check["id"]
        != ("project-verify" if binding_key == "project_setup" else "automatic")
        or receipt["operation_id"] != manifest["operation_id"]
        or receipt["run_id"] != host.run_id
        or receipt["source_digest"] != manifest["source_digest"]
        or receipt["execution_identity"] != binding["execution_identity"]
    ):
        return

    deadline = time.monotonic() + RELAY_SECONDS

    def remaining():
        if (
            not host.local_checkpoint()
            or host.run["run"].get("state") != "active"
            or host.run["run"].get("cancellation_requested_at")
            or host.run["run"].get("documentation_catalog_withheld")
        ):
            return 0
        return deadline - time.monotonic()

    allowance = MAX_BUILD_OUTPUT_BYTES
    for path in paths:
        if remaining() <= 0:
            return
        if binding_key == "project_setup":
            output = next(
                (
                    row
                    for row in payload["project_verification"]["build_outputs"]
                    if row["path"] == path
                ),
                None,
            )
        else:
            output = build_output_evidence(payload["automatic_checks"], path)
        if output is None or output["bytes"] > allowance:
            continue
        content, transferred = _read_output(host.executor, receipt, output, remaining)
        allowance -= transferred
        if content is None:
            continue

        for _ in range(2):
            timeout = remaining()
            if timeout <= 0:
                return
            try:
                host.client.upload_build_output(
                    host.run_id,
                    host.token,
                    validation_id,
                    receipt["operation_id"],
                    path,
                    content,
                    timeout=timeout,
                    checkpoint=lambda: remaining() > 0,
                )
                break
            except AmbiguousRequest:
                # The same receipt and path replay an idempotent upload.
                continue
            except (AuthenticationError, ConflictError):
                return
            except APIError:
                break

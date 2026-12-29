import base64
from binascii import Error as Base64Error
from http.client import HTTPException
import ipaddress
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .artifacts import result_manifest
from .contracts import MAX_ARCHIVE, MAX_RESULT, Rejected, canonical, digest, identifier


class ExecutorUnavailable(RuntimeError):
    def __init__(self, message: str, *, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


class ExecutorRejected(ExecutorUnavailable):
    pass


class ExecutorArtifactRemoved(ExecutorRejected):
    pass


class ExecutorNotFound(ExecutorRejected):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ExecutorUnavailable("Executor redirects are forbidden.")


class Client:
    def __init__(self, url: str, token: str, *, timeout: int = 90):
        parsed = urllib.parse.urlsplit(url)
        try:
            loopback = ipaddress.ip_address(parsed.hostname or "").is_loopback
        except ValueError:
            loopback = parsed.hostname == "localhost"
        protocol = os.environ.get("VIBERR_RUNTIME_PROTOCOL", "compact-worker-v1")
        if protocol != "compact-worker-v1":
            raise Rejected("Use the dedicated worker protocol.")
        compact = parsed.hostname == "worker" and parsed.port == 8791
        if not (compact or loopback):
            raise Rejected("Use the registered compact worker origin.")
        if compact:
            addresses = socket.getaddrinfo(parsed.hostname, parsed.port, socket.AF_INET)
            if not addresses or any(
                not ipaddress.ip_address(value[4][0]).is_private
                or ipaddress.ip_address(value[4][0]).is_loopback
                or ipaddress.ip_address(value[4][0]).is_link_local
                for value in addresses
            ):
                raise Rejected(
                    "Docker worker control must resolve on private container networks."
                )
        if parsed.scheme not in {"http", "https"}:
            raise Rejected("Use HTTPS or loopback executor control.")
        if (
            parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise Rejected("Supply only an executor origin URL.")
        if len(token) < 32:
            raise Rejected("Executor control token is missing.")
        self.url, self.token, self.timeout = url.rstrip("/"), token, timeout
        self.expected_runtime = "compact-worker-v1"
        self.compact = True
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )

    @classmethod
    def from_environment(cls):
        import os

        if not os.environ.get("VIBERR_EXECUTOR_URL") or not os.environ.get(
            "VIBERR_EXECUTOR_TOKEN_FILE"
        ):
            raise Rejected(
                "Set VIBERR_EXECUTOR_URL and VIBERR_EXECUTOR_TOKEN_FILE for authenticated executor control."
            )
        path = Path(os.environ["VIBERR_EXECUTOR_TOKEN_FILE"])
        from .control_token import read_control_token

        token = read_control_token(path)
        client = cls(os.environ["VIBERR_EXECUTOR_URL"], token)
        if os.environ.get("VIBERR_MEDIATION_CONTROLLER_TOKEN_FILE"):
            from viberr_runner.compact_connections import CompactClient
            from .control_token import read_control_token

            selected = Path(os.environ["VIBERR_MEDIATION_CONTROLLER_TOKEN_FILE"])
            return CompactClient(
                client,
                os.environ["VIBERR_MEDIATION_URL"],
                read_control_token(selected),
            )
        return client

    def request(
        self,
        path: str,
        data: dict | None = None,
        *,
        response_limit: int | None = None,
        timeout: float | None = None,
    ) -> dict:
        if self.expected_runtime and data is not None:
            from .compact_protocol import PREFIX, recovery_request

            if not recovery_request(path):
                path = PREFIX + path
        headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
        }
        request = urllib.request.Request(
            self.url + path,
            data=canonical(data) if data is not None else None,
            headers=headers,
        )
        limit = (
            response_limit
            if response_limit is not None
            else MAX_ARCHIVE * 4 // 3 + MAX_RESULT + 65536
        )
        wait = self.timeout if timeout is None else min(timeout, self.timeout)
        try:
            with self.opener.open(request, timeout=wait) as response:
                content = response.read(limit)
                if response.read(1):
                    raise ExecutorUnavailable("Executor response exceeds byte limit.")
                value = json.loads(content)
                if not isinstance(value, dict):
                    raise ExecutorUnavailable("Invalid executor response.")
                return value
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                raise ExecutorNotFound(
                    "Executor identity was never prepared in this state.",
                    http_status=404,
                ) from exc
            if exc.code == 410:
                raise ExecutorArtifactRemoved(
                    "Executor artifact was removed by retention.", http_status=410
                ) from exc
            error = ExecutorRejected if 400 <= exc.code < 500 else ExecutorUnavailable
            raise error(
                (
                    "Executor rejected the request."
                    if exc.code < 500
                    else "Executor operation is uncertain; reconcile status."
                ),
                http_status=exc.code,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise ExecutorUnavailable(
                "Executor request failed; reconcile operation status before any retry."
            ) from exc

    def capabilities(self) -> dict:
        value = self.request("/v1/capabilities")
        if self.expected_runtime and value.get("runtime") != self.expected_runtime:
            raise ExecutorUnavailable(
                "Executor boundary differs from the registered runtime."
            )
        return value

    def prepare_dependencies(self, manifest: dict) -> dict:
        return self.request("/v1/dependency-builds/prepare", manifest)

    def dependencies(self, build_id: str, action: str) -> dict:
        identifier(build_id)
        if action not in {"start", "status", "stop", "pause", "resume"}:
            raise Rejected("Unknown dependency-build operation.")
        return self.request(f"/v1/dependency-builds/{build_id}/{action}", {})

    def pause_dependencies(self, build_id: str) -> dict:
        return self.dependencies(build_id, "pause")

    def resume_dependencies(self, build_id: str) -> dict:
        return self.dependencies(build_id, "resume")

    def purge_dependencies(
        self, build_id: str, *, run_id: str, resources=("source", "logs")
    ) -> dict:
        identifier(build_id)
        identifier(run_id)
        return self.request(
            f"/v1/dependency-builds/{build_id}/purge",
            {"run_id": run_id, "resources": list(resources)},
        )

    def upload(self, kind: str, content: bytes) -> dict:
        return self.request(
            "/v1/artifacts",
            {
                "kind": kind,
                "sha256": digest(content),
                "content": base64.b64encode(content).decode(),
            },
        )

    def prepare(self, manifest: dict) -> dict:
        value = self.request("/v1/prepare", manifest)
        self.require_current_boundary(value)
        return value

    def require_current_boundary(self, value):
        if (
            self.expected_runtime
            and value.get("execution_identity", {}).get("runtime")
            != self.expected_runtime
        ):
            raise ExecutorUnavailable(
                "New operation belongs to another runtime boundary."
            )

    def operation(
        self, operation_id: str, action: str, data: dict | None = None
    ) -> dict:
        identifier(operation_id)
        if action not in {
            "start",
            "status",
            "stop",
            "pause",
            "resume",
            "purge",
            "logs",
            "secret",
            "result",
            "termination_receipt",
        }:
            raise Rejected("Unknown executor operation.")
        return self.request(f"/v1/operations/{operation_id}/{action}", data or {})

    def start(self, operation_id: str) -> dict:
        value = self.operation(operation_id, "start")
        self.require_current_boundary(value)
        return value

    def browser_result(self, operation_id):
        identifier(operation_id)
        result = self.request(f"/v4/browser/{operation_id}/result", {})
        content = base64.b64decode(result["content"], validate=True)
        if (
            len(content) > 16 * 1024 * 1024
            or result.get("bytes") != len(content)
            or result.get("sha256") != digest(content)
        ):
            raise ExecutorUnavailable("Browser output digest or size differs.")
        self.require_current_boundary(result)
        if result.get("operation_id") != operation_id:
            raise ExecutorUnavailable("Browser output belongs to another operation.")
        return result["report"], content

    def native_result(self, operation_id):
        from .automatic_evidence import verify_native_png
        from .build_plan import MAX_NATIVE_BYTES, NATIVE_EVIDENCE

        identifier(operation_id)
        result = self.request(f"/v4/native-render/{operation_id}/result")
        self.require_current_boundary(result)
        if result.get("operation_id") != operation_id:
            raise ExecutorUnavailable("Native output belongs to another operation.")
        encoded = result.pop("content", None)
        try:
            if (
                not isinstance(encoded, str)
                or len(encoded) > (MAX_NATIVE_BYTES + 2) // 3 * 4
            ):
                raise Rejected("Native render output exceeds its transfer bounds.")
            content = base64.b64decode(encoded, validate=True)
            evidence = result["evidence"]
            if evidence["kind"] != NATIVE_EVIDENCE:
                raise Rejected("Native render output requires a protected X11 capture.")
            verify_native_png(content, evidence)
        except (Base64Error, KeyError, TypeError, Rejected) as exc:
            raise ExecutorUnavailable(
                "Native output digest, type or size differs."
            ) from exc
        return result, content

    def build_output_chunk(
        self, operation_id, run_id, path, offset, limit, *, timeout: float | None = None
    ):
        from .build_outputs import MAX_BUILD_OUTPUT_BYTES
        from .contracts import sha256
        from .slot_build_outputs import build_output_range

        identifier(operation_id)
        identifier(run_id)
        build_output_range(path, offset, limit)
        max_encoded = (limit + 2) // 3 * 4
        try:
            result = self.request(
                f"/v2/operations/{operation_id}/build-output",
                {"run_id": run_id, "path": path, "offset": offset, "limit": limit},
                response_limit=max_encoded + 4096,
                timeout=timeout,
            )
            self.require_current_boundary(result)
            encoded, size = result["content"], result["size"]
            if (
                result["operation_id"] != operation_id
                or result["run_id"] != run_id
                or result["path"] != path
                or type(result["offset"]) is not int
                or result["offset"] != offset
                or type(size) is not int
                or not offset < size <= MAX_BUILD_OUTPUT_BYTES
                or not isinstance(encoded, str)
                or len(encoded) > max_encoded
            ):
                raise ValueError
            sha256(result["sha256"])
            content = base64.b64decode(encoded, validate=True)
            if (
                len(content) != min(limit, size - offset)
                or type(result["next_offset"]) is not int
                or result["next_offset"] != offset + len(content)
            ):
                raise ValueError
        except (
            AttributeError,
            Base64Error,
            HTTPException,
            KeyError,
            RecursionError,
            TypeError,
            ValueError,
        ):
            raise ExecutorUnavailable("Invalid build package byte range.") from None
        return {**result, "content": content}

    def status(self, operation_id: str) -> dict:
        return self.operation(operation_id, "status")

    def termination_receipt(self, operation_id: str) -> dict:
        return self.operation(operation_id, "termination_receipt")

    def stop(self, operation_id: str) -> dict:
        return self.operation(operation_id, "stop")

    def pause(self, operation_id: str) -> dict:
        return self.operation(operation_id, "pause")

    def resume(self, operation_id: str) -> dict:
        return self.operation(operation_id, "resume")

    def purge(
        self, operation_id: str, *, run_id: str, resources=("source", "logs")
    ) -> dict:
        identifier(run_id)
        return self.operation(
            operation_id, "purge", {"run_id": run_id, "resources": list(resources)}
        )

    def supply_secret(self, operation_id: str, secret: str) -> dict:
        return self.operation(operation_id, "secret", {"secret": secret})

    def logs(self, operation_id: str, offset: int = 0, limit: int = 65536) -> bytes:
        result = self.operation(
            operation_id, "logs", {"offset": offset, "limit": limit}
        )
        content = base64.b64decode(result["content"], validate=True)
        if len(content) > limit or result["next_offset"] != offset + len(content):
            raise ExecutorUnavailable("Invalid log byte range.")
        return content

    def export(self, operation_id: str, source: bytes) -> tuple[dict, bytes]:
        result = self.operation(operation_id, "result")
        content = base64.b64decode(result["content"], validate=True)
        if canonical(result_manifest(source, content)) != canonical(result["manifest"]):
            raise ExecutorUnavailable(
                "Executor returned an invalid result digest/inventory."
            )
        return result["manifest"], content

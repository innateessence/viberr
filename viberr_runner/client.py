import json
import math
from http.client import HTTPException
import socket
import threading
import time
from base64 import b64decode
from hashlib import sha256
from typing import Any, Callable, NoReturn
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class APIError(Exception):
    pass


class AuthenticationError(APIError):
    pass


class ConflictError(APIError):
    pass


class SupersededSourceError(ConflictError):
    pass


class NotFoundError(APIError):
    pass


class InvalidResponse(APIError):
    pass


class UnavailableError(APIError):
    pass


class AmbiguousRequest(APIError):
    """Reconcile before repeating a mutation, including after an invalid response."""


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(
        self, url: str, token: str, timeout: float = 15, max_bytes: int = 1048576
    ):
        parsed = urlsplit(url)
        invalid = parsed.username or parsed.password or parsed.query or parsed.fragment
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or invalid:
            raise ValueError(
                "Use an HTTP(S) queue URL without credentials, query, or fragment."
            )
        if not token or any(character.isspace() for character in token):
            raise ValueError("A runner bearer token is required.")
        if not 0 < timeout <= 60 or not 0 < max_bytes <= 8388608:
            raise ValueError("Request limits are out of range.")
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.controller_secret: str | None = None
        self.opener = build_opener(ProxyHandler({}), NoRedirects())
        self.request_lock = threading.Lock()

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        checkpoint: Callable[[], bool] | None = None,
        query: dict[str, str | int] | None = None,
    ) -> dict[str, Any]:
        if not path.startswith("/api/v1/runner/") or "?" in path or "#" in path:
            raise ValueError("Use a runner API path.")
        if query:
            if method != "GET":
                raise ValueError(
                    "Query parameters are supported only for read requests."
                )
            path += "?" + urlencode(query)
        body = (
            None if payload is None else json.dumps(payload, allow_nan=False).encode()
        )
        if body is not None and len(body) > self.max_bytes:
            raise ValueError("Request exceeds size limit.")
        headers = self._headers()
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.url + path, data=body, headers=headers, method=method)
        return self._exchange(request, timeout=timeout, checkpoint=checkpoint)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if self.controller_secret is not None:
            headers["X-Viberr-Controller-Secret"] = self.controller_secret
        return headers

    def _exchange(self, request, *, timeout, checkpoint):
        mutation = request.get_method() != "GET"
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Request timeout must be finite and positive.")
        if checkpoint is not None and checkpoint() is not True:
            raise UnavailableError("Request interrupted before transport.")
        allowance = min(self.timeout, timeout) if timeout is not None else self.timeout
        deadline = time.monotonic() + allowance
        if not self.request_lock.acquire(blocking=False):
            self._unavailable(mutation)
        finished = threading.Event()
        outcome: list[Any] = []

        def send():
            try:
                outcome.append(self._send(request, mutation, deadline))
            except Exception as exc:
                outcome.append(exc)
            finally:
                self.request_lock.release()
                finished.set()

        # Socket timeouts alone do not bound DNS or a peer dripping HTTP headers.
        worker = threading.Thread(target=send, daemon=True)
        worker.start()
        while True:
            if checkpoint is not None and checkpoint() is not True:
                self._unavailable(mutation)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._unavailable(mutation)
            if finished.wait(min(0.1, remaining)):
                break
        if time.monotonic() >= deadline:
            self._unavailable(mutation)
        if checkpoint is not None and checkpoint() is not True:
            self._unavailable(mutation)
        result = outcome[0]
        if isinstance(result, Exception):
            raise result
        return result

    def upload_build_output(
        self,
        run_id,
        claim_token,
        validation_id,
        operation_id,
        path,
        content,
        *,
        timeout,
        checkpoint,
    ):
        from uuid import UUID

        from viberr_executor.build_outputs import (
            MAX_BUILD_OUTPUT_BYTES,
            parse_build_outputs,
        )

        parse_build_outputs([path])
        if (
            not isinstance(content, bytes)
            or not 0 < len(content) <= MAX_BUILD_OUTPUT_BYTES
        ):
            raise ValueError("Build output exceeds its upload limit.")
        endpoint = (
            f"/api/v1/runner/runs/{UUID(run_id)}/build-outputs/"
            f"{UUID(validation_id)}/{UUID(operation_id)}/"
        )
        request = Request(
            self.url + endpoint,
            data=content,
            headers={
                **self._headers(),
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(content)),
                "X-Viberr-Claim-Token": str(UUID(claim_token)),
                "X-Viberr-Evidence-Path": path,
            },
            method="POST",
        )
        response = self._exchange(request, timeout=timeout, checkpoint=checkpoint)
        try:
            if set(response) == {"id"} and isinstance(response["id"], str):
                if str(UUID(response["id"])) == response["id"]:
                    return
        except ValueError:
            pass
        raise AmbiguousRequest("Build output acknowledgement was invalid.")

    def _unavailable(self, mutation: bool) -> NoReturn:
        error = AmbiguousRequest if mutation else UnavailableError
        raise error(
            "Queue unavailable; mutation outcomes require reconciliation."
        ) from None

    def _send(
        self, request: Request, mutation: bool, deadline: float
    ) -> dict[str, Any]:
        try:
            remaining = min(self.timeout, deadline - time.monotonic())
            if remaining <= 0:
                self._unavailable(mutation)
            with self.opener.open(request, timeout=remaining) as response:
                if response.status != 200:
                    raise InvalidResponse("Unexpected successful response status.")
                if response.headers.get_content_type() != "application/json":
                    raise InvalidResponse("Expected a JSON response.")
                chunks = bytearray()
                while True:
                    remaining = self.max_bytes + 1 - len(chunks)
                    chunk = response.read1(min(65536, remaining))
                    chunks.extend(chunk)
                    if len(chunks) > self.max_bytes or time.monotonic() > deadline:
                        raise InvalidResponse("Response exceeded request limits.")
                    if not chunk:
                        break
                data = json.loads(chunks)
                if not isinstance(data, dict):
                    raise InvalidResponse("Expected a JSON object.")
                return data
        except HTTPError as exc:
            status = exc.code
            if status == 409:
                try:
                    superseded = self._superseded_source(request, exc)
                finally:
                    exc.close()
                if superseded:
                    raise SupersededSourceError(
                        "A newer source observation requires fresh collection."
                    ) from None
                raise ConflictError(
                    "Runner operation conflicted; reconcile before retrying."
                ) from None
            exc.close()
            if status == 401 or status == 403:
                raise AuthenticationError("Runner authentication rejected.") from None
            if status == 404:
                raise NotFoundError("Runner resource was not found.") from None
            if mutation and status >= 500:
                raise AmbiguousRequest(
                    "Mutation outcome unknown; reconcile before retrying."
                ) from None
            raise APIError(f"Runner API returned HTTP {status}.") from None
        except (URLError, TimeoutError, socket.timeout, OSError, HTTPException):
            self._unavailable(mutation)
        except (ValueError, InvalidResponse, RecursionError):
            response_error = AmbiguousRequest if mutation else InvalidResponse
            raise response_error(
                "Invalid queue response; mutation outcomes require reconciliation."
            ) from None

    def _superseded_source(self, request: Request, error: HTTPError) -> bool:
        path = urlsplit(request.full_url).path
        if request.get_method() != "POST" or not path.endswith("/source/refresh/"):
            return False
        if (
            error.headers is None
            or error.headers.get_content_type() != "application/json"
        ):
            return False
        try:
            limit = min(self.max_bytes, 4096)
            content = error.read(limit + 1)
            if len(content) > limit:
                return False
            data = json.loads(content)
        except (OSError, HTTPException, ValueError, RecursionError):
            return False
        return (
            isinstance(data, dict)
            and data.get("code") == "source_observation_superseded"
        )

    def identity(self) -> dict[str, Any]:
        return self.request("GET", "/api/v1/runner/identity/")

    def configuration(self, *, timeout: float | None = None) -> dict[str, Any]:
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Request timeout must be finite and positive.")
        deadline = time.monotonic() + (
            self.timeout if timeout is None else min(self.timeout, timeout)
        )
        path = "/api/v1/runner/configuration/"
        query: dict[str, str | int] = (
            {"limit": self.max_bytes} if self.max_bytes < 1048576 else {}
        )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._unavailable(False)
        page = self.request("GET", path, query=query, timeout=remaining)
        if not {"chunk", "offset", "size"}.intersection(page):
            return page

        revision, size = page.get("revision"), page.get("size")
        if (
            not isinstance(revision, str)
            or len(revision) != 64
            or any(character not in "0123456789abcdef" for character in revision)
            or type(size) is not int
            or not 0 < size <= 16 * 1048576
        ):
            raise InvalidResponse("Invalid configuration page metadata.")

        content = bytearray()
        while True:
            offset, chunk = page.get("offset"), page.get("chunk")
            if (
                set(page) != {"revision", "offset", "size", "chunk"}
                or page["revision"] != revision
                or type(page["size"]) is not int
                or page["size"] != size
                or type(offset) is not int
                or offset != len(content)
                or not isinstance(chunk, str)
            ):
                raise InvalidResponse("Invalid configuration page metadata.")
            try:
                decoded = b64decode(chunk, validate=True)
            except ValueError:
                raise InvalidResponse("Invalid configuration chunk.") from None
            if not decoded or offset + len(decoded) > size:
                raise InvalidResponse("Invalid configuration chunk length.")
            content.extend(decoded)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._unavailable(False)
            if len(content) == size:
                break
            query.update(revision=revision, offset=len(content))
            page = self.request("GET", path, query=query, timeout=remaining)

        if sha256(content).hexdigest() != revision:
            raise InvalidResponse("Configuration content does not match its revision.")
        try:
            document = json.loads(content)
        except (ValueError, RecursionError):
            raise InvalidResponse("Invalid configuration document.") from None
        if not isinstance(document, dict) or "revision" in document:
            raise InvalidResponse("Invalid configuration document.")
        if time.monotonic() >= deadline:
            self._unavailable(False)
        document["revision"] = revision
        return document

    def active(self) -> dict[str, Any]:
        return self.request("GET", "/api/v1/runner/runs/active/")

    def upload_retained_fix(self, run_id, payload, *, checkpoint):
        return self.request(
            "POST",
            f"/api/v1/runner/runs/{run_id}/retained-fix/",
            payload,
            checkpoint=checkpoint,
        )

    def read_retained_fix(self, run_id, claim_token, *, checkpoint):
        return self.request(
            "POST",
            f"/api/v1/runner/runs/{run_id}/retained-fix/read/",
            {"claim_token": claim_token},
            checkpoint=checkpoint,
        )

    def reconcile(self, run_id: str) -> dict[str, Any]:
        from uuid import UUID

        run_id = str(UUID(run_id))
        return self.request("GET", f"/api/v1/runner/runs/{run_id}/")

    def gate_report(self, report: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/api/v1/runner/gates/report/", {"report": report})

"""Read-only connection checks with no provider operation selected by the browser."""

from contextlib import closing
from dataclasses import asdict, dataclass
import http.client
from ipaddress import IPv4Address, IPv4Network
import json
from pathlib import Path
import re
import socket
import ssl
import sys


from vibearr_executor.ollama_relay import resolve_endpoint
from vibearr_runner.opencode_connection import valid_model


TIMEOUT = 3
MAX_BODY = 256 * 1024
GITHUB_REPOSITORY_PATH = re.compile(r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
READABLE = "Readable"
UNAVAILABLE = "Could not verify"


@dataclass(frozen=True)
class CheckResult:
    status: str
    details: tuple[str, ...]
    models: list[str] | None = None


def connected_ipv4_networks():
    # Linux lists each connected Docker subnet, including its gateway and service IPs.
    routes = Path("/proc/net/route").read_text().splitlines()[1:]
    return [
        IPv4Network(
            (
                socket.inet_ntoa(bytes.fromhex(destination)[::-1]),
                socket.inet_ntoa(bytes.fromhex(mask)[::-1]),
            ),
            strict=False,
        )
        for row in routes
        for _, destination, _, flags, _, _, _, mask, *_ in [row.split()]
        if destination != "00000000" and int(flags, 16) & 3 == 1
    ]


def prohibited_probe_address(address):
    ip = IPv4Address(address)
    return (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
        or ip in IPv4Network("0.0.0.0/8")
        or ip in IPv4Network("100.64.0.0/10")
        or ip == IPv4Address("168.63.129.16")
        or any(ip in network for network in connected_ipv4_networks())
    )


def inspect_json(connection, path, headers):
    with closing(connection):
        connection.request("GET", path, headers=headers)
        with connection.getresponse() as response:
            status = response.status
            if status != 200:
                return status, response.headers, {}
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise ValueError
            size = response.getheader("Content-Length")
            if size is not None and not 0 <= int(size) <= MAX_BODY:
                raise ValueError
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                raise ValueError
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError
            return status, response.headers, data


def github_get(path, token):
    if path != "/user" and not GITHUB_REPOSITORY_PATH.fullmatch(path):
        raise ValueError
    return inspect_json(
        http.client.HTTPSConnection("api.github.com", timeout=TIMEOUT),
        path,
        {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "vibearr-connection-check",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )


def github_problem(status, headers, *, repository=False):
    if status == 429 or (
        status == 403
        and (headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After"))
    ):
        return "GitHub rate limited this check. Try again after the limit resets."
    if status == 401:
        return "GitHub rejected the token. Rotate it and check again."
    if status == 403 and headers.get("X-GitHub-SSO"):
        return (
            "GitHub requires organization single sign-on authorization for this token."
        )
    if repository and status in (403, 404):
        permissions = headers.get("X-Accepted-GitHub-Permissions", "")
        if re.search(r"(?:^|[;, ])metadata=read(?:$|[;, ])", permissions):
            return "GitHub did not confirm repository access. Check that the fine-grained token includes this repository and Metadata read access."
        return "GitHub did not confirm repository access. Check repository selection and organization restrictions on the token."
    if status == 403:
        return "GitHub denied token access. Review token permissions and organization restrictions."
    return "GitHub could not complete the read check. Check GitHub availability and try again."


def check_github(token, repository_path):
    status, headers, payload = github_get(repository_path or "/user", token)
    if status != 200:
        return CheckResult(
            UNAVAILABLE,
            (github_problem(status, headers, repository=bool(repository_path)),),
        )
    if repository_path:
        if type(payload.get("id")) is not int or payload["id"] < 1:
            raise ValueError
        details = ["GitHub returned metadata for the selected repository."]
    else:
        if not isinstance(payload.get("login"), str) or not payload["login"]:
            raise ValueError
        details = ["GitHub accepted this token for the account read."]
    scopes = {value.strip() for value in headers.get("X-OAuth-Scopes", "").split(",")}
    if "repo" in scopes:
        details.append(
            "GitHub reports the classic repo scope, which permits broad repository access."
        )
    elif "public_repo" in scopes:
        details.append(
            "GitHub reports the classic public_repo scope. For private repositories, select a token that covers the repository."
        )
    else:
        details.append(
            "GitHub did not report a classic repository scope. Review repository selection and permissions in GitHub for fine-grained tokens."
        )
    if not repository_path:
        details.append("Select a saved repository to check repository metadata access.")
    details.append(
        "This check leaves issue, pull request, code and write permissions unverified."
    )
    return CheckResult(READABLE, tuple(details))


def ollama_tags(endpoint):
    parsed, address, port = resolve_endpoint(endpoint)
    if prohibited_probe_address(address):
        raise ValueError
    connection = http.client.HTTPConnection(address, port, timeout=TIMEOUT)
    if parsed.scheme == "https":
        # Pin the allowed IP and retain TLS verification for the saved hostname.
        with closing(connection):
            raw = socket.create_connection((address, port), timeout=TIMEOUT)
            try:
                connection.sock = ssl.create_default_context().wrap_socket(
                    raw, server_hostname=parsed.hostname
                )
            except BaseException:
                raw.close()
                raise
            return inspect_json(connection, "/api/tags", {"Host": parsed.netloc})
    return inspect_json(connection, "/api/tags", {"Host": parsed.netloc})


def check_ollama(secret):
    status, _, payload = ollama_tags(json.loads(secret)["base_url"])
    if status != 200 or not isinstance(payload.get("models"), list):
        raise ValueError
    models = set()
    for entry in payload["models"]:
        name = (
            entry.get("name") or entry.get("model") if isinstance(entry, dict) else None
        )
        if isinstance(name, str) and valid_model(name):
            models.add(name)
    if not models:
        return CheckResult(
            READABLE,
            (
                "Ollama returned no compatible installed model IDs. Install models on the Ollama server.",
            ),
            [],
        )
    return CheckResult(
        READABLE,
        (
            "Ollama returned an installed model list. Choose a model in Code Runners in this browser.",
        ),
        sorted(models),
    )


def main():
    provider, secret, repository_path = json.load(sys.stdin)
    if provider == "github":
        result = check_github(secret, repository_path)
    elif provider == "opencode":
        result = check_ollama(secret)
    else:
        raise ValueError
    json.dump(asdict(result), sys.stdout)


if __name__ == "__main__":
    main()

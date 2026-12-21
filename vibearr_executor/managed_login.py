"""Persist only selected native subscription login material."""

import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
from subprocess import TimeoutExpired
import sys
import tempfile
import time

from vibearr_runner.login_protocol import FINGERPRINT, LIFETIME

from .contracts import Rejected, canonical
from .login_lease import lease_owner
from .provider_login import ProviderLogin
from .runtime import durable
from .secret_material import codex_user_identity
from .worker import task_pids


ROOT = Path("/logins")
FILES = {
    "codex": (".codex/auth.json",),
    "claude": (".claude/.credentials.json", ".claude.json"),
}


class WrongAccount(ValueError):
    pass


class DuplicateAccount(ValueError):
    def __init__(self, connections):
        if len(connections) == 1:
            message = f"This subscription belongs to connection #{connections[0]}. Use that connection in Vibearr."
        else:
            message = (
                "More than one saved connection has this subscription. Use Test connection or Verify Docker login "
                "in Connections on a stored connection before revoking any connection."
            )
        super().__init__(message)


def bounded_json(path, *, directory=None):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as stream:
        value = stream.read(16385)
    if len(value) > 16384:
        raise ValueError("Login material exceeds its bound.")
    result = json.loads(value)
    if not isinstance(result, dict):
        raise ValueError("Invalid subscription login material.")
    return result


def validate(provider, files):
    if provider == "codex":
        auth = files[".codex/auth.json"]
        tokens = auth.get("tokens")
        if auth.get("OPENAI_API_KEY") or auth.get("auth_mode", "chatgpt") != "chatgpt":
            raise ValueError("Codex requires a ChatGPT subscription login.")
        if not isinstance(tokens, dict) or not all(
            isinstance(tokens.get(key), str) and tokens[key]
            for key in ("access_token", "refresh_token", "id_token", "account_id")
        ):
            raise ValueError("Codex subscription login is incomplete.")
    elif provider == "claude":
        auth = files[".claude/.credentials.json"].get("claudeAiOauth")
        if not isinstance(auth, dict) or not all(
            isinstance(auth.get(key), str) and auth[key]
            for key in ("accessToken", "refreshToken")
        ):
            raise ValueError("Claude requires a Claude subscription login.")
    else:
        raise ValueError("Choose Codex or Claude subscription login.")
    return files


def bounded_login(provider, files):
    if not isinstance(files, dict) or provider not in FILES:
        raise Rejected("Select a native subscription login.")
    if set(files) - set(FILES[provider]) or len(canonical(files)) > 12000:
        raise Rejected("Subscription login files differ from the registered profile.")
    if any(not isinstance(value, dict) for value in files.values()):
        raise Rejected("Subscription login files must be objects.")
    if provider == "claude" and ".claude.json" in files:
        settings = files[".claude.json"]
        if set(settings) - {"hasCompletedOnboarding", "oauthAccount"}:
            raise Rejected("Claude login cannot contain task settings.")
        identity = settings.get("oauthAccount", {})
        if not isinstance(identity, dict) or set(identity) - {
            "accountUuid",
            "organizationUuid",
        }:
            raise Rejected("Claude selected account identity is invalid.")
        if any(
            not isinstance(value, str) or not value or len(value) > 200
            for value in identity.values()
        ):
            raise Rejected("Claude selected account identity is invalid.")
    try:
        json.dumps(files, allow_nan=False)
        validate(provider, files)
    except (KeyError, ValueError, TypeError):
        raise Rejected("Subscription login is incomplete.") from None
    return files


def login_directory(root, provider):
    if provider not in FILES:
        raise Rejected("Select a subscription provider.")
    directory = root / provider
    if root.is_symlink() or directory.is_symlink():
        raise Rejected("Login storage cannot contain links.")
    return directory


def login_file_path(provider, credential_id, *, root=None):
    if type(credential_id) is not int or not 0 < credential_id < 2**63:
        raise Rejected("Select a positive credential ID.")
    directory = login_directory(root or ROOT, provider) / str(credential_id)
    if directory.is_symlink():
        raise Rejected("Login storage cannot contain links.")
    return directory / "login.json"


def read_login(provider, credential_id):
    path = login_file_path(provider, credential_id)
    return login_files(live_login_record(path, provider))


def login_files(record):
    if record["files"] is None:
        raise FileNotFoundError("Subscription login removed.")
    return record["files"]


def read_login_record(path):
    value = bounded_json(path)
    if set(value) == {"files", "account", "receipt", "changed_at"}:
        return value
    return {"files": value, "account": "", "receipt": "", "changed_at": 0}


def account_fingerprint(provider, files):
    if provider == "codex":
        tokens = files[".codex/auth.json"]["tokens"]
        user = codex_user_identity(tokens["id_token"])
        if not user:
            return ""
        identity = [tokens["account_id"], user]
    else:
        account = files.get(".claude.json", {}).get("oauthAccount", {})
        if not account.get("accountUuid"):
            return ""
        identity = [account["accountUuid"], account.get("organizationUuid", "")]
    return hashlib.sha256(json.dumps([provider, *identity]).encode()).hexdigest()


def login_record(path, provider):
    try:
        record = read_login_record(path)
    except FileNotFoundError:
        return {"files": None, "account": "", "receipt": "", "changed_at": 0}
    if record["files"] is not None:
        bounded_login(provider, record["files"])
        observed = account_fingerprint(provider, record["files"])
        if record["account"] and record["account"] != observed:
            raise ValueError("Stored login differs from the selected account.")
        record["account"] = observed
    return record


def login_disconnect(path):
    try:
        cutoff = bounded_json(path.with_name("disconnect.json"))
    except FileNotFoundError:
        return None
    if (
        set(cutoff) != {"before", "permanent"}
        or type(cutoff["before"]) not in {int, float}
        or not math.isfinite(cutoff["before"])
        or type(cutoff["permanent"]) is not bool
    ):
        raise Rejected("Subscription disconnect record is invalid.")
    return cutoff


def mark_login_disconnected(path, before, permanent):
    previous = login_disconnect(path)
    cutoff = {"before": before, "permanent": permanent}
    if previous:
        cutoff["before"] = max(previous["before"], before)
        cutoff["permanent"] = previous["permanent"] or permanent
    if cutoff != previous:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        durable(path.with_name("disconnect.json"), canonical(cutoff))


def login_disconnected(path, started_at):
    cutoff = login_disconnect(path)
    return cutoff is not None and (
        cutoff["permanent"] or started_at <= cutoff["before"]
    )


def live_login_record(path, provider):
    record = login_record(path, provider)
    if login_disconnected(path, record["changed_at"]):
        raise Rejected("Selected subscription login was disconnected.")
    return record


def matching_local_connections(root, provider, account):
    if not isinstance(account, str) or not FINGERPRINT.fullmatch(account):
        return []
    matches = []
    for child in login_directory(root, provider).glob("*"):
        name = child.name
        if child.is_symlink() or not name.isascii() or not name.isdecimal():
            continue
        reference = int(name)
        if not 0 < reference < 2**63 or str(reference) != name:
            continue
        path = login_file_path(provider, reference, root=root)
        try:
            record = login_record(path, provider)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if record["account"] == account:
            cutoff = login_disconnect(path)
            if cutoff is None or not cutoff["permanent"]:
                matches.append(reference)
    return sorted(matches)


def encoded_login_record(record):
    payload = json.dumps(record, allow_nan=False, separators=(",", ":")).encode()
    if len(payload) > 16384:
        raise ValueError("Login material exceeds its bound.")
    return payload


def write_login_record(path, record):
    payload = encoded_login_record(record)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    durable(path, payload)


def collect(provider, home):
    files = {}
    for relative in FILES[provider]:
        directory = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            parts = relative.split("/")
            for part in parts[:-1]:
                nested = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                os.close(directory)
                directory = nested
            files[relative] = bounded_json(parts[-1], directory=directory)
        except FileNotFoundError:
            pass
        finally:
            os.close(directory)
    if ".claude.json" in files:
        account = files[".claude.json"].get("oauthAccount", {})
        identity = {
            key: account[key]
            for key in ("accountUuid", "organizationUuid")
            if isinstance(account, dict)
            and isinstance(account.get(key), str)
            and account[key]
        }
        files[".claude.json"] = {"hasCompletedOnboarding": True}
        if identity:
            files[".claude.json"]["oauthAccount"] = identity
    return validate(provider, files)


def collect_authorized(provider, home):
    files = collect(provider, home)
    if provider == "claude":
        scopes = files[".claude/.credentials.json"]["claudeAiOauth"].get("scopes")
        if not isinstance(scopes, list) or "user:inference" not in scopes:
            raise ValueError("The provider did not return a Claude subscription login.")
    return files


def save_login(
    provider,
    credential_id,
    files,
    *,
    root=None,
    receipt="",
    expected="",
    started_at=None,
):
    bounded_login(provider, files)
    root = root or ROOT
    path = login_file_path(provider, credential_id, root=root)
    started_at = started_at if started_at is not None else time.time()
    if login_disconnected(path, started_at):
        raise Rejected("This sign-in predates the subscription disconnect.")
    old = login_record(path, provider)
    account = account_fingerprint(provider, files)
    if (
        not account
        or (old["files"] is not None and not old["account"])
        or any(value and value != account for value in (old["account"], expected))
    ):
        raise WrongAccount(
            "Subscription login belongs to another or unverified account."
        )
    # The app resolves local matches against its approved account ownership for browser receipts.
    if not receipt:
        matches = matching_local_connections(root, provider, account)
        if any(reference != credential_id for reference in matches):
            raise DuplicateAccount(matches)
    write_login_record(
        path,
        {
            "files": files,
            "account": account,
            "receipt": receipt,
            "changed_at": started_at,
        },
    )


def remove_login(path, provider, *, before=None):
    try:
        old = login_record(path, provider)
    except (ValueError, KeyError, TypeError, OSError):
        path.unlink(missing_ok=True)
        path.with_suffix(".pending").unlink(missing_ok=True)
        return
    if before is not None and old["changed_at"] > before:
        return
    if old["files"] is not None:
        write_login_record(
            path,
            {
                "files": None,
                "account": old["account"] or "unverified",
                "receipt": "",
                "changed_at": 0,
            },
        )
    path.with_suffix(".pending").unlink(missing_ok=True)


def install_login(provider, files, home):
    validate(provider, files)
    for relative, value in files.items():
        if relative not in FILES[provider]:
            raise ValueError("Login bundle contains an unexpected file.")
        path = home / relative
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        durable(path, json.dumps(value).encode())


def manual_code(deadline):
    from getpass import getpass

    if not sys.stdin.isatty():
        raise ValueError("Use an interactive Docker terminal for Claude sign-in.")

    def expired(*_):
        raise TimeoutError("The sign-in expired.")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, max(0.01, deadline - time.monotonic()))
    try:
        return getpass("One-time authorization code: ").strip()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def main():
    parser = argparse.ArgumentParser(
        description="Manage subscription logins inside the runner; no model API keys."
    )
    parser.add_argument("action", choices=["login", "logout", "status"])
    parser.add_argument("provider", choices=sorted(FILES))
    parser.add_argument("--credential-id", required=True, type=int)
    args = parser.parse_args()
    ROOT.mkdir(mode=0o700, exist_ok=True)
    with (ROOT / "execution.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Stop active coding work before changing a login.")
        if (ROOT / "execution-lease.json").exists():
            raise SystemExit(
                "Reconcile the prior coding operation before changing a login."
            )
        if task_pids():
            raise SystemExit(
                "A prior login process must be cleaned up before proceeding."
            )
        target = login_file_path(args.provider, args.credential_id)
        if args.action == "logout":
            remove_login(target, args.provider)
            print("Subscription login removed.")
            return
        if args.action == "status":
            try:
                read_login(args.provider, args.credential_id)
            except (OSError, ValueError, KeyError):
                raise SystemExit("Subscription login required.") from None
            print("Subscription login stored; live readiness is checked before coding.")
            return
        started_at = time.time()
        home = Path(tempfile.mkdtemp(prefix=args.provider + "-", dir="/login-work"))
        mediation = None
        grant = None
        process = None
        try:
            os.chown(home, 1000, 1000)
            proxy = "http://127.0.0.1:3128"
            controller_token = os.environ.get("VIBEARR_MEDIATION_CONTROLLER_TOKEN_FILE")
            if controller_token:
                from vibearr_runner.compact_connections import MediationClient

                mediation = MediationClient(
                    "http://127.0.0.1:8792", Path(controller_token).read_text().strip()
                )
                grant = mediation.request(
                    "/v4/logins/begin",
                    {"provider": args.provider, "owner": lease_owner(lock)},
                )
                proxy = "http://grant:" + grant["token"] + "@127.0.0.1:3128"
            process = ProviderLogin(args.provider, home, proxy)
            deadline = time.monotonic() + (
                900 if args.provider == "codex" else LIFETIME
            )
            presented = False
            while time.monotonic() < deadline and process.outcome is None:
                process.update()
                if process.response and not presented:
                    print(process.response["url"], flush=True)
                    if args.provider == "codex":
                        print(
                            f"One-time device code: {process.response['code']}",
                            flush=True,
                        )
                    else:
                        process.submit(manual_code(deadline))
                    presented = True
                time.sleep(0.1)
            if process.outcome is not True or time.monotonic() >= deadline:
                raise ValueError("Subscription authorization failed or expired.")
            process.close()
            process = None
            save_login(
                args.provider,
                args.credential_id,
                collect_authorized(args.provider, home),
                started_at=started_at,
            )
            print("Subscription login saved in the runner volume.")
        except DuplicateAccount as exc:
            raise SystemExit(str(exc)) from None
        except (EOFError, OSError, ValueError, KeyError, TypeError):
            raise SystemExit(
                "Subscription authorization could not be saved. Use the selected account and try again."
            ) from None
        finally:
            try:
                if mediation is not None and grant is not None:
                    mediation.request("/v4/logins/end", {"token": grant["token"]})
            finally:
                try:
                    if process is not None:
                        process.close()
                except (OSError, TimeoutExpired):
                    raise SystemExit(
                        "The login process has not stopped. Finish runner recovery before proceeding."
                    ) from None
                finally:
                    shutil.rmtree(home)


if __name__ == "__main__":
    main()

"""Selected structured credentials contain independently sensitive values."""

import base64
import json
from urllib.parse import urlsplit

SECRET_FIELDS = {
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "apikey",
    "token",
    "secret",
    "password",
    "passphrase",
    "authorization",
    "bearertoken",
    "clientsecret",
    "databaseurl",
}
ACCOUNT_FIELDS = {"accountid", "accountuuid", "organizationuuid"}


def codex_user_identity(id_token):
    if not isinstance(id_token, str):
        return ""
    try:
        encoded = id_token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        )
        auth = claims.get("https://api.openai.com/auth", {})
        user = auth.get("chatgpt_user_id") or claims.get("sub", "")
    except (AttributeError, IndexError, ValueError, RecursionError):
        return ""
    return user if isinstance(user, str) else ""


def protection_material(secret: bytes, database_url: str = "") -> bytes:
    if not database_url:
        return secret
    values = {
        "secret": secret.decode(),
        "database_url": database_url,
        "password": urlsplit(database_url).password or "",
    }
    try:
        values["backend"] = json.loads(secret)
    except (ValueError, UnicodeError, RecursionError):
        pass
    return json.dumps(values, sort_keys=True).encode()


def secret_values(secret: bytes) -> tuple[bytes, ...]:
    if not secret:
        return ()
    values = {secret}
    try:
        document = json.loads(secret)
    except (ValueError, UnicodeError, RecursionError):
        return (secret,)
    pending = [("", document)]
    while pending:
        key, value = pending.pop()
        if isinstance(value, dict):
            pending.extend(
                (str(name).lower().replace("_", ""), item)
                for name, item in value.items()
            )
        elif isinstance(value, list):
            pending.extend((key, item) for item in value)
        elif key in SECRET_FIELDS | ACCOUNT_FIELDS and isinstance(value, str) and value:
            encoded = json.dumps(value)[1:-1].encode()
            if key not in ACCOUNT_FIELDS and len(encoded) < 8:
                continue
            if key == "idtoken" and (user := codex_user_identity(value)):
                pending.append(("accountid", user))
            values.add(encoded)
            try:
                values.add(value.encode())
            except UnicodeError:
                continue
    return tuple(sorted(values, key=lambda value: (-len(value), value)))


def redact(content: bytes, secret: bytes, *, incomplete: bool = False) -> bytes:
    for value in secret_values(secret):
        content = content.replace(value, b"[REDACTED]")
        if not incomplete:
            continue
        for length in range(min(len(value) - 1, len(content)), 0, -1):
            if content.endswith(value[:length]):
                content = content[:-length]
                break
    return content


def contains_secret(content: bytes, secret: bytes) -> bool:
    return any(value in content for value in secret_values(secret))

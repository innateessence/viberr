import re
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError


def normalize_repository_url(value, *, field_name="repository_url"):
    if not isinstance(value, str):
        raise ValidationError({field_name: "Enter a GitHub repository URL."})
    value = value.strip()
    try:
        parsed = urlsplit(value)
    except ValueError:
        message = "Enter a valid GitHub repository URL."
        raise ValidationError({field_name: message}) from None

    message = "Use an HTTPS GitHub repository URL: https://github.com/owner/repo."
    error = {field_name: message}
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise ValidationError(error)
    if parsed.query or parsed.fragment:
        raise ValidationError(error)
    parts = parsed.path.strip("/").split("/")
    if len(parts) != 2:
        raise ValidationError(error)
    valid_parts = all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts)
    if not valid_parts:
        raise ValidationError(error)
    owner, repository = parts
    repository = repository.removesuffix(".git")
    if not repository or repository in {".", ".."} or owner in {".", ".."}:
        message = "Enter a GitHub owner and repository."
        raise ValidationError({field_name: message})
    return f"https://github.com/{owner}/{repository}.git"


def normalize_fork_url(value):
    if value == "":
        return ""
    if isinstance(value, str):
        value = value.strip()
        if (
            "?" in value
            or "#" in value
            or "//" in value.partition("://")[2]
            or any(char.isspace() or ord(char) < 32 for char in value)
        ):
            raise ValidationError({"fork_url": "Use an HTTPS GitHub repository URL."})
        value = re.sub(r"\.git(?=/?$)", ".git", value, flags=re.IGNORECASE)
    url = normalize_repository_url(value, field_name="fork_url")
    if len(url) > 500:
        raise ValidationError(
            {"fork_url": "Enter a GitHub fork URL up to 500 characters."}
        )
    return url


def display_fork_url(value):
    try:
        return normalize_fork_url(value)
    except ValidationError:
        return ""


def validate_branch(value):
    if not value:
        return
    message = "Enter a valid Git branch name."
    if value.startswith(("-", "/")) or value.endswith(("/", ".")) or value == "@":
        raise ValidationError(message)
    if any(sequence in value for sequence in ("..", "@{", "//")):
        raise ValidationError(message)
    if re.search(r"[\x00-\x20\x7f~^:?*\[\\]", value):
        raise ValidationError(message)
    for part in value.split("/"):
        if part.startswith(".") or part.endswith(".lock"):
            raise ValidationError(message)

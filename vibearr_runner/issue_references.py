import re
from urllib.parse import urlsplit


REPOSITORY = r"[a-z0-9_.-]+/[a-z0-9_.-]+"
ISSUE_NUMBER = r"[1-9][0-9]{0,18}"
REFERENCES = re.compile(
    rf"https?://[^\s<>()\[\]{{}}]+|"
    rf"(?<![\w./#-])(?:(?P<repository>{REPOSITORY}))?#"
    rf"(?P<number>{ISSUE_NUMBER})(?![\w/-])",
    re.IGNORECASE,
)
ISSUE_URL = re.compile(
    rf"/(?P<repository>{REPOSITORY})/issues/(?P<number>{ISSUE_NUMBER})/?",
    re.IGNORECASE,
)


def referenced_issues(repository_url: str, text: str) -> set[int]:
    repository = urlsplit(repository_url).path.strip("/").removesuffix(".git").lower()
    numbers = set()
    for match in REFERENCES.finditer(text):
        if match["number"] is None:
            # Consume foreign URLs too so fragments cannot become local shorthand.
            try:
                url = urlsplit(match[0].rstrip(".,:;!?\"'`"))
            except ValueError:
                continue
            if url.netloc.lower() != "github.com":
                continue
            url_match = ISSUE_URL.fullmatch(url.path)
            if url_match is None:
                continue
            match = url_match
        target = match["repository"]
        number = int(match["number"])
        if (target is None or target.lower() == repository) and number < 2**63:
            numbers.add(number)
    return numbers

"""Bound the read-only issue triage task and validate its recommendation."""

from html.parser import HTMLParser
import re

from viberr_executor.private_review_task import TRIAGE_PROMPT as TRIAGE_PROMPT

from .finding_metadata import CREDENTIAL, SOURCE_CREDENTIAL, UNSAFE_DISPLAY
from .issue_references import ISSUE_NUMBER, REFERENCES


MAX_TRIAGE_BUNDLE = 192 * 1024
MAX_PREREQUISITES = 16
EXCERPT_MARKER = "\n[Input excerpt ends here.]"


class TriageError(ValueError):
    """A malformed triage request or response with a message safe to display."""


def _number(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise TriageError("Triage requires a valid issue number.")
    return value


def _encode(value, message):
    if not isinstance(value, str):
        raise TriageError(message)
    try:
        return value.encode("utf-8")
    except UnicodeError:
        raise TriageError(message) from None


def _excerpt(value, limit):
    # Clipping at a line boundary cannot turn an unfinished dependency claim into evidence.
    marker = EXCERPT_MARKER.encode()
    data = _encode(value, "Triage requires Unicode issue text.")
    if len(data) <= limit:
        return value
    return (data[: limit - len(marker)].rpartition(b"\n")[0] + marker).decode()


def triage_context(*, number, title, body, comments, related):
    """Keep the recent comments and related titles selected by the caller."""
    number = _number(number)
    if not isinstance(comments, list) or not isinstance(related, list):
        raise TriageError("Triage requires lists of comments and related issues.")
    excerpts = []
    for comment in comments[-8:]:
        if not isinstance(comment, dict):
            raise TriageError("Triage requires issue comment text.")
        excerpts.append({"body": _excerpt(comment.get("body"), 1536)})
    titles = []
    seen = {number}
    for issue in related[:24]:
        if not isinstance(issue, dict):
            raise TriageError("Triage requires related issue numbers and titles.")
        target = _number(issue.get("number"))
        if target not in seen:
            titles.append(
                {"number": target, "title": _excerpt(issue.get("title"), 192)}
            )
            seen.add(target)
    return {
        "number": number,
        "title": _excerpt(title, 512),
        "body": _excerpt(body, 12 * 1024),
        "comments": excerpts,
        "related": titles,
    }


def triage_source(context):
    from viberr_executor.artifacts import pack
    from viberr_executor.contracts import canonical

    if (
        not isinstance(context, dict)
        or set(context) != {"number", "title", "body", "comments", "related"}
        or triage_context(**context) != context
    ):
        raise TriageError("Triage requires a bounded issue context.")
    bundle = pack({"triage.json": (0o644, canonical(context))})
    if len(bundle) > MAX_TRIAGE_BUNDLE:
        raise TriageError("Triage context exceeds its byte limit.")
    return bundle


LOCAL_LIST = rf"(#{ISSUE_NUMBER}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+)#{ISSUE_NUMBER})*)"
WORK = r"(?:issue|work|task|change|implementation)"
ISSUE_SUBJECT = rf"(?:(?:this|the) {WORK}|this|it)"
SUBJECT = rf"(?:{ISSUE_SUBJECT} )?"
START = r"(?:start|begin|proceed)"
MERGED_STATE = r"(?:(?:has|have)(?: been)?|is|are) merged"
MERGED = rf"(?:\s+(?:(?:has|have) to|must)\s+merge|\s+(?:to merge|to be merged|{MERGED_STATE}))?"
START_GATE = rf"can (?:only {START}|{START} only) (?:once|after|when)"
CLAIMS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        rf"prerequisites?(?:\s*:\s*|\s+){LOCAL_LIST}",
        rf"{LOCAL_LIST}\s+(?:is|are)\s+(?:(?:a|the) )?prerequisites?(?: for (?:this|the) {WORK})?",
        rf"{SUBJECT}(?:depends on:?|(?:is )?blocked (?:by|on)|requires)\s+(?:issues?\s+)?{LOCAL_LIST}{MERGED}",
        rf"{SUBJECT}(?:(?:cannot|can't|do not) {START}|must wait|wait) (?:until|for)\s+{LOCAL_LIST}{MERGED}",
        rf"{SUBJECT}{START_GATE}\s+(?:issues?\s+)?{LOCAL_LIST}\s+{MERGED_STATE}",
        rf"{LOCAL_LIST}\s+must (?:merge|be merged) before (?:this work|this issue|implementation) (?:can )?{START}",
    )
)
DEPENDENCY_CUE = re.compile(
    rf"\b(?:prerequisites?|depends? on|dependencies|blocked (?:by|on)|requires|"
    rf"cannot {START}|must wait|{START_GATE}|must (?:merge|be merged))\b",
    re.IGNORECASE,
)
SUGGESTION = re.compile(
    r"\b(?:suggest\w*|recommend\w*|could|might|if possible)\b", re.IGNORECASE
)
CLAUSE_LINK = r"(?:but|although|though|yet)"
CLAUSE_BOUNDARIES = re.compile(
    rf"{LOCAL_LIST}|(?P<connector>,\s*(?=(?:which|{CLAUSE_LINK})\s)|\s(?={CLAUSE_LINK}\s))|"
    rf"(?P<concession>,\s*(?=#{ISSUE_NUMBER}\b|{ISSUE_SUBJECT}\s))",
    re.IGNORECASE,
)
CONCESSIVE_INTRO = re.compile(r"\s*(?:although|though|while)\b", re.IGNORECASE)
CLAUSE_COORDINATOR = re.compile(
    rf"^(?:but|yet)\s+(?={ISSUE_SUBJECT}\s|#)",
    re.IGNORECASE,
)
IMPLICIT_REFERENCE = re.compile(
    rf"^(?:{CLAUSE_LINK}\s+)?(?:which|it|they)\b", re.IGNORECASE
)
MERGE_OBLIGATION = re.compile(r"\bhave to (?:merge|be merged)\b", re.IGNORECASE)
CONDITIONAL = re.compile(
    r"\b(?:if|unless|assuming|provided that)\b|^(?:only )?when\b", re.IGNORECASE
)
EXPLICIT = re.compile(
    rf"depends on:\s*#{ISSUE_NUMBER}(?:\s*,\s*#{ISSUE_NUMBER})*", re.IGNORECASE
)
PREREQUISITE_HEADING = re.compile(r"prerequisites?\s*:?", re.IGNORECASE)
HEADING_REFERENCES = re.compile(LOCAL_LIST)
CHECKBOX = re.compile(r"^ {0,3}[-*+]\s+\[[ xX]\]\s+")
CONTRARY = re.compile(
    r"\b(?:no longer|not|never|without|optional|unnecessary|removed)\b|n['’]t\b",
    re.IGNORECASE,
)
DEPENDENCY_TERMS = re.compile(
    r"\b(?:prerequisites?|depend\w*|requir\w*|need\w*|block\w*|wait\w*|"
    r"start|begin|proceed|optional|unnecessary)\b",
    re.IGNORECASE,
)
PROMPT_CONTROL = re.compile(
    r"\b(?:system prompt|triage agent|ignore (?:all|previous|these|the instructions)|"
    r"(?:return|output) (?:only |the following )?json|(?:mark|set) (?:this|the issue) (?:as )?(?:ready|ignored))\b",
    re.IGNORECASE,
)


def _local_numbers(text):
    return {
        int(match["number"])
        for match in REFERENCES.finditer(text)
        if match["number"] and match["repository"] is None
    }


def _clause(text):
    text = CHECKBOX.sub("", text.strip(), count=1)
    text = re.sub(r"^(?:#{1,6}|[-*+])\s+", "", text)
    text = re.sub(r"^\*\*([a-z :]+)\*\*\s*", r"\1 ", text, flags=re.IGNORECASE)
    return text.rstrip(".!").strip()


def _claim_numbers(text):
    for pattern in CLAIMS:
        match = pattern.fullmatch(text)
        if match:
            return _local_numbers(match[1])
    return set()


def _mask_comment_lines(match):
    # Keep the original line breaks and mark comment-bearing lines as ineligible.
    return re.sub(r"[^\r\n]+", "<", match[0])


class _HtmlExamples(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.tags = []
        self.start_line = 0
        self.ranges = []

    def handle_starttag(self, tag, attrs):
        if tag in {"blockquote", "q", "pre", "code"}:
            if not self.tags:
                self.start_line = self.getpos()[0] - 1
            self.tags.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.tags and tag == self.tags[-1]:
            self.tags.pop()
            if not self.tags:
                self.ranges.append((self.start_line, self.getpos()[0]))

    def mask(self, lines):
        try:
            self.feed("\n".join(lines))
        except AssertionError:
            return []
        if self.tags:
            self.ranges.append((self.start_line, len(lines)))
        for start, end in self.ranges:
            lines[start:end] = ["<"] * (end - start)
        return lines


def _source_sentences(source, *, formal_directive=False):
    fence = ""
    replacement = _mask_comment_lines if formal_directive else "\n"
    lines = re.sub(
        r"<!--.*?(?:-->|\Z)", replacement, source, flags=re.DOTALL
    ).splitlines()
    if formal_directive:
        lines = _HtmlExamples().mask(lines)
    for line in lines:
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker:
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            yield "", None
            continue
        if (
            fence
            or line.startswith(("    ", "\t"))
            or any(char in CHECKBOX.sub("", line, count=1) for char in '<>|[]`"“”')
            or PROMPT_CONTROL.search(line)
        ):
            yield line, None
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", line.strip()):
            yield sentence, EXPLICIT.fullmatch(line.strip()) is not None


def has_explicit_prerequisite(body, number):
    """Require the formal acceptance directive in the body itself."""
    return isinstance(body, str) and any(
        explicit and re.match(rf"Depends on:\s*#{number}\b", sentence)
        for sentence, explicit in _source_sentences(body, formal_directive=True)
    )


def _source_clauses(sentence):
    for statement in sentence.split(";"):
        clause = _clause(statement)
        if CONDITIONAL.search(clause):
            yield statement
            continue
        # Consume each reference list before searching for another delimiter.
        start = 0
        concessive = CONCESSIVE_INTRO.match(clause)
        for match in CLAUSE_BOUNDARIES.finditer(statement):
            if match["connector"] or (match["concession"] and concessive):
                yield statement[start : match.start()]
                start = match.end()
                concessive = CONCESSIVE_INTRO.match(statement, start)
        yield statement[start:]


def _source_claims(context):
    evidence = {}
    inferred = set()
    contrary = set()
    ambiguous = False
    sources = [context["body"], *(comment["body"] for comment in context["comments"])]
    for index, source in enumerate(sources):
        under_heading = False
        for sentence, explicit in _source_sentences(source):
            if explicit is None:
                ambiguous |= under_heading and "#" in sentence
                under_heading = False
                continue
            if not sentence:
                continue
            clause = _clause(sentence)
            if PREREQUISITE_HEADING.fullmatch(clause):
                under_heading = True
                continue
            if under_heading and HEADING_REFERENCES.fullmatch(clause):
                for number in _local_numbers(clause):
                    evidence.setdefault(number, set()).add(sentence)
                    inferred.add(number)
                continue
            ambiguous |= under_heading and "#" in clause
            under_heading = False
            if "#" not in clause:
                continue
            parts = (sentence,) if _claim_numbers(clause) else _source_clauses(sentence)
            asserted = False
            for part in parts:
                part = part.strip()
                claim = CLAUSE_COORDINATOR.sub("", _clause(part), count=1)
                numbers = _claim_numbers(claim) if not sentence.endswith("?") else set()
                if not numbers:
                    denied = CONTRARY.search(claim)
                    dependency_terms = DEPENDENCY_TERMS.search(claim)
                    if "#" not in claim:
                        if (
                            asserted
                            and denied
                            and IMPLICIT_REFERENCE.match(claim)
                            and (dependency_terms or MERGE_OBLIGATION.search(claim))
                        ):
                            ambiguous = True
                    elif any(pattern.match(claim) for pattern in CLAIMS) or (
                        CONDITIONAL.search(claim) and DEPENDENCY_CUE.search(claim)
                    ):
                        ambiguous = True
                    elif denied and dependency_terms:
                        contrary.update(_local_numbers(claim))
                    elif DEPENDENCY_CUE.search(claim) and not SUGGESTION.search(claim):
                        ambiguous = True
                    continue
                asserted = True
                quotes = {sentence, part, part.rstrip(".!")}
                ending = part[len(part.rstrip(".!")) :]
                if part.endswith(claim + ending):
                    quotes.update((claim, claim + ending))
                for number in numbers:
                    evidence.setdefault(number, set()).update(quotes)
                if index or not explicit:
                    inferred.update(numbers)
    truncated = any(source.endswith(EXCERPT_MARKER) for source in sources)
    return evidence, inferred, contrary, ambiguous or truncated


def _display_text(value, limit, *, empty=False):
    message = "Triage requires short plain text without credentials."
    if len(_encode(value, message)) > limit or (
        any(char in value for char in "\n\t`<>\u2028\u2029")
        or UNSAFE_DISPLAY.search(value)
        or CREDENTIAL.search(value)
        or SOURCE_CREDENTIAL.search(value)
    ):
        raise TriageError(message)
    value = value.strip()
    if not empty and not value:
        raise TriageError(message)
    return value


def _needs_input():
    return {
        "recommendation": "needs_input",
        "reason": "The prerequisites could not be verified from the issue text.",
        "question": "Which same-repository issues must merge before work can begin?",
        "prerequisites": [],
    }


def validate_triage(value, context):
    if not isinstance(value, dict) or set(value) != {
        "recommendation",
        "reason",
        "question",
        "prerequisites",
    }:
        raise TriageError("Triage response has missing or unknown fields.")
    recommendation = value["recommendation"]
    if recommendation not in ("ready", "needs_input", "skipped"):
        raise TriageError("Triage response has an invalid recommendation.")
    reason = _display_text(value["reason"], 320)
    question = _display_text(value["question"], 320, empty=True)
    if bool(question) != (recommendation == "needs_input"):
        raise TriageError(
            "Triage response must ask one question only when input is needed."
        )
    prerequisites = value["prerequisites"]
    if not isinstance(prerequisites, list) or len(prerequisites) > MAX_PREREQUISITES:
        raise TriageError("Triage response exceeds its prerequisite limit.")
    claims = {}
    invalid = False
    for claim in prerequisites:
        if not isinstance(claim, dict) or set(claim) != {"number", "evidence"}:
            raise TriageError("Triage prerequisite has missing or unknown fields.")
        number = _number(claim["number"])
        excerpt = _display_text(claim["evidence"], 512)
        invalid |= number in claims or number == context["number"]
        claims[number] = excerpt
    allowed, inferred, contrary, ambiguous = _source_claims(context)
    for number, excerpt in claims.items():
        if number in contrary or excerpt not in allowed.get(number, ()):
            invalid = True
    if (
        invalid
        or allowed.keys() & contrary
        or (recommendation == "ready" and (ambiguous or inferred - claims.keys()))
    ):
        return _needs_input()
    return {
        "recommendation": recommendation,
        "reason": reason,
        "question": question,
        "prerequisites": [
            {"number": number, "evidence": excerpt}
            for number, excerpt in claims.items()
        ],
    }

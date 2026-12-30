"""Redact credentials from repository text before it is parsed, embedded or
sent to an LLM.

Indexed text reaches vector stores, LLM-provider logs and agent transcripts,
and embeddings can be inverted, so a secret has to be gone before any of
that. Rules follow gitleaks' high-precision ones: provider token formats,
private-key blocks, passwords in connection URLs, plus one generic rule for
high-entropy literals assigned to a secret-named variable.

Pure functions -- no I/O.
"""
from __future__ import annotations

import codecs
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["MAX_SCAN_BYTES", "RedactionResult", "looks_binary", "redact_secrets", "redact_secrets_bytes"]

# Above the largest file a pushed repository sends (a 10 MB request); a caller must not index a larger file unscanned.
MAX_SCAN_BYTES = 16 * 1024 * 1024
# UTF-32 LE first: its byte-order mark starts with UTF-16 LE's.
_WIDE_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"),
)
# A removed key block keeps every character any reader counts as a line break (a lone CR too), as it was. Text between a
# lone CR and a lone LF (group 1) becomes one space, so those two breaks do not merge into one CRLF.
_NOT_A_LINE_BREAK = re.compile(r"((?<=\r)[^\n\r\v\f\x1c-\x1e\x85\u2028\u2029]+(?=\n))|[^\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


class _KeyBlock:
    """A BEGIN line, anything, and the next END line, found in linear time. ``repl`` gets the block's text."""

    _BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
    _END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")

    def sub(self, repl: Callable[[object], str], text: str) -> str:
        out, at = [], 0
        while begin := self._BEGIN.search(text, at):
            end = self._END.search(text, begin.end())
            if not end:
                break  # no later BEGIN can have one either
            piece = repl(text[begin.start():end.end()])
            # The END line sat between a lone CR and the LF after the block; keep it as a space so they stay two breaks.
            out += [text[at:begin.start()], piece + " " if piece.endswith("\r") and text.startswith("\n", end.end()) else piece]
            at = end.end()
        return "".join(out) + text[at:]


class _Jwt:
    """``eyJ….eyJ….…``. The first part is read once per run of token characters."""

    _HEAD = re.compile(r"\beyJ[A-Za-z0-9_\-]*")
    _REST = re.compile(r"\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")

    def sub(self, repl: Callable[[object], str], text: str) -> str:
        out, done, at = [], 0, 0
        while head := self._HEAD.search(text, at):
            at = head.end()
            rest = self._REST.match(text, at) if len(head[0]) >= 13 else None
            if rest:
                out += [text[done:head.start()], repl(None)]
                done = at = rest.end()
        return "".join(out) + text[done:]


class _OpenAiKey:
    """``sk-…T3BlbkFJ…``, with 20 characters on each side of the mark. Each run is taken once and then looked
    into."""

    _RUN = re.compile(r"\bsk-[A-Za-z0-9_\-]+")

    def sub(self, repl: Callable[[object], str], text: str) -> str:
        def check(run: re.Match[str]) -> str:
            body = run[0][3:]
            mark = body.find("T3BlbkFJ", 20)
            return repl(run) if mark >= 0 and len(body) - mark - 8 >= 20 else run[0]

        return self._RUN.sub(check, text)


_TOKEN_RULES: tuple[tuple[str, re.Pattern[str] | _KeyBlock | _Jwt | _OpenAiKey], ...] = (
    ("private-key", _KeyBlock()),
    ("aws-access-key", re.compile(r"\b(?:A3T[A-Z0-9]|AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{80,})\b")),
    ("gitlab-token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b")),
    ("slack-webhook", re.compile(r"https://hooks\.slack\.com/services/T[A-Za-z0-9_]+/B[A-Za-z0-9_]+/[A-Za-z0-9_]+")),
    ("stripe-key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{20,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{40,}")),
    ("openai-key", _OpenAiKey()),
    ("jwt", _Jwt()),
)

# A literal every match of the rule contains: a file holding none of them is not run
# through that rule's regex. Scanning is per file and on the indexing path, and most
# files hold no secret at all.
_TOKEN_HINTS: dict[str, tuple[str, ...]] = {
    "private-key": ("PRIVATE KEY",),
    "aws-access-key": ("A3T", "AKIA", "ASIA", "ABIA", "ACCA"),
    "github-token": ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
    "gitlab-token": ("glpat-",),
    "slack-token": ("xox",),
    "slack-webhook": ("hooks.slack.com",),
    "stripe-key": ("_live_", "_test_"),
    "google-api-key": ("AIza",),
    "anthropic-key": ("sk-ant-",),
    "openai-key": ("T3BlbkFJ",),
    "jwt": ("eyJ",),
}

# scheme://user:PASSWORD@host -- only the password is replaced.
_URL_PASSWORD = re.compile(r"\b([a-z][a-z0-9+.\-]{1,20}://[^\s:/@'\"]+:)([^\s@'\"/]{3,})(@)", re.IGNORECASE)

_SECRET_NAME = re.compile(
    r"(?i)(?:passw(?:or)?d|\bpwd\b|secret|token|api[_\-]?key|apikey|access[_\-]?key|private[_\-]?key"
    r"|signing[_\-]?key|client[_\-]?secret|credential|auth[_\-]?key|encryption[_\-]?key)"
)
# `name = ...`, `name: ...`, `"name": ...`, `name := ...`, `export NAME=...`
# Lowercase literals one of which every _SECRET_NAME match contains, for ASCII text.
_SECRET_NAME_HINTS = ("passw", "pwd", "secret", "token", "api", "access", "private", "signing",
                      "credential", "auth", "encryption")
_ASSIGNMENT = re.compile(r"""^[\s{\[,]*(?:export\s+|(?:const|let|var|final|val)\s+)?["']?([\w.\-]+)["']?\s*(?::=|=|:)(?!=)(.*)$""")
# `=` only as base64 padding: inside a token it is a `key=value` pair.
_VALUE_TOKEN = re.compile(r"[A-Za-z0-9+/_\-.~]{10,}={0,2}")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_PLACEHOLDER = re.compile(r"(?i)changeme|example|placeholder|your[_\-]|xxxx|dummy|redacted|<[^<>]*>|\$\{|%\(")
# What docs put where a URL's password goes: `user:password@host`.
_URL_PLACEHOLDER = re.compile(r"(?i)^(?:pass(?:word|wd)?|pwd|pw|secret|\*+|x+|\.\.\.)$")


@dataclass(frozen=True)
class RedactionResult:
    text: str
    count: int
    kinds: tuple[str, ...] = ()


def _entropy(value: str) -> float:
    counts = Counter(value)
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def _looks_secret(token: str) -> bool:
    if _ENV_NAME.match(token) or _PLACEHOLDER.search(token):
        return False
    # Paths and URLs (`token_url = "https://.../oauth2/token"`) are endpoints.
    if token.startswith("/") or ("/" in token and "." in token):
        return False
    digits = sum(ch.isdigit() for ch in token)
    if digits < 2 or not re.search(r"[A-Za-z]", token):
        return False
    # Identifiers (`resolveS3Credentials`, `settings.api_key_v2`) are code;
    # an alphanumeric secret carries far more digits.
    if re.fullmatch(r"[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*", token) and digits < 4:
        return False
    return _entropy(token) >= 3.0


def _redact_assignment(line: str, kinds: list[str]) -> str:
    body = line.rstrip("\r\n")
    ending = line[len(body):]
    m = _ASSIGNMENT.match(body)
    if not m or not _SECRET_NAME.search(m.group(1)):
        return line
    head, rhs = body[: m.start(2)], m.group(2)

    def sub(tok: re.Match[str]) -> str:
        # `base64.b64encode(...)` is a call, not a value.
        if rhs[tok.end():tok.end() + 1] == "(" or not _looks_secret(tok.group(0)):
            return tok.group(0)
        kinds.append("generic-secret")
        return "«REDACTED:generic-secret»"

    return head + _VALUE_TOKEN.sub(sub, rhs) + ending


def _may_name_a_secret(text: str) -> bool:
    """False only when _SECRET_NAME cannot match. Its IGNORECASE also folds a few
    non-ASCII letters (the long s, the Kelvin sign) that str.lower() keeps, so the
    shortcut is taken for ASCII text only."""
    if not text.isascii():
        return True
    lowered = text.lower()
    return any(hint in lowered for hint in _SECRET_NAME_HINTS)


def redact_secrets(text: str) -> RedactionResult:
    kinds: list[str] = []

    for kind, rule in _TOKEN_RULES:
        if not any(hint in text for hint in _TOKEN_HINTS[kind]):
            continue
        def sub(_m: object, kind: str = kind) -> str:
            kinds.append(kind)
            # A removed key block (handed in as its text) keeps its line breaks, so the lines after it keep their
            # numbers; every other rule matches within one line.
            return f"«REDACTED:{kind}»" + (_NOT_A_LINE_BREAK.sub(lambda c: " " if c[1] else "", _m) if isinstance(_m, str) else "")
        text = rule.sub(sub, text)

    def url_sub(m: re.Match[str]) -> str:
        if _PLACEHOLDER.search(m.group(2)) or _URL_PLACEHOLDER.match(m.group(2)):
            return m.group(0)
        kinds.append("url-password")
        return f"{m.group(1)}«REDACTED:url-password»{m.group(3)}"
    if "://" in text:
        text = _URL_PASSWORD.sub(url_sub, text)

    if _may_name_a_secret(text) and _SECRET_NAME.search(text):
        text = "".join(_redact_assignment(line, kinds) for line in text.splitlines(keepends=True))

    return RedactionResult(text, len(kinds), tuple(sorted(set(kinds))))


def looks_binary(content: bytes) -> bool:
    """What git calls binary (a NUL in the first 8000 bytes), except UTF-16/32 text with a byte-order mark, which every
    text reader decodes; the scan reads that text too, so it never marks text it could not read as scanned."""
    return not content.startswith(tuple(bom for bom, _ in _WIDE_BOMS)) and b"\x00" in content[:8000]


def redact_secrets_bytes(content: bytes) -> tuple[bytes, RedactionResult]:
    """Redact text in any ASCII-compatible encoding (a UTF-8 byte-order mark kept), or UTF-16/32 with a byte-order mark
    (written back in it);
    binary or oversized content is returned unchanged.

    Bytes that are not UTF-8 (a Latin-1 ``é`` in a comment) round-trip through
    ``surrogateescape`` untouched, so one of them does not exempt the file.
    """
    if len(content) > MAX_SCAN_BYTES or looks_binary(content):
        return content, RedactionResult("", 0)
    bom, codec = next(((bom, codec) for bom, codec in _WIDE_BOMS if content.startswith(bom)), (b"", "utf-8"))
    # A damaged wide file is read as the text readers read it (``decode_text`` replaces bad bytes).
    errors = "replace" if bom else "surrogateescape"
    if content.startswith(codecs.BOM_UTF8):
        bom = codecs.BOM_UTF8  # kept out of the text: the line-start rules would not match a first line behind it
    result = redact_secrets(content[len(bom):].decode(codec, errors=errors))
    if not result.count:
        return content, result
    return bom + result.text.encode(codec, errors=errors), result

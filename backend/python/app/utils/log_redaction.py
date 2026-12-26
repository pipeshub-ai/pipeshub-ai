"""Mask credentials in free text on its way to a log.

The Python counterpart of ``redactSecretsInText`` in
backend/nodejs/apps/src/libs/utils/log-redaction.utils.ts, applied to every
formatted log line by ``RedactingFormatter`` (app/utils/logger.py). It is a
safety net under the rule that call sites never log a stored value, not a
replacement for it.

Every pattern runs in time linear in the text: each run of token characters
can start a match at only one position (a look-behind on the same character
class), no quantified group nests another, and the URL redactor, which is not
linear, only sees URLs up to a bounded size. A pass whose trigger substring is
absent is skipped, so an ordinary line costs a few substring checks.
"""

import functools
import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from itertools import accumulate
from typing import Any, NamedTuple

from app.utils.sensitive_names import is_credential_name, name_words
from app.utils.url_redaction import (
    REDACTED_URL,
    is_ambiguous_url,
    redact_sensitive_query_params,
    redact_url,
    url_spans,
)

REDACTED = "[REDACTED]"
_REDACTED_KEY = "[REDACTED PRIVATE KEY]"

# Env vars whose names carry one of these words hold this process's own
# credentials (SECRET_KEY, REDIS_PASSWORD, QDRANT_API_KEY, ...).
_ENV_SECRET_WORDS = frozenset({"PASSWORD", "PASSWD", "SECRET", "TOKEN", "APIKEY", "CREDENTIALS"})
_ENV_KEY_QUALIFIERS = frozenset({"API", "PRIVATE", "SECRET", "ACCESS", "ENCRYPTION", "SIGNING"})
# ...unless the name says the value is about the secret, not the secret.
_ENV_NOT_SECRET_WORDS = frozenset({
    "URL", "URI", "PATH", "FILE", "DIR", "ID", "NAME", "TYPE", "HEADER", "PREFIX", "NAMESPACE",
    "EXPIRY", "EXPIRES", "TTL", "TIMEOUT", "LIMIT", "MAX", "MIN", "COUNT", "SIZE", "ENABLED", "CONFIG",
})
# Shorter values would mask ordinary words and numbers all over the logs.
_MIN_ENV_SECRET_LENGTH = 8
_NO_VALUE_WORDS = frozenset({"true", "false", "none", "null", "undefined"})
_NOT_SECRET_VALUES = _NO_VALUE_WORDS | {"changeme", "password"}

_env_secrets: list[str] = []


def _is_secret_env_name(name: str) -> bool:
    words = name.upper().split("_")
    if any(w in _ENV_NOT_SECRET_WORDS for w in words):
        return False
    return any(
        w in _ENV_SECRET_WORDS or (w == "KEY" and i and words[i - 1] in _ENV_KEY_QUALIFIERS)
        for i, w in enumerate(words)
    )


def refresh_env_secrets() -> None:
    """Re-read which env values to mask. Called at import and again once a
    service has loaded its environment (``install_log_redaction``)."""
    values = {
        value
        for name, value in os.environ.items()
        if len(value) >= _MIN_ENV_SECRET_LENGTH
        and value.lower() not in _NOT_SECRET_VALUES
        and not value.isdigit()
        and _is_secret_env_name(name)
    }
    # Longest first, so a secret that contains another is masked whole.
    _env_secrets[:] = sorted(values, key=len, reverse=True)


refresh_env_secrets()


_TOKEN = r"A-Za-z0-9_\-"
# A key may follow `_`, `-` or `.` (as in `report_sk-....txt`) but not a letter
# or digit, so `task-...` and `disk-...` stay. A JWT keeps the stricter rule: a
# run like `_eyJ_eyJ...` would otherwise be rescanned from every `eyJ`.
_KEY_SHAPES = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    rf"phpat_[{_TOKEN}]{{8,}}"
    rf"|sk-[{_TOKEN}]{{20,}}"
    rf"|(?:AKIA|ASIA)[0-9A-Z]{{16}}(?![0-9A-Za-z])"
    rf"|xox[abposr]-[A-Za-z0-9\-]{{10,}}"
    rf"|AIza[{_TOKEN}]{{30,}}"
    rf"|gh[pousr]_[A-Za-z0-9]{{36,}}"
    rf"|github_pat_[A-Za-z0-9_]{{22,}}"
    # Tokens the connectors hold: Google OAuth access (a service account's has dots: `ya29.c.c0…`) and refresh, GitLab
    # personal and OAuth-application, Notion current and legacy, Atlassian, Linear API and OAuth. A legacy Notion token
    # is exactly 43 characters after `secret_`, and not after `_`, so `secret_<sha1>` in a path or `top_secret_…` stays.
    rf"|ya29\.[{_TOKEN}.]{{20,}}"
    rf"|1//0[{_TOKEN}]{{30,}}"
    rf"|gl(?:pat|oas)-[{_TOKEN}]{{20,}}"
    rf"|ntn_[A-Za-z0-9]{{40,}}"
    rf"|(?<!_)secret_[A-Za-z0-9]{{43}}(?![A-Za-z0-9])"
    rf"|ATATT[{_TOKEN}=]{{20,}}"
    rf"|lin_(?:api|oauth)_[A-Za-z0-9]{{32,}}"
    rf"|(?<![_\-])eyJ[{_TOKEN}]{{8,}}\.[{_TOKEN}]{{8,}}\.[{_TOKEN}]*"
    rf")"
)
_KEY_SHAPE_TRIGGERS = (
    "phpat_", "sk-", "akia", "asia", "xox", "aiza", "gh", "eyj", "ya29.", "1//0", "glpat-", "gloas-", "ntn_", "secret_", "atatt",
    "lin_api_", "lin_oauth_",
)

# `Bearer` is matched in any case; lowercase "basic" is an ordinary word, so
# only `Basic` followed by something base64-shaped is taken as a credential.
_AUTH_SCHEME = re.compile(
    r"\b((?i:bearer))[ \t]+(?!\[REDACTED)[^\s'\",;]+"
    r"|\b(Basic)[ \t]+[A-Za-z0-9+/]{6,}={0,2}(?![^\s'\",;])"
)

# `name: value`, `name=value`, `"name": "value"` and `'name': 'value'`. Only
# the name and separator are matched here; the value is matched separately,
# and only after the name has been found to be a credential, so a value
# that holds a further pair (`Error: password=x`) is still scanned. The name is
# possessive: no shorter one can be followed by a quote, a blank or a separator.
_PAIR_HEAD = re.compile(r"(?<![A-Za-z0-9_.\-])([A-Za-z][A-Za-z0-9_.\-]{0,127}+)['\"]?[ \t]*[:=][ \t]*")
# The repeats of an alternation are possessive (`*+`, `++`): re otherwise keeps one backtrack point per character
# matched, so a long value grew memory with its length and ran 3-5x slower per character once that outgrew the CPU
# cache. Nothing after them can fail, so they match exactly what the greedy forms did.
_PAIR_VALUE = re.compile(
    r"b?\"(?:[^\"\\\n]|\\.)*+\"?"
    r"|b?'(?:[^'\\\n]|\\.)*+'?"
    r"|(?:(?i:bearer|basic|token)[ \t]+)?[^\s,;&'\"(){}\[\]<>]+"
)
# str(pydantic.ValidationError) echoes each rejected value as
# `input_value=<repr>, input_type=<type>`; the repr can be a password. A repr
# may hold `]` or `,` itself, so the value runs to `, input_type=` or, when
# that was cut off, to the end of the line.
_PYDANTIC_INPUT_VALUE = re.compile(r"(input_value=)(?:(?!, input_type=)[^\n])++")

# A traceback's source line: the line after `File "...", line N, in f`, two
# spaces deeper under the same `|` gutter (exception groups). It is code read
# from a source file, where `token = await f()` is code, not a pair. `, in` ends the
# digit run, and leaves out a SyntaxError's frame, whose line is the parsed input.
_TRACEBACK_SOURCE_LINE = re.compile(r'^([ |]*)File "[^"\n]*", line \d+, in [^\n]*\n\1  (\S[^\n]*)', re.MULTILINE)

_PAIR_TRIGGERS = ("pass", "pwd", "secret", "token", "sig", "credential", "api", "auth", "cookie", "private", "key", "connection")
_AUTH_SCHEME_WORDS = frozenset({"bearer", "basic", "token"})
# Counts, ports and limits next to a credential word (`token_limit=4096`).
_SHORT_NUMBER = re.compile(r"\d{1,6}")
# Bare pair values that say whether a credential is there, not what it is (`refresh_token=None`, `access_token=present`).
_PRESENCE_WORDS = _NO_VALUE_WORDS | {"present", "missing"}
# The name holds a time when no credential word follows its last time word: token_expires_at, not updated_password.
_TIME_NAME_WORDS = frozenset({
    "expires", "expire", "expiry", "expiration", "exp", "ttl", "timeout", "issued", "created", "updated", "refreshed",
})
_TIME_VALUE = re.compile(r"\d[\d.:+\-TZ]*")
# OAuth endpoints, public by design. Other *_url names stay masked: a reset link or a webhook holds its secret in the
# path. authorize_url, revocation_endpoint, jwks_uri and the like are not credential names, so they are never masked.
_OAUTH_ENDPOINT_NAMES = frozenset({"token_url", "token_uri", "token_endpoint", "authorization_url", "authorization_endpoint"})
# Scheme, host and path only: no userinfo, query, fragment, pair or escape that could carry a secret.
_PUBLIC_URL = re.compile(r"(?i:https?)://[^\s'\"\\?#@=;&%]+")
_QUOTED = re.compile(r"(b?)(['\"])")

# The URL redactor is not linear in the length of a URL, so a longer one, or
# any past this much URL text in one line, loses its whole query instead.
_MAX_URL_LENGTH = 1024
_URL_BUDGET = 4096

# The same few field names come in every line.
_is_credential_key = functools.lru_cache(maxsize=1024)(is_credential_name)


def _redact_private_keys(text: str) -> str:
    out = []
    pos = 0
    while True:
        begin = text.find("-----BEGIN ", pos)
        if begin < 0:
            break
        header_end = text.find("-----", begin + 11, begin + 11 + 64)
        if header_end < 0 or not text[begin:header_end].endswith("PRIVATE KEY"):
            out.append(text[pos : begin + 11])
            pos = begin + 11
            continue
        out.append(text[pos:begin])
        out.append(_REDACTED_KEY)
        end = text.find("-----END ", header_end + 5)
        if end < 0:
            # A key cut off by truncation is still a key.
            pos = len(text)
            break
        close = text.find("-----", end + 9, end + 9 + 64)
        pos = close + 5 if close >= 0 else end + 9
    out.append(text[pos:])
    return "".join(out)


def _redact_pairs(text: str) -> str:
    if 'File "' not in text:
        return _redact_pairs_in(text)
    out = []
    pos = 0
    for source in _TRACEBACK_SOURCE_LINE.finditer(text):
        out += (_redact_pairs_in(text[pos : source.start(2)]), _redact_pairs_in(source.group(2), literals_only=True))
        pos = source.end(2)
    out.append(_redact_pairs_in(text[pos:]))
    return "".join(out)


def _is_time(words: list[str], value: str) -> bool:
    if not _TIME_VALUE.fullmatch(value):
        return False
    last = max((i for i, w in enumerate(words) if w in _TIME_NAME_WORDS), default=-1)
    return last >= 0 and not is_credential_name("_".join(words[last + 1 :]))


def _is_oauth_endpoint(words: list[str], value: str) -> bool:
    return "_".join(words) in _OAUTH_ENDPOINT_NAMES and _PUBLIC_URL.fullmatch(value) is not None


def _redact_pairs_in(text: str, *, literals_only: bool = False) -> str:
    """``literals_only`` is for a traceback's source line, which is code: a
    pair there is masked only when its value is a non-empty ``"..."``,
    ``'...'`` or ``b'...'`` literal (a hard-coded secret), since any other
    value is an expression. A pair inside a string or after a ``#`` is text and
    keeps the normal rule. Other literals (``r``/``f`` prefixes, triple quotes)
    leave their content unmasked, as on main."""
    out = []
    pos = 0
    scanned = 0
    double = single = 0
    comment = False
    url_end = 0
    for head in _PAIR_HEAD.finditer(text):
        if head.start() < pos or not _is_credential_key(head.group(1)):
            continue
        in_code = False
        if literals_only:
            # A pair inside a string or comment is text, not code: `"password=x"`.
            double += text.count('"', scanned, head.end())
            single += text.count("'", scanned, head.end())
            comment = comment or "#" in text[scanned : head.end()]
            scanned = head.end()
            in_code = not (double % 2 or single % 2 or comment)
        # Before the value match: a skipped bare value does not move `pos`, so matching it would rescan the run.
        if in_code and not _QUOTED.match(text, head.end()):
            continue
        value = _PAIR_VALUE.match(text, head.end())
        if value is None:
            continue
        raw = value.group()
        lowered = raw.lower()
        if lowered in _AUTH_SCHEME_WORDS or lowered in _PRESENCE_WORDS or _SHORT_NUMBER.fullmatch(raw):
            continue
        opening = _QUOTED.match(raw)
        if in_code and len(raw) <= len(opening.group()) + 1:
            continue
        prefix = opening.group() if opening else ""
        closing = opening.group(2) if opening and len(raw) > len(prefix) and raw.endswith(opening.group(2)) else ""
        content = raw[len(prefix) : len(raw) - len(closing)]
        words = name_words(head.group(1))
        if _is_time(words, content):
            continue
        # Heads inside a kept URL are not skipped, so one there that kept the rest of the run too would make this quadratic.
        if head.start() >= url_end and _is_oauth_endpoint(words, content):
            url_end = value.end()
            continue
        out.append(f"{text[pos : head.end()]}{prefix}{REDACTED}{closing}")
        pos = value.end()
    if not out:
        return text
    out.append(text[pos:])
    return "".join(out)


def _redact_urls(text: str) -> str:
    budget = _URL_BUDGET
    out: list[str] = []
    last = 0
    for start, end in url_spans(text):
        url = text[start:end]
        if is_ambiguous_url(url):
            # The parsers disagree about where its host is (a `/`, `?`, `#` or port in the user
            # info), so the query pass cannot tell what is a password: show nothing of it.
            redacted = REDACTED_URL
        elif len(url) <= _MAX_URL_LENGTH and len(url) <= budget:
            budget -= len(url)
            redacted = redact_sensitive_query_params(url)
        else:
            redacted = redact_url(url)
        if redacted != url:
            out.append(text[last:start])
            out.append(redacted)
            last = end
    if not out:
        return text
    out.append(text[last:])
    return "".join(out)


def redact_secrets_in_text(text: str) -> str:
    """``text`` with credentials masked: private keys, this process's secret
    env values, known key shapes (``phpat_``, ``sk-``, ``AKIA``, ``xox*-``,
    ``AIza``, GitHub tokens, JWTs, Google OAuth ``ya29.``/``1//0`` tokens,
    GitLab ``glpat-``/``gloas-``, Notion ``ntn_``/``secret_``, Atlassian
    ``ATATT``, Linear ``lin_api_``/``lin_oauth_``), credential-named ``name: value`` pairs,
    ``Bearer``/``Basic`` credentials, and URL passwords and query secrets.

    A pair value that only describes the credential is kept: a bare presence
    word (``None``, ``true``, ``missing``, ...), a time under a name whose
    last time word no credential word follows (``token_expires_at=1730000000``),
    and an ``http(s)`` scheme, host and path under an OAuth endpoint name
    (``token_url``, ``tokenUri``, ``authorization_endpoint``, ...; a dotted
    ``oauth.tokenUrl`` stays masked).

    On a traceback's source lines a pair in code is masked only when its value
    is a string literal, so ``token = await f()`` stays readable. A bare value
    is kept there: a long number (``password = 12345678``), a non-string local
    that ``capture_locals`` prints under a frame with no source, a one-character
    unterminated literal, a pair after an odd number of escaped quotes inside
    a literal (``'it\\'s token=v'``), and anything under a fake frame line."""
    if not text:
        return text
    lower = text.lower()
    if "PRIVATE KEY" in text:
        text = _redact_private_keys(text)
    for secret in _env_secrets:
        if secret in text:
            text = text.replace(secret, REDACTED)
    if "input_value=" in text:
        text = _PYDANTIC_INPUT_VALUE.sub(rf"\g<1>{REDACTED}", text)
    if any(t in lower for t in _PAIR_TRIGGERS):
        text = _redact_pairs(text)
    # After pairs: a `[REDACTED]` inserted inside a pair value would cut that value short.
    if any(t in lower for t in _KEY_SHAPE_TRIGGERS):
        text = _KEY_SHAPES.sub(REDACTED, text)
    if "bearer" in lower or "Basic" in text:
        text = _AUTH_SCHEME.sub(lambda m: f"{m.group(1) or m.group(2)} {REDACTED}", text)
    if "://" in text:
        text = _redact_urls(text)
    return text


# A value shorter than this is masked only where it stands alone: inside words it would cut letters
# all through the text. A text that has one inside a word is withheld whole (`WITHHELD`) when the value
# could still be a secret there (`_could_be_a_secret`); `1` in `401` or `id` in `invalid` is not.
_MIN_UNBOUNDED_VALUE_CHARS = 4
_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
# `%2541` and `%252541` are escapes too: the `%` of a value's own `%41`, encoded once or more. A server
# can encode each escape of a value a different number of times, so every depth decodes to one byte.
_TEXT_ESCAPE = re.compile(r"%(?:25(?=[0-9A-Fa-f]{2}))*[0-9A-Fa-f]{2}")
# A text is decoded again at most this many times, so a long one stays linear. One that still has an
# escape after them is withheld whole (`WITHHELD`): only an echo built to hide a value nests that deep.
_MAX_DECODE_PASSES = 8
WITHHELD = "[withheld: the text repeats a credential that cannot be masked in it]"


class _TooDeep(Exception):
    """A text still has an escape after `_MAX_DECODE_PASSES` more decodings."""


def _covered_by(value: str, text: str) -> list[tuple[int, int]]:
    """The stretches of ``text`` that occurrences of ``value`` cover, overlapping ones merged, in
    linear time. The C search finds the first occurrence of each stretch; a KMP walk then follows
    only while further occurrences overlap it. A lookahead regex would compare the whole value
    again at every position, which a repetitive value makes quadratic."""
    failure = [0] * len(value)
    k = 0
    for i in range(1, len(value)):
        while k and value[i] != value[k]:
            k = failure[k - 1]
        if value[i] == value[k]:
            k += 1
        failure[i] = k
    stretches: list[tuple[int, int]] = []
    for found in re.finditer(re.escape(value), text):
        start, end = found.span()
        if stretches and start < stretches[-1][1]:
            continue  # inside a stretch the walk already followed
        state, pos = failure[-1], end
        # Only a value whose start is also its end (a border) can recur overlapping itself.
        while state and pos < len(text):
            char = text[pos]
            while state and char != value[state]:
                state = failure[state - 1]
            if char == value[state]:
                state += 1
            pos += 1
            if pos - state >= end:
                break  # the next occurrence, if any, starts after this stretch
            if state == len(value):
                end, state = pos, failure[-1]
        stretches.append((start, end))
    return stretches


class _View(NamedTuple):
    """A text as `_url_decoded` decodes it, one character per byte: where in the text each byte
    starts and ends, and how many of the bytes before each came from an escape."""

    text: str
    starts: list[int]
    ends: list[int]
    escapes_before: list[int]


def _url_decoded(text: str, *, plus_is_space: bool, one_level: bool = False) -> _View:
    """``text`` as a URL (or, with ``plus_is_space``, a form) decodes it, reading `%2541` as one
    escape, or with ``one_level`` as a `%` then `41`. Every encoder keeps a different set of
    characters raw and writes hex in either case, so a value is looked for here, not as each
    encoder would write it."""
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    escaped: list[int] = []

    def plain(stretch: str, at: int) -> None:
        if plus_is_space:
            stretch = stretch.replace("+", " ")
        if stretch.isascii():
            chars.append(stretch)
            starts.extend(range(at, at + len(stretch)))
            ends.extend(range(at + 1, at + len(stretch) + 1))
            escaped.extend([0] * len(stretch))
            return
        for offset, char in enumerate(stretch):
            encoded = char.encode("utf-8", "surrogatepass")
            chars.append(encoded.decode("latin-1"))
            starts.extend([at + offset] * len(encoded))
            ends.extend([at + offset + 1] * len(encoded))
            escaped.extend([0] * len(encoded))

    copied_to = 0
    for escape in (_PERCENT_ESCAPE if one_level else _TEXT_ESCAPE).finditer(text):
        plain(text[copied_to:escape.start()], copied_to)
        chars.append(chr(int(escape.group()[-2:], 16)))
        starts.append(escape.start())
        ends.append(escape.end())
        escaped.append(1)
        copied_to = escape.end()
    plain(text[copied_to:], copied_to)
    return _View("".join(chars), starts, ends, [0, *accumulate(escaped)])


def _decodings(text: str) -> list[dict[str, bool]]:
    """How ``text`` can be decoded, as arguments for `_url_decoded`: as a URL always (a text with no
    escape decodes to itself, where a value a server decoded before it echoed it still shows), as
    a form if it has a `+`, and each also one level only if it has a `%25`, which is the encoded `%`
    of a value's own escape or a `%` a server encoded after it decoded the value."""
    return [
        {"plus_is_space": plus_is_space, "one_level": one_level}
        for plus_is_space in ((False, True) if "+" in text else (False,))
        for one_level in ((False, True) if "%25" in text else (False,))
    ]


def _fully_decoded(view: _View) -> _View | None:
    """``view`` decoded again until nothing changes, mapped to the text it came from, or None if it
    has no escape left. A server can encode the characters of an escape themselves: `%25%32%35%34%31`
    decodes to `%2541`, and that to `A`. Raises `_TooDeep` if it still has one after
    `_MAX_DECODE_PASSES`."""
    text, starts, ends = view.text, view.starts, view.ends
    escaped = [after - before for before, after in zip(view.escapes_before, view.escapes_before[1:])]
    changed = False
    for _ in range(_MAX_DECODE_PASSES):
        chars: list[str] = []
        new_starts: list[int] = []
        new_ends: list[int] = []
        new_escaped: list[int] = []
        copied_to = 0
        for escape in _TEXT_ESCAPE.finditer(text):
            start, end = escape.span()
            chars.append(text[copied_to:start])
            new_starts += starts[copied_to:start]
            new_ends += ends[copied_to:start]
            new_escaped += escaped[copied_to:start]
            chars.append(chr(int(escape.group()[-2:], 16)))
            new_starts.append(starts[start])
            new_ends.append(ends[end - 1])
            new_escaped.append(1)
            copied_to = end
        if not copied_to:
            break
        chars.append(text[copied_to:])
        text = "".join(chars)
        starts = new_starts + starts[copied_to:]
        ends = new_ends + ends[copied_to:]
        escaped = new_escaped + escaped[copied_to:]
        changed = True
    else:
        if _TEXT_ESCAPE.search(text):
            raise _TooDeep
    return _View(text, starts, ends, [0, *accumulate(escaped)]) if changed else None


def _views(text: str) -> Iterator[_View]:
    """``text`` as each of `_decodings` decodes it, and each of those decoded until nothing changes."""
    for decoding in _decodings(text):
        view = _url_decoded(text, **decoding)
        yield view
        if "%" in view.text and (fully := _fully_decoded(view)):
            yield fully


def _as_bytes(value: str) -> str:
    return value.encode("utf-8", "surrogatepass").decode("latin-1")


# An escape such as `\n` in JSON text ends the word before it, though a letter is next.
_STANDS_ALONE = r"(?=(?:(?<![A-Za-z0-9])|(?<=\\[a-z]))({})(?![A-Za-z0-9]))"


def _is_short(value: str) -> bool:
    return len(value) < _MIN_UNBOUNDED_VALUE_CHARS


def _decoded_forms(value: str) -> set[str]:
    """``value`` as a decoded view of a text can hold it. Decoded by the same `_url_decoded`, each
    escape it holds itself (`%41`, `%2541`) is the byte the text's copy decodes to, whether the text
    left that `%` raw or encoded it, or a server decoded the value first. Decoded one level (each
    `%XX` once), it is what the view of a text that encoded the whole value (`quote`) holds. Decoded
    until nothing changes, it is what a server that decoded it, then encoded each byte any number of
    times, leaves in the view (`%9%61` decodes to `%9a`, then to one byte). Each also as a form decodes
    it, since a server can read a `+` of the value as a space."""
    forms = set()
    for plus_is_space in (False, True):
        forms |= {
            _url_decoded(value, plus_is_space=plus_is_space, one_level=one_level).text for one_level in (False, True)
        }
        fully = _url_decoded(value, plus_is_space=plus_is_space).text
        # Each pass makes the form shorter, and a value is one this process sends, so no cap is needed.
        while (decoded := _TEXT_ESCAPE.sub(lambda escape: chr(int(escape.group()[-2:], 16)), fully)) != fully:
            fully = decoded
        forms.add(fully)
    return forms


def _spans_in_view(form: str, view: _View, *, short: bool, plain_alone: bool = False) -> list[tuple[int, int]]:
    """Where a decoded ``view`` holds ``form``, as stretches of the text it came from. A form of 4
    or more characters of a long value counts anywhere. A shorter form, or a short value's, counts
    only where the text spelled part of it with an escape, since the text as written is searched
    already and a plain `ab` in `table` is not `a%62`; a short value's also only where it stands
    alone. With ``plain_alone``, a shorter form of a long value also counts with no escape where it
    stands alone, as a server that decoded `%6B9z` echoes `k9z`."""
    if not short and len(form) >= _MIN_UNBOUNDED_VALUE_CHARS:
        return [(view.starts[start], view.ends[end - 1]) for start, end in _covered_by(form, view.text)]
    if short:
        found = [m.span(1) for m in re.finditer(_STANDS_ALONE.format(re.escape(form)), view.text)]
    else:
        # Every occurrence, overlapping ones too, since one the check drops can hide the next. A form
        # this short has few characters to compare at each.
        found, at = [], view.text.find(form)
        while at != -1:
            found.append((at, at + len(form)))
            at = view.text.find(form, at + 1)
    alone = (
        {m.span(1) for m in re.finditer(_STANDS_ALONE.format(re.escape(form)), view.text)}
        if plain_alone and not short else set()
    )
    return [
        (view.starts[start], view.ends[end - 1]) for start, end in found
        if view.escapes_before[end] > view.escapes_before[start] or (start, end) in alone
    ]


def _spans_in(forms: Iterable[tuple[str, bool]], text: str) -> list[tuple[int, int]]:
    """Where ``text`` holds one of ``forms``, each a form of a value and whether that value is short:
    a long value's form anywhere, in linear time, and a short value's only where it stands alone."""
    return [
        *(span for form, short in forms if not short for span in _covered_by(form, text)),
        *(
            m.span(1)
            for form, short in forms if short
            for m in re.finditer(_STANDS_ALONE.format(re.escape(form)), text)
        ),
    ]


def _value_spans(values: set[str], text: str) -> list[tuple[int, int]]:
    """Where ``text`` holds one of ``values``: as written (or as its UTF-8 bytes, which a server can
    echo as Latin-1), and as a URL or a form decodes it. A value is long or short as it was sent,
    whatever length a form of it has (`%6B9z` decodes to `k9z`)."""
    spans = [
        span
        for v in values
        for form in {v, _as_bytes(v)}
        for span in _spans_in({(form, _is_short(v))}, text)
    ]
    # A server that decodes a value once can leave a `%` the views below would read as an escape
    # (`abc%9%41def` becomes `abc%9Adef`), so a long value's decoded forms are looked for as written too,
    # as bytes and as the UTF-8 text they spell.
    spans += _spans_in(
        {
            (text_form, False)
            for v in values if not _is_short(v)
            for form in _decoded_forms(v)
            for text_form in (form, form.encode("latin-1").decode("utf-8", "replace"))
            if len(text_form) >= _MIN_UNBOUNDED_VALUE_CHARS
        },
        text,
    )
    for view in _views(text):
        for v in values:
            for form in _decoded_forms(v):
                spans += _spans_in_view(form, view, short=_is_short(v), plain_alone=True)
    return spans


def _withholds(masked: str, short_secrets: list[str]) -> bool:
    """Whether a short value that could be a secret is still in ``masked``, inside a word, in any form."""
    unmasked = masked.replace(REDACTED, "\0")  # so a short value can't match inside the mask itself
    if any(form in unmasked for v in short_secrets for form in {v, _as_bytes(v)}):
        return True
    for view in _views(unmasked):
        if any(_spans_in_view(form, view, short=False) for v in short_secrets for form in _decoded_forms(v)):
            return True
    return False


def _could_be_a_secret(short_value: str) -> bool:
    """Whether a value under 4 characters still means something inside a word: 3 characters with a
    digit (`k9z`). Shorter ones and plain words (`1`, `us`, `key`) are in ordinary text everywhere,
    and withholding every text that has them would hide the error the model has to correct."""
    return len(short_value) >= 3 and any(c.isdigit() for c in short_value)


def redact_values(text: str, values: Iterable[object]) -> str:
    """``text`` with each of ``values`` masked, at any length: credentials this process sent, which
    a server can echo with no shape ``redact_secrets_in_text`` knows. A value with spaces
    (``Bearer <key>``) is masked whole and by its last word, which may be echoed alone. A value is
    also found as a JSON string holds it (quotes and backslashes escaped) and as a URL or a form
    holds it (any of its characters percent-encoded, in either case of hex), and overlapping matches
    are masked as one, so no part of either survives. A value under 4 characters is masked where it
    stands alone, encoded or not; if one that could still be a secret is also inside a word, the
    whole text is ``WITHHELD``, as is a text that still has an escape after `_MAX_DECODE_PASSES`
    decodings."""
    found = {part for v in values if isinstance(v, str) for part in (v.strip(), *v.split()[-1:]) if part}
    found |= {json.dumps(v, ensure_ascii=ascii_only)[1:-1] for v in found for ascii_only in (False, True)}
    if not text or not found:
        return text
    try:
        spans = sorted(_value_spans(found, text))
    except _TooDeep:
        return WITHHELD
    merged: list[list[int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    pieces, copied_to = [], 0
    for start, end in merged:
        pieces += [text[copied_to:start], REDACTED]
        copied_to = end
    masked = "".join(pieces) + text[copied_to:]
    if _withholds(masked, [v for v in found if _is_short(v) and _could_be_a_secret(v)]):
        return WITHHELD
    return masked



URL_PATTERN = re.compile(r"https?://\S+")
# OpenAI-style organization/project/account ids (org-abc123, proj_x9...). A digit is required and
# `.py`/`(` must not follow, so our own names (org_context.py, org_id_hash, account_service.get) survive.
# The digit is checked in `_mask_provider_account_id`: a lookahead here would rescan the rest of the
# token at every `org-` in it, which is quadratic.
PROVIDER_ACCOUNT_ID_PATTERN = re.compile(r"\b(?:org|proj|acct|account)[-_][A-Za-z0-9_-]{4,}\b(?!\.py|\()")
_DIGIT_AHEAD = re.compile(r"[A-Za-z0-9_-]*\d")


def _mask_provider_account_id(match: re.Match[str]) -> str:
    # From the match start, as the prefix has no digit; the digit may sit past where `(?!\.py|\()` ended the match.
    return "[redacted]" if _DIGIT_AHEAD.match(match.string, match.start()) else match.group()


def redact_error_for_log(error_msg: str, max_len: int = 1000) -> str:
    """The raw error with URLs, account ids and credentials masked, capped at `max_len`.

    A provider's error can echo the request URL, whose query string may carry
    a credential (Google's REST endpoints accept `?key=`), or a request header.
    """
    text = URL_PATTERN.sub("[url]", error_msg)
    text = PROVIDER_ACCOUNT_ID_PATTERN.sub(_mask_provider_account_id, text)
    return redact_secrets_in_text(text)[:max_len]

# `input` is the rejected value itself and `ctx` can quote it back.
_UNSAFE_VALIDATION_ERROR_KEYS = frozenset({"input", "ctx"})


def log_safe_validation_errors(errors: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Pydantic or FastAPI validation errors reduced to what a log may hold:
    each error's ``loc``, ``type`` and ``msg``, never the rejected input."""
    return [{k: v for k, v in error.items() if k not in _UNSAFE_VALIDATION_ERROR_KEYS} for error in errors]

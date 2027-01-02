"""Remove credentials from session text.

``secret_scan`` is written for source files, where a secret sits in an assignment at the start of a line. A session also
holds shell commands and HTTP headers, so this adds the forms those take. The plugin runs a copy of both files before
upload (``integrations/claude-code``); the server runs them again because it cannot trust the client's version.

Keep this module free of third-party imports and valid on Python 3.9: the plugin ships it as is.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

try:
    from app.modules.parsers.code_parser.secret_scan import redact_secrets
except ImportError:  # the plugin's copy, beside its copy of secret_scan
    from secret_scan import redact_secrets  # type: ignore[no-redef]

__all__ = ["redact_text"]

_MARK = "«REDACTED:{}»"
_PAT = re.compile(r"\bphpat_[A-Za-z0-9._\-]{16,}")
_AUTH_HEADER = re.compile(r"(?i)\b(authorization\\?[\"']?\s*[:=]\s*\\?[\"']?(?:bearer|basic|token)\s+)([A-Za-z0-9._~+/=\-]{8,})")
_BEARER = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=\-]{20,})")
_NAME = r"[A-Za-z0-9_\-]{0,40}(?:password|passwd|secret|token|api[_\-]?key|access[_\-]?key|credential)[A-Za-z0-9_\-]{0,20}"
# `FOO_TOKEN=value cmd` and `--password value` anywhere in a line. `$VAR` and `$(…)` are references, not values.
_INLINE = re.compile(rf"(?i)(?<![A-Za-z0-9_\-])({_NAME}=)([\"']?)([^\s\"'$<`«&|;,)]{{8,}})")
_FLAG = re.compile(rf"(?i)(?<!\S)(--{_NAME}[ =])([\"']?)([^\s\"'$<`«\-][^\s\"'`]{{7,}})")


def _escaped(quote: int) -> str:
    r"""One step inside a text that group ``quote`` opened as `\"`: it ends at the next `\"`, and `\\\"` is part of it.
    The alternatives never overlap, so a text without an end is read only once."""
    return rf"(?:\\\\(?:\\[^\n]|(?!\\[^\n]))|\\(?!\\|\{quote})|(?!\{quote})[^\n\\])"


# `X-Api-Key: value` and `"api_key": "value"` anywhere in a line. An address (`token_url: https://…`) and the tag of an
# image (`registry/token-service:v1.20.3`) are not values. A quoted value is read to its closing quote; what starts as a
# reference, or is a mark and nothing else, is not one.
_ADDRESS = r"[a-z][a-z0-9+.\-]{0,20}://"
_NO_VALUE = rf"(?![\s$<`]|\{{\{{|{_ADDRESS}|«[^»\n]{{0,40}}»\\?[\"'])"
_COLON = re.compile(
    rf"(?i)(?<![A-Za-z0-9_\-/]){_NAME}\\?[\"']?[ \t]{{0,8}}:[ \t]{{0,8}}"
    rf"(?:\\([\"']){_NO_VALUE}({_escaped(1)}{{8,}})(?=\\\1)"
    rf"|([\"']){_NO_VALUE}((?:\\[^\n]|(?!\3)[^\n\\]){{8,}})(?=\3)"
    rf"|\\?[\"']?(?!{_ADDRESS})([^\s\"'$<`«:(\[{{\\][^\s\"'`<«\\,;)}}]{{7,}}))"
)
# The name itself ends in the word (`password`, `x_api_key`), so what it holds is the secret; `token_help` is about one.
_HOLDS_SECRET = re.compile(r"(?i)(?:password|passwd|secret|token|api[_\-]?key|access[_\-]?key|credential)$")

# The `user:password` of a curl command is found by reading the line as the shell does, because the shell joins what
# stands side by side: `'app:'"two words"9` is one word. A string that holds a command, as in JSON, in source code or after
# `bash -c`, is unescaped and read the same way.
_LINE_WITH_CURL = re.compile(r"(?i)\bcurl\b(?:[^\\\n]+|\\(?:\r\n|[\s\S]))*")  # lines continued with a backslash are one
_IS_CURL = re.compile(r"(?i)\bcurl(?:\.exe)?\W*\Z")
# `-u`, also as `-sSu` or `-uuser:…`, `--user=`, and for a proxy. Group 1: what follows in the same word.
_USER_OPTION = re.compile(r"(?:--(?:proxy-)?user(?:=|\Z)|-[#0-46afgijklnpqsvBGIJLNORSZ]{0,12}[uU])([\s\S]*)")
_USER_ITEM = re.compile(
    r"""(["'])(?:--(?:proxy-)?user|-[#0-46afgijklnpqsvBGIJLNORSZ]{0,12}[uU])\1\s*,\s*(?=["'])"""  # `"-u", "user:…"`
)
_ITEM_JOINED = re.compile(r"""\s*(?:\+\s*)?(?=["'])""")  # `"app:" "secret"`, `"app:" + "secret"`
_BARE = re.compile(r"""[^\s\\'"`$;|&():]+""")
_IN_QUOTES = re.compile(r"""[^\\"`$:]+""")
_SPACES = re.compile(r"[ \t\r\f\v]+")
_END_OF_STRING = {quote: re.compile(rf"(?:[^\\{quote}]|\\[\s\S])*{quote}") for quote in "\"'"}
_ESCAPED = re.compile(r"""\\(["'\\$`/nrt])""")
_CUT_STRING = re.compile(r"""[^"\\]*\\"(?:[^"\\]|\\[\s\S])*\Z""")  # `{\"command\": \"curl`: the string began on an earlier line
_BRACKET = re.compile(r"\$\(|[()]")
_OPENING = re.compile(r"""\$?(\\?["'])""")
_PLACEHOLDER = re.compile(r"""(?:<[^<>\n]*>|«[^»\n]*»)(?:\\*["'])*\Z""")
_MAX_USER = 200
_MAX_DEPTH = 8


class _Word:
    """A word of a command: its start, its text without quotes (as much as an option or a name needs), and where the first
    colon is, with the quote around it and the place of the quote that ends this."""

    __slots__ = ("close", "colon", "quote", "start", "text")

    def __init__(self, start: int) -> None:
        self.start, self.text, self.colon, self.quote, self.close = start, "", -1, "", -1

    def add(self, text: str) -> None:
        if len(self.text) <= _MAX_USER:
            self.text += text[:_MAX_USER]

    def found_colon(self, at: int, quote: str = "") -> None:
        if self.colon < 0:
            self.colon, self.quote = at + 1, quote


class _Command:
    """The command being read: of the line, or in a `$(…)` or backticks (``ends``)."""

    __slots__ = ("curl", "ends", "quoted", "value", "word")

    def __init__(self, ends: str = "") -> None:
        self.ends, self.word = ends, None
        self.curl = self.value = self.quoted = False  # value: the next word is the user; quoted: inside "…"

    def reads_user(self) -> bool:
        return self.curl and (self.value or bool(self.word and _USER_OPTION.match(self.word.text)))


class _Reader:
    """Reads ``text``. ``places`` holds where each of its characters is in the original, and one more for its end."""

    def __init__(self, text: str, places: Sequence[int], found: list[tuple[int, int, int, int]], depth: int = 0) -> None:
        self.text, self.places, self.found, self.depth = text, places, found, depth
        self.last_bracket = self.last_quote = -1  # of the lines being read

    def read(self, at: int, end: int) -> int:
        """Read the commands from ``at`` to ``end``, or as far as a quoted password goes past it; returns where it stopped."""
        text, commands = self.text, [_Command()]
        self.last_bracket, self.last_quote = text.rfind(")", at, end), text.rfind('"', at, end)
        self.items(at, end)
        while at < end:
            command, char = commands[-1], text[at]
            if not command.quoted and (char.isspace() or char in ";|&)" or (char == "`" and command.ends == "`")):
                if char == "&" and text[at + 1:at + 2] != "&" and command.word:
                    command.word.add(char)  # `https://…?a=1&b=2`, which people also write without quotes
                    at += 1
                    continue
                self.finish(command, at)
                if char == command.ends and len(commands) > 1:
                    commands.pop()
                elif char in ";|&)\n":
                    command.curl = command.value = False
                spaces = _SPACES.match(text, at, end)
                at = spaces.end() if spaces else at + 1
                continue
            word = command.word = command.word or _Word(at)
            if char == '"' and command.quoted:
                command.quoted = False
                if word.quote == '"' and word.close < 0:
                    word.close = at
                at += 1
            elif char == "\\":
                at = self.backslash(command, at, end)
            elif char in "$`" and self.opens_command(at, end):
                commands.append(_Command(")" if char == "$" else "`"))
                at += 2 if char == "$" else 1
            elif char in "\"'" or (char == "$" and not command.quoted and text[at + 1:at + 2] in ("'", '"')):
                if command.quoted:
                    word.add(char)
                    at += 1
                else:
                    at, longer = self.quote(command, at, end)
                    if longer > end:
                        self.last_bracket, self.last_quote = text.rfind(")", at, longer), text.rfind('"', at, longer)
                        end = longer
            elif char == ":":
                word.add(char)
                word.found_colon(at, '"' if command.quoted else "")
                at += 1
            else:
                plain = (_IN_QUOTES if command.quoted else _BARE).match(text, at, end)
                stop = plain.end() if plain else at + 1
                word.add(text[at:min(stop, at + _MAX_USER)])
                at = stop
        for command in reversed(commands):
            self.finish(command, end)
        return end

    def backslash(self, command: _Command, at: int, end: int) -> int:
        text, word = self.text, command.word
        following = text[at + 1:at + 2]
        if following == "\n" or text.startswith("\r\n", at + 1):  # the word goes on in the next line
            if word.start == at:
                command.word = None
            return min(end, at + (2 if following == "\n" else 3))
        if following in ("'", '"') and not command.quoted and command.reads_user() and at in (word.start, word.colon):
            closing = text.find(text[at:at + 2], at + 2, end)  # a string around the command whose start was cut off
            if closing >= 0 and closing == text.find(following, at + 2, end) - 1:
                inside = text.find(":", at + 2, closing)
                if inside >= 0:
                    word.found_colon(inside, text[at:at + 2])
                    word.close = closing if word.colon == inside + 1 else word.close
                word.add(text[at + 2:min(closing, at + _MAX_USER)])
                return closing + 2
        word.add(following)
        if following == ":":
            word.found_colon(at + 1, '"' if command.quoted else "")
        return min(end, at + 2)

    def opens_command(self, at: int, end: int) -> bool:
        if self.text[at] == "`":
            return 0 <= self.text.find("`", at + 1, end)
        return self.text.startswith("$(", at) and at < self.last_bracket

    def quote(self, command: _Command, at: int, end: int) -> tuple[int, int]:
        """Read on from an opening quote. Returns the place after the quoted text, and the new end of what is read."""
        text, word, start = self.text, command.word, at
        source = text[at] == "$"
        at += source
        quote, is_user = text[at], command.reads_user()
        before, after = text[start - 1:start] if start else "", text[at + 1:at + 2]
        if not is_user and not source and before.isalnum() and (quote == "'" or not after or after.isspace()):
            return at + 1, end  # an apostrophe, or the end of a string that began on an earlier line
        escapes = quote == '"' or source
        limit = len(text) if is_user else end  # a password may hold a line break
        if escapes:
            found = _END_OF_STRING[quote].match(text, at + 1, limit)
            closing = found.end() - 1 if found else -1
        else:
            closing = text.find(quote, at + 1, limit)
        if closing < 0:
            if is_user and after.strip():  # never closed: all of the line
                inside = self.colon_in(at + 1, end, quote)
                if inside >= 0:
                    word.found_colon(inside, quote)
                return end, end
            return at + 1, end
        if quote == '"' and not source and self.nested(at + 1, closing):
            command.quoted = True  # quotes in a `$(…)` in quotes: read piece by piece
            return at + 1, end
        if closing >= end:
            newline = text.find("\n", closing)
            end = newline if newline >= 0 else len(text)
        inside = self.colon_in(at + 1, closing, quote)
        if inside >= 0 and word.colon < 0:
            word.found_colon(inside, quote)
            word.close = closing
        word.add(text[at + 1:min(closing, at + 1 + _MAX_USER)])
        self.string(at + 1, closing, escapes=escapes)
        return closing + 1, end

    def nested(self, start: int, closing: int) -> bool:
        """Whether a `$(` in this text is closed only after the quote that seems to end it."""
        if closing > self.last_bracket or self.text.find("$(", start, closing) < 0 or self.text.find(")", closing) > self.last_quote:
            return False
        depth = 0
        for bracket in _BRACKET.finditer(self.text, start, closing):
            escaped = bracket.group() == "$(" and self.text[bracket.start() - 1] == "\\"
            if bracket.group() == "$(" and not escaped:
                depth += 1
            elif depth:
                depth += 1 if bracket.group() != ")" else -1
        return depth > 0

    def colon_in(self, start: int, end: int, quote: str) -> int:
        """The first colon of a quoted text that is in no `$(…)` and no backticks; -1 when there is none near."""
        text, end = self.text, min(end, start + _MAX_USER + 1)
        if quote == "'":
            return text.find(":", start, end)
        depth, ticks = 0, False
        for at in range(start, end):
            char = text[at]
            if char == "`":
                ticks = not ticks
            elif char == "(" and (depth or text[at - 1] == "$"):
                depth += 1
            elif char == ")" and depth:
                depth -= 1
            elif char == ":" and not depth and not ticks:
                return at
        return -1

    def string(self, start: int, end: int, *, escapes: bool) -> None:
        """Read the commands in a string."""
        if self.depth >= _MAX_DEPTH or end - start < len("curl -u a:b") or not _LINE_WITH_CURL.search(self.text, start, end):
            return
        if not escapes or self.text.find("\\", start, end) < 0:
            text, places = self.text[start:end], self.places[start:end + 1]
        else:
            pieces, places, at = [], [], start
            for escape in _ESCAPED.finditer(self.text, start, end):
                pieces += self.text[at:escape.start()], {"n": "\n", "r": "\r", "t": "\t"}.get(escape.group(1), escape.group(1))
                places.extend(self.places[at:escape.start() + 1])
                at = escape.end()
            text = "".join([*pieces, self.text[at:end]])
            places.extend(self.places[at:end + 1])
        _Reader(text, places, self.found, self.depth + 1).read(0, len(text))

    def finish(self, command: _Command, end: int) -> None:
        """A word ends."""
        word, command.word = command.word, None
        command.quoted = False
        if word is None:
            return
        option = None if command.value or not command.curl else _USER_OPTION.match(word.text)
        if command.value or option:
            command.value = bool(option) and not option.group(1)
            if not command.value:
                self.password(word.start, word.colon, word.quote, word.close, end)
        elif _IS_CURL.search(word.text):
            command.curl = True

    def items(self, start: int, end: int) -> None:
        """The user as an item of a list in source code: `["curl", "-u", "user:password"]`."""
        curl = _LINE_WITH_CURL.search(self.text, start, end)
        for option in _USER_ITEM.finditer(self.text, curl.start(), end) if curl else ():
            at, word = option.end(), _Word(option.end())
            while True:
                quote = self.text[at]
                found = _END_OF_STRING[quote].match(self.text, at + 1, end)
                if not found:
                    break
                inside = self.text.find(":", at + 1, found.end() - 1) if word.colon < 0 else -1
                if inside >= 0:
                    word.found_colon(inside, quote)
                    word.close = found.end() - 1
                at = found.end()
                joined = _ITEM_JOINED.match(self.text, at, end)
                if not joined or joined.end() >= end:
                    break
                at = joined.end()
            self.password(word.start, word.colon, word.quote, word.close, at)

    def password(self, start: int, colon: int, quote: str, close: int, end: int) -> None:
        """Note the password between ``colon`` and ``end``, if it is one: not nothing, a reference, a placeholder or a mark."""
        raw = self.text[colon:end]
        if not 0 <= colon < end or colon - start > _MAX_USER + 12 or raw.startswith("//"):
            return
        at, literal = 0, quote.endswith("'")
        while True:
            if quote and raw.startswith(quote, at):
                at, quote = at + len(quote), ""
                joined = _ITEM_JOINED.match(raw, at)
                at = joined.end() if joined else at
            elif not quote and (opening := _OPENING.match(raw, at)):
                at, quote = opening.end(), opening.group(1)
                literal = quote.endswith("'")
            else:
                break
        if not raw[at:].strip() or _PLACEHOLDER.match(raw, at) or (raw[at] in "$`" and not literal):
            return  # between single quotes the shell reads `$` as a character
        after = close + len(self.text[close:close + 1]) + (self.text[close:close + 1] == "\\") if close >= 0 else -1
        self.found.append((self.places[colon], self.places[end], *((self.places[close], self.places[after]) if close >= 0 else (0, 0))))


def _curl_passwords(text: str) -> str:
    found: list[tuple[int, int, int, int]] = []
    at, reader = 0, _Reader(text, range(len(text) + 1), found)
    while line := _LINE_WITH_CURL.search(text, at):
        start, at = max(at, text.rfind("\n", 0, line.start()) + 1), line.end()
        if _CUT_STRING.match(text, start, line.start()):
            reader.string(start, at, escapes=True)
        else:
            at = reader.read(start, at)
    out: list[str] = []
    done = 0
    for start, end, close, after in sorted(found, key=lambda place: (place[0], -place[1])):
        if start >= done:  # not inside one that is gone already
            out += text[done:start], _MARK.format("curl-password"), text[close:after]
            done = end
    return "".join([*out, text[done:]])


def _value(kind: str, group: int):  # noqa: ANN202
    def sub(m: re.Match[str]) -> str:
        value = m.group(group)
        # Code (`token=get_token()`, `api_key=settings.key`) and plain words are not values.
        if "(" in value or not any(c.isdigit() for c in value):
            return m.group(0)
        return "".join(m.groups()[: group - 1]) + _MARK.format(kind)
    return sub


def _named(m: re.Match[str]) -> str:
    quoted = m.group(2) or m.group(4)
    value = quoted or m.group(5)
    words = value.split()
    first = words[0]
    before = m.group(0)[: -len(value)]
    secret = len(first) >= 8 and any(c.isdigit() for c in first) and (quoted or "(" not in value)
    # Under another name the first word decides, so that a sentence (`"token_help": "Paste the token from step 2"`) is kept.
    if quoted and not secret and _HOLDS_SECRET.search(before.split(":")[0].rstrip("\\\"' \t")):
        secret = any(c.isdigit() for word in words if word[0] not in "$<{«" for c in word)
    if secret or "«REDACTED:" in first:  # a mark with more behind it: an earlier rule took only a part
        return before + _MARK.format("named-secret")
    return before + _COLON.sub(_named, value) if quoted else m.group(0)


def redact_text(text: str) -> str:
    text = redact_secrets(text).text
    if "phpat_" in text:
        text = _PAT.sub(_MARK.format("pipeshub-token"), text)
    lowered = text.lower()
    if "authorization" in lowered:
        text = _AUTH_HEADER.sub(lambda m: m.group(1) + _MARK.format("auth-header"), text)
    if "bearer" in lowered:
        text = _BEARER.sub(lambda m: m.group(1) + _MARK.format("bearer"), text)
    if "=" in text:
        text = _INLINE.sub(_value("inline-secret", 3), text)
    if "--" in text:
        text = _FLAG.sub(_value("flag-secret", 3), text)
    if ":" in text:
        text = _COLON.sub(_named, text)
        if "curl" in lowered:
            text = _curl_passwords(text)
    return text

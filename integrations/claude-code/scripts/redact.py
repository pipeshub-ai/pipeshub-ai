"""Remove credentials from session text.

``secret_scan`` is written for source files, where a secret sits in an assignment at the start of a line. A session also
holds shell commands and HTTP headers, so this adds the forms those take. The plugin runs a copy of both files before
upload (``integrations/claude-code``); the server runs them again because it cannot trust the client's version.

Keep this module free of third-party imports and valid on Python 3.9: the plugin ships it as is.
"""
from __future__ import annotations

import re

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

# The `user:password` of a curl command is read as one shell word, because the shell joins what stands side by side:
# `'app:'"two words"9`. A command goes to its line's end, lines continued with a backslash included.
_CURL = re.compile(r"(?i)\bcurl\b(?:[^\\\n]+|\\(?:\r\n|[\s\S]))*")
# `-u`, also as `-sSu` or `--user=`, or for a proxy, up to where its value starts. Group 1: the option is an item of a list.
_CURL_USER = re.compile(
    r"""(?<![^\s"',\[])(?:--(?:proxy-)?user(?![\w\-])|-[#0-46afgijklnpqsvBGIJLNORSZ]{0,12}[uU])"""
    r"""(?:(\\*["'](?=\s*,))|\\*["'](?=\s))?(?:[\s=,]|\\(?=\s)){0,40}"""
)
# What says where a curl command and the string around it start and end.
_SHELL = re.compile(
    r"""(?<!\\)(?P<slashes>\\*)(?P<quote>["'])|(?P<open>\$\()|(?P<close>\))|(?P<tick>`)|(?<!\\)(?P<end>;|&&|\|)|(?P<curl>(?i:\bcurl\b))"""
)
#: How deep a quote is, by the backslashes before it: none, one in a string, three in a string of a string.
_LEVELS = {0: 0, 1: 1, 3: 2}


def _level(slashes: int) -> int:
    r"""The same after escaped backslashes: `"C:\\\\"` ends with a plain quote. -1: deeper than what is read here."""
    return next((level for level in range(len(_LEVELS)) if slashes % 2 ** (level + 1) == 2**level - 1), -1)


_QUOTES = re.compile(r"""(?<!\\)(\\*)(["'])""")
#: A quote that opens a piece of a word; `$'…'` and `$"…"` are quotes too.
_OPENING = re.compile(r"""(\$?)(\\\\\\|\\|)(["'])""")
_PLAIN = re.compile(r"""[^\s;|&)`"'\\$:]+""")
_SLASHES = re.compile(r"\\+")
_PARENTHESIS = re.compile(r"[()]")
_TICKS = re.compile(r"`[^`\n]+`")
#: Between two literals of one item in source code: `"app:" "secret"`, `"app:" + "secret"`.
_JOINED = re.compile(r"""\s*(?:\+\s*)?(?=\\*["'])""")
_PLACEHOLDER = re.compile(r"""(?:<[^<>\n]*>|«[^»\n]*»)(?:\\*["'])*\Z""")
_MAX_USER = 200


class _Around:
    """What stands open around a place in a line: quotes, `$(` and backticks; and whether that place is in a curl command."""

    def __init__(self) -> None:
        self.frames: list[tuple[str, list[str], int]] = [("", [""] * len(_LEVELS), 0)]  # the last: the depth outside
        self.curl: tuple[int, list[str]] | None = None
        self.last: dict[tuple[str, int], int] = {}
        self.inner = ""  # a quote of the command itself, in a command that stands in a string

    @property
    def quotes(self) -> list[str]:
        """The open quote of each level, the innermost `$(…)` or backticks only: a command in there has quotes of its own."""
        return self.frames[-1][1]

    @property
    def depth(self) -> int:
        """How many strings the place is inside, which says how the command's own quotes and backslashes are written."""
        return max(self.frames[-1][2], *(level + 1 for level, quote in enumerate(self.quotes) if quote), 0)

    def read(self, text: str, start: int, end: int, line_end: int) -> None:
        for token in _SHELL.finditer(text, start, end):
            kind = token.lastgroup
            if kind == "quote":
                self._quote(text, token)
            elif kind == "curl":
                if not self.curl:
                    self.curl, self.inner = (len(self.frames), list(self.quotes)), ""
            elif kind == "end":
                if self.curl and not self.inner and len(self.frames) == self.curl[0] and self.quotes == self.curl[1]:
                    self.curl = None
            elif "'" in (self.quotes[0], self.inner):
                continue  # between single quotes `$(` and a backtick are characters
            elif (kind == "open" or self.frames[-1][0] != "`") and kind != "close" and token.start() >= self._last(text, kind, line_end):
                continue  # nothing on the line ends it, so it is a character too
            elif kind == "open" or (kind == "tick" and self.frames[-1][0] != "`"):
                self.frames.append(("`" if kind == "tick" else "(", [""] * len(_LEVELS), self.depth))
            elif len(self.frames) > 1 and (kind == "tick" or (self.frames[-1][0] == "(" and not self.quotes[0])):
                self.frames.pop()
                if self.curl and len(self.frames) < self.curl[0]:
                    self.curl = None

    def _last(self, text: str, kind: str, line_end: int) -> int:
        if (kind, line_end) not in self.last:
            self.last[kind, line_end] = text.rfind(")" if kind == "open" else "`", 0, line_end)
        return self.last[kind, line_end]

    def _quote(self, text: str, token: re.Match[str]) -> None:
        level, quote, at = _level(len(token["slashes"])), token["quote"], token.start("quote")
        if quote == self.quotes[0] == "'" and text[at + 1:at + 2].isspace():
            level = 0  # in the shell's `'…'` a backslash is a character
        open_one = self.quotes[level] if level >= 0 else ""
        if level < 0 or (quote == "'" and not open_one and text[at - 1:at].isalnum() and text[at + 1:at + 2].isalpha()):
            return  # an apostrophe (`don't`)
        if open_one not in ("", quote):
            if self.inner in ("", quote):
                self.inner = "" if self.inner else quote
            return
        self.quotes[level] = "" if self.quotes[level] else quote


def _closing(text: str, start: int, end: int, level: int, quote: str, *, escapes: bool) -> tuple[int, int]:
    r"""Where the quoted text from ``start`` ends, and where the text goes on: the same place when its closing quote is
    missing. `\"` does not end a plain quote and `\\\"` does not end a `\"`; the quote of a string around it ends the text.
    ``escapes`` is False for the shell's `'…'`, where a backslash is a character."""
    for found in _QUOTES.finditer(text, start, end):
        slashes, at = len(found.group(1)), found.start(2)
        if found.group(2) != quote:
            continue
        found_level = _level(slashes)
        if found_level == level or not (level or escapes):
            return at - (2**level - 1), at + 1
        if 0 <= found_level < level:
            return found.start(), found.start()
    return end, end


def _after_command(text: str, at: int, end: int, *, ticks: bool) -> int:
    """Where the `$(…)` or the backticks at ``at`` end; ``at`` when there are none, or no end in reach."""
    if text[at] == "`":
        found = _TICKS.match(text, at, end) if ticks else None
        return found.end() if found else at
    if text.startswith("$(", at):
        depth = 0
        for found in _PARENTHESIS.finditer(text, at, min(end, at + _MAX_USER)):
            depth += 1 if found.group() == "(" else -1
            if not depth:
                return found.end()
    return at


def _shell_word(text: str, start: int, end: int, around: _Around, *, item: bool) -> tuple[int, str, int]:
    """Read ``user:password``. Returns where the password starts (-1: there is no colon), the closing quote the colon stands
    before, and the word's end. The quotes that are open ``around`` the command end the word and are not a part of it.
    ``item``: the word is an item of a list in source code, one string literal or a few joined ones."""
    at, colon, close, cut = start, -1, "", False
    quotes, unit = around.quotes, 2**around.depth  # a backslash of the command is written as two in a string
    while at < end:
        plain = _PLAIN.match(text, at, end)
        if plain:
            at = plain.end()
            continue
        char = text[at]
        if char in "$`" and not cut:  # a command in the word, as in `$(whoami):password`
            after = _after_command(text, at, end, ticks=around.frames[-1][0] != "`")
            cut = after == at and text.startswith("$(", at)
            if after > at:
                at = after
                continue
        if char.isspace() or char in ";|&)`":
            break
        if char == ":":
            at += 1
            colon = at if colon < 0 else colon
            continue
        opening = _OPENING.match(text, at, end)
        if not opening:
            if char == "\\":  # a continued line, or a character taken as it is
                slashes = _SLASHES.match(text, at, end).end() - at
                at += slashes
                if slashes // unit % 2 and at < end:
                    at += 2 if text.startswith("\r\n", at) else 1
                    if colon < 0 and text[at - 1] == ":":
                        colon = at
            else:
                at += 1
            continue
        quote, level, inside = opening.group(3), _LEVELS[len(opening.group(2))], opening.end()
        follows = text[inside:inside + 1] if inside < end else ""
        first, word = at in (start, colon), follows.isalnum() or follows == "_"
        if quotes[level] == quote and not word:
            break
        escapes = item or bool(opening.group(1)) or quote == '"'
        if level > around.depth:  # no string is around it: a character, unless the string's start was cut off
            if not follows or follows.isspace() and not first:
                break
            if not first or level > 1 or len(set(_closing(text, inside, end, level, quote, escapes=escapes))) == 1:
                at = inside
                continue
        stop, after = _closing(text, inside, end, level, quote, escapes=escapes)
        if stop == after and not (around.depth or level or item):  # a password may hold a line break
            stop, after = _closing(text, inside, len(text), level, quote, escapes=escapes)
            if stop == after:
                stop = after = end
            else:
                newline = text.find("\n", after)
                end = newline if newline >= 0 else len(text)
        if stop == after and not (first and follows.strip()):
            if not word:
                break
            at = inside
            continue
        if colon < 0 and (found := text.find(":", inside, stop)) >= 0:
            colon, close = found + 1, text[stop:after]
        at = after
        if item:
            joined = _JOINED.match(text, at, end)
            if not joined:
                break
            at = joined.end()
    return colon, close, at


def _is_password(raw: str, close: str) -> bool:
    """Whether the raw text after ``user:`` holds a password, and not nothing, a reference, a placeholder or a mark."""
    at, quote = 0, close
    while True:
        if quote and raw.startswith(quote, at):
            at, quote = at + len(quote), ""
            joined = _JOINED.match(raw, at)
            at = joined.end() if joined else at
        elif not quote and (opening := _OPENING.match(raw, at)):
            at, quote = opening.end(), opening.group(2) + opening.group(3)
        else:
            break
    if not raw[at:].strip() or raw.startswith("//", at) or _PLACEHOLDER.match(raw, at):
        return False
    return raw[at] not in "$`" or quote.endswith("'")  # between single quotes the shell reads `$` as a character


def _curl_passwords(text: str) -> str:
    """``-u`` means other things elsewhere (`docker run -u 1000:1000`), so it counts only in a curl command: up to a `;`,
    `&&` or `|` outside quotes, or the end of the `$(…)` or the backticks it stands in."""
    out: list[str] = []
    done = at = 0
    while command := _CURL.search(text, at):
        at, end, around = command.start(), command.end(), _Around()
        read = text.rfind("\n", 0, at) + 1
        while option := _CURL_USER.search(text, at, end):
            value = option.end()
            around.read(text, read, value, end)
            at = read = value
            if not around.curl:
                continue
            colon, close, at = _shell_word(text, value, end, around, item=bool(option.group(1)))
            end = max(end, at)
            if 0 <= colon < at and colon - value <= _MAX_USER and _is_password(text[colon:at], close):
                out += text[done:colon], _MARK.format("curl-password"), close
                done = at
        at = end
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

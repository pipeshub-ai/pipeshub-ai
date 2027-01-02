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

# The `user:password` of a curl command is read piece by piece (`_curl_password`), because the shell joins what stands
# side by side: `'app:'"two words"9` is one word.
_LINE = re.compile(r"(?:[^\\\n]+|\\(?:\r\n|[\s\S]?))+")  # lines continued with a backslash are one
# What decides where a curl command starts and ends, and its `-u`, `-sSu`, `-uuser:…`, `--user` and `--proxy-user`.
_SHELL = re.compile(
    r"""(?P<quote>\\*["'])|\\+[`;|&$)]?|(?P<open>\$\()|(?P<close>\))|(?P<tick>`)|(?P<end>;|&&|\|)|(?P<curl>(?i:\bcurl\b))"""
    r"""|(?P<option>(?<![^\s"',\[])(?:--(?:proxy-)?user(?![\w\-])|-[#0-46afgijklnpqsvBGIJLNORSZ]{0,12}[uU]))"""
)
# Between the option and its value. Group 1: the option is an item of a list (`"-u", "user:password"`).
_TO_VALUE = re.compile(r"""(\\*["'](?=\s*,))?(?:[\s=,]|\\(?=\s)){0,40}""")
_QUOTE = re.compile(r"""(?<!\\)(\\*)(["'])""")
_BARE = re.compile(r"""(?:[^\s"'\\`;|&)$]+|\$(?!\\*["']))+""")
_SPACE = re.compile(r"\s")
_BACKSLASHES = re.compile(r"\\+")
# After a quote: it ended a string (`"curl -u app:" + password`) and opened nothing.
_OPERATOR = re.compile(r"\s*[+,;)\]}](?!\S)")
_PLACEHOLDER = re.compile(r"""(?:<[^<>\n]*>|«[^»\n]*»)\\*["']*""")
_MAX_USER = 200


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


# An open quote: how many backslashes stand before it (`\"` in a string: 1), its character, and whether a backslash
# escapes it even as a single quote, as in source code and `$'…'` but not in the shell's `'…'`.
def _opened(backslashes: int, char: str, *, escapes: bool) -> tuple[int, str, bool]:
    # `\\"` is an escaped backslash and a plain quote, so only the 0, 1, 3, 7… last backslashes belong to the quote.
    return (backslashes ^ (backslashes + 1)) >> 1, char, escapes


def _closes(quote: tuple[int, str, bool], backslashes: int, char: str) -> bool:
    depth, opener, escapes = quote
    pairs, rest = divmod(backslashes - depth, depth + 1)
    return char == opener and backslashes >= depth and not rest and (pairs % 2 == 0 or (char == "'" and not escapes))


def _is_word(char: str) -> bool:
    return char.isalnum() or char == "_"


def _closing(
    line: str, at: int, quote: tuple[int, str, bool], around: list[tuple[int, str, bool]],
) -> tuple[int, int, bool] | None:
    """Where the text in ``quote`` ends, where the line goes on, and False when a string around the command ended first."""
    for m in _QUOTE.finditer(line, at):
        backslashes, char = len(m[1]), m[2]
        if _closes(quote, backslashes, char):
            return m.end() - 1 - quote[0], m.end(), True
        if not _is_word(line[m.end():m.end() + 1]):
            for outer in around:
                if _closes(outer, backslashes, char):
                    end = m.end() - 1 - outer[0]
                    return end, end, False
    return None


def _curl_password(
    line: str, at: int, around: list[tuple[int, str, bool]], *, item: bool,
) -> tuple[int, int, str] | None:
    """The password in the word at ``at``: its start, its end, and the closing quote to put back. ``around`` holds the
    quotes of the strings the command stands in; ``item`` says that the word is an item of a list, one string literal."""
    i, start, tail, begun = at, -1, "", False
    while i < len(line):
        begin, char, closed = i, "", True
        # Until the colon is found only a user's length is read, so that `,-u,-u,-u…` is not read to its end each time.
        bare = _BARE.match(line, i, len(line) if start >= 0 else at + _MAX_USER + 1)
        mark = None if bare else _QUOTE.match(line, i + (line[i] == "$"))
        slashes = None if bare or mark else _BACKSLASHES.match(line, i)
        if bare:
            end = after = bare.end()
        elif mark:
            backslashes, char, begin = len(mark[1]), mark[2], mark.end()
            following = line[begin:begin + 1]
            if i == at and any(_closes(outer, backslashes, char) for outer in around):
                around = []  # a value starts here, so the quote taken for an open string was an apostrophe
            quote = _opened(backslashes, char, escapes=item or (line[i] == "$" and char == "'"))
            found = _closing(line, begin, quote, around)
            operator = _OPERATOR.match(line, begin)
            if i == at:
                pass
            elif any(_closes(outer, backslashes, char) for outer in around):
                if not _is_word(following):
                    break  # the string around the command ends
                if not (found and found[2]):
                    i = begin
                    continue
            elif backslashes == 1 and char == "'" and line[i - 1] == "'" and following == "'":
                i, begun = begin, begun or start >= 0  # the quote in `'it'\''s'`
                continue
            elif backslashes % 2 and not around and not (i == start and found and not operator):
                if not (_is_word(following) or following in ("'", '"')):
                    break  # the end of a string that began on an earlier line
                i, begun = begin, begun or start >= 0
                continue
            elif operator or (not found and (not following or following.isspace())):
                break
            if found:
                end, after, closed = found
            else:
                newline = line.find("\n", begin)
                end = after = newline if newline >= 0 else len(line)
                closed = False
        elif slashes:
            end = slashes.end()
            if (end - i) % 2:
                if line[end:end + 1] in ("", "\r", "\n"):
                    break
                end += 1
            after = end
        else:
            break
        if start < 0:
            limit = min(end, at + _MAX_USER)
            colon = line.find(":", begin, limit)
            if _SPACE.search(line, begin, colon if colon >= 0 else limit) or (colon < 0 and end > limit):
                return None
            if colon >= 0:
                start = begin = colon + 1
                if line.startswith("//", start):
                    return None
                if mark and closed:
                    tail = line[end:after]
        if start >= 0 and not begun and begin < end:
            begun = True
            # Between single quotes the shell reads `$` as a character, elsewhere it starts a reference.
            if line[begin] == "$" and char != "'":
                return None
        i = after
        if item or not closed:
            break
    if not begun or _PLACEHOLDER.fullmatch(line, start, i):
        return None
    return start, i, tail


def _quotes_around(opened: list[tuple[int, str, bool] | str]) -> list[tuple[int, str, bool]]:
    """The open quotes, innermost first, up to the `$(` or backtick that started a command with quotes of its own."""
    quotes = []
    for quote in reversed(opened):
        if isinstance(quote, str):
            break
        quotes.append(quote)
    return quotes


def _curl_passwords(m: re.Match[str]) -> str:
    """``-u`` means other things elsewhere (`docker run -u 1000:1000`), so its value is looked for only between `curl`
    and the end of that command: a `;`, `&&`, `||` or `|` outside quotes, or the end of the `$(…)` it stands in."""
    line = m.group(0)
    if "curl" not in line.lower():
        return line
    out: list[str] = []
    done = 0
    opened: list[tuple[int, str, bool] | str] = []  # quotes, and "(" or "`" for a command in `$(…)` or backticks
    base = -1  # how many of them were open at `curl`; -1 outside a curl command
    for token in _SHELL.finditer(line):
        kind = token.lastgroup
        if kind == "curl" and base < 0:
            base = len(opened)
        elif kind == "end" and len(opened) <= base:
            base = -1
        elif kind == "open":
            opened.append("(")
        elif kind == "close" and opened and opened[-1] == "(":
            opened.pop()
            if len(opened) < base:
                base = -1
        elif kind == "tick":
            n = len(opened) - 1
            while n >= 0 and opened[n] not in ("(", "`"):
                n -= 1
            if n >= 0 and opened[n] == "`":
                del opened[n:]
                if len(opened) < base:
                    base = -1
            else:
                opened.append("`")
        elif kind == "quote":
            backslashes, char = len(token[0]) - 1, token[0][-1]
            before, following = line[max(token.start() - 1, 0):token.start()], line[token.end():token.end() + 1]
            closes = False
            for n, quote in enumerate(_quotes_around(opened), 1):
                if _closes(quote, backslashes, char):
                    del opened[-n:]
                    base = min(base, len(opened))
                    closes = True
                    break
            # A quote between a space and a word opens, whatever an earlier apostrophe seemed to open.
            starts = _is_word(following) and (not before or before.isspace())
            apostrophe = token[0] == "'" and _is_word(before) and _is_word(following)
            if starts or not (closes or apostrophe):
                opened.append(_opened(backslashes, char, escapes=True))
        elif kind == "option" and base >= 0 and token.start() >= done and (value := _TO_VALUE.match(line, token.end())):
            around = [] if value[1] else _quotes_around(opened)
            password = _curl_password(line, value.end(), around, item=bool(value[1]))
            if password:
                out += [line[done:password[0]], _MARK.format("curl-password"), password[2]]
                done = password[1]
    return "".join(out) + line[done:]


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
            text = _LINE.sub(_curl_passwords, text)
    return text

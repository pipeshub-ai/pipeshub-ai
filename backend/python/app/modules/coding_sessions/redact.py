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
    rf"(?i)(?<![A-Za-z0-9_\-/]){_NAME}\\?[\"']?[ \t]{{0,8}}(?::|\\+(?:x3a|u003a|U0000003a|0?72))[ \t]{{0,8}}"
    rf"(?:\\([\"']){_NO_VALUE}({_escaped(1)}{{8,}})(?=\\\1)"
    rf"|([\"']){_NO_VALUE}((?:\\[^\n]|(?!\3)[^\n\\]){{8,}})(?=\3)"
    rf"|\\?[\"']?(?!{_ADDRESS}|{_NAME}[\"']?[ \t]{{0,8}}:)([^\s\"'$<`«:(\[{{\\][^\s\"'`<«\\,;)}}]{{7,}}))"
)
# The name itself ends in the word (`password`, `x_api_key`), so what it holds is the secret; `token_help` is about one.
_HOLDS_SECRET = re.compile(r"(?i)(?:password|passwd|secret|token|api[_\-]?key|access[_\-]?key|credential)$")

# The user and the headers given to curl. A plain `user:password` loses its password and a plain header with the name of a
# secret its value. What is plainly neither is kept. Anything else (quotes that join, escapes, a command in the value, a
# string in a string) is not read at all: the rest of the command goes.
_J = r"""(?:[\\"']|\$(?=["'])){0,32}"""  # what the shell drops inside a word: `-'u'`, `--us""er`, `-\u`
_FLAGS = rf"(?:[#0-46afgijklnpqsvBGIJLNORSZ]{_J}){{0,12}}"


def _option(name: str, letter: str) -> re.Pattern[str]:
    long = rf"-{_J}-{_J}(?:{_J.join('proxy-')}{_J})?{_J.join(name)}(?![\w\-])"
    return re.compile(
        rf"""(?<![^\s"'`,;|&=(\[{{\\])(?:{long}|-{_J}{_FLAGS}{letter})"""
        r"""(?=[ \t="'$\\]|`\w|[^\s:\\]{1,100}[:\\])"""  # `-uuser:password`, and not `-unset` or the end of a quoted `-u`
        r"""(?:(\\*["'])\s*,\s*|\\*["'](?=\s))?(?:[ \t=]|\\+\r?\n)*(?![\s,;|&)\]}>]|<[(<\s]|\+%|$)"""  # group 1: an item of a list in source code
    )


_CURL_USER, _CURL_HEADER = _option("user", "[uU]"), _option("header", "H")
_REFERENCE = r"(?:\$\w+|\$\(id -[ug]n?\)|\$\{\w+(?:\[\w+\])?\}|<[\w .\-]{1,60}>|«[^»\n]{0,40}»)"
_BARE, _QUOTED = r"""[^\s"'\\$`;|&()<>«]""", r"""[^"'\\$`\n«]"""  # characters that mean nothing else to a shell
_USER = rf"""((\\*["'])?(?:{_REFERENCE}|(?(2)(?:(?!:){_QUOTED})|(?:(?!:){_BARE})){{1,200}}):)(?:({_REFERENCE})|(?(2){_QUOTED}+|{_BARE}+))(?(2)\2)"""
_HEADER = rf"""((\\*["'])?([\w\-]+):[ \t]*)(?:((?:\w+ )?{_REFERENCE})|(?(2)(?!\s){_QUOTED}+|{_BARE}+))(?(2)\2)"""
_PASSED = rf"""(?:@?\\*"{_REFERENCE}(?:/[\w./\-]*)?\\*"|{_REFERENCE})"""
_KEPT = rf"""(?:(\\*["'])(?:(?!:){_QUOTED})+\1|(?:(?!:){_BARE})+|\\*"(?:[\w.@\-]+|{_REFERENCE}):{_REFERENCE}\\*"|(?:[\w.@\-]+:)?{_PASSED}(?::{_PASSED})?)"""
# By what ends the value: the end of a word, or for an item of a list what follows an item.
_CURL_VALUES = [tuple(re.compile(value + end) for value in (_KEPT, _USER, _HEADER)) for end in (r"(?=[\s;|&)]|$)", r"(?=\s*[,)\]])")]
# The value when a quote before the option holds both, as in `"-u user:two words"`, up to that quote.
_IN_QUOTES = {
    q: re.compile(rf"""(?:((?:([\w\-]+)|(?:(?!:){_QUOTED}){{0,200}}):[ \t]*)(?![ \t])((?:{_REFERENCE}|{_QUOTED})+)|(?:(?!:){_QUOTED})*)(?=(\\*){q}(?:[\s;|&),\]}}.]|$))""")
    for q in ('"', "'", "`")
}
_SECRET_HEADER = re.compile(rf"(?i){_NAME}|cookie|x-auth|x-access|authorization|signature|-key$")
_LIKE_AN_OPTION = re.compile(r"(?:^|[\s=,;&(\[{])-")
_EMPTY_HEADER = re.compile(r"[\w\-]{1,200}:[ \t]+(?=-)")  # `-H Accept: -u user:password`: the next option begins
_DONE = re.compile(r"[^:«]{0,200}(?::[ \t]{0,8})?«REDACTED:curl-")  # nothing but words, maybe a name, and then what an earlier cleaning put
_MAX_LINES = 10
_MAX_VALUE = 1000  # what is not plain within this is not plain, so that no pattern reads a long text for each option
_LINE = re.compile(r"(?:[^\\\n]+|\\+(?:\r?\n|[^\n]?))*")  # lines continued with a backslash are one, in a string with more
# Up to a line break that is in no quotes. A quote that is never closed goes to the end of the text.
_QUOTED_LINE = re.compile(r"""(?:[^\\'"$\n]+|(?:\\\\)+(?:\\?\r?\n)?|\\[\s\S]|\$'(?:[^'\\]|\\[\s\S])*(?:'|\Z)|'[^']*(?:'|\Z)|"(?:[^"\\]|\\[\s\S])*(?:"|\Z)|\$|\\\Z)*""")
_QUOTE = re.compile(r'(?<!\\)"')


def _rest_of_command(text: str, at: int) -> int:
    """The end of the command: of its line, or of a later line when quotes hold the line breaks between. That is at most
    ``_MAX_LINES`` lines later: a quote that stays open longer is mostly one that opened nothing."""
    start, line = text.rfind("\n", 0, at) + 1, _LINE.match(text, at).end()
    limit = line
    for _ in range(_MAX_LINES):
        limit = text.find("\n", limit + 1)
        if limit < 0:
            limit = len(text)
            break
    # In a string, as in `run("curl …")`, the next quote may close that, so the line is read from its start. Not behind a
    # `$(` or a backtick, where quotes start anew.
    in_string = len(_QUOTE.findall(text, start, at)) % 2 and text.find("$(", start, at) < 0 and text.find("`", start, at) < 0
    end = max(_QUOTED_LINE.match(text, start if in_string else at, limit).end(), line)
    inner = text.count('\\"', at, end)  # the quotes of a command in a string, as far as they can be told
    while inner % 2 and (closing := text.find('\\"', end, limit)) >= 0:
        after = min(_LINE.match(text, closing).end(), limit)
        inner, end = inner + text.count('\\"', closing, after), after
    return end


def _curl_value(text: str, option: re.Match[str]) -> tuple[bool, str, str, int]:
    """What stands after an option of curl: whether it is kept, else what is kept before and after the mark, and its end."""
    at, is_user, before = option.end(), option.re is _CURL_USER, text[option.start() - 1:option.start()]
    limit = min(len(text), at + _MAX_VALUE)
    if before in _IN_QUOTES and not text.count(before, option.start(), at) % 2:
        value, opening = _IN_QUOTES[before].match(text, at, limit), text[max(0, option.start() - 65):option.start() - 1]
        if value and len(value.group(4)) != len(opening) - len(opening.rstrip("\\")):
            value = None  # `"-u user:a\" b"`: that quote is a character, and the value goes on
        name, secret, closing = (value.group(2), value.group(3), "") if value else ("", "", "")
        reference = secret and re.fullmatch(_REFERENCE, secret)
    elif not is_user and (empty := _EMPTY_HEADER.match(text, at)):
        return True, "", "", empty.end()
    else:
        passed, user, header = _CURL_VALUES[bool(option.group(1))]
        if (value := passed.match(text, at, limit)) and (value.end() < limit or limit == len(text)):
            return True, "", "", value.end()
        value = (user if is_user else header).match(text, at, limit)
        name, secret, closing = ("" if is_user else value.group(3), value.group(0)[len(value.group(1)):], value.group(2) or "") if value else ("", "", "")
        reference = value and value.group(3 if is_user else 4)
    if not value or value.end() == limit < len(text):
        return False, "", "", _rest_of_command(text, at)
    other = not is_user and name and not _SECRET_HEADER.search(name) and not _LIKE_AN_OPTION.search(secret)
    # A reference, a placeholder or a mark is kept, but `'…'` holds no reference; and a header with another name.
    if not secret or other or (reference and not ("$" in secret and (closing or before).endswith("'"))):
        return True, "", "", value.end()
    return False, value.group(1), closing, value.end()


def _curl_secrets(text: str) -> str:
    """Passwords given to curl, and its secret headers whatever their length. Every `-u` in a text that mentions curl counts,
    so the `-u 1000:1000` of a `docker run` there goes too: rather too much than too little. Only what stands at an option
    decides about it, so that a second cleaning, as the server does it after the plugin, changes nothing."""
    out, done, masked, mark = [], 0, 0, -1
    for option in sorted([*_CURL_USER.finditer(text), *_CURL_HEADER.finditer(text)], key=lambda m: m.end()):
        at = option.end()
        if at < done or option.start() < masked:
            continue
        if mark < at:
            mark = text.find("«REDACTED:curl-", at)
            mark = mark if mark >= 0 else 2 * len(text) + 210
        if mark - at < 210 and _DONE.match(text, at):
            continue
        kept, prefix, closing, end = _curl_value(text, option)
        out.append(text[done:end if kept else at])
        if not kept:
            out += prefix, _MARK.format("curl-password" if option.re is _CURL_USER else "curl-header"), closing
            masked = end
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
    if not quoted and value.replace(".", "").isdigit() and not _HOLDS_SECRET.search(re.split(r"[:\\]", before)[0].rstrip("\"' \t")):
        return m.group(0)  # a bare number: `"max_tokens": 16000000`, `token_expires_at: 1767225600`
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
    if ":" in text or "\\" in text:
        text = _COLON.sub(_named, text)
    if "curl" in lowered:
        before, text = text, _curl_secrets(text)
        if text != before:  # a mark can end what a name and a colon were read up to
            text = _COLON.sub(_named, text)
    return text

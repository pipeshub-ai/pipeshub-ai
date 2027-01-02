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

# The user of a curl command. A plain `user:password` loses its password. Anything else with a colon behind it (quotes that
# join, escapes, a command in the value, a string in a string) is not read at all: the rest of the command goes.
_J = r"""(?:\\*["']|\\+|\$(?=["'])){0,9}"""  # what the shell drops inside a word: `-'u'`, `--us""er`, `-\u`


def _option(names: str, letters: str) -> str:
    long = "|".join(_J.join(name) for name in names.split())
    return rf"""(?<![^\s"'`,;|&=(\[{{\\])(?:-{_J}-{_J}(?:{long})(?![\w\-])|-{_J}(?:[#0-46afgijklnpqsvBGIJLNORSZ]{_J}){{0,12}}{letters})"""


_CURL_USER = re.compile(
    _option("user proxy-user", "[uU]") +
    r"""(?=[ \t="'$\\]|`\w|(?:\\\s|\S){1,200}:)"""  # `-uuser:password`, and not `-unset` or the end of a quoted `-u`
    r"""(?:(\\*["'])\s*,\s*|\\*["'](?=\s))?(?:[ \t=]|\\+\r?\n)*(?![\s,;|&)\]}]|\+%|$)"""
)
_CURL_HEADER = re.compile(
    _option("header proxy-header", "H") +
    rf"""(?:(\\*["'])\s*,\s*|\\*["'](?=\s))?[ \t=]*(?=[^\w\s]{{0,9}}(?i:{_NAME}|cookie|x-auth|(?:proxy-)?authorization)[^\w\s:]{{0,9}}[ \t]*:)"""
)
_REFERENCE = r"(?:\$\w+|\$\{\w+\}|<[\w .\-]{1,60}>|«[^»\n]{0,40}»)"
_END = r"(?=[\s;|&)]|$)"  # of a word
_ITEM_END = r"(?=\s*[,)\]])"  # of an item of a list in source code
_USER = rf"""((\\*["'])?(?:[\w.@%+\-]{{1,200}}|{_REFERENCE}):)(?:({_REFERENCE})|[\w.@%+\-=~!#*/^?]+)(?(2)\2)"""
_HEADER = rf"""((\\*["'])?[\w\-]+:[ \t]*)(?:((?:\w+ )?{_REFERENCE})|(?(2)[^"'\\$`\s][^"'\\$`\n]*|[\w.%+\-=~/]+))(?(2)\2)"""
# By what follows: the end of a word, or the end of an item.
_PLAIN = {(what, item): re.compile(value + end) for what, value in (("user", _USER), ("header", _HEADER)) for item, end in ((False, _END), (True, _ITEM_END))}
_NO_SECRET = re.compile(rf"""(?:(\\*["'])?(?:[\w.@%+\-/~]+|{_REFERENCE})(?(1)\1)|(?:\\*"|)(?:[\w.@\-]+|{_REFERENCE})(?:\\*"|):(?:\\*"|){_REFERENCE}(?:\\*"|))(?:{_END}|{_ITEM_END})""")
_COLON_SIGN = re.compile(r":|\\+(?:x3a|u003a|0?72)", re.IGNORECASE)
_LINE = re.compile(r"(?:[^\\\n]+|\\+(?:\r?\n|[^\n]?))*")  # lines continued with a backslash are one, in a string with more

# Up to a line break that is in no quotes. A quote that is never closed goes to the end of the text.
_QUOTED_LINE = re.compile(r"""(?:[^\\'"$\n]+|(?:\\\\)+(?:\\?\r?\n)?|\\[\s\S]|\$'(?:[^'\\]|\\[\s\S])*(?:'|\Z)|'[^']*(?:'|\Z)|"(?:[^"\\]|\\[\s\S])*(?:"|\Z)|\$|\\\Z)*""")
_QUOTE = re.compile(r'(?<!\\)"')


def _rest_of_command(text: str, at: int) -> int:
    """The end of the command: of its line, or of a later line when quotes hold the line breaks between."""
    start = text.rfind("\n", 0, at) + 1
    # In a string, as in `run("curl …")`, the next quote may close that, so the line is read from its start. Not behind a
    # `$(` or a backtick, where quotes start anew.
    in_string = len(_QUOTE.findall(text, start, at)) % 2 and text.find("$(", start, at) < 0 and text.find("`", start, at) < 0
    end = max(_QUOTED_LINE.match(text, start if in_string else at).end(), _LINE.match(text, at).end())
    inner = text.count('\\"', at, end)  # the quotes of a command in a string, as far as they can be told
    while inner % 2 and (closing := text.find('\\"', end)) >= 0:
        after = _LINE.match(text, closing).end()
        inner, end = inner + text.count('\\"', closing, after), after
    return end


def _curl_secrets(text: str) -> str:
    """Passwords given to curl, and its secret headers whatever their length. Every `-u` in a text that mentions curl counts,
    so the `-u 1000:1000` of a `docker run` there goes too: rather too much than too little."""
    out, done, colon, line = [], 0, -1, -1
    for option in sorted([*_CURL_USER.finditer(text), *_CURL_HEADER.finditer(text)], key=lambda m: m.end()):
        at, what = option.end(), "user" if option.re is _CURL_USER else "header"
        if at < done or _NO_SECRET.match(text, at):
            continue
        if colon < at:
            colon = found.start() if (found := _COLON_SIGN.search(text, at)) else len(text)
        if line < at:
            line = _LINE.match(text, at).end()
        if colon >= line:
            continue
        plain = _PLAIN[what, bool(option.group(1))].match(text, at)
        if plain and plain.group(3) and not ("$" in plain.group(3) and (plain.group(2) or "").endswith("'")):
            continue  # a placeholder, a mark or a reference, which `'…'` does not hold
        # A quote before the option holds its value too: `"-u user:two words"`.
        if text[option.start() - 1:option.start()] in ("'", '"') and text[option.start():at].rstrip()[-1:] not in "\"',":
            plain = None
        out += text[done:at], plain.group(1) if plain else "", _MARK.format(f"curl-{'password' if what == 'user' else what}"), (plain and plain.group(2)) or ""
        done = plain.end() if plain else _rest_of_command(text, at)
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
            text = _curl_secrets(text)
    return text

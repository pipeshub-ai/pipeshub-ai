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
# A curl command up to its line's end, lines continued with a backslash included. `-u` means other things elsewhere
# (`docker run -u 1000:1000`), so its value is looked for only in here.
_CURL = re.compile(r"(?i)\bcurl\b(?:[^\\\n]+|\\(?:\r\n|[\s\S]))*")


def _shell_quoted(quote: int) -> str:
    r"""One step inside a text that group ``quote`` opened as a plain quote: `\"` and `'\''` are part of it."""
    return rf"(?:\{quote}\\\{quote}\{quote}|\\[^\n]?|(?!\{quote})[^\n\\])"


# After a quote that follows `user:`. A space, or a comma, a plus or a closing bracket with a space after it, means that the
# quote ended a string (`"curl -u app:" + password`) and opened nothing.
_OPENS = r"(?![\s<`«]|[+,;)\]}](?!\S))"
# `-u user:password`, also as `-sSu`, `-uuser:password`, `--user=`, for a proxy, quoted, or as items of a list. The
# password's forms, in order: the quote before the user is still open, as `\"` (a command inside a string) or plain
# (`$'…'` too); it has its own `\"`; or it is a shell word, where quoted and bare pieces may follow each other and a
# backslash keeps a space. Inside that word a quote counts only when a word character follows, else it ends a string.
_CURL_USER = re.compile(
    r"""((?<![^\s"',\[])(?:--(?:proxy-)?user(?![\w\-])|-[#0-46afgijklnpqsvBGIJLNORSZ]{0,12}[uU])(?:\\?["'],)?[\s=\\,]{0,40}"""
    r"""(?:\\?["'][^\s"':\\]{0,200}\\?["']|(?:(?<=\\)(["'])|(?<!\\)\$?(["']))?[^\s"':]{0,200}):)(?!//|[\s<`«])"""
    rf"""(?(2){_escaped(2)}+|(?(3){_shell_quoted(3)}+"""
    rf"""|(?:\\(["']){_OPENS}{_escaped(4)}+(?:\\\4)?"""
    rf"""|(?:\$?(["'])(?:(?<=:["'])|(?<=:\$["'])|(?=\w)){_OPENS}{_shell_quoted(5)}+\5?"""
    r"""|\\[^\r\n"']|\\["'](?=\w)|[^\s"'\\`;|&)])+)))"""
)
# A password that starts as `$VAR`, `"$VAR` or `$"$VAR`. The `$` of `$'…'` and `$"…"` belongs to the quote.
_REFERENCE = re.compile(r"""\$?(?:\\?")?\$(?!["'])""")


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
    # The first word decides, so that a sentence (`"token_help": "Paste the token from step 2"`) is kept.
    first = value.split()[0]
    secret = len(first) >= 8 and any(c.isdigit() for c in first) and (quoted or "(" not in value)
    before = m.group(0)[: -len(value)]
    if secret or "«REDACTED:" in first:  # a mark with more behind it: an earlier rule took only a part
        return before + _MARK.format("named-secret")
    return before + _COLON.sub(_named, value) if quoted else m.group(0)


def _curl_password(m: re.Match[str]) -> str:
    # Between single quotes the shell reads `$` as a character, elsewhere it starts a reference.
    if "'" not in (m.group(2), m.group(3)) and _REFERENCE.match(m.string, m.end(1)):
        return m.group(0)
    return m.group(1) + _MARK.format("curl-password")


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
            text = _CURL.sub(lambda c: _CURL_USER.sub(_curl_password, c.group(0)), text)
    return text

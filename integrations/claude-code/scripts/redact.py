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
# `X-Api-Key: value` and `"api_key": "value"` anywhere in a line. An address (`token_url: https://…`) and the tag of an
# image (`registry/token-service:v1.20.3`) are not values.
_COLON = re.compile(
    rf"(?i)(?<![A-Za-z0-9_\-/])({_NAME}\\?[\"']?[ \t]{{0,8}}:[ \t]{{0,8}}\\?[\"']?)(?![a-z][a-z0-9+.\-]{{0,20}}://)"
    rf"([^\s\"'$<`«:(\[{{\\][^\s\"'`<«\\,;)}}]{{7,}})"
)
# A curl command up to its line's end, lines continued with a backslash included. `-u` means other things elsewhere
# (`docker run -u 1000:1000`), so its value is looked for only in here.
_CURL = re.compile(r"(?i)\bcurl\b(?:[^\\\n]+|\\(?:\r\n|[\s\S]))*")
# `-u user:password`, also as `-sSu`, `-uuser:password`, `--user=`, for a proxy, quoted, or as items of a list. The
# password's three forms, in order: opened by `\"` (a command inside a string), it ends at the next `\"`, and `\\\"` is
# part of it; opened by a plain quote, it ends at the next plain one, and `\"` and `'\''` are part of it; unquoted, it
# ends at a space or the end of the shell word, and `\"` is part of it only when a word character follows.
_CURL_USER = re.compile(
    r"""((?<![^\s"',\[])(?:--(?:proxy-)?user(?![\w\-])|-[#0-46afgijklnpqsvBGIJLNORSZ]{0,12}[uU])"""
    r"""(?:\\?["'],)?[\s=\\,]{0,40}(?:(?<=\\)(["'])|(?<!\\)(["']))?[^\s"':]{0,200}:)(?!//|[\s$<`«])"""
    r"""(?(2)(?:\\\\(?:\\[^\n])?|\\(?!\2)|(?!\2)[^\n\\])+"""
    r"""|(?(3)(?:\3\\\3\3|\\[^\n]?|(?!\3)[^\n\\])+"""
    r"""|(?:\\[^\s"']|\\["'](?=\w)|[^\s"'\\`;|&)])+))"""
)


def _value(kind: str, group: int):  # noqa: ANN202
    def sub(m: re.Match[str]) -> str:
        value = m.group(group)
        # Code (`token=get_token()`, `api_key=settings.key`) and plain words are not values.
        if "(" in value or not any(c.isdigit() for c in value):
            return m.group(0)
        return "".join(m.groups()[: group - 1]) + _MARK.format(kind)
    return sub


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
        text = _COLON.sub(_value("named-secret", 2), text)
        if "curl" in lowered:
            text = _CURL.sub(lambda c: _CURL_USER.sub(lambda m: m.group(1) + _MARK.format("curl-password"), c.group(0)), text)
    return text

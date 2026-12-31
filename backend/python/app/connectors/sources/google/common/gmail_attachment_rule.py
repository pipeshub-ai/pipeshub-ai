"""Whether a Gmail message has an attachment, with the meaning the shared ``hasAttachments`` field keeps for every
source: a real attachment, inline pictures excluded.

Gmail gives no such flag, so it is decided here from the ``full`` payload the sync already reads. Stored answers
depend on this rule: a change to it raises ``GMAIL_ATTACHMENT_RULE_VERSION`` and needs a re-read of the mail
stored under the old one.

The rule, in order:

1. A part that is encrypted or opaque-signed (``application/pkcs7-mime``, ``multipart/encrypted``) hides its
   parts: the answer is ``None`` (unknown).
2. A signature part (``application/pkcs7-signature``, ``application/pgp-signature``) never counts.
3. An attached message (``message/rfc822``) counts with or without a file name, as Graph counts an item attachment.
4. A part with a file name counts when its ``Content-Disposition`` is ``attachment``, or when the HTML body does
   not reference its ``Content-ID``. A named part the body shows inline is a picture, not an attachment. A reference
   is a ``cid:`` URL that is a whole HTML attribute value or a CSS ``url()``, HTML-unescaped and then percent-decoded
   once (RFC 2392), equal to the ``Content-ID`` without its angle brackets, case ignored. A ``cid:`` in the text, or
   one the ``Content-ID`` only starts, is no reference.
   Gmail serves a large body part by ``attachmentId`` with no ``data``; while an HTML body is not in the payload, a
   part with a ``Content-ID`` cannot be told and leaves the answer ``None`` unless another part counts.
5. Otherwise the answer is ``False``. The payload root is a part like any other, so a mail that is one file counts.
"""

from __future__ import annotations

import html as html_lib
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from app.connectors.sources.google.common.gmail_message_parts import decode_body_data

if TYPE_CHECKING:
    from collections.abc import Iterator

GMAIL_ATTACHMENT_RULE_VERSION = 1

_OPAQUE = frozenset({"application/pkcs7-mime", "application/x-pkcs7-mime", "multipart/encrypted"})
_SIGNATURES = frozenset({"application/pkcs7-signature", "application/x-pkcs7-signature", "application/pgp-signature"})
# The body is the sender's, and the scan runs on the sync's event loop. A pattern that searches to the end for every
# opener that never closes ("<a", "<style>", "url(") costs time quadratic in the body, so the scanner below moves only
# forward. It reads the body in order, as HTML does: a comment (``<!-- ... -->``, ``--!>``, or the short ``<!-->`` and
# ``<!--->``), a bogus comment (``<!...>``, ``<?...>``, ``</`` with no tag name) and an end tag hold no tag; a quoted
# attribute value (after "=") may hold ">"; a style element's content is raw text up to ``</style>``. A construct that
# never ends takes the rest of the body, so nothing after it is read. Possessive quantifiers (``*+``) do not change what
# a pattern matches here, only that it does not backtrack into a run it cannot use.
_MARKUP = re.compile(r"<(?:(!--)|([!?])|(/)|[a-z])", re.IGNORECASE)
_COMMENT_END = re.compile(r"--!?>")
_LETTER = re.compile(r"[a-z]", re.IGNORECASE)
_TAG_STOP = re.compile(r"""[>=]""")
_QUOTE_AFTER_EQUALS = re.compile(r"""\s*+(["'])""")
_STYLE_TAG_NAME = re.compile(r"style[\s/>]", re.IGNORECASE)
_ATTRIBUTE_VALUE = re.compile(r"""=\s*+(?:"([^"]*+)"|'([^']*+)'|([^\s"'=<>`]++))""")
_STYLE_END = re.compile(r"</style\s*+>", re.IGNORECASE)
_CSS_URL_START = re.compile(r"url\(", re.IGNORECASE)
_CSS_URL = re.compile(r"""url\(\s*+(?:"([^"]*+)"|'([^']*+)'|([^)\s]*+))\s*+\)""", re.IGNORECASE)
_CSS_URL_QUOTED = re.compile(r"""url\((?:"([^"]*+)"|'([^']*+)')\s*+\)""", re.IGNORECASE)
_CSS_URL_UNQUOTED_RUN = re.compile(r"\s*+[^)\s]*+")


def _parts(part: dict[str, Any]) -> list[dict[str, Any]]:
    found = [part]
    for child in part.get("parts") or []:
        if isinstance(child, dict):
            found.extend(_parts(child))
    return found


def _header(part: dict[str, Any], name: str) -> str:
    for header in part.get("headers") or []:
        if isinstance(header, dict) and str(header.get("name", "")).lower() == name:
            return str(header.get("value") or "")
    return ""


def _cid(value: str) -> str | None:
    value = html_lib.unescape(value).strip()
    if value[:4].lower() != "cid:":
        return None
    return unquote(value[4:]).strip().lower()


def _tag_end(text: str, cursor: int) -> int | None:
    """Where the tag whose name starts before ``cursor`` ends (after its ">"); ``None`` when it never does."""
    while stop := _TAG_STOP.search(text, cursor):
        cursor = stop.end()
        if stop.group() == ">":
            return cursor
        quote = _QUOTE_AFTER_EQUALS.match(text, cursor)
        if quote:
            closing = text.find(quote.group(1), quote.end())
            if closing < 0:
                return None
            cursor = closing + 1
    return None


def _markup(text: str) -> Iterator[tuple[str, str]]:
    """Each start tag of ``text`` as ``("tag", its text)`` and each style element's content as ``("style", it)``."""
    position = 0
    while start := _MARKUP.search(text, position):
        comment, bogus, closing = start.group(1), start.group(2), start.group(3)
        after = start.end()
        if comment:
            if text.startswith(">", after) or text.startswith("->", after):  # <!--> and <!---> end at once
                position = text.find(">", after) + 1
                continue
            end = _COMMENT_END.search(text, after)
            if end is None:
                return
            position = end.end()
            continue
        if closing and text.startswith(">", after):
            position = after + 1
            continue
        if bogus or (closing and not _LETTER.match(text, after)):
            end = text.find(">", after)
            if end < 0:
                return
            position = end + 1
            continue
        end = _tag_end(text, after + 1 if closing else after)
        if end is None:
            return
        position = end
        if closing:
            continue
        yield "tag", text[start.start():end]
        if _STYLE_TAG_NAME.match(text, start.start() + 1):
            style_end = _STYLE_END.search(text, end)
            if style_end is None:
                return
            yield "style", text[end:style_end.start()]
            position = style_end.end()


def _css_urls(text: str) -> Iterator[str]:
    """The value of each CSS ``url()`` in ``text``, as ``_CSS_URL.finditer`` finds them.

    An unquoted value that fails ends at the same place for every ``url(`` that starts inside it, and fails there
    the same way, so only a quoted value can still match at those; the run is not read again for each of them."""
    position, failed_run_end = 0, -1
    while start := _CSS_URL_START.search(text, position):
        inside = start.end() < failed_run_end
        found = (_CSS_URL_QUOTED if inside else _CSS_URL).match(text, start.start())
        if found:
            yield next(group for group in found.groups() if group is not None)
            position = found.end()
            continue
        if not inside:
            failed_run_end = _CSS_URL_UNQUOTED_RUN.match(text, start.end()).end()
        position = start.start() + 1


def _cid_references(text: str) -> set[str]:
    values: list[str] = []
    for kind, part in _markup(text):
        if kind == "style":
            values.extend(_css_urls(part))
            continue
        for match in _ATTRIBUTE_VALUE.finditer(part):
            value = next(group for group in match.groups() if group is not None)
            values.append(value)
            values.extend(_css_urls(html_lib.unescape(value)))
    return {cid for cid in map(_cid, values) if cid}


def _html_references(parts: list[dict[str, Any]]) -> set[str] | None:
    """The ``cid:`` references of the HTML bodies; ``None`` when one is not in the payload."""
    references: set[str] = set()
    for part in parts:
        if str(part.get("mimeType", "")).lower() == "text/html":
            body = part.get("body") or {}
            data = body.get("data")
            if not data and body.get("attachmentId"):
                return None
            references |= _cid_references(decode_body_data(data).decode("utf-8", errors="replace"))
    return references


def gmail_has_attachment(payload: object) -> bool | None:
    """The rule above over a ``users.messages.get(format=full)`` payload; ``None`` when it cannot be told."""
    if not isinstance(payload, dict) or not payload:
        return None
    parts = _parts(payload)
    mime_types = [str(part.get("mimeType", "")).lower() for part in parts]
    if any(mime in _OPAQUE for mime in mime_types):
        return None
    references: set[str] | None = None
    html_read = False
    unknown = False
    for part, mime in zip(parts, mime_types, strict=True):
        if mime in _SIGNATURES:
            continue
        if mime == "message/rfc822":
            return True
        if not part.get("filename"):
            continue
        if _header(part, "content-disposition").strip().lower().startswith("attachment"):
            return True
        content_id = _header(part, "content-id").strip().strip("<>").strip().lower()
        if not content_id:
            return True
        if not html_read:
            references, html_read = _html_references(parts), True
        if references is None:
            unknown = True
        elif content_id not in references:
            return True
    return None if unknown else False

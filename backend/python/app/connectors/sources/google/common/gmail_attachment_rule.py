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
   not reference its ``Content-ID`` (``cid:...``). A named part the body shows inline is a picture, not an attachment.
   Gmail serves a large body part by ``attachmentId`` with no ``data``; while an HTML body is not in the payload, a
   part with a ``Content-ID`` cannot be told and leaves the answer ``None`` unless another part counts.
5. Otherwise the answer is ``False``. The payload root is a part like any other, so a mail that is one file counts.
"""

from __future__ import annotations

from typing import Any

from app.connectors.sources.google.common.gmail_message_parts import decode_body_data

GMAIL_ATTACHMENT_RULE_VERSION = 1

_OPAQUE = frozenset({"application/pkcs7-mime", "application/x-pkcs7-mime", "multipart/encrypted"})
_SIGNATURES = frozenset({"application/pkcs7-signature", "application/x-pkcs7-signature", "application/pgp-signature"})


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


def _html_bodies(parts: list[dict[str, Any]]) -> str | None:
    """The HTML bodies, lower-cased; ``None`` when one is not in the payload."""
    texts = []
    for part in parts:
        if str(part.get("mimeType", "")).lower() == "text/html":
            body = part.get("body") or {}
            data = body.get("data")
            if not data and body.get("attachmentId"):
                return None
            texts.append(decode_body_data(data).decode("utf-8", errors="replace"))
    return "\n".join(texts).lower()


def gmail_has_attachment(payload: object) -> bool | None:
    """The rule above over a ``users.messages.get(format=full)`` payload; ``None`` when it cannot be told."""
    if not isinstance(payload, dict) or not payload:
        return None
    parts = _parts(payload)
    mime_types = [str(part.get("mimeType", "")).lower() for part in parts]
    if any(mime in _OPAQUE for mime in mime_types):
        return None
    html: str | None = None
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
            html, html_read = _html_bodies(parts), True
        if html is None:
            unknown = True
        elif f"cid:{content_id}" not in html:
            return True
    return None if unknown else False

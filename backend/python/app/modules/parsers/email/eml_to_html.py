"""An .eml file (RFC 822 / MIME mail) as the same HTML page a .msg becomes: headers, body, attachment names.

Runs in a parse worker, like ``msg_to_html``, whose page, body cleaning and size limit it shares. The body is
every text part shown in the mail, reading one version of each ``multipart/alternative`` (HTML, else plain).
Attachments, attached mails among them, are listed by name, type and size; their contents are not read.
"""
from __future__ import annotations

import datetime as dt
import email
import re
from email import policy
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING

from app.modules.parsers.email.msg_to_html import (
    MSG_MAX_BYTES,
    attachment_item,
    body_html,
    mail_page,
    text_html,
    too_large_reason,
)
from app.modules.parsers.text.capped_text import decode_whole_text
from app.services.parsing.interface import (
    NeverTextFileError,
    UnreadableFileError,
    damaged_file_reason,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from email.message import Message

# The parser takes any text for a mail with no headers, so a file is a mail only when it has one of these.
_MAIL_HEADERS = frozenset({
    "from", "sender", "to", "cc", "subject", "date", "message-id", "received", "return-path", "mime-version",
    "content-type",
})
# shortcut: a header is read to its first 64K characters (some 1,500 recipients), as decoding one takes time
# quadratic in its length; decode it in pieces if longer recipient lists must be searchable.
_MAX_HEADER_CHARS = 64 * 1024
# Real mail nests a handful of multiparts; choosing a version in each level takes time quadratic in the depth.
_MAX_DEPTH = 100
_PART_HEADER = re.compile(r"^content-(?:type|transfer-encoding|disposition)\s*:", re.IGNORECASE | re.MULTILINE)


def _headers(message: Message) -> dict[str, str]:
    """The first value of each header, by lower-case name, still encoded."""
    headers: dict[str, str] = {}
    for name, value in message.raw_items():
        headers.setdefault(name.lower(), str(value))
    return headers


def _decoded(value: str) -> str:
    """A header value unfolded, with its encoded words (``=?utf-8?B?...?=``) read."""
    text = " ".join(value[:_MAX_HEADER_CHARS].split())
    try:
        # "subject" is the free-text kind of header: an address list is read the same way, never refused.
        return str(policy.default.header_factory("subject", text))
    except Exception:  # the library raises whatever a malformed header trips
        return text


def _date(value: str) -> str:
    """The date as .msg shows it (ISO, in UTC), or as the mail wrote it when it is not a date."""
    try:
        sent = parsedate_to_datetime(value)
        return (sent if sent.tzinfo else sent.replace(tzinfo=dt.UTC)).astimezone(dt.UTC).isoformat()
    except (ValueError, TypeError, OverflowError):
        return _decoded(value)


def _attached(part: Message) -> bool:
    """Whether a part of a mail is an attachment: it says so, or it has a file name (many programs send only the name)."""
    return part.get_content_disposition() == "attachment" or bool(part.get_filename())


def _parts(root: Message, *, one_version: bool = True) -> Iterator[Message]:
    """The parts of *root* that hold no others, or are attached, in order."""
    stack = [(root, 0)]
    while stack:
        part, depth = stack.pop()
        kind = part.get_content_type()
        # An attached multipart is one attachment: what it holds is not the mail's own text. The mail itself is always opened.
        opened = kind.startswith("multipart/") and ((one_version and part is root) or not _attached(part))
        children = part.get_payload() if opened else None
        if not isinstance(children, list):
            yield part
            continue
        if depth == _MAX_DEPTH:
            raise ValueError("multiparts nested too deep")
        if one_version and kind == "multipart/alternative":
            children = _best_version(children)
        stack.extend((child, depth + 1) for child in reversed(children))


def _best_version(versions: list[Message]) -> list[Message]:
    for wanted in ("text/html", "text/plain"):
        for version in reversed(versions):
            if any(
                p.get_content_type() == wanted and not _attached(p) and _text(p).strip()
                for p in _parts(version, one_version=False)
            ):
                return [version]
    return versions


def _text(part: Message) -> str:
    """The text of a part: in its declared charset, else UTF-8, else the one its bytes look like."""
    content = part.get_payload(decode=True) or b""
    for charset in (part.get_content_charset(), "utf-8"):
        try:
            return content.decode(charset or "utf-8")
        except (LookupError, ValueError):  # a charset Python has no codec for, or bytes that are not in it
            continue
    detected = decode_whole_text(content)
    return content.decode("utf-8", "replace") if detected is None else detected


def _attachment(part: Message) -> str:
    kind, name = part.get_content_type(), part.get_filename()
    if not name and kind == "message/rfc822" and isinstance(part.get_payload(), list):
        name = _headers(part.get_payload(0)).get("subject")
    content = part.get_payload(decode=True)
    return attachment_item(_decoded(name or "") or "attachment", kind, len(content) if content else None)


def _page(message: Message) -> str:
    headers = _headers(message)
    body: list[str] = []
    attachments: list[str] = []
    for part in _parts(message):
        kind = part.get_content_type()
        # A multipart that holds no parts lost its boundary: what it has is its text, unless its parts are still in there.
        unsplit = kind.startswith("multipart/")
        plain = unsplit or kind == "text/plain"
        if (part is not message and _attached(part)) or not (plain or kind == "text/html"):
            attachments.append(_attachment(part))
        elif unsplit and _PART_HEADER.search(_text(part)):
            raise ValueError("a multipart whose parts cannot be told apart")
        else:
            body.append(text_html(_text(part)) if plain else body_html(_text(part)))
    return mail_page(
        subject=_decoded(headers.get("subject", "")),
        sender=_decoded(headers.get("from") or headers.get("sender", "")),
        to=_decoded(headers.get("to", "")), cc=_decoded(headers.get("cc", "")),
        date=_date(headers["date"]) if headers.get("date") else None,
        body="".join(body), attachments=attachments,
    )


def _is_mail(source: bytes) -> bool:
    headers = BytesHeaderParser(policy=policy.compat32).parsebytes(source).keys()
    return not _MAIL_HEADERS.isdisjoint(name.lower() for name in headers)


def _source(content: bytes) -> bytes | None:
    """The mail in *content*, from its first header on, or None when it is no mail."""
    # A byte-order mark or a blank line ahead of the headers would end them before they start.
    source = bytes(content).removeprefix(b"\xef\xbb\xbf").lstrip()
    if _is_mail(source):
        return source
    # A mail saved in another encoding (UTF-16), read as the text fallback would read it.
    # shortcut: unencoded accents under a declared charset other than UTF-8 read wrong, until a real export shows up with them.
    source = (decode_whole_text(bytes(content)) or "").lstrip().encode("utf-8", "replace")
    return source if _is_mail(source) else None


def eml_to_html(content: bytes) -> str:
    """*content*, an .eml file, as an HTML page. Raises only ``UnreadableFileError`` for a problem with the file, and its
    ``NeverTextFileError`` for a mail: only a file that is no mail may be indexed as the text it is."""
    if len(content) > MSG_MAX_BYTES:
        raise NeverTextFileError("eml", too_large_reason("eml"))
    source = _source(content)
    if source is None:
        raise UnreadableFileError("eml", damaged_file_reason("eml"))
    failure: Exception | None = None
    # The older policy reads the malformed headers the current one trips on (an IndexError for `filename*0*`).
    for rules in (policy.default, policy.compat32):
        try:
            return _page(email.message_from_bytes(source, policy=rules))
        except MemoryError:
            raise
        except Exception as exc:  # any other error means this reading failed
            failure = exc
    raise NeverTextFileError("eml", damaged_file_reason("eml")) from failure

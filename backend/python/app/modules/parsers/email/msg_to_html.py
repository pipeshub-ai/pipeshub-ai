"""An Outlook .msg file as one HTML page: its headers, its body and a list of its attachments.

Runs in a parse worker (``parse_pool.run_blocking``): the file is an OLE compound document from
anywhere, and a damaged one must cost a worker, not the service. Every content problem is raised
as ``UnreadableFileError``, which pickles whole back to the parent.

The body is the first of: the HTML body; the HTML encapsulated in the compressed RTF body; the
plain-text body; the text of the RTF body. Remote images are removed from it, and the caller
parses the page with remote fetching off as well, so opening a mail never contacts its sender.
Attachments are listed by name, type and size; their contents are not read.

For a record scanned for secrets (``redact``), the decoded text is masked where the page is built: the scan of the file's
bytes cannot see a body sent base64 or quoted-printable, nor anything in a .msg.

The page, the body cleaning and the size limit are shared with ``eml_to_html``.
"""
from __future__ import annotations

import datetime as dt
import html
from contextvars import ContextVar
from typing import TYPE_CHECKING

from app.services.parsing.interface import UnreadableFileError, damaged_file_reason
from app.utils.env_config import env_int

if TYPE_CHECKING:
    from bs4 import BeautifulSoup
    from oxmsg import Message

MSG_MAX_BYTES = env_int("MSG_MAX_BYTES", 64 * 1024 * 1024)
# Set for one conversion (msg_to_html, eml_to_html): the helpers below mask secrets in the decoded text.
_REDACT: ContextVar[bool] = ContextVar("mail_redact", default=False)

_PID_RTF_COMPRESSED = 0x1009
_PID_RECIPIENT_TYPE = 0x0C15
_PID_DISPLAY_TO = 0x0E04
_PID_DISPLAY_CC = 0x0E03
_PID_ATTACH_FILENAME = 0x3704
_PID_ATTACH_SIZE = 0x0E20
_TO, _CC = 1, 2
# A FILETIME of 0 (an unsent draft) reads as 1601-01-01.
_NO_DATE_YEAR = 1601
_REMOTE_ATTRIBUTES = ("src", "srcset", "href", "xlink:href", "poster", "background")
# Tags that load or embed something from elsewhere, or style that can (url(...)).
_DROPPED_TAGS = (
    "script", "style", "title", "meta", "link", "base", "iframe", "frame", "frameset", "object", "embed", "applet",
)
_IMAGE_TAGS = ("img", "picture", "source", "image", "input", "video", "audio", "body", "table", "td")


def too_large_reason(extension: str) -> str:
    megabytes = MSG_MAX_BYTES // (1024 * 1024)
    return f"This .{extension} file is larger than {megabytes} MB, so PipesHub doesn't read it."


def _scrub(text: str | None) -> str | None:
    if not text or not _REDACT.get():
        return text
    from app.modules.parsers.code_parser.secret_scan import redact_secrets

    return redact_secrets(text).text


def _remote(value: str) -> bool:
    return not value.strip().lower().startswith("data:")


def _strip_remote(soup: BeautifulSoup) -> None:
    for tag in soup.find_all(_IMAGE_TAGS):
        for attribute in _REMOTE_ATTRIBUTES:
            value = tag.get(attribute)
            if isinstance(value, str) and (tag.name != "body" or attribute == "background") and _remote(value):
                del tag[attribute]


def body_html(fragment: str) -> str:
    from bs4 import BeautifulSoup, Doctype, NavigableString

    # The raw fragment is the only text that holds attribute values (a link target).
    soup = BeautifulSoup(_scrub(fragment), "html.parser")
    _strip_remote(soup)
    for tag in soup.find_all(_DROPPED_TAGS):
        tag.decompose()
    for tag in soup.find_all(style=True):
        if "url(" in str(tag["style"]).lower().replace(" ", ""):
            del tag["style"]
    # Every part of the page, not the body alone: </head> may be left out, and a reply may stand ahead of the page it quotes.
    for tag in soup.find_all(["html", "head", "body"]):
        tag.hidden = True  # written without its own tag; unwrap() takes time quadratic in the nesting
    for doctype in soup.find_all(string=lambda text: isinstance(text, Doctype)):
        doctype.extract()
    if _REDACT.get():
        # The text as the HTML reader sees it, character references (&quot;) decoded.
        for tag in [soup, *soup.find_all(True)]:
            # By position: replace_with() searches the parent for each node, time in the square of its children.
            for i, node in enumerate(tag.contents):
                if isinstance(node, NavigableString) and (clean := _scrub(str(node))) != node:
                    node.extract(_self_index=i)
                    tag.insert(i, type(node)(clean))  # a comment stays a comment, hidden
            # Attribute values decoded too: a link target that writes a token's characters as references (&#95;).
            for name, value in tag.attrs.items():
                tag[name] = [_scrub(v) for v in value] if isinstance(value, list) else _scrub(value)
    return str(soup)


def text_html(text: str) -> str:
    text = _scrub(text)  # before escaping: the rules read whole lines
    paragraphs = [p for p in text.replace("\r\n", "\n").split("\n\n") if p.strip()]
    return "".join(f"<p>{html.escape(p).replace(chr(10), '<br/>')}</p>" for p in paragraphs)


def _rtf(message: Message) -> bytes | None:
    compressed = message.properties.binary_prop_value(_PID_RTF_COMPRESSED)
    if not compressed:
        return None
    import compressed_rtf

    return compressed_rtf.decompress(compressed)


def _body(message: Message) -> str:
    from app.modules.parsers.email.rtf_deencapsulate import (
        deencapsulate_html,
        is_encapsulated_html,
    )

    if html_body := message.html_body:
        return body_html(html_body)
    rtf = _rtf(message)
    if rtf and is_encapsulated_html(rtf):
        return body_html(deencapsulate_html(rtf))
    if plain := message.body:
        return text_html(plain)
    if rtf:
        from striprtf.striprtf import rtf_to_text

        return text_html(rtf_to_text(rtf.decode("latin-1"), errors="ignore"))
    return ""


def _addresses(message: Message) -> tuple[list[str], list[str]]:
    to: list[str] = []
    cc: list[str] = []
    for recipient in message.recipients:
        kind = recipient.properties.int_prop_value(_PID_RECIPIENT_TYPE)
        name, address = recipient.name, recipient.email_address
        shown = f"{name} <{address}>" if name and address and name != address else (address or name)
        if not shown:
            continue
        if kind == _TO:
            to.append(shown)
        elif kind == _CC:
            cc.append(shown)
    if not to and not cc:
        props = message.properties
        to = [props.str_prop_value(_PID_DISPLAY_TO) or ""]
        cc = [props.str_prop_value(_PID_DISPLAY_CC) or ""]
    return [a for a in to if a], [a for a in cc if a]


def attachment_item(name: str, mime_type: str, size: int | None) -> str:
    name, mime_type = _scrub(name), _scrub(mime_type)
    detail = f"{mime_type}, {size:,} bytes" if size else mime_type
    return f"<li>{html.escape(name)} ({html.escape(detail)})</li>"


def _attachments(message: Message) -> list[str]:
    listed = []
    for attachment in message.attachments:
        props = attachment.properties
        name = attachment.file_name or props.str_prop_value(_PID_ATTACH_FILENAME) or "attachment"
        size = props.int_prop_value(_PID_ATTACH_SIZE)
        listed.append(attachment_item(name, attachment.mime_type or "application/octet-stream", size))
    return listed


def _header(label: str, value: str | None) -> str:
    return f"<p><strong>{label}:</strong> {html.escape(value)}</p>" if value else ""


def mail_page(
    *, subject: str, sender: str | None, to: str, cc: str, date: str | None, body: str, attachments: list[str],
) -> str:
    """The page every mail format is read as. *body* and *attachments* are HTML; the headers are text."""
    subject, sender, to, cc, date = (_scrub(v) for v in (subject, sender, to, cc, date))
    parts = [
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">",
        f"<title>{html.escape(subject)}</title></head><body>",
        f"<h1>{html.escape(subject)}</h1>" if subject else "",
        _header("From", sender),
        _header("To", to),
        _header("Cc", cc),
        _header("Date", date),
        "<hr/>",
        body,
    ]
    if attachments:
        parts += ["<h2>Attachments</h2><ul>", *attachments, "</ul>"]
    parts.append("</body></html>")
    from app.modules.parsers.email.rtf_deencapsulate import fix_surrogates

    # striprtf hands back a \uN pair as two surrogate halves; a page must encode as UTF-8.
    return fix_surrogates("".join(parts))


def _page(message: Message) -> str:
    sent: dt.datetime | None = message.sent_date
    to, cc = _addresses(message)
    return mail_page(
        subject=message.subject or "", sender=message.sender, to="; ".join(to), cc="; ".join(cc),
        date=sent.astimezone(dt.UTC).isoformat() if sent and sent.year > _NO_DATE_YEAR else None,
        body=_body(message), attachments=_attachments(message),
    )


def msg_to_html(content: bytes, redact: bool = False) -> str:  # noqa: FBT001, FBT002 - passed positionally by run_blocking
    """*content*, an Outlook .msg file, as an HTML page, its secrets masked when *redact*. Raises only
    ``UnreadableFileError`` for a problem with the file."""
    if len(content) > MSG_MAX_BYTES:
        raise UnreadableFileError("msg", too_large_reason("msg"))
    damaged = UnreadableFileError("msg", damaged_file_reason("msg"))
    from oxmsg import Message

    token = _REDACT.set(redact)
    try:
        message = Message.load(bytes(content))
        return _page(message)
    except MemoryError:
        raise
    except Exception as exc:
        # olefile and python-oxmsg raise whatever the structure trips (struct, Index, Key,
        # Value, Assertion, OSError, decode errors): any of them means this file cannot be read.
        raise damaged from exc
    finally:
        _REDACT.reset(token)

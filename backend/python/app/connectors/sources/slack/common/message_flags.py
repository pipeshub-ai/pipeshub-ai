"""A chat record's flags, decided from the messages it holds: true when any of them has the thing, false when none has.

Both Slack connectors call these, so a record reads the same whichever one stored it. In message text Slack wraps every
web address, a bare one included, as ``<https://...>`` or ``<https://...|label>``; mentions, channels, special mentions,
dates and mail addresses take their own ``<@``, ``<#``, ``<!`` and ``<mailto:`` forms
(https://docs.slack.dev/messaging/formatting-message-text, read 2026-12-30).

An app's message can hold its link only in blocks: a rich_text ``link`` element with a ``url``, inside sections, lists
and quotes (https://docs.slack.dev/reference/block-kit/blocks/rich-text-block), or mrkdwn text in the same form as
above. Or only in a legacy attachment: ``title_link`` is a URL, its text, pretext and field values are mrkdwn, and its
``blocks`` are layout blocks read as the message's own
(https://docs.slack.dev/legacy/legacy-messaging/legacy-secondary-message-attachments, read 2026-12-30 and 2027-01-01).
"Attachment" in has_attachments means a shared file, never a legacy attachment.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

_WEB_LINK = re.compile(r"<https?://[^\s|>]+(?:\|[^>]*)?>", re.IGNORECASE)


def live_file(file: dict[str, Any]) -> bool:
    # A deleted file stays on its message as a tombstone: history serves it with mode "tombstone", and the file object
    # documents the state as is_tombstoned (https://docs.slack.dev/reference/objects/file-object, read 2027-01-02).
    return file.get("mode") != "tombstone" and file.get("is_tombstoned") is not True


def has_attachments(messages: Iterable[dict[str, Any]]) -> bool:
    return any(live_file(f) for m in messages for f in m.get("files") or [] if isinstance(f, dict))


def _web_address(value: object) -> bool:
    return isinstance(value, str) and value.lower().startswith(("http://", "https://"))


def _block_links(node: object) -> bool:
    if isinstance(node, list):
        return any(_block_links(item) for item in node)
    if not isinstance(node, dict):
        return False
    if node.get("type") == "link" and _web_address(node.get("url")):
        return True
    if node.get("type") == "mrkdwn" and _WEB_LINK.search(node.get("text") or ""):
        return True
    return any(_block_links(value) for value in node.values() if isinstance(value, (dict, list)))


def _attachment_links(attachment: object) -> bool:
    if not isinstance(attachment, dict):
        return False
    texts = [attachment.get("text"), attachment.get("pretext"),
             *(f.get("value") for f in attachment.get("fields") or [] if isinstance(f, dict))]
    return (_web_address(attachment.get("title_link"))
            or any(isinstance(t, str) and _WEB_LINK.search(t) for t in texts)
            or _block_links(attachment.get("blocks") or []))


def has_links(messages: Iterable[dict[str, Any]]) -> bool:
    return any(
        _WEB_LINK.search(m.get("text") or "")
        or _block_links(m.get("blocks") or [])
        or any(_attachment_links(a) for a in m.get("attachments") or [])
        for m in messages
    )


def has_edits(messages: Iterable[dict[str, Any]]) -> bool:
    return any(m.get("edited") for m in messages)


def message_flags(messages: Iterable[dict[str, Any]]) -> dict[str, bool]:
    """The flags as ``MessageRecord`` keyword arguments."""
    held = list(messages)
    return {"has_attachments": has_attachments(held), "has_links": has_links(held), "has_edits": has_edits(held)}


__all__ = ["has_attachments", "has_edits", "has_links", "live_file", "message_flags"]

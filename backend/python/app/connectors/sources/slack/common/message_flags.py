"""A chat record's flags, decided from the messages it holds: true when any of them has the thing, false when none has.

Both Slack connectors call these, so a record reads the same whichever one stored it. In message text Slack wraps every
web address, a bare one included, as ``<https://...>`` or ``<https://...|label>``; mentions, channels, special mentions,
dates and mail addresses take their own ``<@``, ``<#``, ``<!`` and ``<mailto:`` forms
(https://docs.slack.dev/messaging/formatting-message-text, read 2026-12-30).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

_WEB_LINK = re.compile(r"<https?://[^\s|>]+(?:\|[^>]*)?>", re.IGNORECASE)


def has_attachments(messages: Iterable[dict[str, Any]]) -> bool:
    # A deleted file stays on its message as a tombstone.
    return any(f.get("mode") != "tombstone" for m in messages for f in m.get("files") or [] if isinstance(f, dict))


def has_links(messages: Iterable[dict[str, Any]]) -> bool:
    return any(_WEB_LINK.search(m.get("text") or "") for m in messages)


def has_edits(messages: Iterable[dict[str, Any]]) -> bool:
    return any(m.get("edited") for m in messages)


def message_flags(messages: Iterable[dict[str, Any]]) -> dict[str, bool]:
    """The flags as ``MessageRecord`` keyword arguments."""
    held = list(messages)
    return {"has_attachments": has_attachments(held), "has_links": has_links(held), "has_edits": has_edits(held)}


__all__ = ["has_attachments", "has_edits", "has_links", "message_flags"]

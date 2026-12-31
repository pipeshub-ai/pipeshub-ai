"""Whether a Slack message is a thread reply, read from the message object itself."""

from __future__ import annotations

from typing import Any


def is_thread_reply(message: dict[str, Any]) -> bool:
    """A reply carries its parent's ``ts`` in ``thread_ts``; a parent carries its own, and a plain message none."""
    thread_ts = message.get("thread_ts")
    return bool(thread_ts) and thread_ts != message.get("ts")

"""A chat channel's pinned messages on its channel group, and whether a chat record holds one (the ``pinned`` field).

Slack lists a channel's pins with ``pins.list`` (https://docs.slack.dev/reference/methods/pins.list, read 2027-01-02).
A pin moves no message's ``ts`` or ``edited``, so a message read once by history never says it was pinned later. The
connector therefore reads each channel's pins whole, in turn, and writes them to the channel group node:

- ``pinnedMessages``: one entry per pinned message, ``"<ts>"`` for a message of the channel itself and
  ``"<thread_ts>:<ts>"`` for a thread reply (a reply also sent to the channel is stored both ways);
- ``pinsReadAt``: when the request that read them was sent, in epoch milliseconds.

The two are written together. A channel with more pins than ``CHANNEL_PINS_STORED_MAX`` is written with no entries
and a read time the freshness window never admits, so its records read not known.

A record's ``pinned`` is TRUE when an entry falls in its range of messages, FALSE when none does and the channel's pins
were read within ``CHANNEL_PINS_FRESH_MS`` and after the record's last message, and not known otherwise: a channel never
read, a read too old, a record newer than the read, or a record saved before its thread facts were stored.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from app.utils.clock import now_ms

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

CHANNEL_PINS_PROPERTY = "pinnedMessages"
CHANNEL_PINS_READ_AT_PROPERTY = "pinsReadAt"
# This store's bound, not Slack's (pins.list states no limit and no paging): a channel with more stores none.
CHANNEL_PINS_STORED_MAX = 200
# This store's bound on one entry, not Slack's: room for two ts values of the form Slack's own examples show
# ("1358878755.000001", https://docs.slack.dev/reference/events/message/message_changed, read 2027-01-02) and a colon.
CHANNEL_PIN_MAX_LENGTH = 40
# A stored list read longer ago than this is not exact: it neither matches nor excludes. The connector reads every
# channel's pins again in a pass that aims well inside it.
CHANNEL_PINS_FRESH_MS = 14 * 24 * 60 * 60 * 1000

_THREAD_SEPARATOR = ":"


def pin_entries(message: Mapping[str, Any]) -> list[str]:
    """The entries a pinned message object stores: its own ts, under its thread when it is a reply, and both for a reply
    also sent to the channel (``subtype`` ``thread_broadcast``). None of them for a message with no ts."""
    ts = message.get("ts")
    if not isinstance(ts, str) or not ts:
        return []
    thread = message.get("thread_ts")
    if not isinstance(thread, str) or not thread or thread == ts:
        return [ts]
    reply = f"{thread}{_THREAD_SEPARATOR}{ts}"
    return [ts, reply] if message.get("subtype") == "thread_broadcast" else [reply]


def _stamp(value: object) -> Decimal | None:
    """A Slack ts as an exact number: a float would merge two messages a microsecond apart."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        stamp = Decimal(str(value))
    except InvalidOperation:
        return None
    return stamp if stamp.is_finite() else None


def _parse(entry: object) -> tuple[Decimal | None, Decimal] | None:
    """(thread ts or None, ts) of a stored entry; None for one that is not an entry."""
    if not isinstance(entry, str):
        return None
    thread_part, sep, ts_part = entry.rpartition(_THREAD_SEPARATOR)
    ts = _stamp(ts_part)
    if ts is None:
        return None
    if not sep:
        return None, ts
    thread = _stamp(thread_part)
    return (thread, ts) if thread is not None else None


def fresh_pins_read_at(value: object, now: int | None = None) -> int | None:
    """``pinsReadAt`` when it is an epoch-ms integer within the freshness bound, else None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    bound = (now_ms() if now is None else now) - CHANNEL_PINS_FRESH_MS
    return value if value >= bound else None


def pinned_value(message: Mapping[str, Any] | None, channel: Mapping[str, Any] | None,
                 now: int | None = None) -> str | None:
    """TRUE, FALSE or None (not known) for a chat record from its row's message and channel parts."""
    message, channel = message or {}, channel or {}
    read_at = fresh_pins_read_at(channel.get(CHANNEL_PINS_READ_AT_PROPERTY), now)
    pins = channel.get(CHANNEL_PINS_PROPERTY)
    start, end = _stamp(message.get("startTs")), _stamp(message.get("endTs"))
    in_thread = message.get("inThread")
    if read_at is None or not isinstance(pins, list) or start is None or end is None or not isinstance(in_thread, bool):
        return None
    # A thread's record has its threadId. A channel burst made only of broadcast replies is saved inThread with none,
    # and is matched as the channel record it is: each broadcast pin is also stored under its plain ts.
    thread = _stamp(message.get("threadId")) if in_thread else None
    if any(_holds(entry, start, end, thread) for entry in _entries(pins)):
        return "TRUE"
    # A message posted after the read may have been pinned since.
    return "FALSE" if end <= Decimal(read_at) / 1000 else None


def _entries(pins: Iterable[object]) -> Iterable[tuple[Decimal | None, Decimal]]:
    return (parsed for parsed in map(_parse, pins) if parsed is not None)


def _holds(entry: tuple[Decimal | None, Decimal], start: Decimal, end: Decimal, thread: Decimal | None) -> bool:
    """Whether a record of messages ``start``..``end`` holds the pinned message: a channel record (``thread`` None) a
    message of the channel, a thread's record a reply in that thread or the message that started it."""
    entry_thread, ts = entry
    if not start <= ts <= end:
        return False
    if thread is None:
        return entry_thread is None
    return entry_thread == thread or (entry_thread is None and ts == thread)


__all__ = [
    "CHANNEL_PINS_FRESH_MS",
    "CHANNEL_PINS_PROPERTY",
    "CHANNEL_PINS_READ_AT_PROPERTY",
    "CHANNEL_PINS_STORED_MAX",
    "CHANNEL_PIN_MAX_LENGTH",
    "fresh_pins_read_at",
    "pin_entries",
    "pinned_value",
]

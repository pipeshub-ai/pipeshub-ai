"""Reading each channel's pins in turn and writing them to its channel group (``app.models.chat_pins``).

A pin moves no message, so history never shows one made after a message was read. ``pins.list`` returns a channel's
pinned items whole, one call per channel, Tier 2, scope ``pins:read``
(https://docs.slack.dev/reference/methods/pins.list, read 2027-01-02). Each sync reads ``PINS_CHANNELS_PER_SYNC``
channels, those read longest ago first, so every channel is read again in turn and its stored list stays within the
freshness window the record query trusts.

A read that cannot be made leaves the channel as it was: a missing scope or a rate limit ends the pass for this sync,
a channel Slack will not answer for is left for the next one. Neither fails the sync, and nothing is written as "no
pins" that was not read as none.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Protocol

from app.config.constants.arangodb import CollectionNames
from app.models.chat_pins import (
    CHANNEL_PINS_PROPERTY,
    CHANNEL_PINS_READ_AT_PROPERTY,
    CHANNEL_PINS_STORED_MAX,
    pin_entries,
)
from app.utils.clock import now_ms
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

# 20+ calls a minute at Tier 2: a pass of this size takes about a minute and a half of the sync. A workspace of 5,000
# channels synced hourly reads each again in about eight days, inside the 14-day window.
PINS_CHANNELS_PER_SYNC = 25
PINS_SYNC_POINT_KEY = "slack_channel_pins"
# A read time the freshness window never admits: written with an empty list for a channel whose pins are more than the
# stored bound, so the pair stays valid and the record query reads the channel's records as not known.
NEVER_FRESH = 0
# The answers that end the pass: the token lacks the scope, or the method is not for it.
_SCOPE_ERRORS = frozenset({"missing_scope", "not_allowed_token_type", "no_permission"})


class PinsResponse(Protocol):
    success: bool
    data: dict[str, Any] | None
    error: str | None
    status_code: int | None


class SyncPointStore(Protocol):
    async def read_sync_point(self, key: str) -> dict[str, Any] | None: ...
    async def update_sync_point(self, key: str, data: dict[str, Any]) -> Any: ...  # noqa: ANN401


def channels_due(channel_groups: dict[str, str], read: dict[str, Any], limit: int = PINS_CHANNELS_PER_SYNC) -> list[str]:
    """Up to ``limit`` channel ids of ``channel_groups``, never read first, then those read longest ago."""
    def read_at(cid: str) -> int:
        value = read.get(cid)
        return value if isinstance(value, int) and not isinstance(value, bool) else -1
    return sorted(channel_groups, key=lambda cid: (read_at(cid), cid))[:limit]


def stored_pins(items: Iterable[Any], read_at: int) -> dict[str, Any]:
    """The pair to write for a channel whose ``pins.list`` returned ``items``, read at ``read_at``."""
    entries: list[str] = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == "message" and isinstance(item.get("message"), dict):
            entries.extend(e for e in pin_entries(item["message"]) if e not in entries)
    if len(entries) > CHANNEL_PINS_STORED_MAX:
        return {CHANNEL_PINS_PROPERTY: [], CHANNEL_PINS_READ_AT_PROPERTY: NEVER_FRESH}
    return {CHANNEL_PINS_PROPERTY: entries, CHANNEL_PINS_READ_AT_PROPERTY: read_at}


async def read_channel_pins(
    channel_groups: dict[str, str],
    *,
    pins_list: Callable[[str], Awaitable[PinsResponse | None]],
    write: Callable[[list[dict[str, Any]]], Awaitable[Any]],
    sync_point: SyncPointStore,
    logger: logging.Logger,
    connector_id: str,
    limit: int = PINS_CHANNELS_PER_SYNC,
) -> int:
    """Read the pins of the channels due (``channel_groups`` maps a channel id to its group's id), write each to its
    group, and record when it was read. Returns how many channels were read."""
    state = await sync_point.read_sync_point(PINS_SYNC_POINT_KEY) or {}
    read: dict[str, Any] = dict(state.get("read") or {})
    done = 0
    stop: str | None = None
    for cid in channels_due(channel_groups, read, limit):
        read_at = now_ms()
        resp = await pins_list(cid)
        if resp is None or not resp.success:
            error = getattr(resp, "error", None) or "no_response"
            if error in _SCOPE_ERRORS or getattr(resp, "status_code", None) == 429 or error == "ratelimited":
                stop = "scope" if error in _SCOPE_ERRORS else "rate_limited"
                break
            log_event(logger, "slack.pins_channel_not_read", level=logging.INFO, connector_id=connector_id,
                      channel_id=cid, error_code=error)
            continue
        await write([{"id": channel_groups[cid], **stored_pins((resp.data or {}).get("items") or [], read_at)}])
        read[cid] = read_at
        done += 1
    if done:
        # Channels no longer listed are dropped, so the map holds only what can still be due.
        await sync_point.update_sync_point(PINS_SYNC_POINT_KEY, {"read": {c: t for c, t in read.items() if c in channel_groups}})
    log_event(logger, "slack.pins_pass", level=logging.WARNING if stop == "scope" else logging.INFO,
              connector_id=connector_id, channels_read=done, channels_listed=len(channel_groups), stopped=stop or "none")
    return done


def group_writer(data_store_provider: Any) -> Callable[[list[dict[str, Any]]], Awaitable[Any]]:  # noqa: ANN401
    """Writes the pair onto existing channel groups only: a group the sync did not store is never made here."""
    async def write(nodes: list[dict[str, Any]]) -> None:
        async with data_store_provider.transaction() as tx:
            await tx.batch_update_nodes(nodes, CollectionNames.RECORD_GROUPS.value)
    return write


__all__ = ["NEVER_FRESH", "PINS_CHANNELS_PER_SYNC", "PINS_SYNC_POINT_KEY", "channels_due", "group_writer",
           "read_channel_pins", "stored_pins"]

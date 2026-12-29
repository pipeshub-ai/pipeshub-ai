"""Ids waiting to be read again, kept beside a feed's checkpoint in parts of a fixed size."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

from app.connectors.core.base.data_store.graph_data_store import retry_on_deadlock
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Collection
    from logging import Logger

    from app.connectors.core.base.sync_point.sync_point import SyncPoint

SAVE_WHEN_STOPPED_SECONDS = 10


async def read_id_queue(sync_point: SyncPoint, key: str) -> list[str]:
    first = await sync_point.read_sync_point(key) or {}
    ids = [str(i) for i in first.get("ids") or []]
    gen = int(first.get("gen") or 0)
    for part in range(1, int(first.get("parts") or 1)):
        doc = await sync_point.read_sync_point(f"{key}_g{gen}_part{part}") or {}
        ids.extend(str(i) for i in doc.get("ids") or [])
    return list(dict.fromkeys(ids))


async def write_id_queue(sync_point: SyncPoint, key: str, ids: list[str], part_size: int, *, read: Collection[str]) -> None:
    """Replace the queue the caller ``read`` with ``ids``. An id saved since that read (`save_when_stopped`) stays.

    A new queue's parts go on keys of a new generation, which the first key names only in its own single
    write: until that write, the first key still reads the earlier queue whole."""
    first = await sync_point.read_sync_point(key) or {}
    old_gen, old_parts = int(first.get("gen") or 0), int(first.get("parts") or 1)
    gen = old_gen + 1
    chunks = [ids[i:i + part_size] for i in range(0, len(ids), part_size)] or [[]]
    for part, chunk in enumerate(chunks[1:], 1):
        await sync_point.update_sync_point(f"{key}_g{gen}_part{part}", {"ids": chunk})
    known = {*read, *ids}

    @retry_on_deadlock()
    async def replace(sync_point: SyncPoint) -> None:
        await sync_point.rewrite_sync_point(key, lambda stored: {
            "ids": [*chunks[0], *(i for i in map(str, stored.get("ids") or []) if i not in known)],
            "parts": len(chunks), "gen": gen,
        })

    await replace(sync_point)
    for part in range(1, old_parts):  # no longer read; a failure leaves a key nothing reads
        with contextlib.suppress(Exception):
            await sync_point.delete_sync_point(f"{key}_g{old_gen}_part{part}")


@retry_on_deadlock()
async def _add_to_id_queue(sync_point: SyncPoint, key: str, ids: Collection[str]) -> None:
    """Merged into what the queue holds at this moment: another run may have written it since this one read it."""
    await sync_point.rewrite_sync_point(key, lambda stored: {
        "ids": list(dict.fromkeys([*(str(i) for i in stored.get("ids") or []), *sorted(ids)])),
        "parts": int(stored.get("parts") or 1), "gen": int(stored.get("gen") or 0),
    })


async def finish_when_stopped(write: Awaitable[object], what: str, logger: Logger) -> None:
    """The last write of a cancelled sync; the caller raises the cancellation on. A second one does not cut the write
    short, and a write that fails or takes too long is only logged: a stop must not wait for it."""
    try:
        await asyncio.wait_for(asyncio.shield(write), SAVE_WHEN_STOPPED_SECONDS)
    except Exception as e:
        logger.warning(f"{what} could not be saved when the sync was stopped: {error_text(e)}")


async def save_when_stopped(sync_point: SyncPoint, key: str, ids: Collection[str], logger: Logger) -> None:
    """Queue the ids a cancelled sync has only in memory."""
    if ids:
        await finish_when_stopped(_add_to_id_queue(sync_point, key, ids), f"{len(ids)} item(s) to read again", logger)

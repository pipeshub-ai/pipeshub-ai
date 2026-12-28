"""Ids waiting to be read again, kept beside a feed's checkpoint in parts of a fixed size."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.connectors.core.base.sync_point.sync_point import SyncPoint


async def read_id_queue(sync_point: SyncPoint, key: str) -> list[str]:
    first = await sync_point.read_sync_point(key) or {}
    ids = [str(i) for i in first.get("ids") or []]
    gen = int(first.get("gen") or 0)
    for part in range(1, int(first.get("parts") or 1)):
        doc = await sync_point.read_sync_point(f"{key}_g{gen}_part{part}") or {}
        ids.extend(str(i) for i in doc.get("ids") or [])
    return ids


async def write_id_queue(sync_point: SyncPoint, key: str, ids: list[str], part_size: int) -> None:
    """A new queue's parts go on keys of a new generation, which the first key names only in its own single
    write: until that write, the first key still reads the earlier queue whole."""
    first = await sync_point.read_sync_point(key) or {}
    old_gen, old_parts = int(first.get("gen") or 0), int(first.get("parts") or 1)
    gen = old_gen + 1
    chunks = [ids[i:i + part_size] for i in range(0, len(ids), part_size)] or [[]]
    for part, chunk in enumerate(chunks[1:], 1):
        await sync_point.update_sync_point(f"{key}_g{gen}_part{part}", {"ids": chunk})
    await sync_point.update_sync_point(key, {"ids": chunks[0], "parts": len(chunks), "gen": gen})
    for part in range(1, old_parts):  # no longer read; a failure leaves a key nothing reads
        with contextlib.suppress(Exception):
            await sync_point.delete_sync_point(f"{key}_g{old_gen}_part{part}")

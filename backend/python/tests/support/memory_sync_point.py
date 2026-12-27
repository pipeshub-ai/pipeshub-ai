"""An in-memory stand-in for a connector's SyncPoint: what is written is what is read back."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock


def memory_sync_point() -> MagicMock:
    """The SyncPoint methods the connectors use, over ``.store`` (key -> stored data). Each is an ``AsyncMock``, so a
    test can replace one or assert on it."""
    store: dict = {}

    async def read(key) -> dict:
        return dict(store.get(key) or {})

    async def update(key, data) -> None:
        store[key] = dict(data)

    async def update_if(key, expected, data) -> bool:
        if key not in store or any(store[key].get(f) != v for f, v in expected.items()):
            return False
        store[key] = {**store[key], **data}
        return True

    async def create_if_absent(key, data) -> bool:
        if key in store:
            return False
        store[key] = dict(data)
        return True

    sync_point = MagicMock()
    sync_point.store = store
    sync_point.read_sync_point = AsyncMock(side_effect=read)
    sync_point.update_sync_point = AsyncMock(side_effect=update)
    sync_point.update_sync_point_if = AsyncMock(side_effect=update_if)
    sync_point.create_sync_point_if_absent = AsyncMock(side_effect=create_if_absent)
    return sync_point

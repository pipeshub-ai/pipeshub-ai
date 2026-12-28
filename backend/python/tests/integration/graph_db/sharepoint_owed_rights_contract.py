"""What a SharePoint library owes another read of its rights, on every graph store: a sync and a reindex may note something at once.

Through the connector's own method, the real ``SyncPoint`` and ``GraphDataStore``. Used by the Neo4j and ArangoDB cases in
``test_sharepoint_owed_rights_real_backends.py`` and the PostgreSQL cases in ``postgres/test_sharepoint_owed_rights.py``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
)
from app.ee.permission_sync.sharepoint_online import (
    OWED_RIGHTS_SYNC_POINT_KEY,
    SharePointPermissionsMixin,
)

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

DRIVE, CONNECTOR = "b!drive", "conn-owed-rights"


class Notes(SharePointPermissionsMixin):
    """The notes of one library as the connector keeps them, and nothing else of it."""

    def __init__(self, provider: IGraphDBProvider, org: str) -> None:
        store = GraphDataStore(logging.getLogger("owed-rights-it"), provider)
        self.drive_delta_sync_point = SyncPoint(CONNECTOR, org, SyncDataPointType.RECORDS, store)

    async def owe(self, item: str) -> None:
        await self._change_owed_rights(DRIVE, lambda noted: {"owed": {item, *noted.get("owed", [])}})

    async def owed(self) -> list[str]:
        return (await self._owed_rights(DRIVE)).get("owed", [])


async def forget(provider: IGraphDBProvider, org: str) -> None:
    await provider.remove_sync_point(f"{org}/{CONNECTOR}/records/{OWED_RIGHTS_SYNC_POINT_KEY}/{DRIVE}", "syncPoints")


async def assert_nothing_noted_at_once_is_lost(provider: IGraphDBProvider, org: str) -> None:
    """Eight at once, also the first time, when nothing is stored for the library."""
    writers = [Notes(provider, org) for _ in range(8)]
    for turn in range(5):
        await asyncio.gather(*(writer.owe(f"{turn}-{n}") for n, writer in enumerate(writers)))
        assert await writers[0].owed() == [f"{t}-{n}" for t in range(turn + 1) for n in range(8)]


async def assert_a_note_between_a_read_and_its_write_stays(provider: IGraphDBProvider, org: str) -> None:
    sync, reindex = Notes(provider, org), Notes(provider, org)
    await sync.owe("earlier")
    read, waiting = sync.drive_delta_sync_point.read_sync_point, [reindex]

    async def read_and_meanwhile(key: str) -> dict:
        noted = await read(key)
        while waiting:
            await waiting.pop().owe("folder")
        return noted

    sync.drive_delta_sync_point.read_sync_point = read_and_meanwhile
    await sync.owe("file")

    assert await reindex.owed() == ["earlier", "file", "folder"]

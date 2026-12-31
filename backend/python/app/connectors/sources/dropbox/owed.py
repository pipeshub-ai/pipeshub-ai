"""Work an earlier run owes, kept with the connector's sync points so it survives a restart.

Dropbox lists each change once. A delete whose existence check failed, or a folder whose cursor was reset part way,
must not be forgotten when the cursor moves on: the external ids are kept here and the next run tries them again.
The same goes for a file whose members could not be read again after a sharing change.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)

if TYPE_CHECKING:
    from app.connectors.core.base.sync_point.sync_point import SyncPoint

OWED_DELETES_KEY = generate_record_sync_point_key("owed", "deletes", "global")
OWED_FILE_READS_KEY = generate_record_sync_point_key("owed", "file_members", "global")


class OwedDeletes:
    def __init__(self, sync_point: SyncPoint) -> None:
        self.sync_point = sync_point
        self.ids: list[str] = []

    async def load(self) -> list[str]:
        data = await self.sync_point.read_sync_point(OWED_DELETES_KEY) or {}
        self.ids = list(dict.fromkeys(data.get("externalIds") or []))
        return list(self.ids)

    def add(self, external_ids: list[str]) -> None:
        for external_id in external_ids:
            if external_id not in self.ids:
                self.ids.append(external_id)

    def settle(self, still_owed: list[str]) -> None:
        """After the owed ids were checked again: only those still unsure stay."""
        self.ids = list(dict.fromkeys(still_owed))

    async def save(self) -> None:
        await self.sync_point.update_sync_point(OWED_DELETES_KEY, {"externalIds": self.ids})


class OwedFileReads:
    """Files whose members are still to be read again after a sharing change.

    ``keepOnFullSync``: a requested full sync deletes the other sync points before it starts. One that is then cut off, or
    that cannot store a file's members, would leave nothing that says the stored access of that file is out of date.
    """

    def __init__(self, sync_point: SyncPoint) -> None:
        self.sync_point = sync_point
        self.ids: list[str] = []
        self._stored: list[str] = []

    async def load(self) -> list[str]:
        data = await self.sync_point.read_sync_point(OWED_FILE_READS_KEY) or {}
        self._stored = list(data.get("externalIds") or [])
        self.ids = list(dict.fromkeys(self._stored))
        return list(self.ids)

    def note(self, external_id: str, *, done: bool) -> None:
        """The file was read again (``done``), or still has to be."""
        if done and external_id in self.ids:
            self.ids.remove(external_id)
        elif not done and external_id not in self.ids:
            self.ids.append(external_id)

    async def save(self) -> None:
        if self.ids != self._stored:
            await self.sync_point.update_sync_point(OWED_FILE_READS_KEY, {"keepOnFullSync": True, "externalIds": self.ids})
            self._stored = list(self.ids)

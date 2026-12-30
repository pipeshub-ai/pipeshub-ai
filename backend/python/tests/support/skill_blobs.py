"""An in-memory `SkillResourceBlobs`: skill files a test writes stay in the process."""

from __future__ import annotations

import itertools


class InMemorySkillResourceBlobs:
    def __init__(self) -> None:
        self.documents: dict[str, bytes] = {}
        self.owners: dict[str, str] = {}
        self.puts = 0
        self._ids = itertools.count(1)

    async def put(self, org_id: str, skill_key: str, path: str, data: bytes, content_type: str) -> str:
        document_id = f"skill-file-{next(self._ids)}"
        self.documents[document_id] = data
        self.owners[document_id] = org_id
        self.puts += 1
        return document_id

    async def get(self, org_id: str, document_id: str) -> bytes:
        from app.agents.agent_loop.skills.resource_blobs import SkillResourcesDamaged

        if document_id not in self.documents:
            raise SkillResourcesDamaged("a skill file is gone from storage")  # as the storage service's not-found
        if self.owners.get(document_id) != org_id:
            raise KeyError(document_id)
        return self.documents[document_id]

    async def purge(self, org_id: str, document_id: str) -> None:
        if self.owners.get(document_id) == org_id:
            del self.documents[document_id]
            del self.owners[document_id]

"""A collection has no trash: deleting from it is permanent, so restore and the trash list refuse."""

import pytest

from app.connectors.sources.localKB.handlers.kb_service import (
    RESTORE_TURNED_OFF_REASON,
    TRASH_TURNED_OFF_REASON,
    KnowledgeBaseService,
)

REFUSED = {"success": False, "code": 403, "reason": RESTORE_TURNED_OFF_REASON}


@pytest.mark.asyncio
async def test_restore_and_the_trash_list_refuse() -> None:
    service = KnowledgeBaseService.__new__(KnowledgeBaseService)

    assert await service.restore_record("r1", "user1", "org1") == REFUSED
    result = await service.restore_records(["r1", "r2"], "user1", "org1")
    assert (result["code"], result["failedCount"]) == (200, 2)
    assert [r["code"] for r in result["results"]] == [403, 403]
    assert await service.list_trash("kb1", "user1", "org1") == {
        "success": False, "code": 403, "reason": TRASH_TURNED_OFF_REASON,
    }

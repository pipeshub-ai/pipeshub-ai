"""Two requests that create a folder of one name in one place at the same moment make one folder.

The name check reads the parent's folders, then the write lands several awaits later, so two requests that
arrived together both passed the check and both wrote: two sibling folders with one name. The second request
is now refused with the duplicate-name 409, at the knowledge base root and in a folder alike.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

KB, PARENT, NAME = "kb1", "parent1", "Reports"


def _graph_that_stores_folders(service) -> list[tuple[str | None, str]]:
    """The provider answers the name check from the folders written so far, and a write yields first, as a real one does."""
    written: list[tuple[str | None, str]] = []

    async def find(*, kb_id: str, folder_name: str, parent_folder_id: str | None, **_k: object) -> dict | None:
        await asyncio.sleep(0)
        return {"id": "existing"} if (parent_folder_id, folder_name.lower()) in written else None

    async def write(entities: list) -> None:
        await asyncio.sleep(0)
        for record, _ in entities:
            written.append((record.parent_external_record_id, record.record_name.lower()))

    gp = service.graph_provider
    gp._validate_folder_creation = AsyncMock(return_value={"valid": True})
    gp.validate_folder_in_kb = AsyncMock(return_value=True)
    gp.find_folder_by_name_in_parent = AsyncMock(side_effect=find)
    service.processor_for_kb.return_value.on_new_records = AsyncMock(side_effect=write)
    return written


@pytest.mark.asyncio
async def test_two_creates_of_one_name_at_the_root_make_one_folder(service) -> None:
    written = _graph_that_stores_folders(service)

    results = await asyncio.gather(*(service.create_folder_in_kb(KB, NAME, "user1", "org1") for _ in range(2)))

    assert written == [(None, NAME.lower())]
    assert sorted(r["success"] for r in results) == [False, True]
    assert [r["code"] for r in results if not r["success"]] == [409]


@pytest.mark.asyncio
async def test_two_creates_of_one_name_in_a_folder_make_one_folder(service) -> None:
    written = _graph_that_stores_folders(service)

    results = await asyncio.gather(
        *(service.create_nested_folder(KB, PARENT, NAME, "user1", "org1") for _ in range(2))
    )

    assert written == [(PARENT, NAME.lower())]
    assert sorted(r["success"] for r in results) == [False, True]
    assert [r["code"] for r in results if not r["success"]] == [409]


@pytest.mark.asyncio
async def test_two_different_names_at_once_make_both(service) -> None:
    written = _graph_that_stores_folders(service)

    results = await asyncio.gather(
        service.create_folder_in_kb(KB, "A", "user1", "org1"), service.create_folder_in_kb(KB, "B", "user1", "org1"),
    )

    assert sorted(written) == [(None, "a"), (None, "b")]
    assert all(r["success"] for r in results)

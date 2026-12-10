"""get_linked_document_ids: which storage documents any record or file still names."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


def _provider(rows=None, error=None) -> SimpleNamespace:
    return SimpleNamespace(_ref_link_rows=AsyncMock(return_value=rows or [], side_effect=error))


@pytest.mark.asyncio
async def test_wraps_ref_link_rows() -> None:
    fake = _provider([{"docId": "a", "recordId": "r1"}, {"docId": "a", "recordId": "f1"}, {"docId": None}])

    linked = await IGraphDBProvider.get_linked_document_ids(fake, ["b", "a", "a", ""])

    assert linked == {"a"}
    fake._ref_link_rows.assert_awaited_once_with(["a", "b"], None)


@pytest.mark.asyncio
async def test_raises_on_error() -> None:
    fake = _provider(error=RuntimeError("graph down"))

    with pytest.raises(RuntimeError):
        await IGraphDBProvider.get_linked_document_ids(fake, ["a"])


@pytest.mark.asyncio
async def test_no_ids_reads_nothing() -> None:
    fake = _provider()

    assert await IGraphDBProvider.get_linked_document_ids(fake, []) == set()
    fake._ref_link_rows.assert_not_awaited()


async def test_the_org_is_passed_to_the_link_read() -> None:
    fake = _provider([{"docId": "a"}])
    assert await IGraphDBProvider.get_linked_document_ids(fake, ["a"], org_id="o1") == {"a"}
    fake._ref_link_rows.assert_awaited_once_with(["a"], "o1")

"""``get_typed_record_by_external_id`` with ``raise_on_error``: a failed read raises, never reads as "nothing stored".

Jira reads a changed issue's stored ticket this way when it could not read the issue's sprints or story points;
None there would let the write clear them.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.models.entities import Record, RecordType

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def _processor(get_record_by_id: AsyncMock) -> DataSourceEntitiesProcessor:
    stored = Record(
        id="rec-1", org_id="o", record_name="KEEL-7", record_type=RecordType.TICKET, external_record_id="20001",
        version=1, origin="CONNECTOR", connector_name="JIRA", connector_id="conn-1",
    )
    tx_store = MagicMock()
    tx_store.get_record_by_external_id = AsyncMock(return_value=stored)

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[MagicMock]:
        yield tx_store

    store = MagicMock()
    store.transaction = transaction
    store.graph_provider.get_record_by_id = get_record_by_id
    return DataSourceEntitiesProcessor(MagicMock(), store, AsyncMock())


async def test_a_failed_typed_read_raises_when_asked() -> None:
    read = AsyncMock(side_effect=ConnectionError("graph down"))
    processor = _processor(read)

    with pytest.raises(ConnectionError):
        await processor.get_typed_record_by_external_id("conn-1", "20001", raise_on_error=True)

    read.assert_awaited_once_with("rec-1", raise_on_error=True)


async def test_without_it_the_read_answers_as_the_provider_does() -> None:
    read = AsyncMock(return_value=None)
    processor = _processor(read)

    assert await processor.get_typed_record_by_external_id("conn-1", "20001") is None
    read.assert_awaited_once_with("rec-1")

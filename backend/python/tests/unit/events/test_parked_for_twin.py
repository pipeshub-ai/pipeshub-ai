"""An item of a custom source that waits for another record of the same bytes: what is stored of it while it waits."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import Connectors, ProgressStatus
from app.exceptions.indexing_exceptions import SupersededRun
from app.services.graph_db.conditions import holds
from tests.unit.events.test_events import _make_event_processor

if TYPE_CHECKING:
    from app.events.events import EventProcessor
    from app.services.graph_db.conditions import Cond

MD5 = "abc"


def _item(key: str, status: ProgressStatus, **more: object) -> dict[str, Any]:
    return {
        "_key": key, "orgId": "org-1", "connectorName": Connectors.CUSTOM_SOURCE.value, "externalRevisionId": "text-1",
        "md5Checksum": MD5, "recordType": "FILE", "sizeInBytes": 10, "indexingStatus": status.value, **more,
    }


def _stored() -> tuple[EventProcessor, dict[str, dict[str, Any]]]:
    """An item that failed before, and its twin at work, in a store that keeps a write only while its conditions hold."""
    records = {
        "item": _item("item", ProgressStatus.FAILED, reason="The file could not be read."),
        "twin": _item("twin", ProgressStatus.IN_PROGRESS),
    }
    ep, _, _, graph = _make_event_processor()
    graph.find_duplicate_records.return_value = [dict(records["twin"])]

    async def get_document(key: str, *_: object, **__: object) -> dict[str, Any] | None:
        return dict(records[key]) if key in records else None

    async def update_if(key: str, _collection: str, fields: dict[str, Any], conditions: list[Cond]) -> bool:
        kept = all(holds(condition, records[key]) for condition in conditions)
        if kept:
            records[key].update(fields)
        return kept

    graph.get_document = AsyncMock(side_effect=get_document)
    graph.update_node_fields_if = AsyncMock(side_effect=update_if)
    return ep, records


@pytest.mark.asyncio
async def test_an_item_that_waits_for_its_twin_shows_no_earlier_reason() -> None:
    ep, records = _stored()

    decision = await ep._check_duplicate_by_md5(b"x", dict(records["item"]), md5=MD5)

    assert decision.skip_indexing is True
    assert records["item"]["indexingStatus"] == ProgressStatus.QUEUED.value
    assert records["item"]["reason"] is None


@pytest.mark.asyncio
async def test_an_item_whose_text_was_replaced_is_not_put_in_the_queue_by_the_earlier_run() -> None:
    ep, records = _stored()
    read = dict(records["item"])
    records["item"]["externalRevisionId"] = "text-2"
    before = dict(records["item"])

    with pytest.raises(SupersededRun):
        await ep._check_duplicate_by_md5(b"x", read, md5=MD5)

    assert records["item"] == before

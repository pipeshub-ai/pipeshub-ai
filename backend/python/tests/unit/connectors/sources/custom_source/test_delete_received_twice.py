"""A deleted item is told of twice: ``deleteRecord`` and the removal of its title. Whichever comes first, and also when
both come again, the search index ends the same. Both real receivers, over points kept in memory."""

from __future__ import annotations

from itertools import permutations
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.entities import EntityType
from app.modules.indexing.record_title_consumer import (
    RecordTitleWriter,
    parse_title_event,
)
from app.services.messaging.record_titles import DELETE, build_record_title_message
from tests.unit.services.messaging.test_record_delete_guard import (
    LIVE,
    OLD_VRID,
    ORG,
    REC,
    World,
)

pytestmark = pytest.mark.unit

OTHER = "rec-of-somebody-else"


@pytest.mark.parametrize("row", [None, LIVE], ids=["gone", "pushed again"])
@pytest.mark.parametrize("order", sorted(set(permutations(["record", "record", "title", "title"]))), ids="-".join)
async def test_the_index_ends_the_same_in_any_order_and_twice(row: dict | None, order: tuple[str, ...]) -> None:
    texts = {OLD_VRID, "vr-new", "vr-other"}
    titles = {(ORG, REC), (ORG, OTHER), ("org-2", REC)}
    world = World(lambda _key, _n: row)

    async def drop_texts(ids: list[str], **_: object) -> None:
        texts.difference_update(ids)

    async def drop_titles(org: str, kind: str, ids: list[str]) -> None:
        assert kind == EntityType.RECORD.value
        titles.difference_update((org, i) for i in ids)

    world.handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock(side_effect=drop_texts)
    async def drop_title(org: str, kind: str, i: str) -> None:
        await drop_titles(org, kind, [i])

    world.store.delete_entity = AsyncMock(side_effect=drop_title)
    world.store.delete_entities = AsyncMock(side_effect=drop_titles)
    graph = AsyncMock()
    graph.get_nodes_by_field_in.return_value = [{**row, "id": REC}] if row else []
    writer = RecordTitleWriter(logger=MagicMock(), graph_provider=graph, get_store=AsyncMock(return_value=world.store))
    removal = parse_title_event(build_record_title_message(
        org_id=ORG, record_id=REC, record_name=None, connector_id="kb-1", record_group_id=None, event_type=DELETE,
        timestamp=1,
    )["payload"])
    assert removal is not None

    for message in order:
        if message == "record":
            await world.delete()
        else:
            assert await writer._write_org(ORG, [removal]) == ""

    assert texts == {"vr-new", "vr-other"}
    assert titles == {(ORG, OTHER), ("org-2", REC)} | ({(ORG, REC)} if row else set())

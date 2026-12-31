"""A removed record group's name leaves the entity search index."""

from unittest.mock import AsyncMock, MagicMock

from app.models.entities import EntityType
from app.modules.indexing.record_title_consumer import (
    RecordTitleWriter,
    parse_title_event,
)
from app.services.messaging.record_titles import (
    DELETE,
    UPSERT,
    build_record_title_message,
)


def message(group_id: str, event_type: str = DELETE, org_id: str = "org-1") -> dict:
    return build_record_title_message(
        org_id=org_id, record_id=group_id, record_name=None, connector_id="c", record_group_id=None,
        event_type=event_type, timestamp=1, group=True,
    )["payload"]


async def written(stored_groups: list[dict], *ids: str) -> list[tuple]:
    store, graph = AsyncMock(), AsyncMock()
    graph.get_nodes_by_field_in.return_value = stored_groups
    writer = RecordTitleWriter(logger=MagicMock(), graph_provider=graph, get_store=AsyncMock(return_value=store))
    assert await writer._write_org("org-1", [parse_title_event(message(i)) for i in ids]) == ""
    return [c.args for c in store.delete_entities.await_args_list]


async def test_the_point_of_a_group_that_is_gone_is_deleted_in_its_organization_only() -> None:
    assert await written([], "g1", "g2") == [("org-1", EntityType.RECORD_GROUP.value, ["g1", "g2"])]


async def test_a_group_that_is_there_again_keeps_its_point() -> None:
    assert await written([{"id": "g1"}], "g1", "g2") == [("org-1", EntityType.RECORD_GROUP.value, ["g2"])]


def test_only_a_delete_may_name_a_group_and_a_requeued_one_still_does() -> None:
    assert parse_title_event(message("g1", UPSERT)) is None
    event = parse_title_event(message("g1"))
    assert parse_title_event(RecordTitleWriter._message_of(event, 1)["payload"]).group is True


async def test_an_index_that_does_not_answer_is_asked_again() -> None:
    store, graph = AsyncMock(), AsyncMock()
    graph.get_nodes_by_field_in.return_value = []
    store.delete_entities.side_effect = [TimeoutError("no answer"), None]
    writer = RecordTitleWriter(
        logger=MagicMock(), graph_provider=graph, get_store=AsyncMock(return_value=store), retry_first_seconds=0,
        max_attempts=3,
    )
    event = parse_title_event(message("g1"))
    writer._pending[(event.org_id, event.record_id)] = event

    assert await writer.flush()

    assert [c.args for c in store.delete_entities.await_args_list] == [
        ("org-1", EntityType.RECORD_GROUP.value, ["g1"]),
    ] * 2

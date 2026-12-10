"""A record delete removes the record's text from stored conversations: inline on ``deleteRecord``, and through
``redactConversationRecords`` for the records a connector or knowledge base delete listed. A failure raises, so the
broker redelivers; an outage of the graph never reads as a deletion."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames, EventTypes
from app.connectors.services.vector_cleanup_events import (
    build_conversation_redaction_events,
    publish_conversation_redaction,
)
from app.exceptions.indexing_exceptions import IndexingError, ProcessingError
from app.modules.indexing import conversation_redaction as mod
from app.services.messaging.cleanup_lane import CLEANUP_EVENT_TYPES
from app.services.messaging.config import IndexingEvent
from tests.support.log_capture import assert_not_logged
from tests.support.record_handler import make_record_handler
from tests.unit.services.messaging.test_record_delete_guard import LIVE, ORG, REC, World

pytestmark = pytest.mark.unit

RECORDS = CollectionNames.RECORDS.value


# --- the call to Node ---------------------------------------------------------------------------------------


class Node:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.calls: list[tuple[str, dict, dict]] = []

    async def post(self, url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
        self.calls.append((url, json, headers))
        return self.status, {"citations": len(json["recordIds"]), "messages": 1}


@pytest.fixture
def node_call(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    minted: list[dict] = []
    monkeypatch.setattr("app.services.janitor.node_call.nodejs_endpoint", AsyncMock(return_value="http://node"))
    monkeypatch.setattr("app.services.janitor.node_call.mint_service_token", lambda _s, claims: minted.append(claims) or "tok")
    return minted


def _config() -> AsyncMock:
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "secret"}
    return config


async def test_node_is_asked_in_pages_with_a_purge_token_for_the_org(node_call: list[dict]) -> None:
    node = Node()
    ids = [f"r{i:03d}" for i in range(mod.MAX_RECORD_IDS_PER_CALL + 5)] + ["r000", ""]

    changed = await mod.redact_record_text(_config(), ORG, ids, node)

    assert [c[0] for c in node.calls] == [f"http://node{mod.REDACT_PATH}"] * 2
    assert [len(c[1]["recordIds"]) for c in node.calls] == [mod.MAX_RECORD_IDS_PER_CALL, 5]
    assert node_call == [{"orgId": ORG, "scopes": ["conversation:purge"]}] * 2
    assert changed == mod.MAX_RECORD_IDS_PER_CALL + 5


async def test_a_refused_or_unreachable_node_raises_for_a_redelivery(node_call: list[dict]) -> None:
    with pytest.raises(IndexingError):
        await mod.redact_record_text(_config(), ORG, ["r1"], Node(status=503))
    config = AsyncMock()
    config.get_config.return_value = {}
    with pytest.raises(IndexingError):
        await mod.redact_record_text(config, ORG, ["r1"], Node())


async def test_gone_ids_are_those_the_graph_does_not_hold_and_an_outage_raises() -> None:
    graph = AsyncMock()
    graph.get_existing_keys.return_value = {"held", "trashed"}
    assert await mod.gone_record_ids(graph, ["held", "gone", "trashed", "gone"]) == ["gone"]
    graph.get_existing_keys.assert_awaited_once_with(RECORDS, ["held", "gone", "trashed"])

    graph.get_existing_keys.side_effect = ConnectionError("graph down")
    with pytest.raises(ConnectionError):
        await mod.gone_record_ids(graph, ["gone"])


# --- deleteRecord ---------------------------------------------------------------------------------------------


async def test_a_record_delete_redacts_the_record_in_its_org() -> None:
    world = World([None])

    await world.delete()

    world.handler._redact_conversations.assert_awaited_once_with(ORG, [REC])


async def test_a_failed_redaction_fails_the_delete_so_the_broker_redelivers() -> None:
    world = World([None])
    world.handler._redact_conversations.side_effect = IndexingError("Node down")

    with pytest.raises(IndexingError):
        await world.delete()


async def test_a_late_delete_of_an_id_live_again_still_redacts_the_earlier_life_s_text() -> None:
    world = World([LIVE])

    await world.delete()

    world.handler._redact_conversations.assert_awaited_once_with(ORG, [REC])


# --- redactConversationRecords ----------------------------------------------------------------------------------


async def _redact_event(handler: Any, payload: dict) -> list[str]:  # noqa: ANN401
    return [
        e.event async for e in handler.process_event(EventTypes.REDACT_CONVERSATION_RECORDS.value, payload)
        if e.event != IndexingEvent.START_DOWNLOAD
    ]


async def test_the_event_redacts_only_what_the_graph_no_longer_holds() -> None:
    handler = make_record_handler()
    handler.event_processor.graph_provider.get_existing_keys = AsyncMock(return_value={"still-there"})

    events = await _redact_event(handler, {"orgId": ORG, "recordIds": ["gone-1", "still-there", "gone-2"]})

    assert events == ["parsing_complete", "indexing_complete"]
    handler._redact_conversations.assert_awaited_once_with(ORG, ["gone-1", "gone-2"])


async def test_the_event_redacts_nothing_when_every_record_is_still_there() -> None:
    handler = make_record_handler()
    handler.event_processor.graph_provider.get_existing_keys = AsyncMock(return_value={"a", "b"})

    await _redact_event(handler, {"orgId": ORG, "recordIds": ["a", "b"]})

    handler._redact_conversations.assert_not_awaited()


async def test_a_graph_outage_raises_and_redacts_nothing() -> None:
    handler = make_record_handler()
    handler.event_processor.graph_provider.get_existing_keys = AsyncMock(side_effect=ConnectionError("down"))

    with pytest.raises(ConnectionError):
        await _redact_event(handler, {"orgId": ORG, "recordIds": ["a"]})
    handler._redact_conversations.assert_not_awaited()


async def test_an_event_without_its_org_or_ids_is_refused() -> None:
    handler = make_record_handler()
    for payload in ({"recordIds": ["a"]}, {"orgId": ORG, "recordIds": "a"}):
        with pytest.raises(ProcessingError):
            await _redact_event(handler, payload)
    handler._redact_conversations.assert_not_awaited()


# --- the events a connector or knowledge base delete publishes ---------------------------------------------------


def test_the_events_are_chunked_cleanup_events() -> None:
    ids = [f"r{i}" for i in range(5001)] + ["r0", "", None]

    events = build_conversation_redaction_events(org_id=ORG, record_ids=ids)  # type: ignore[arg-type]

    assert [e["eventType"] for e in events] == [EventTypes.REDACT_CONVERSATION_RECORDS.value] * 2
    assert [len(e["payload"]["recordIds"]) for e in events] == [5000, 1]
    assert {e["payload"]["orgId"] for e in events} == {ORG}
    assert EventTypes.REDACT_CONVERSATION_RECORDS.value in CLEANUP_EVENT_TYPES
    assert build_conversation_redaction_events(org_id=ORG, record_ids=[]) == []


async def test_a_failed_publish_is_logged_without_the_broker_error_text_never_raised(caplog: pytest.LogCaptureFixture) -> None:
    published: list[dict] = []

    async def publish(event: dict) -> None:
        if published:
            raise RuntimeError("broker down at kafka-7.internal:9092")
        published.append(event)

    logger = logging.getLogger("test.redaction.publish")
    with caplog.at_level(logging.ERROR, logger=logger.name):
        await publish_conversation_redaction(
            publish, logger, org_id=ORG, record_ids=[f"r{i}" for i in range(5001)], subject="connector c1",
        )

    assert [e["eventType"] for e in published] == [EventTypes.REDACT_CONVERSATION_RECORDS.value]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [r.getMessage() for r in errors] == ["conversation_redaction.publish_failed"]
    assert errors[0].records == 1 and errors[0].error_type == "RuntimeError"
    assert_not_logged(caplog.records, "kafka-7.internal", "broker down")


async def test_a_record_delete_hands_its_shared_copy_over_before_it_redacts() -> None:
    world = World([None])
    order: list[str] = []
    world.handler._hand_over_shared_copy = AsyncMock(side_effect=lambda *_a: order.append("hand_over"))

    async def redact(*_a: object) -> None:
        order.append("redact")
        raise IndexingError("Node down")

    world.handler._redact_conversations.side_effect = redact

    with pytest.raises(IndexingError):
        await world.delete()

    assert order == ["hand_over", "redact"]

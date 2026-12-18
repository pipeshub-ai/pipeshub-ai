"""MEM-V2-CIT-3b: ``recordIndexed`` on ``entity-events``. Published after COMPLETED for a harness org only, ids only,
keyed by org; never fails the run. Python's own entity consumer acknowledges it without work."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.citation_verifier import indexed_events
from app.modules.citation_verifier.indexed_events import (
    RECORD_INDEXED,
    publish_record_indexed,
)
from tests.support.log_capture import failure_line


class _Producer:
    def __init__(self, *, failing: bool = False, sends: bool = True) -> None:
        self.sent: list[tuple[str, dict[str, Any], str | None]] = []
        self.failing, self.sends = failing, sends

    async def send_message(self, topic: str, message: dict[str, Any], key: str | None = None) -> bool:
        if self.failing:
            raise ConnectionError("broker at 10.0.0.9 refused")
        self.sent.append((topic, message, key))
        return self.sends


@pytest.fixture
def producer(monkeypatch: pytest.MonkeyPatch) -> _Producer:
    made = _Producer()

    async def source() -> _Producer:
        return made

    monkeypatch.setitem(indexed_events._state, "producer", source)
    return made


def _harness(on: bool):  # noqa: ANN202
    return patch.object(indexed_events, "is_agent_harness_on", AsyncMock(return_value=on))


async def test_a_harness_org_gets_one_ids_only_event_keyed_by_org(producer: _Producer) -> None:
    with _harness(True):
        await publish_record_indexed("org-1", "rec-1", MagicMock())
    [(topic, message, key)] = producer.sent
    assert (topic, key, message["eventType"]) == ("entity-events", "org-1", RECORD_INDEXED)
    assert message["payload"] == {"orgId": "org-1", "recordId": "rec-1"}


async def test_an_org_without_the_harness_publishes_nothing(producer: _Producer) -> None:
    with _harness(False):
        await publish_record_indexed("org-1", "rec-1", MagicMock())
    assert producer.sent == []


async def test_nothing_without_an_installed_producer_or_an_org(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = AsyncMock(return_value=True)
    monkeypatch.setitem(indexed_events._state, "producer", None)
    with patch.object(indexed_events, "is_agent_harness_on", harness):
        await publish_record_indexed("org-1", "rec-1", MagicMock())
    harness.assert_not_awaited()


async def test_a_broker_failure_is_one_text_free_warning_and_never_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def source() -> _Producer:
        return _Producer(failing=True)

    monkeypatch.setitem(indexed_events._state, "producer", source)
    with _harness(True), caplog.at_level(logging.WARNING):
        await publish_record_indexed("org-1", "rec-1", MagicMock())
    failure_line(caplog.records, "citation_verify.indexed_event_not_published", "unavailable", logging.WARNING, "10.0.0.9")


async def test_the_sink_publishes_after_the_completed_write_and_not_for_a_deleted_record() -> None:
    from app.modules.transformers import sink_orchestrator as sink
    from tests.unit.modules.transformers.test_sink_orchestrator import (
        _make_ctx,
        _make_orchestrator,
    )

    published = AsyncMock()
    orch = _make_orchestrator()
    ctx = _make_ctx("rec-7")
    ctx.record.org_id = "org-1"
    with patch.object(sink, "publish_record_indexed", published), patch.object(sink, "notify_record_indexed", AsyncMock()):
        assert await orch._update_indexing_status(ctx)
        published.assert_awaited_once_with("org-1", "rec-7", orch.config_service)
        published.reset_mock()
        orch.graph_provider.update_node_fields_if.return_value = False
        assert not await orch._update_indexing_status(ctx)
    published.assert_not_awaited()


async def test_the_platforms_entity_consumer_acknowledges_it_without_work() -> None:
    from app.services.messaging.kafka.handlers.entity import EntityEventService

    service = EntityEventService.__new__(EntityEventService)
    assert await service._dispatch(RECORD_INDEXED, {"orgId": "org-1", "recordId": "rec-1"}) is True

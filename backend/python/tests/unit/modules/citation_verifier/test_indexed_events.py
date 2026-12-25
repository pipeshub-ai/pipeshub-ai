"""MEM-V2-CIT-3b: ``recordIndexed`` on ``entity-events``. Published after COMPLETED for a harness org only, ids only,
keyed by org; never fails the run. Python's own entity consumer acknowledges it without work."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.indexing_exceptions import RecordDeletedError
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

    order: list[str] = []
    orch = _make_orchestrator(graph_doc={"indexingStatus": "IN_PROGRESS"}, vector_result=True)
    orch.graph_provider.update_node_fields_if = AsyncMock(side_effect=lambda *a, **k: order.append("completed") or True)
    ctx = _make_ctx("rec-7")
    ctx.record.org_id = "org-1"
    with patch.object(sink, "publish_record_indexed_later", MagicMock(side_effect=lambda *a: order.append("publish"))) as later, \
            patch.object(sink, "notify_record_indexed", AsyncMock()):
        await orch.index(ctx)
        later.assert_called_once_with("org-1", "rec-7", orch.config_service)
        assert order.index("publish") > order.index("completed")
        later.reset_mock()
        orch.graph_provider.update_node_fields_if = AsyncMock(return_value=False)
        with pytest.raises(RecordDeletedError):
            await orch.index(_make_ctx("rec-8"))
        later.assert_not_called()


async def test_a_send_that_never_completes_does_not_hold_the_caller_and_is_given_up_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    stalled = asyncio.Event()

    class _Stalled(_Producer):
        async def send_message(self, *_a: object, **_k: object) -> bool:
            await stalled.wait()
            return True

    async def source() -> _Producer:
        return _Stalled()

    monkeypatch.setitem(indexed_events._state, "producer", source)
    monkeypatch.setattr(indexed_events, "PUBLISH_TIMEOUT_S", 0)
    with _harness(True), caplog.at_level(logging.WARNING):
        indexed_events.publish_record_indexed_later("org-1", "rec-1", MagicMock())  # returns at once
        tasks = list(indexed_events._in_flight)
        assert len(tasks) == 1 and not tasks[0].done()
        await asyncio.gather(*tasks)
    lines = [r for r in caplog.records if r.getMessage() == "citation_verify.indexed_event_not_published"]
    assert len(lines) == 1 and getattr(lines[0], "reason", None) == "timeout"
    assert not indexed_events._in_flight


async def test_no_org_publishes_nothing_even_for_a_harness_org(producer: _Producer) -> None:
    with _harness(True):
        await publish_record_indexed(None, "rec-1", MagicMock())
        await publish_record_indexed("", "rec-1", MagicMock())
        indexed_events.publish_record_indexed_later(None, "rec-1", MagicMock())
    assert producer.sent == [] and not indexed_events._in_flight


async def test_a_harness_flag_that_cannot_be_read_is_one_warning_and_never_raises(
    producer: _Producer, caplog: pytest.LogCaptureFixture,
) -> None:
    gate = AsyncMock(side_effect=ConnectionError("config store at 10.0.0.8 refused"))
    with patch.object(indexed_events, "is_agent_harness_on", gate), caplog.at_level(logging.WARNING):
        await publish_record_indexed("org-1", "rec-1", MagicMock())
    assert producer.sent == []
    failure_line(caplog.records, "citation_verify.indexed_event_not_published", "unavailable", logging.WARNING, "10.0.0.8")


async def test_the_platforms_entity_consumer_acknowledges_it_without_work() -> None:
    from app.services.messaging.kafka.handlers.entity import EntityEventService

    service = EntityEventService.__new__(EntityEventService)
    assert await service._dispatch(RECORD_INDEXED, {"orgId": "org-1", "recordId": "rec-1"}) is True


@pytest.mark.parametrize("failure", ["raises", "hangs"])
async def test_a_producer_whose_start_fails_or_hangs_is_closed_and_not_kept(failure: str) -> None:
    """QA-CIT3b3-8: no half-started producer per publish window."""
    made: list[MagicMock] = []

    def create_producer(**_: object) -> MagicMock:
        producer = MagicMock()
        if failure == "raises":
            producer.initialize = AsyncMock(side_effect=ConnectionError("broker down"))
        else:
            async def hang() -> None:
                await asyncio.Event().wait()

            producer.initialize = AsyncMock(side_effect=hang)
        producer.cleanup = AsyncMock()
        made.append(producer)
        return producer

    with patch("app.services.messaging.messaging_factory.MessagingFactory.create_producer", side_effect=create_producer), \
            patch("app.services.messaging.utils.MessagingUtils.create_producer_config_from_service", AsyncMock(return_value={})), \
            patch("app.services.messaging.config.get_message_broker_type", return_value="kafka"):
        source = indexed_events.lazy_producer(MagicMock(), logging.getLogger("t"))
        for _ in range(2):
            with pytest.raises((ConnectionError, TimeoutError)):
                await asyncio.wait_for(source(), 0.05)
    assert len(made) == 2
    assert all(p.cleanup.await_count == 1 for p in made)

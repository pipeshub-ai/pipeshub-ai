"""A connector its source paused is not asked for its records again until the pause ends.

When a stream's 429 says the wait holds for the whole connector (a spent hourly quota), every other queued record of
that connector would be refused the same way. Before the gate, each one cost a stream request, a refusal and two log
lines (12,657 records in 8 minutes on one GitHub connector). Now the first refusal pauses the connector in this worker,
and its records are put back in line until then without a fetch, through the same deferral as a refused fetch.
"""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.indexing.rate_limit_deferral import RETRY_NOT_BEFORE_FIELD
from app.services.messaging.config import IndexingEvent
from app.services.messaging.kafka.handlers import record as record_module
from app.utils.api_call import ApiCallError
from tests.support.record_event_harness import Harness, make_payload, make_record

_NOW_MS = 1_800_000_000_000
_PAUSE_S = 1800


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    now = {"ms": _NOW_MS}
    monkeypatch.setattr(record_module, "get_epoch_timestamp_in_ms", lambda: now["ms"])
    return now


def _refusal(*, connector_wide: bool = True, retry_after: float = _PAUSE_S) -> ApiCallError:
    exc = ApiCallError("API call failed with status 429", status_code=429, retry_after_seconds=retry_after)
    exc.connector_paused = connector_wide
    return exc


def _harness(**record: Any) -> Harness:  # noqa: ANN401
    return Harness(make_record(indexingStatus="QUEUED", **record))


def _queued(harness: Harness) -> list[dict]:
    return [w for w in harness.writes() if w.get("indexingStatus") == "QUEUED" and RETRY_NOT_BEFORE_FIELD in w]


async def _run(harness: Harness, *, error: Exception | None = None, **payload: Any) -> None:  # noqa: ANN401
    await harness.run(make_payload(parseNow=False, **payload), download_error=error)


class TestTheGate:
    async def test_a_later_record_of_a_paused_connector_is_put_back_without_a_fetch(self, clock: dict[str, int]) -> None:
        harness = _harness()
        await _run(harness, error=_refusal())
        assert harness.download.await_count == 1

        events = await harness.run(make_payload(parseNow=False))

        harness.download.assert_not_awaited()
        assert IndexingEvent.START_DOWNLOAD not in events, "a held record takes no download place"
        [_first, second] = _queued(harness)
        assert second[RETRY_NOT_BEFORE_FIELD] >= _NOW_MS + _PAUSE_S * 1000

    async def test_another_connector_is_still_fetched(self, clock: dict[str, int]) -> None:
        harness = _harness()
        await _run(harness, error=_refusal())

        harness.record = make_record(indexingStatus="QUEUED", connectorId="conn-2")
        await _run(harness, connectorId="conn-2")

        harness.download.assert_awaited_once()

    async def test_a_record_only_refusal_does_not_pause_the_connector(self, clock: dict[str, int]) -> None:
        harness = _harness()
        await _run(harness, error=_refusal(connector_wide=False))
        await _run(harness)

        harness.download.assert_awaited_once()

    async def test_the_pause_ends_at_its_time(self, clock: dict[str, int]) -> None:
        harness = _harness()
        await _run(harness, error=_refusal())
        clock["ms"] = _NOW_MS + _PAUSE_S * 1000 + 1

        await _run(harness)

        harness.download.assert_awaited_once()

    async def test_a_reader_waiting_on_a_parse_now_record_is_still_fetched(self, clock: dict[str, int]) -> None:
        harness = _harness()
        await _run(harness, error=_refusal())

        await harness.run(make_payload(parseNow=True))

        harness.download.assert_awaited_once()

    async def test_a_record_past_its_allowance_ends_failed_and_its_duplicate_goes_next(
        self, clock: dict[str, int], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("INDEXING_RATE_LIMIT_MAX_DEFER_SECONDS", "3600")
        harness = _harness()
        await _run(harness, error=_refusal(retry_after=60))
        harness.handler._connector_pauses.pause("conn-1", _PAUSE_S, clock["ms"])
        harness.graph.has_records_indexed_since = AsyncMock(return_value=False)
        harness.record = make_record(
            indexingStatus="QUEUED", rateLimitedSince=_NOW_MS - 3_000_000, retryNotBefore=_NOW_MS - 1000,
        )

        await _run(harness)

        harness.download.assert_not_awaited()
        assert any(w.get("indexingStatus") == "FAILED" for w in harness.writes())
        harness.handler._trigger_next_queued_duplicate.assert_awaited()

    async def test_a_record_that_could_not_be_stored_waiting_does_not_pause_the_connector(
        self, clock: dict[str, int],
    ) -> None:
        harness = _harness()
        harness.graph.update_node = AsyncMock(return_value=False)
        with pytest.raises(Exception):  # noqa: B017 - the ordinary retry path, whatever it raises
            await _run(harness, error=_refusal())
        harness.graph.update_node = AsyncMock(return_value=True)

        await _run(harness)

        harness.download.assert_awaited_once()

    async def test_a_held_record_that_could_not_be_stored_waiting_is_fetched_and_not_counted(
        self, clock: dict[str, int],
    ) -> None:
        harness = _harness()
        await _run(harness, error=_refusal())
        harness.graph.update_node = AsyncMock(return_value=False)

        await _run(harness)

        harness.download.assert_awaited_once()
        assert harness.handler._connector_pauses._held.get("conn-1", 0) == 0

    async def test_the_deferral_is_reported_as_skipped_rate_limited(self, clock: dict[str, int]) -> None:
        harness = _harness()
        noted: list[dict] = []
        with patch.object(record_module, "note", side_effect=lambda **facts: noted.append(facts)):
            await _run(harness, error=_refusal())
            await _run(harness)

        refused, gated = [n for n in noted if n.get("reason") == "rate_limited"]
        assert refused["outcome"] == gated["outcome"] == "skipped"
        assert refused.get("end_level") is None
        assert gated["end_level"] == logging.DEBUG


class TestConnectorPauseGate:
    @staticmethod
    def _gate(logger: MagicMock | None = None):  # noqa: ANN205
        from app.modules.indexing.rate_limit_deferral import ConnectorPauseGate

        return ConnectorPauseGate(logger or MagicMock())

    def test_a_huge_retry_after_pauses_for_at_most_an_hour_and_a_minute(self) -> None:
        gate = self._gate()
        gate.pause("c", 999_999, _NOW_MS)
        assert gate.hold("c", _NOW_MS) == 3660

    def test_a_shorter_pause_never_shortens_one_in_force(self) -> None:
        gate = self._gate()
        gate.pause("c", 1800, _NOW_MS)
        gate.pause("c", 60, _NOW_MS)
        assert gate.hold("c", _NOW_MS) == 1800
        gate.pause("c", 2400, _NOW_MS)
        assert gate.hold("c", _NOW_MS) == 2400

    def test_one_line_when_a_pause_starts_and_one_with_the_count_when_it_ends(self) -> None:
        logger = MagicMock()
        gate = self._gate(logger)
        gate.pause("c", 10, _NOW_MS)
        gate.pause("c", 10, _NOW_MS + 1)
        for offset in range(5):
            assert gate.hold("c", _NOW_MS + offset) is not None
            gate.count_held("c")
        assert gate.hold("c", _NOW_MS + 6) is not None  # asked, but not stored waiting: not counted
        assert gate.hold("c", _NOW_MS + 11_000) is None
        assert gate.hold("c", _NOW_MS + 20_000) is None

        lines = [call.args for call in logger.info.call_args_list]
        assert len(lines) == 2
        assert lines[1][-1] == 5
        logger.warning.assert_not_called()

    def test_an_unpaused_connector_is_not_held(self) -> None:
        assert self._gate().hold("c", _NOW_MS) is None

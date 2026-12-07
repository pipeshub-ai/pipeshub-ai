"""The reason a record shows while its parse waits for a parsing slot."""
from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.services.parsing import wait_reason
from app.services.parsing.client import ParsingClient
from app.services.parsing.wait_reason import (
    bind_wait_reason_sink,
    note_parsing_capacity_wait,
    release_wait_reason_sink,
    settle_wait_reason,
)
from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY

if TYPE_CHECKING:
    from collections.abc import Iterator

RECORDS = "records"
WRITE = ({"reason": WAITING_FOR_PARSING_CAPACITY}, {"indexingStatus": "IN_PROGRESS", "reason": None})
CLEAR = ({"reason": None}, {"reason": WAITING_FOR_PARSING_CAPACITY, "indexingStatus": "IN_PROGRESS"})


class _Graph:
    """Applies ``update_node_fields_if_match`` to one stored record, as the stores do."""

    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record
        self.calls: list[tuple[dict, dict]] = []
        self.hold: asyncio.Event | None = None
        self.fail = False

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict) -> bool:
        assert (key, collection) == ("rec-1", RECORDS)
        self.calls.append((updates, expected))
        if self.hold is not None:
            await self.hold.wait()
        if self.fail:
            raise ConnectionError("graph down")
        if any(self.record.get(k) != v for k, v in expected.items()):
            return False
        self.record.update(updates)
        return True


@pytest.fixture(autouse=True)
def _no_sink_left() -> Iterator[None]:
    release_wait_reason_sink()
    yield
    release_wait_reason_sink()


def _bound(record: dict[str, Any] | None = None) -> _Graph:
    graph = _Graph(record if record is not None else {"indexingStatus": "IN_PROGRESS", "reason": None})
    bind_wait_reason_sink("rec-1", graph)
    return graph


async def _written() -> None:
    note_parsing_capacity_wait()
    await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_written_once_and_settled() -> None:
    graph = _bound()

    await _written()
    note_parsing_capacity_wait()  # a second 429 while the first write is outstanding schedules nothing
    await asyncio.sleep(0)
    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY
    assert graph.calls == [WRITE]

    await settle_wait_reason()
    assert graph.record["reason"] is None
    assert graph.calls == [WRITE, CLEAR]


@pytest.mark.asyncio
async def test_never_overwrites() -> None:
    graph = _bound({"indexingStatus": "IN_PROGRESS", "reason": "AUTO_INDEX_OFF text"})

    await _written()
    await settle_wait_reason()

    assert graph.record["reason"] == "AUTO_INDEX_OFF text"
    assert graph.calls == [WRITE]  # the write did not apply, so there is nothing to clear


@pytest.mark.asyncio
async def test_no_write_on_a_record_that_left_in_progress() -> None:
    graph = _bound({"indexingStatus": "COMPLETED", "reason": None})

    await _written()

    assert graph.record["reason"] is None


@pytest.mark.asyncio
async def test_clear_requires_in_progress() -> None:
    graph = _bound()
    await _written()
    graph.record["indexingStatus"] = "FAILED"
    graph.record["reason"] = WAITING_FOR_PARSING_CAPACITY

    await settle_wait_reason()

    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY  # not ours to clear any more


@pytest.mark.asyncio
async def test_no_write_after_error() -> None:
    graph = _bound()
    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await asyncio.sleep(0)
    settling = asyncio.ensure_future(settle_wait_reason(clear=False))
    await asyncio.sleep(0)
    graph.hold.set()
    await settling

    # The write has landed before the caller goes on to write the failure reason; nothing was cleared.
    assert graph.calls == [WRITE]
    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY


@pytest.mark.asyncio
async def test_no_sink() -> None:
    note_parsing_capacity_wait()
    await settle_wait_reason()  # nothing bound: both are no-ops


@pytest.mark.asyncio
async def test_settle_with_nothing_written_is_a_no_op() -> None:
    graph = _bound()

    await settle_wait_reason()

    assert graph.calls == []


@pytest.mark.asyncio
async def test_reset() -> None:
    graph = _bound()
    release_wait_reason_sink()

    await _written()

    assert graph.calls == []


@pytest.mark.asyncio
async def test_rearm() -> None:
    graph = _bound()

    for _ in range(2):
        await _written()
        await settle_wait_reason()
    await _written()  # past the cap
    await settle_wait_reason()

    assert graph.calls == [WRITE, CLEAR, WRITE, CLEAR]


@pytest.mark.asyncio
async def test_rearm_only_after_write_done() -> None:
    graph = _bound()
    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await asyncio.sleep(0)
    with patch.object(wait_reason, "PENDING_WRITE_WAIT_S", 0.01):
        await settle_wait_reason()  # the write is still pending: timed out, nothing cleared
    note_parsing_capacity_wait()  # still outstanding: schedules nothing new
    await asyncio.sleep(0)
    assert graph.calls == [WRITE]

    graph.hold.set()
    await settle_wait_reason()  # now it finishes and clears
    assert graph.calls == [WRITE, CLEAR]
    assert graph.record["reason"] is None


@pytest.mark.asyncio
async def test_a_failing_store_never_raises() -> None:
    graph = _bound()
    graph.fail = True

    await _written()
    await settle_wait_reason()
    await settle_wait_reason(clear=False)


class _SecretsConfigService:
    async def get_config(self, key, **kwargs) -> dict[str, str]:
        return {"scopedJwtSecret": "scoped-secret-for-tests"}


def _response(status: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, content=json.dumps({}).encode(), headers=headers or {})


@contextmanager
def _fake_http(client: ParsingClient, request_impl) -> Iterator[None]:
    mock_httpx = AsyncMock()
    mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
    mock_httpx.__aexit__ = AsyncMock(return_value=False)
    mock_httpx.request = request_impl
    with patch.object(client, "_make_client", return_value=mock_httpx):
        yield


@pytest.mark.asyncio
async def test_the_parsing_clients_429_wait_writes_it_once_and_the_settle_clears_it() -> None:
    graph = _bound()
    client = ParsingClient(
        service_url="http://fake-parsing:8092", max_retries=1, retry_delay=0.0, config_service=_SecretsConfigService()
    )
    seen: list[str | None] = []
    calls = 0

    async def _request(method, url, **kwargs) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)  # lets the scheduled write run, as a real wait would
        seen.append(graph.record["reason"])
        if calls <= 3:
            return _response(429, {"Retry-After": "0.001"})
        return _response(200)

    with _fake_http(client, _request):
        response = await client._post_json("/parse", {})
    assert response.status_code == 200

    assert seen[1:] == [WAITING_FOR_PARSING_CAPACITY] * 3
    assert graph.calls == [WRITE]  # three 429s, one write
    await settle_wait_reason()
    assert graph.record["reason"] is None


@pytest.mark.asyncio
async def test_a_slow_write_arriving_after_the_run_ended_is_refused() -> None:
    graph = _bound()
    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await asyncio.sleep(0)

    graph.record["indexingStatus"] = "COMPLETED"  # the run ended while the write was in flight
    graph.hold.set()
    await asyncio.sleep(0.01)

    assert graph.record["reason"] is None
    assert wait_reason.clearing_fields() == {}  # nothing of ours is on the record


@pytest.mark.asyncio
async def test_the_run_end_write_clears_the_wait_text() -> None:
    assert wait_reason.clearing_fields() == {}  # no sink bound
    graph = _bound()
    assert wait_reason.clearing_fields() == {}  # nothing written yet

    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await asyncio.sleep(0)
    assert wait_reason.clearing_fields() == {"reason": None}  # a write is in flight and may still land

    graph.hold.set()
    await asyncio.sleep(0.01)
    assert wait_reason.clearing_fields() == {"reason": None}  # landed

    await settle_wait_reason()
    assert wait_reason.clearing_fields() == {}  # cleared already


def test_the_chain_end_fields_carry_the_clear() -> None:
    from app.modules.indexing.embed_resume import cleared_fields

    assert "reason" not in cleared_fields()


@pytest.mark.asyncio
async def test_a_clear_that_fails_leaves_the_text_to_the_run_end_write() -> None:
    graph = _bound()
    await _written()
    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY

    async def failing_clear(*_a: Any, **_k: Any) -> bool:  # noqa: ANN401
        raise ConnectionError("graph blip")

    graph.update_node_fields_if_match = failing_clear  # type: ignore[method-assign]
    await settle_wait_reason()

    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY  # the clear did not land
    assert wait_reason.clearing_fields() == {"reason": None}  # so the write that ends the run still takes it away

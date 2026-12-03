"""Paid results of a deleted connector's or knowledge base's records: listed before the graph delete, purged after it."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.services import paid_results_cleanup as mod
from app.services.graph_db.common.record_visibility import RecordVisibility


class _Graph:
    def __init__(self, ids: list[str]) -> None:
        self.ids, self.calls = sorted(ids), []

    async def get_records_by_status(self, org_id: str, connector_id: str, status: object, *, limit: int, after_key: str | None = None,
                                    visibility: RecordVisibility = RecordVisibility.LIVE) -> list:
        self.calls.append((org_id, connector_id, after_key, visibility))
        rest = [i for i in self.ids if after_key is None or i > after_key]
        return [SimpleNamespace(id=i) for i in rest[:limit]]


@pytest.mark.asyncio
async def test_lists_every_record_in_pages_trashed_included(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CACHE_WRITE", "on")
    monkeypatch.setattr(mod, "PAGE_SIZE", 2)
    graph = _Graph(["a", "b", "c", "d", "e"])
    assert await mod.connector_record_ids(graph, MagicMock(), "o1", "kb1") == ["a", "b", "c", "d", "e"]
    assert [c[2] for c in graph.calls] == [None, "b", "d"]
    assert all(c[3] is RecordVisibility.ALL for c in graph.calls)


@pytest.mark.asyncio
async def test_nothing_is_read_while_paid_result_writes_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAID_CACHE_WRITE", raising=False)
    graph = _Graph(["a"])
    assert await mod.connector_record_ids(graph, MagicMock(), "o1", "kb1") == []
    assert graph.calls == []


@pytest.mark.asyncio
async def test_a_failed_listing_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CACHE_WRITE", "on")
    graph = MagicMock(get_records_by_status=AsyncMock(side_effect=ConnectionError("down")))
    assert await mod.connector_record_ids(graph, MagicMock(), "o1", "kb1") == []


@pytest.mark.asyncio
async def test_purge_hands_the_ids_to_the_cache_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = MagicMock(purge_records=AsyncMock(return_value={"a": None, "b": OSError("x")}))
    monkeypatch.setattr(mod.paid_cache_access, "paid_cache_for", lambda *_a, **_k: cache)
    logger = MagicMock()
    await mod.purge_paid_results(MagicMock(), logger, "o1", ["a", "b"])
    cache.purge_records.assert_awaited_once_with("o1", ["a", "b"])
    logger.warning.assert_called_once()

    cache.purge_records = AsyncMock(side_effect=RuntimeError("storage down"))
    await mod.purge_paid_results(MagicMock(), logger, "o1", ["a"])

    cache.purge_records = AsyncMock()
    await mod.purge_paid_results(MagicMock(), logger, "o1", [])
    cache.purge_records.assert_not_awaited()


@pytest.mark.asyncio
async def test_after_a_partial_delete_the_results_of_the_records_already_gone_are_purged(monkeypatch: pytest.MonkeyPatch) -> None:
    purge = AsyncMock()
    monkeypatch.setattr(mod, "purge_paid_results", purge)
    graph = MagicMock(get_existing_keys=AsyncMock(return_value={"b"}))
    await mod.purge_paid_results_of_gone(graph, MagicMock(), MagicMock(), "o1", ["a", "b", "c"])
    purge.assert_awaited_once()
    assert purge.await_args.args[2:] == ("o1", ["a", "c"])

    purge.reset_mock()
    graph.get_existing_keys = AsyncMock(side_effect=ConnectionError("down"))
    await mod.purge_paid_results_of_gone(graph, MagicMock(), MagicMock(), "o1", ["a"])
    purge.assert_not_awaited()

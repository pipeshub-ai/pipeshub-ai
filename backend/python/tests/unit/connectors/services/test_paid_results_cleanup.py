"""Paid results of a deleted connector's or knowledge base's records: listed before the graph delete, purged after it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest

from app.connectors.services import paid_results_cleanup as mod
from app.modules.indexing import replay_set
from app.services.graph_db.common.record_visibility import RecordVisibility


class _Graph:
    def __init__(self, ids: list[str]) -> None:
        self.ids, self.calls = sorted(ids), []

    async def get_records_by_status(self, org_id: str, connector_id: str, status: object, *, limit: int, after_key: str | None = None,
                                    visibility: RecordVisibility = RecordVisibility.LIVE) -> list:
        self.calls.append((org_id, connector_id, after_key, visibility))
        rest = [i for i in self.ids if after_key is None or i > after_key]
        return [SimpleNamespace(id=i) for i in rest[:limit]]


@pytest.fixture(autouse=True)
def redis(monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    client.aclose = AsyncMock()
    monkeypatch.setattr(mod, "redis_from_config_service", AsyncMock(return_value=client))
    return client


async def _indexed(redis: Any, *record_ids: str) -> None:  # noqa: ANN401
    for record_id in record_ids:
        await replay_set.record_delivery(redis, record_id, event_id="e1", delivery_id=None, flags="", completed_at_ms=1)


@pytest.mark.asyncio
async def test_lists_every_record_in_pages_trashed_included(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CACHE_WRITE", "on")
    monkeypatch.setattr(mod, "PAGE_SIZE", 2)
    graph = _Graph(["a", "b", "c", "d", "e"])
    assert await mod.connector_record_ids(graph, MagicMock(), MagicMock(), "o1", "kb1") == ["a", "b", "c", "d", "e"]
    assert [c[2] for c in graph.calls] == [None, "b", "d"]
    assert all(c[3] is RecordVisibility.ALL for c in graph.calls)


@pytest.mark.asyncio
async def test_writes_off_still_lists_every_id_and_every_page_forgets_its_replay_set(monkeypatch: pytest.MonkeyPatch, redis: Any) -> None:  # noqa: ANN401
    # The ids also name the records whose conversation text goes, whatever the paid-result switch.
    monkeypatch.setenv("PAID_CACHE_WRITE", "off")
    monkeypatch.setattr(mod, "PAGE_SIZE", 2)
    await _indexed(redis, "a", "b", "c", "other-connector")
    graph = _Graph(["a", "b", "c"])

    assert await mod.connector_record_ids(graph, MagicMock(), MagicMock(), "o1", "kb1") == ["a", "b", "c"]

    assert len(graph.calls) == 2
    assert sorted(await redis.keys("messaging:indexed:*")) == [
        replay_set.hash_key("other-connector"), replay_set.order_key("other-connector"),
    ]
    redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_redis_failure_stops_the_forgetting_not_the_listing(monkeypatch: pytest.MonkeyPatch, redis: Any) -> None:  # noqa: ANN401
    monkeypatch.setenv("PAID_CACHE_WRITE", "on")
    monkeypatch.setattr(mod, "PAGE_SIZE", 2)
    forget = AsyncMock(side_effect=ConnectionError("down"))
    monkeypatch.setattr(mod.replay_set, "forget_records", forget)
    logger = MagicMock()

    assert await mod.connector_record_ids(_Graph(["a", "b", "c"]), MagicMock(), logger, "o1", "kb1") == ["a", "b", "c"]

    forget.assert_awaited_once()
    logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_no_redis_still_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CACHE_WRITE", "on")
    monkeypatch.setattr(mod, "redis_from_config_service", AsyncMock(side_effect=OSError("no redis")))
    assert await mod.connector_record_ids(_Graph(["a"]), MagicMock(), MagicMock(), "o1", "kb1") == ["a"]


@pytest.mark.asyncio
async def test_a_failed_listing_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CACHE_WRITE", "on")
    graph = MagicMock(get_records_by_status=AsyncMock(side_effect=ConnectionError("down")))
    assert await mod.connector_record_ids(graph, MagicMock(), MagicMock(), "o1", "kb1") == []


async def test_results_stored_before_storing_was_switched_off_go_with_the_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CACHE_WRITE", "off")
    cache = MagicMock(delete_records=AsyncMock(return_value={"a": None}))
    monkeypatch.setattr(mod.paid_cache_access, "paid_cache_for", lambda *_a, **_k: cache)
    graph = MagicMock(get_existing_keys=AsyncMock(return_value={"b"}))
    await mod.purge_paid_results(MagicMock(), MagicMock(), "o1", ["a"])
    await mod.purge_paid_results_of_gone(graph, MagicMock(), MagicMock(), "o1", ["a", "b"])
    assert [c.args for c in cache.delete_records.await_args_list] == [("o1", ["a"]), ("o1", ["a"])]


async def test_purge_hands_the_ids_to_the_cache_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CACHE_WRITE", "on")
    cache = MagicMock(delete_records=AsyncMock(return_value={"a": None, "b": OSError("x")}))
    monkeypatch.setattr(mod.paid_cache_access, "paid_cache_for", lambda *_a, **_k: cache)
    logger = MagicMock()
    await mod.purge_paid_results(MagicMock(), logger, "o1", ["a", "b"])
    cache.delete_records.assert_awaited_once_with("o1", ["a", "b"])
    logger.warning.assert_called_once()

    cache.delete_records = AsyncMock(side_effect=RuntimeError("storage down"))
    await mod.purge_paid_results(MagicMock(), logger, "o1", ["a"])

    cache.delete_records = AsyncMock()
    await mod.purge_paid_results(MagicMock(), logger, "o1", [])
    cache.delete_records.assert_not_awaited()


@pytest.mark.asyncio
async def test_after_a_partial_delete_the_results_of_the_records_already_gone_are_purged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CACHE_WRITE", "on")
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


@pytest.mark.asyncio
async def test_a_knowledge_base_delete_lists_with_its_config_service_before_the_graph_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib

    from app.connectors.sources.localKB.handlers import kb_service as kb_module

    svc = kb_module.KnowledgeBaseService.__new__(kb_module.KnowledgeBaseService)
    svc.logger, svc.config_service = MagicMock(), MagicMock()
    svc.graph_provider = MagicMock(delete_connector_instance=AsyncMock(side_effect=RuntimeError("stop here")))
    svc._schedule_upload_removal = AsyncMock(return_value=None)
    listed = AsyncMock(return_value=[])
    monkeypatch.setattr(kb_module, "connector_record_ids", listed)
    monkeypatch.setattr(kb_module, "hold_delete_lease", lambda *_a, **_k: contextlib.nullcontext())
    monkeypatch.setattr(kb_module, "notify_principals_changed", AsyncMock())
    monkeypatch.setattr(kb_module, "notify_kb_records_changed", AsyncMock())

    with pytest.raises(RuntimeError, match="stop here"):
        await svc._run_delete("kb1", "o1", restore_status=kb_module._KEEP_STATUS)

    listed.assert_awaited_once_with(svc.graph_provider, svc.config_service, svc.logger, "o1", "kb1", raise_on_error=True)


async def test_a_knowledge_base_delete_records_its_listed_records_before_the_graph_delete_and_settles_after(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib

    from app.connectors.sources.localKB.handlers import kb_service as kb_module

    order: list[str] = []
    svc = kb_module.KnowledgeBaseService.__new__(kb_module.KnowledgeBaseService)
    svc.logger, svc.config_service = MagicMock(), MagicMock()
    svc.graph_provider = MagicMock(
        delete_connector_instance=AsyncMock(side_effect=lambda **k: order.append("graph") or {"success": False, "error": "x"}),
        get_document=AsyncMock(return_value={"_key": "kb1"}),
        get_existing_keys=AsyncMock(return_value={"r2"}),
    )
    svc._schedule_upload_removal = AsyncMock(return_value=None)
    monkeypatch.setattr(kb_module, "connector_record_ids", AsyncMock(return_value=["r1", "r2"]))
    record = AsyncMock(side_effect=lambda *_a, **k: order.append("record") or ["k1"])
    settle = AsyncMock(side_effect=lambda *_a, **_k: order.append("settle"))
    monkeypatch.setattr(kb_module, "record_redaction_intent", record)
    monkeypatch.setattr(kb_module, "settle_after_delete", settle)
    monkeypatch.setattr(kb_module, "hold_delete_lease", lambda *_a, **_k: contextlib.nullcontext())
    monkeypatch.setattr(kb_module, "notify_principals_changed", AsyncMock())
    monkeypatch.setattr(kb_module, "notify_kb_records_changed", AsyncMock())

    result = await svc._run_delete("kb1", "o1", restore_status=kb_module._KEEP_STATUS)

    assert result["success"] is False
    assert order == ["record", "graph", "settle"]
    assert record.await_args.kwargs == {"org_id": "o1", "connector_id": "kb1", "record_ids": ["r1", "r2"]}


async def test_a_knowledge_base_delete_whose_records_cannot_be_recorded_does_not_start(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib

    from app.connectors.services.conversation_redaction_intents import (
        RedactionIntentError,
    )
    from app.connectors.sources.localKB.handlers import kb_service as kb_module

    svc = kb_module.KnowledgeBaseService.__new__(kb_module.KnowledgeBaseService)
    svc.logger, svc.config_service = MagicMock(), MagicMock()
    svc.graph_provider = MagicMock(delete_connector_instance=AsyncMock())
    svc._schedule_upload_removal = AsyncMock(return_value=None)
    svc._restore_status = AsyncMock()
    monkeypatch.setattr(kb_module, "connector_record_ids", AsyncMock(return_value=["r1"]))
    monkeypatch.setattr(kb_module, "record_redaction_intent", AsyncMock(side_effect=RedactionIntentError("kv down")))
    monkeypatch.setattr(kb_module, "hold_delete_lease", lambda *_a, **_k: contextlib.nullcontext())

    with pytest.raises(RedactionIntentError):
        await svc._run_delete("kb1", "o1", restore_status="ACTIVE")

    svc.graph_provider.delete_connector_instance.assert_not_awaited()
    svc._restore_status.assert_awaited_once_with("kb1", "ACTIVE")

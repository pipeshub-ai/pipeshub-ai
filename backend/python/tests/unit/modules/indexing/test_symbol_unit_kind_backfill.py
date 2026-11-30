"""The one-time back-fill that marks the symbol points of already indexed code files (``symbol_unit_kind_backfill``)."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.indexing.symbol_unit_kind_backfill import (
    backfill_symbol_unit_kind,
    symbol_points_of,
)
from app.services.vector_db.const.const import UNIT_KIND_FIELD
from app.services.vector_db.symbol_unit_kind import MARKER_KEY

LOG = logging.getLogger("test.symbol_unit_kind")


def _graph(orgs: dict[str, list[str]], vrid_of: dict[str, str | None]) -> MagicMock:
    graph = MagicMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": o} for o in orgs])

    async def page(org: str, types: list[str], *, after_key: str | None = None, limit: int = 500) -> list[str]:
        assert types == ["CODE_FILE"]
        ids = sorted(orgs[org])
        return [i for i in ids if after_key is None or i > after_key][:limit]

    async def batch(ids: list[str], *, raise_on_error: bool = False) -> dict:
        assert raise_on_error is True        # a failed read must not look like "no code records"
        return {i: SimpleNamespace(virtual_record_id=vrid_of[i]) for i in ids if i in vrid_of}

    graph.page_record_ids_by_type = page
    graph.get_typed_records_batch = batch
    return graph


async def test_every_code_record_of_every_org_is_marked_in_every_collection_and_only_its_symbol_points() -> None:
    graph = _graph({"o1": ["a", "b"], "o2": ["c"]}, {"a": "vr-a", "b": "vr-b", "c": "vr-c"})
    vector_db = MagicMock()
    vector_db.set_payload = AsyncMock()

    done = await backfill_symbol_unit_kind(vector_db=vector_db, collections=["c1", "c2"], graph_provider=graph, logger=LOG)

    assert done == 3
    calls = [(c.args[0], c.args[1], c.args[2]) for c in vector_db.set_payload.call_args_list]
    assert len(calls) == 6
    for collection, payload, flt in calls:
        assert collection in ("c1", "c2") and payload == {UNIT_KIND_FIELD: "symbol"}
        org = next(c.value for c in flt.must if c.key == "metadata.orgId")
        vrid = next(c.value for c in flt.must if c.key == "metadata.virtualRecordId")
        assert (org, vrid) in {("o1", "vr-a"), ("o1", "vr-b"), ("o2", "vr-c")}
    assert {(c[2].must[0].value, c[2].must[1].value) for c in calls} == {("o1", "vr-a"), ("o1", "vr-b"), ("o2", "vr-c")}


def test_the_points_marked_are_the_ones_that_are_not_the_summary_a_class_header_or_the_residue() -> None:
    flt = symbol_points_of("o", "vr")
    assert [(c.key, c.value) for c in flt.must] == [("metadata.orgId", "o"), ("metadata.virtualRecordId", "vr")]
    assert [(c.key, c.value, c.values) for c in flt.must_not] == [
        (UNIT_KIND_FIELD, None, ["class", "residue"]), ("metadata.blockType", "record_summary", None)]


async def test_a_record_with_no_virtual_record_id_is_skipped_and_pages_are_walked_to_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.modules.indexing.symbol_unit_kind_backfill._PAGE", 2)
    ids = [f"r{i}" for i in range(5)]
    graph = _graph({"o": ids}, {"r0": "v0", "r1": None, "r2": "v2", "r3": "v3", "r4": "v4"})
    vector_db = MagicMock()
    vector_db.set_payload = AsyncMock()

    assert await backfill_symbol_unit_kind(vector_db=vector_db, collections=["c"], graph_provider=graph, logger=LOG) == 4


async def test_a_failed_write_ends_the_pass_with_the_error_so_no_marker_follows() -> None:
    graph = _graph({"o": ["a"]}, {"a": "vr-a"})
    vector_db = MagicMock()
    vector_db.set_payload = AsyncMock(side_effect=RuntimeError("store down"))

    with pytest.raises(RuntimeError, match="store down"):
        await backfill_symbol_unit_kind(vector_db=vector_db, collections=["c"], graph_provider=graph, logger=LOG)


async def test_a_lost_lease_ends_the_pass() -> None:
    graph = _graph({"o": ["a"]}, {"a": "vr-a"})
    vector_db = MagicMock()
    vector_db.set_payload = AsyncMock()
    lease = MagicMock()
    lease.refresh = AsyncMock(return_value=False)

    with pytest.raises(RuntimeError, match="lease"):
        await backfill_symbol_unit_kind(vector_db=vector_db, collections=["c"], graph_provider=graph, logger=LOG, lease=lease)


async def test_the_loop_marks_when_done_and_returns_and_does_nothing_once_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    config: dict[str, object] = {}
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=lambda key, default=None, **_: config.get(key, default))
    service.set_config = AsyncMock(side_effect=lambda key, value, **_: config.__setitem__(key, value) or True)
    container = MagicMock()
    container.config_service = lambda: service
    container.logger = lambda: LOG
    pipeline = SimpleNamespace(vector_db_service=MagicMock(), collection_locator=MagicMock(all_collections=AsyncMock(return_value=["c"])))
    lock = MagicMock(try_acquire=AsyncMock(return_value=True), release=AsyncMock(), close=AsyncMock(), refresh=AsyncMock(return_value=True))
    ran = AsyncMock(return_value=1)
    monkeypatch.setattr(mod, "backfill_symbol_unit_kind", ran)
    monkeypatch.setattr(mod, "_resolve_indexing_pipeline", AsyncMock(return_value=pipeline))
    monkeypatch.setattr(mod, "VectorMembershipBackfillLeaderLock", lambda *a, **k: lock)
    monkeypatch.setattr(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=None))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_startup_grace_seconds", property(lambda _: 0.0))

    await mod.run_symbol_unit_kind_backfill_loop(container, MagicMock())
    assert ran.await_count == 1 and config[MARKER_KEY] is True

    await mod.run_symbol_unit_kind_backfill_loop(container, MagicMock())      # marked: nothing runs
    assert ran.await_count == 1


async def test_a_replica_without_the_lease_waits_and_a_failed_pass_leaves_no_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    config: dict[str, object] = {}
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=lambda key, default=None, **_: config.get(key, default))
    service.set_config = AsyncMock(side_effect=lambda key, value, **_: config.__setitem__(key, value) or True)
    container = MagicMock()
    container.config_service = lambda: service
    container.logger = lambda: LOG
    pipeline = SimpleNamespace(vector_db_service=MagicMock(), collection_locator=MagicMock(all_collections=AsyncMock(return_value=["c"])))
    lock = MagicMock(try_acquire=AsyncMock(side_effect=[False, True, True]), release=AsyncMock(), close=AsyncMock())
    ran = AsyncMock(side_effect=[RuntimeError("down"), 1])
    monkeypatch.setattr(mod, "backfill_symbol_unit_kind", ran)
    monkeypatch.setattr(mod, "_resolve_indexing_pipeline", AsyncMock(return_value=pipeline))
    monkeypatch.setattr(mod, "VectorMembershipBackfillLeaderLock", lambda *a, **k: lock)
    monkeypatch.setattr(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=None))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_startup_grace_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_interval_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())

    await mod.run_symbol_unit_kind_backfill_loop(container, MagicMock())

    assert ran.await_count == 2 and config[MARKER_KEY] is True      # not leader once, a failed pass once, then done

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
from app.services.vector_db.symbol_unit_kind import MARKER_KEY, POSITION_KEY

LOG = logging.getLogger("test.symbol_unit_kind")


def _rec(rid: str, vrid: str | None, *, record_type: str = "CODE_FILE", mime: str = "text/x-python", name: str = "a.py") -> SimpleNamespace:
    return SimpleNamespace(id=rid, virtual_record_id=vrid, record_type=record_type, mime_type=mime, record_name=name)


def _graph(orgs: dict[str, list[SimpleNamespace]]) -> MagicMock:
    graph = MagicMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": o} for o in orgs])
    graph.pages: list[tuple] = []

    async def page(org: str, types: list[str], *, after_key: str | None = None, limit: int = 500) -> list[str]:
        graph.pages.append((org, tuple(types), after_key))
        ids = sorted(r.id for r in orgs[org])
        return [i for i in ids if after_key is None or i > after_key][:limit]

    async def batch(ids: list[str], *, raise_on_error: bool = False) -> dict:
        assert raise_on_error is True        # a failed read must not look like "no code records"
        by_id = {r.id: r for rs in orgs.values() for r in rs}
        return {i: by_id[i] for i in ids}

    graph.page_record_ids_by_type = page
    graph.get_typed_records_batch = batch
    return graph


def _config() -> tuple[MagicMock, dict]:
    store: dict[str, object] = {}
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=lambda key, default=None, **_: store.get(key, default))
    service.set_config = AsyncMock(side_effect=lambda key, value, **_: store.__setitem__(key, value) or True)
    return service, store


def _vector_db() -> MagicMock:
    db = MagicMock()
    db.set_payload = AsyncMock()
    db.make_searchable = AsyncMock()
    return db


def _vrids_of(call) -> list[str]:
    return next(c.values for c in call.args[2].must if c.key == "metadata.virtualRecordId")


async def _run(graph: MagicMock, db: MagicMock, config: MagicMock, collections: list[str] | None = None, **kw) -> int:
    return await backfill_symbol_unit_kind(
        vector_db=db, collections=collections or ["c1", "c2"], graph_provider=graph, config_service=config, logger=LOG, **kw)


async def test_a_page_of_records_is_one_update_per_collection_and_one_refresh_at_the_end() -> None:
    graph = _graph({"o1": [_rec("a", "vr-a"), _rec("b", "vr-b")], "o2": [_rec("c", "vr-c")]})
    db, (config, _) = _vector_db(), _config()

    assert await _run(graph, db, config) == 3

    calls = db.set_payload.call_args_list
    assert len(calls) == 4                                              # two orgs x two collections, not three records x two collections
    assert all(c.args[1] == {UNIT_KIND_FIELD: "symbol"} and c.kwargs == {"refresh": False} for c in calls)
    assert sorted((c.args[0], tuple(_vrids_of(c))) for c in calls) == [
        ("c1", ("vr-a", "vr-b")), ("c1", ("vr-c",)), ("c2", ("vr-a", "vr-b")), ("c2", ("vr-c",))]
    assert [c.args[0] for c in db.make_searchable.call_args_list] == ["c1", "c2"]


async def test_a_file_record_that_reads_as_code_is_marked_and_one_that_does_not_is_not() -> None:
    """Whether a record has symbol points is decided by how the indexer reads it (its mime and extension), whatever its record type."""
    graph = _graph({"o": [
        _rec("a", "vr-code-file"),
        _rec("b", "vr-drive-py", record_type="FILE", name="app.py"),
        _rec("c", "vr-attachment-py", record_type="ATTACHMENT", name="x.py"),
        _rec("d", "vr-pdf", record_type="FILE", mime="application/pdf", name="a.pdf"),
        _rec("e", "vr-notes", record_type="FILE", mime="text/plain", name="notes.txt"),
        _rec("f", None),
    ]})
    db, (config, _) = _vector_db(), _config()

    await _run(graph, db, config, ["c"])

    (call,) = db.set_payload.call_args_list
    assert _vrids_of(call) == ["vr-attachment-py", "vr-code-file", "vr-drive-py"]
    assert {t for _, types, _ in graph.pages for t in types} == {"CODE_FILE", "FILE", "ATTACHMENT"}


def test_the_points_marked_are_the_ones_that_are_not_the_summary_a_class_header_or_the_residue() -> None:
    flt = symbol_points_of("o", ["vr1", "vr2"])
    assert [(c.key, c.value, c.values) for c in flt.must] == [("metadata.orgId", "o", None), ("metadata.virtualRecordId", None, ["vr1", "vr2"])]
    assert [(c.key, c.value, c.values) for c in flt.must_not] == [
        (UNIT_KIND_FIELD, None, ["class", "residue"]), ("metadata.blockType", "record_summary", None)]


async def test_pages_are_walked_to_the_end_and_the_position_is_kept_after_each(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.modules.indexing.symbol_unit_kind_backfill._PAGE", 2)
    graph = _graph({"o": [_rec(f"r{i}", f"v{i}") for i in range(5)]})
    db, (config, store) = _vector_db(), _config()

    assert await _run(graph, db, config, ["c"]) == 5
    assert len(db.set_payload.call_args_list) == 3                       # 2 + 2 + 1 records
    assert store[POSITION_KEY] == {"org": "o", "after": "r4"}


async def test_a_run_that_is_interrupted_goes_on_from_its_position_not_from_the_first_org(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.modules.indexing.symbol_unit_kind_backfill._PAGE", 2)
    graph = _graph({"o1": [_rec(f"a{i}", f"va{i}") for i in range(3)], "o2": [_rec(f"b{i}", f"vb{i}") for i in range(3)]})
    db, (config, store) = _vector_db(), _config()
    seen: list[str] = []

    async def failing_third_update(collection: str, payload: dict, flt: object, refresh: bool = False) -> None:
        seen.extend(next(c.values for c in flt.must if c.key == "metadata.virtualRecordId"))
        if len(seen) > 4:
            raise RuntimeError("store down")

    db.set_payload = AsyncMock(side_effect=failing_third_update)
    with pytest.raises(RuntimeError, match="store down"):
        await _run(graph, db, config, ["c"])
    assert store[POSITION_KEY] == {"org": "o1", "after": "a2"}          # o1 done; o2's first page was in flight

    seen.clear()
    db.set_payload = AsyncMock()
    graph.pages.clear()
    await _run(graph, db, config, ["c"])

    assert [after for o, _, after in graph.pages if o == "o1"] == ["a2"]      # o1 is looked at past its last key only, not walked again
    assert sorted(v for c in db.set_payload.call_args_list for v in _vrids_of(c)) == ["vb0", "vb1", "vb2"]


async def test_a_position_inside_an_org_resumes_after_its_key() -> None:
    graph = _graph({"o": [_rec(f"r{i}", f"v{i}") for i in range(4)]})
    db, (config, store) = _vector_db(), _config()
    store[POSITION_KEY] = {"org": "o", "after": "r1"}

    await _run(graph, db, config, ["c"])

    assert next(after for _, _, after in graph.pages) == "r1"
    (call,) = db.set_payload.call_args_list
    assert _vrids_of(call) == ["v2", "v3"]


async def test_a_position_that_cannot_be_saved_ends_the_pass_with_an_error() -> None:
    graph = _graph({"o": [_rec("a", "vr-a")]})
    db, (config, _) = _vector_db(), _config()
    config.set_config = AsyncMock(return_value=False)

    with pytest.raises(RuntimeError, match="position"):
        await _run(graph, db, config, ["c"])


async def test_a_failed_write_ends_the_pass_with_the_error_so_no_marker_follows() -> None:
    graph = _graph({"o": [_rec("a", "vr-a")]})
    db, (config, _) = _vector_db(), _config()
    db.set_payload = AsyncMock(side_effect=RuntimeError("store down"))

    with pytest.raises(RuntimeError, match="store down"):
        await _run(graph, db, config, ["c"])


async def test_a_lost_lease_ends_the_pass() -> None:
    graph = _graph({"o": [_rec("a", "vr-a")]})
    db, (config, _) = _vector_db(), _config()
    lease = MagicMock()
    lease.refresh = AsyncMock(return_value=False)

    with pytest.raises(RuntimeError, match="lease"):
        await _run(graph, db, config, ["c"], lease=lease)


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

"""The one-time back-fill that marks the symbol points of already indexed code files (``symbol_unit_kind_backfill``)."""
from __future__ import annotations

import asyncio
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
from tests.support.config_double import bridge_cas
from tests.support.log_capture import assert_text_free, failure_line

LOG = logging.getLogger("test.symbol_unit_kind")


def _rec(rid: str, vrid: str | None, *, record_type: str = "CODE_FILE", mime: str = "text/x-python", name: str = "a.py") -> SimpleNamespace:
    return SimpleNamespace(id=rid, virtual_record_id=vrid, record_type=record_type, mime_type=mime, record_name=name)


def _graph(
    orgs: dict[str, list[SimpleNamespace]], *, untyped: dict[str, dict | None] | None = None, inactive: dict[str, list[SimpleNamespace]] | None = None,
    org_order: list[str] | None = None, files: dict[str, dict | Exception] | None = None,
) -> MagicMock:
    """``untyped``: ids the typed batch leaves out, each with the base document the graph gives for it (None: the record is not there; an
    exception: the read of it fails).
    ``inactive``: records of deactivated orgs. ``org_order``: the order the graph lists the active orgs in."""
    untyped = untyped or {}
    orgs = {**orgs, **(inactive or {})}
    graph = MagicMock()

    async def all_orgs(*, active: bool = True, raise_on_error: bool = False) -> list[dict]:
        names = [o for o in (org_order or list(orgs)) if (o in (inactive or {})) != active]
        return [{"_key": o} for o in names]

    async def document(key: str, collection: str, **_: object) -> dict | None:
        if collection == "files":      # the type document of a file record: its extension (an exception: the read fails)
            if isinstance((files or {}).get(key), Exception):
                raise (files or {})[key]
            return (files or {}).get(key)
        assert collection == "records"
        if isinstance(untyped[key], Exception):
            raise untyped[key]
        return untyped[key]

    graph.get_all_orgs = all_orgs
    graph.get_document = document
    graph.pages: list[tuple] = []

    async def page(org: str, types: list[str], *, after_key: str | None = None, limit: int = 500) -> list[str]:
        graph.pages.append((org, tuple(types), after_key))
        ids = sorted(r.id for r in orgs[org])
        return [i for i in ids if after_key is None or i > after_key][:limit]

    async def batch(ids: list[str], *, raise_on_error: bool = False) -> dict:
        assert raise_on_error is True        # a failed read must not look like "no code records"
        by_id = {r.id: r for rs in orgs.values() for r in rs}
        return {i: by_id[i] for i in ids if i not in untyped}

    graph.page_record_ids_by_type = page
    graph.get_typed_records_batch = batch
    return graph


def _config() -> tuple[MagicMock, dict]:
    store: dict[str, object] = {}
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=lambda key, default=None, **_: store.get(key, default))
    service.set_config = AsyncMock(side_effect=lambda key, value, **_: store.__setitem__(key, value) or True)
    bridge_cas(service)  # update_config reads and writes through the two above
    return service, store


def _vector_db() -> MagicMock:
    db = MagicMock()
    db.set_payload = AsyncMock()
    db.make_searchable = AsyncMock()
    db.count_points = AsyncMock(return_value=0)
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
    assert all(c.args[1] == {UNIT_KIND_FIELD: "symbol"} and c.kwargs == {"refresh": True} for c in calls)
    assert sorted((c.args[0], tuple(_vrids_of(c))) for c in calls) == [
        ("c1", ("vr-a", "vr-b")), ("c1", ("vr-c",)), ("c2", ("vr-a", "vr-b")), ("c2", ("vr-c",))]
    assert [c.args[0] for c in db.make_searchable.call_args_list] == ["c1", "c2"]


async def test_a_file_record_that_reads_as_code_is_marked_and_one_that_does_not_is_not() -> None:
    """Whether a record has symbol points is decided by how the indexer reads it (its mime and extension), whatever its record type."""
    graph = _graph({"o": [
        _rec("a", "vr-code-file"),
        _rec("b", "vr-drive-py", record_type="FILE", name="app.py"),
        _rec("c", "vr-upload-py", record_type="FILE", mime="application/octet-stream", name="tool.py"),
        _rec("d", "vr-pdf", record_type="FILE", mime="application/pdf", name="a.pdf"),
        _rec("e", "vr-notes", record_type="FILE", mime="text/plain", name="notes.txt"),
        _rec("f", None),
    ]})
    db, (config, _) = _vector_db(), _config()

    await _run(graph, db, config, ["c"])

    (call,) = db.set_payload.call_args_list
    assert _vrids_of(call) == ["vr-code-file", "vr-drive-py", "vr-upload-py"]
    assert {t for _, types, _ in graph.pages for t in types} == {"CODE_FILE", "FILE"}


def _base_doc(rid: str, vrid: str, **extra: object) -> dict:
    return {"_key": rid, "orgId": "o", "recordName": "x.py", "recordType": "CODE_FILE", "externalRecordId": rid, "origin": "CONNECTOR",
            "version": 0, "mimeType": "text/x-python", "virtualRecordId": vrid,
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "connectorId": "c1", **extra}


async def test_a_record_the_typed_batch_leaves_out_is_read_as_its_base_record_and_marked() -> None:
    """A type document without its isOfType edge cannot be built typed; its symbol points must not be left unmarked."""
    graph = _graph({"o": [_rec("a", "vr-a"), _rec("broken", "vr-broken")]}, untyped={"broken": _base_doc("broken", "vr-broken")})
    db, (config, _) = _vector_db(), _config()

    await _run(graph, db, config, ["c"])

    (call,) = db.set_payload.call_args_list
    assert _vrids_of(call) == ["vr-a", "vr-broken"]


async def test_a_record_whose_read_fails_is_kept_apart_and_ends_the_pass_with_an_error_so_no_marker_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.modules.indexing.symbol_unit_kind_backfill._PAGE", 2)
    graph = _graph({"o": [_rec("a", "va"), _rec("b", "vb"), _rec("c", "vc"), _rec("d", "vd"), _rec("e", "ve")]}, untyped={"c": RuntimeError("graph read failed")})
    db, (config, store) = _vector_db(), _config()

    with pytest.raises(RuntimeError, match="could not read 1 record"):
        await _run(graph, db, config, ["col"])

    assert sorted(v for c in db.set_payload.call_args_list for v in _vrids_of(c)) == ["va", "vb", "vd", "ve"]      # the rest was marked
    assert store[POSITION_KEY] == {"org": "o", "after": "e", "collections": ["col"], "held": [["o", "c"]]}                              # the walk went past it; it is kept apart
    assert MARKER_KEY not in store


async def test_a_record_the_graph_no_longer_has_holds_nothing_back() -> None:
    """A file deleted while its page was in hand is not there to read now and will not become readable: only a failed read is held."""
    graph = _graph({"o": [_rec("a", "va"), _rec("gone", "vgone")]}, untyped={"gone": None})
    db, (config, store) = _vector_db(), _config()

    await _run(graph, db, config, ["col"])

    assert [v for c in db.set_payload.call_args_list for v in _vrids_of(c)] == ["va"]
    assert store[POSITION_KEY]["held"] == []


def test_a_point_with_a_block_type_is_not_marked() -> None:
    """The writer gives a symbol point no ``blockType``; the text, table and JSON points of a file read as source have one."""
    from app.modules.indexing.symbol_unit_kind_backfill import NON_CODE_BLOCK_TYPES

    flt = symbol_points_of("o", ["vr"])
    blocks = next(c.values for c in flt.must_not if c.key == "metadata.blockType")
    assert set(blocks) == set(NON_CODE_BLOCK_TYPES) and {"text", "table_row", "record_summary", "sql_table"} <= set(blocks) and "code" not in blocks


async def test_a_deactivated_org_is_visited_and_orgs_are_taken_in_key_order_whatever_the_graph_lists() -> None:
    graph = _graph({"o2": [_rec("b", "vb")], "o1": [_rec("a", "va")]}, inactive={"o0": [_rec("z", "vz")]}, org_order=["o2", "o1", "o0"])
    db, (config, _) = _vector_db(), _config()

    await _run(graph, db, config, ["c"])

    assert list(dict.fromkeys(o for o, _, _ in graph.pages)) == ["o0", "o1", "o2"]


async def test_a_run_resumed_after_an_org_skips_the_orgs_before_it_though_the_graph_lists_them_last() -> None:
    graph = _graph({"o2": [_rec("b", "vb")], "o1": [_rec("a", "va")]}, org_order=["o2", "o1"])
    db, (config, store) = _vector_db(), _config()
    store[POSITION_KEY] = {"org": "o2", "after": "", "collections": ["c"]}

    await _run(graph, db, config, ["c"])

    assert {o for o, _, _ in graph.pages} == {"o2"} and [v for c in db.set_payload.call_args_list for v in _vrids_of(c)] == ["vb"]


@pytest.mark.parametrize(("labels", "reads"), [
    ({"mime_type": "text/x-python", "record_name": "blob"}, True),                                  # only the mime says it is source
    ({"mime_type": "application/octet-stream", "record_name": "blob", "extension": "py"}, True),    # a code file record's extension
    ({"mime_type": "application/octet-stream", "record_name": "blob", "file_path": "src/a.ts"}, True),   # and its repository path
    ({"mime_type": "application/octet-stream", "record_name": "blob", "path": "src/a.ts"}, False),       # a file record's event carries no path
    ({"mime_type": "application/pdf", "record_name": "a.pdf"}, False),
    ({"mime_type": "application/octet-stream", "record_name": "blob"}, False),
])
def test_what_makes_a_record_read_as_source_is_what_the_writer_looks_at(labels: dict, reads: bool) -> None:
    from app.modules.indexing.symbol_unit_kind_backfill import reads_as_code

    assert reads_as_code(SimpleNamespace(record_type="FILE", **labels)) is reads


def test_the_loop_is_started_by_the_indexing_service_and_stopped_with_it() -> None:
    """The back-fill is wired in both start-up branches (worker loop and detached task) and both shutdown paths."""
    import inspect

    import app.indexing_main as main

    assert inspect.getsource(main._start_service).count("run_symbol_unit_kind_backfill_loop(") == 2
    stop = inspect.getsource(main._stop_service)
    assert "symbol_unit_kind_future" in stop and "symbol_unit_kind_task" in stop


def test_the_points_marked_are_the_ones_that_are_not_the_summary_a_class_header_or_the_residue() -> None:
    flt = symbol_points_of("o", ["vr1", "vr2"])
    assert [(c.key, c.value, c.values) for c in flt.must] == [("metadata.orgId", "o", None), ("metadata.virtualRecordId", None, ["vr1", "vr2"])]
    assert [(c.key, c.value) for c in flt.must_not] == [(UNIT_KIND_FIELD, None), ("metadata.blockType", None)]
    assert flt.must_not[0].values == ["class", "residue", "symbol"]


async def test_pages_are_walked_to_the_end_and_the_position_is_kept_after_each(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.modules.indexing.symbol_unit_kind_backfill._PAGE", 2)
    graph = _graph({"o": [_rec(f"r{i}", f"v{i}") for i in range(5)]})
    db, (config, store) = _vector_db(), _config()

    assert await _run(graph, db, config, ["c"]) == 5
    assert len(db.set_payload.call_args_list) == 3                       # 2 + 2 + 1 records
    assert store[POSITION_KEY] == {"org": "o", "after": "r4", "collections": ["c"], "held": []}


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
    assert store[POSITION_KEY] == {"org": "o1", "after": "a2", "collections": ["c"], "held": []}          # o1 done; o2's first page was in flight

    seen.clear()
    db.set_payload = AsyncMock()
    graph.pages.clear()
    await _run(graph, db, config, ["c"])

    assert [after for o, _, after in graph.pages if o == "o1"] == ["a2"]      # o1 is looked at past its last key only, not walked again
    assert sorted(v for c in db.set_payload.call_args_list for v in _vrids_of(c)) == ["vb0", "vb1", "vb2"]


async def test_a_position_inside_an_org_resumes_after_its_key() -> None:
    graph = _graph({"o": [_rec(f"r{i}", f"v{i}") for i in range(4)]})
    db, (config, store) = _vector_db(), _config()
    store[POSITION_KEY] = {"org": "o", "after": "r1", "collections": ["c"]}

    await _run(graph, db, config, ["c"])

    assert next(after for _, _, after in graph.pages) == "r1"
    (call,) = db.set_payload.call_args_list
    assert _vrids_of(call) == ["v2", "v3"]


async def test_the_position_and_the_marker_are_rewritten_through_the_real_encrypted_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The position is saved after every page and the marker may be written again: a blind overwrite of a key the store
    encrypts is refused (``PlainWriteRefused``), so both go through compare-and-set, whatever class the key has."""
    from app.services.vector_db.symbol_unit_kind import mark_backfilled
    from tests.unit.config.test_secret_keys import make

    monkeypatch.setattr("app.modules.indexing.symbol_unit_kind_backfill._PAGE", 2)
    config, _ = make()
    graph = _graph({"o": [_rec(f"r{i}", f"v{i}") for i in range(5)]})

    assert await _run(graph, _vector_db(), config, ["c"]) == 5            # three pages: the position is written three times
    assert await config.get_config(POSITION_KEY, use_cache=False) == {"org": "o", "after": "r4", "collections": ["c"], "held": []}
    await mark_backfilled(config)
    await mark_backfilled(config)
    assert await config.get_config(MARKER_KEY, use_cache=False) is True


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
    bridge_cas(service)  # update_config reads and writes through the two above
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
    bridge_cas(service)  # update_config reads and writes through the two above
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


async def test_a_lease_lost_during_a_pass_is_a_warning_that_says_the_next_pass_resumes_not_an_error_with_a_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    config: dict[str, object] = {}
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=lambda key, default=None, **_: config.get(key, default))
    service.set_config = AsyncMock(side_effect=lambda key, value, **_: config.__setitem__(key, value) or True)
    bridge_cas(service)  # update_config reads and writes through the two above
    log = logging.getLogger("test.symbol_unit_kind.loop")
    container = MagicMock()
    container.config_service = lambda: service
    container.logger = lambda: log
    pipeline = SimpleNamespace(vector_db_service=MagicMock(), collection_locator=MagicMock(all_collections=AsyncMock(return_value=["c"])))
    lock = MagicMock(try_acquire=AsyncMock(return_value=True), release=AsyncMock(), close=AsyncMock())
    ran = AsyncMock(side_effect=[mod.LeaseLostError("lease-detail-text"), 1])
    monkeypatch.setattr(mod, "backfill_symbol_unit_kind", ran)
    monkeypatch.setattr(mod, "_resolve_indexing_pipeline", AsyncMock(return_value=pipeline))
    monkeypatch.setattr(mod, "VectorMembershipBackfillLeaderLock", lambda *a, **k: lock)
    monkeypatch.setattr(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=None))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_startup_grace_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_interval_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())

    with caplog.at_level(logging.DEBUG, logger=log.name):
        await mod.run_symbol_unit_kind_backfill_loop(container, MagicMock())

    lost = [r for r in caplog.records if "lost its lease" in r.getMessage()]
    assert [r.levelno for r in lost] == [logging.WARNING] and "resumes" in lost[0].getMessage()
    assert_text_free(caplog.records, "lease-detail-text")      # no error text, no traceback
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_a_failed_pass_is_one_classified_failure_line_without_the_error_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    config: dict[str, object] = {}
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=lambda key, default=None, **_: config.get(key, default))
    service.set_config = AsyncMock(side_effect=lambda key, value, **_: config.__setitem__(key, value) or True)
    bridge_cas(service)  # update_config reads and writes through the two above
    log = logging.getLogger("test.symbol_unit_kind.failed_pass")
    container = MagicMock()
    container.config_service = lambda: service
    container.logger = lambda: log
    pipeline = SimpleNamespace(vector_db_service=MagicMock(), collection_locator=MagicMock(all_collections=AsyncMock(return_value=["c"])))
    lock = MagicMock(try_acquire=AsyncMock(return_value=True), release=AsyncMock(), close=AsyncMock())
    ran = AsyncMock(side_effect=[RuntimeError("secret-store-detail"), 1])
    monkeypatch.setattr(mod, "backfill_symbol_unit_kind", ran)
    monkeypatch.setattr(mod, "_resolve_indexing_pipeline", AsyncMock(return_value=pipeline))
    monkeypatch.setattr(mod, "VectorMembershipBackfillLeaderLock", lambda *a, **k: lock)
    monkeypatch.setattr(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=None))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_startup_grace_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_interval_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())

    with caplog.at_level(logging.DEBUG, logger=log.name):
        await mod.run_symbol_unit_kind_backfill_loop(container, MagicMock())

    failure_line(caplog.records, "symbol_unit_kind_backfill.pass_failed", "internal", logging.ERROR, "secret-store-detail")


async def test_an_untyped_file_record_is_read_by_the_extension_of_its_file_document() -> None:
    """A FILE whose mime says nothing is source by its extension; the base record has none, so the file document supplies it."""
    graph = _graph(
        {"o": [_rec("f", "vr-f", record_type="FILE", mime="application/octet-stream", name="blob")]},
        untyped={"f": _base_doc("f", "vr-f", recordType="FILE", mimeType="application/octet-stream", recordName="blob")},
        files={"f": {"extension": "py"}},
    )
    db, (config, _) = _vector_db(), _config()

    await _run(graph, db, config, ["c"])

    (call,) = db.set_payload.call_args_list
    assert _vrids_of(call) == ["vr-f"]


async def test_an_untyped_file_record_whose_way_of_being_read_cannot_be_told_holds_the_marker_back() -> None:
    """No file document and a mime that says nothing: the back-fill does not guess that it is not source."""
    graph = _graph(
        {"o": [_rec("f", "vr-f", record_type="FILE", mime="application/octet-stream", name="blob")]},
        untyped={"f": _base_doc("f", "vr-f", recordType="FILE", mimeType="application/octet-stream", recordName="blob")},
    )
    db, (config, store) = _vector_db(), _config()
    db.count_points = AsyncMock(return_value=7)      # it has points: a symbol point could leak

    with pytest.raises(RuntimeError, match="could not read 1 record"):
        await _run(graph, db, config, ["c"])
    assert MARKER_KEY not in store


@pytest.mark.parametrize("mime", ["text/plain", "application/unknown"])
async def test_a_plain_text_mime_with_no_file_document_does_not_decide_a_record_that_has_points(mime: str) -> None:
    """A FILE named ``blob`` and typed ``text/plain`` may be a ``.py`` file whose extension is on the file document the graph no longer has:
    its legacy symbol points must not pass the scope unmarked, so the record is held and the marker withheld."""
    graph = _graph(
        {"o": [_rec("f", "vr-f", record_type="FILE", mime=mime, name="blob")]},
        untyped={"f": _base_doc("f", "vr-f", recordType="FILE", mimeType=mime, recordName="blob")},
    )
    db, (config, store) = _vector_db(), _config()
    db.count_points = AsyncMock(return_value=3)

    with pytest.raises(RuntimeError, match="could not read 1 record"):
        await _run(graph, db, config, ["c"])

    assert MARKER_KEY not in store and store[POSITION_KEY]["held"] == [["o", "f"]]


async def test_a_plain_text_file_whose_file_document_has_no_extension_is_decided_by_its_mime() -> None:
    graph = _graph(
        {"o": [_rec("f", "vr-f", record_type="FILE", mime="text/plain", name="README")]},
        untyped={"f": _base_doc("f", "vr-f", recordType="FILE", mimeType="text/plain", recordName="README")},
        files={"f": {"extension": None}},
    )
    db, (config, store) = _vector_db(), _config()
    db.count_points = AsyncMock(return_value=3)

    await _run(graph, db, config, ["c"])

    assert not db.set_payload.call_args_list and store[POSITION_KEY].get("held", []) == []


async def test_a_pass_held_back_by_unreadable_records_logs_their_count_and_first_id_not_the_repair_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    config: dict[str, object] = {}
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=lambda key, default=None, **_: config.get(key, default))
    service.set_config = AsyncMock(side_effect=lambda key, value, **_: config.__setitem__(key, value) or True)
    bridge_cas(service)  # update_config reads and writes through the two above
    log = logging.getLogger("test.symbol_unit_kind.held")
    container = MagicMock()
    container.config_service = lambda: service
    container.logger = lambda: log
    pipeline = SimpleNamespace(vector_db_service=MagicMock(), collection_locator=MagicMock(all_collections=AsyncMock(return_value=["c"])))
    lock = MagicMock(try_acquire=AsyncMock(return_value=True), release=AsyncMock(), close=AsyncMock())
    ran = AsyncMock(side_effect=[mod.UnreadableRecordsError("fix its isOfType edge please", count=2, first_record_id="rec-42", reason="unreadable_records"), 1])
    monkeypatch.setattr(mod, "backfill_symbol_unit_kind", ran)
    monkeypatch.setattr(mod, "_resolve_indexing_pipeline", AsyncMock(return_value=pipeline))
    monkeypatch.setattr(mod, "VectorMembershipBackfillLeaderLock", lambda *a, **k: lock)
    monkeypatch.setattr(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=None))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_startup_grace_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_interval_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())

    with caplog.at_level(logging.DEBUG, logger=log.name):
        await mod.run_symbol_unit_kind_backfill_loop(container, MagicMock())

    fields = failure_line(caplog.records, "symbol_unit_kind_backfill.pass_failed", "internal", logging.ERROR, "isOfType edge please")
    assert fields["first_record_id"] == "rec-42" and fields["held_records"] == 2 and fields["repair_reason"] == "unreadable_records"


async def test_a_failed_read_of_the_file_document_is_not_taken_for_a_file_with_no_extension() -> None:
    """With no extension to go by the record is undecidable, and with no points that holds nothing back: so a read that failed must not be
    read as "no extension", or a file whose extension would have made it source passes the pass unmarked."""
    graph = _graph(
        {"o": [_rec("f", "vr-f", record_type="FILE", mime="application/octet-stream", name="blob")]},
        untyped={"f": _base_doc("f", "vr-f", recordType="FILE", mimeType="application/octet-stream", recordName="blob")},
        files={"f": RuntimeError("files read failed")},
    )
    db, (config, store) = _vector_db(), _config()
    db.count_points = AsyncMock(return_value=0)      # no points: an undecidable record would hold nothing back

    with pytest.raises(RuntimeError, match="could not read 1 record"):
        await _run(graph, db, config, ["col"])

    assert store[POSITION_KEY]["held"] == [["o", "f"]] and MARKER_KEY not in store


async def test_an_untyped_pdf_is_decided_by_its_mime_and_does_not_hold_the_marker_back() -> None:
    graph = _graph(
        {"o": [_rec("p", "vr-p", record_type="FILE", mime="application/pdf", name="a.pdf")]},
        untyped={"p": _base_doc("p", "vr-p", recordType="FILE", mimeType="application/pdf", recordName="a.pdf")},
    )
    db, (config, _) = _vector_db(), _config()

    assert await _run(graph, db, config, ["c"]) == 0


async def test_a_position_made_for_other_collections_is_not_resumed_from() -> None:
    """A collection that joined after the position was saved has not seen the earlier pages: the pass starts over, for all of them."""
    graph = _graph({"o": [_rec(f"r{i}", f"v{i}") for i in range(3)]})
    db, (config, store) = _vector_db(), _config()
    store[POSITION_KEY] = {"org": "o", "after": "r1", "collections": ["old"]}

    await _run(graph, db, config, ["old", "new"])

    assert next(after for _, _, after in graph.pages) is None
    assert sorted(c.args[0] for c in db.set_payload.call_args_list) == ["new", "old"]
    assert sorted(_vrids_of(db.set_payload.call_args_list[0])) == ["v0", "v1", "v2"]


async def test_the_marker_is_not_set_when_a_collection_joined_while_the_pass_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    config: dict[str, object] = {}
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=lambda key, default=None, **_: config.get(key, default))
    service.set_config = AsyncMock(side_effect=lambda key, value, **_: config.__setitem__(key, value) or True)
    bridge_cas(service)  # update_config reads and writes through the two above
    container = MagicMock()
    container.config_service = lambda: service
    container.logger = lambda: LOG
    listings = iter([["a"], ["a", "b"], ["a", "b"], ["a", "b"]])
    pipeline = SimpleNamespace(vector_db_service=MagicMock(), collection_locator=MagicMock(all_collections=AsyncMock(side_effect=lambda **_: next(listings))))
    lock = MagicMock(try_acquire=AsyncMock(return_value=True), release=AsyncMock(), close=AsyncMock())
    ran = AsyncMock(return_value=1)
    monkeypatch.setattr(mod, "backfill_symbol_unit_kind", ran)
    monkeypatch.setattr(mod, "_resolve_indexing_pipeline", AsyncMock(return_value=pipeline))
    monkeypatch.setattr(mod, "VectorMembershipBackfillLeaderLock", lambda *a, **k: lock)
    monkeypatch.setattr(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=None))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_startup_grace_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_interval_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())

    await mod.run_symbol_unit_kind_backfill_loop(container, MagicMock())

    assert ran.await_count == 2                                         # the first pass saw one collection, the set grew: run again
    assert [c.kwargs["collections"] for c in ran.call_args_list] == [["a"], ["a", "b"]] and config[MARKER_KEY] is True


async def test_an_undecidable_record_with_no_vector_points_holds_nothing_back() -> None:
    """A never indexed or failed record cannot leak a symbol point: it must not keep the scope refused for ever."""
    graph = _graph(
        {"o": [_rec("f", "vr-f", record_type="FILE", mime="application/octet-stream", name="blob")]},
        untyped={"f": _base_doc("f", "vr-f", recordType="FILE", mimeType="application/octet-stream", recordName="blob")},
    )
    db, (config, _) = _vector_db(), _config()

    assert await _run(graph, db, config, ["c1", "c2"]) == 0

    asked = [(c.args[0], [x.value for x in c.args[1].must]) for c in db.count_points.call_args_list]
    assert asked == [("c1", ["o", "vr-f"]), ("c2", ["o", "vr-f"])]


async def test_a_failed_pass_releases_the_lease_so_the_next_pass_does_not_wait_for_its_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    config: dict[str, object] = {}
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=lambda key, default=None, **_: config.get(key, default))
    service.set_config = AsyncMock(side_effect=lambda key, value, **_: config.__setitem__(key, value) or True)
    bridge_cas(service)  # update_config reads and writes through the two above
    container = MagicMock()
    container.config_service = lambda: service
    container.logger = lambda: LOG
    pipeline = SimpleNamespace(vector_db_service=MagicMock(), collection_locator=MagicMock(all_collections=AsyncMock(return_value=["c"])))
    lock = MagicMock(try_acquire=AsyncMock(return_value=True), release=AsyncMock(), close=AsyncMock())
    ran = AsyncMock(side_effect=[RuntimeError("down"), 1])
    monkeypatch.setattr(mod, "backfill_symbol_unit_kind", ran)
    monkeypatch.setattr(mod, "_resolve_indexing_pipeline", AsyncMock(return_value=pipeline))
    monkeypatch.setattr(mod, "VectorMembershipBackfillLeaderLock", lambda *a, **k: lock)
    monkeypatch.setattr(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value=None))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_startup_grace_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_interval_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
    order: list[str] = []
    lock.release.side_effect = lambda: order.append("release")
    lock.close.side_effect = lambda: order.append("close")

    await mod.run_symbol_unit_kind_backfill_loop(container, MagicMock())

    assert order[:2] == ["release", "close"]      # released before it was closed, after the failure


async def test_a_saved_position_that_cannot_be_read_is_logged_and_the_pass_starts_from_the_first_org(caplog: pytest.LogCaptureFixture) -> None:
    graph = _graph({"o1": [_rec("a", "va")], "o2": [_rec("b", "vb")]})
    db, (config, store) = _vector_db(), _config()
    failed: list[str] = []

    async def get_config(key: str, default: object = None, **_: object) -> object:
        if key == POSITION_KEY and not failed:      # the store comes back before the first position is saved
            failed.append(key)
            raise RuntimeError("store down")
        return store.get(key, default)

    config.get_config = AsyncMock(side_effect=get_config)
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        assert await _run(graph, db, config, ["c"]) == 2
    assert {o for o, _, _ in graph.pages} == {"o1", "o2"}, "it starts again from the first org"
    failure_line(caplog.records, "symbol_unit_kind_backfill.position_unreadable", "internal", logging.WARNING, "store down")


async def test_a_saved_position_that_stays_unreadable_is_not_overwritten() -> None:
    """The position is saved through update_config: a stored value that cannot be read is never replaced unseen."""
    graph = _graph({"o1": [_rec("a", "va")]})
    db, (config, _) = _vector_db(), _config()

    async def get_config(key: str, default: object = None, **_: object) -> object:
        if key == POSITION_KEY:
            raise ConnectionError("store down")
        return default

    config.get_config = AsyncMock(side_effect=get_config)
    with pytest.raises(ConnectionError):
        await _run(graph, db, config, ["c"])
    config.set_config.assert_not_awaited()


async def test_a_page_whose_update_left_a_point_unmarked_is_not_passed_and_no_marker_follows() -> None:
    """An update that skipped a point another write touched meanwhile (OpenSearch answers ``version_conflicts`` and goes on) reports success; the
    points the same filter still matches afterwards are what tell."""
    graph = _graph({"o": [_rec("a", "va"), _rec("b", "vb")]})
    db, (config, store) = _vector_db(), _config()
    db.count_points = AsyncMock(return_value=1)

    with pytest.raises(RuntimeError, match="1 symbol point.*were not marked"):
        await _run(graph, db, config, ["col"])

    assert POSITION_KEY not in store and MARKER_KEY not in store, "the position stays before the page"


async def test_a_store_that_cannot_count_is_not_checked() -> None:
    graph = _graph({"o": [_rec("a", "va")]})
    db, (config, _) = _vector_db(), _config()
    db.count_points = AsyncMock(side_effect=NotImplementedError)

    assert await _run(graph, db, config, ["col"]) == 1


async def test_a_held_record_is_tried_again_on_its_own_and_the_walk_is_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.modules.indexing.symbol_unit_kind_backfill._PAGE", 2)
    records = [_rec("a", "va"), _rec("b", "vb"), _rec("c", "vc"), _rec("d", "vd"), _rec("e", "ve")]
    untyped: dict[str, dict | Exception | None] = {"c": RuntimeError("graph read failed")}
    graph = _graph({"o": records}, untyped=untyped)
    db, (config, store) = _vector_db(), _config()
    with pytest.raises(RuntimeError, match="could not read 1 record"):
        await _run(graph, db, config, ["col"])
    walked = len(graph.pages)
    db.set_payload.reset_mock()
    untyped["c"] = _base_doc("c", "vc")          # the record can be read now

    await _run(graph, db, config, ["col"])

    assert [v for c in db.set_payload.call_args_list for v in _vrids_of(c)] == ["vc"], "only the held record is marked again"
    assert len(graph.pages) == walked + 1, "the pass reads the page after the saved position (the end) and nothing earlier"
    assert store[POSITION_KEY]["held"] == []


def test_a_code_file_the_record_handlers_gate_accepts_by_its_extension_is_read_as_code_by_the_back_fill() -> None:
    """The gate hands the reader a route for a code file whose labels name none (``cljs`` with any mime): the writer reads it as source, so
    its symbol points exist and must be marked. Every extension the gate routes this way is checked, under each mime a connector sends."""
    from types import SimpleNamespace

    from app.config import file_types
    from app.modules.indexing.symbol_unit_kind_backfill import reads_as_code

    routed: list[tuple[str, str | None]] = []
    missed: list[tuple[str, str | None]] = []
    for extension in sorted(file_types.REPO_CODE_EXTENSIONS):
        for mime in (None, "text/plain", "application/octet-stream", "unknown"):
            name = f"a.{extension}"
            decision = file_types.gate_decision(
                mime=mime, extension=None, record_name=name, is_code_file=True, code_file_extension=extension,
            )
            if not decision.supported or decision.refusal or decision.route is None:
                continue
            routed.append((extension, mime))
            if not reads_as_code(SimpleNamespace(record_type="CODE_FILE", mime_type=mime, record_name=name, file_path=None)):
                missed.append((extension, mime))
    assert routed, "the gate routes some code files by their extension"
    assert not missed, f"read as source by the writer, not by the back-fill: {missed[:5]}"


async def test_more_unreadable_records_than_the_cap_stop_the_position_and_set_no_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = __import__("app.modules.indexing.symbol_unit_kind_backfill", fromlist=["_MAX_HELD"])
    monkeypatch.setattr(mod, "_MAX_HELD", 2)
    monkeypatch.setattr(mod, "_PAGE", 10)
    bad = [f"a{i}" for i in range(5)]
    graph = _graph({"o": [_rec(b, f"vb{i}") for i, b in enumerate(bad)] + [_rec(f"r{i}", f"v{i}") for i in range(3)]}, untyped=dict.fromkeys(bad, RuntimeError("graph read failed")))
    db, (config, store) = _vector_db(), _config()

    async def count(collection: str, flt: object) -> int:
        verifying = any(c.key == "metadata.unitKind" for c in flt.must_not)      # the check of a page, not the look for a record's points
        return 0 if verifying else 7

    db.count_points = AsyncMock(side_effect=count)      # every unreadable record has points, so each is held

    with pytest.raises(RuntimeError, match="more than 2 records"):
        await _run(graph, db, config, ["c"])

    assert MARKER_KEY not in store
    assert POSITION_KEY not in store or store[POSITION_KEY].get("after", "") < "r0", "the page with the overflow is not passed"
    assert len((store.get(POSITION_KEY) or {}).get("held", [])) <= 2


async def test_a_partial_count_when_a_page_is_verified_fails_the_page() -> None:
    from app.services.vector_db.errors import PartialResult

    graph = _graph({"o": [_rec("a", "va")]})
    db, (config, store) = _vector_db(), _config()
    db.count_points = AsyncMock(side_effect=PartialResult("only part of the shards answered"))

    with pytest.raises(RuntimeError, match="counted only part"):
        await _run(graph, db, config, ["col"])

    assert POSITION_KEY not in store and MARKER_KEY not in store


async def test_the_wait_between_failed_passes_doubles_up_to_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    waits: list[float] = []

    async def record_wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) >= 14:
            raise asyncio.CancelledError

    monkeypatch.setattr(mod.asyncio, "sleep", record_wait)
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_startup_grace_seconds", property(lambda _: 0.0))
    monkeypatch.setattr(mod.messaging_env.__class__, "vector_membership_backfill_interval_seconds", property(lambda _: 30.0))
    monkeypatch.setattr(mod, "is_backfilled", AsyncMock(return_value=False))
    monkeypatch.setattr(mod, "backfill_symbol_unit_kind", AsyncMock(side_effect=RuntimeError("store down")))
    lock = MagicMock(try_acquire=AsyncMock(return_value=True), release=AsyncMock(), close=AsyncMock(), refresh=AsyncMock(return_value=True))
    monkeypatch.setattr(mod, "VectorMembershipBackfillLeaderLock", MagicMock(return_value=lock))
    monkeypatch.setattr(mod.MessagingUtils, "_get_redis_config", AsyncMock(return_value={}))
    pipeline = MagicMock(vector_db_service=MagicMock(), collection_locator=MagicMock(all_collections=AsyncMock(return_value=["c"])))
    monkeypatch.setattr(mod, "_resolve_indexing_pipeline", AsyncMock(return_value=pipeline))
    container = MagicMock()
    container.logger.return_value = logging.getLogger("backoff-test")

    with pytest.raises(asyncio.CancelledError):
        await mod.run_symbol_unit_kind_backfill_loop(container, MagicMock())

    assert waits[:5] == [60.0, 120.0, 240.0, 480.0, 960.0], waits
    assert max(waits) == 3600.0 and waits[-1] == 3600.0, waits


def _paced(
    monkeypatch: pytest.MonkeyPatch, *, update_takes: float, waiting: list[int] | None = None, count_takes: float = 0.0,
    at_rest: object = None,
) -> tuple[MagicMock, list[float]]:
    """A store whose payload update takes ``update_takes`` seconds on the job's clock (and a count ``count_takes``), the rests the job
    takes, and the number of indexing calls waiting for a permit at each look (the last value repeats). ``at_rest`` is called at each rest."""
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    now = [0.0]
    rests: list[float] = []
    looks = list(waiting or [0])

    async def update(*_: object, **__: object) -> None:
        now[0] += update_takes

    async def count(*_: object, **__: object) -> int:
        now[0] += count_takes
        return 1 if count_takes else 0

    async def rest(seconds: float) -> None:
        rests.append(seconds)
        if at_rest is not None:
            at_rest()

    db = _vector_db()
    db.set_payload = AsyncMock(side_effect=update)
    db.count_points = AsyncMock(side_effect=count)
    monkeypatch.setattr(mod, "_clock", lambda: now[0])
    monkeypatch.setattr(mod.asyncio, "sleep", rest)
    monkeypatch.setattr(mod, "lane_waiting", lambda _lane: looks.pop(0) if len(looks) > 1 else looks[0])
    return db, rests


async def test_the_job_rests_after_each_page_for_a_multiple_of_the_time_its_store_calls_took(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    monkeypatch.setattr(mod, "_PAGE", 2)
    config, store = _config()
    saved_at_rest: list[str] = []
    db, rests = _paced(monkeypatch, update_takes=1.5, at_rest=lambda: saved_at_rest.append(store[POSITION_KEY]["after"]))
    graph = _graph({"o": [_rec(f"r{i}", f"v{i}") for i in range(4)]})

    assert await _run(graph, db, config, ["c1", "c2"]) == 4

    # two pages, each two collections x 1.5 s of store time: the rest is that page's time, not the run's
    assert rests == [3.0 * mod._REST_FACTOR, 3.0 * mod._REST_FACTOR]
    assert saved_at_rest == ["r1", "r3"]                                # each page's position was saved before its rest, so a restart loses nothing


async def test_the_rest_after_a_slow_page_is_bounded_so_the_lease_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    db, rests = _paced(monkeypatch, update_takes=400.0)
    config, _ = _config()

    await _run(_graph({"o": [_rec("a", "vr-a")]}), db, config, ["c"])

    assert rests == [mod._MAX_REST_SECONDS]
    assert mod._MAX_REST_SECONDS + mod._MAX_YIELD_SECONDS < 600          # the lease of the job lasts ten minutes and is renewed once a page


async def test_the_job_waits_while_indexing_calls_are_queued_for_the_store_and_goes_on_when_they_are_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    db, rests = _paced(monkeypatch, update_takes=0.0, waiting=[3, 1, 0])
    config, _ = _config()

    assert await _run(_graph({"o": [_rec("a", "vr-a")]}), db, config, ["c"]) == 1

    assert rests == [mod._YIELD_STEP_SECONDS, mod._YIELD_STEP_SECONDS]


async def test_the_wait_for_a_busy_lane_is_bounded_so_the_job_still_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    db, rests = _paced(monkeypatch, update_takes=0.0, waiting=[5])
    config, store = _config()

    assert await _run(_graph({"o": [_rec("a", "vr-a")]}), db, config, ["c"]) == 1

    assert sum(rests) == mod._MAX_YIELD_SECONDS
    assert store[POSITION_KEY]["after"] == "a"


async def test_a_page_with_no_code_record_and_an_idle_lane_costs_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    db, rests = _paced(monkeypatch, update_takes=9.0)
    config, _ = _config()

    assert await _run(_graph({"o": [_rec("d", "vr-pdf", record_type="FILE", mime="application/pdf", name="a.pdf")]}), db, config, ["c"]) == 0

    assert rests == []
    db.set_payload.assert_not_called()


async def test_a_lost_lease_ends_the_pass_before_any_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    db, rests = _paced(monkeypatch, update_takes=5.0)
    config, _ = _config()
    lease = MagicMock()
    lease.refresh = AsyncMock(return_value=False)

    with pytest.raises(RuntimeError, match="lease"):
        await _run(_graph({"o": [_rec("a", "vr-a")]}), db, config, ["c"], lease=lease)

    assert rests == []


async def test_the_counts_made_for_a_record_that_cannot_be_decided_are_store_time_the_rest_counts_too(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.indexing.symbol_unit_kind_backfill as mod

    db, rests = _paced(monkeypatch, update_takes=0.0, count_takes=4.0)
    config, _ = _config()
    graph = _graph({"o": [_rec("u", "vr-u")]}, untyped={"u": _base_doc("u", "vr-u", recordName="blob", mimeType="application/octet-stream")})

    with pytest.raises(mod.UnreadableRecordsError):      # it has points and cannot be decided: held, as before
        await _run(graph, db, config, ["c"])

    db.set_payload.assert_not_called()
    assert rests == [4.0 * mod._REST_FACTOR]


async def test_the_lease_is_renewed_again_after_the_rest_and_a_lease_lost_meanwhile_ends_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    db, rests = _paced(monkeypatch, update_takes=5.0)
    config, store = _config()
    lease = MagicMock()
    lease.refresh = AsyncMock(side_effect=[True, False])

    with pytest.raises(RuntimeError, match="lease"):
        await _run(_graph({"o": [_rec("a", "vr-a"), _rec("b", "vr-b")]}), db, config, ["c"], lease=lease)

    assert len(rests) == 1 and lease.refresh.await_count == 2          # before the rest and after it
    assert store[POSITION_KEY]["after"] == "b"                          # the page is done and saved: the next pass goes on after it

"""The record-index projector (``record_index.projector``): feed, full pass, deletes, epochs and the watermark, against the
in-memory graph of ``tests/support/projection_graph.py`` and the reference writer."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import pytest

from app.core.org_context import bound_org_id, current_or_system
from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.modules.attributes import coverage as coverage_module
from app.modules.attributes.catalog_store import (
    V1_ROOT,
    CatalogRolledBack,
    CatalogUnreadable,
    GenerationalCatalogStore,
)
from app.modules.attributes.coverage import BUILDING, INDEXED, STALE, CoverageStore
from app.modules.attributes.definition import AttributeDefinition, AttributeType
from app.modules.record_index import projector as projector_module
from app.modules.record_index.catalog import ScopedDefinitions
from app.modules.record_index.memory_writer import InMemoryIndexWriter
from app.modules.record_index.projector import (
    FEED_OVERLAP_MS,
    PageNotFinished,
    RecordIndexProjector,
    project_all_orgs,
    start_projector_loop,
)
from app.modules.record_index.projector_state import InMemoryProjectorState
from app.modules.record_index.stores import StoreWriteFailed
from app.services.graph_db import attr_rev
from app.services.vector_db.record_index import (
    MAX_FENCE,
    FencedWriteOutcome,
    IndexDocumentV2,
    StartupCheck,
    WriterCapabilities,
    fence_of,
)
from tests.support.catalog_seal_cases import v1_build
from tests.support.embedding_config import config_service
from tests.support.eventually import until
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import logged_line
from tests.support.projection_graph import ProjectionGraph
from tests.unit.modules.attributes.fixtures import v1_store_c2c731c5 as frozen

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

ORG, CONN, STORE = "org-1", "conn-a", "memory"


@pytest.fixture(autouse=True)
def _no_catalog_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests here are about what a repair writes, not when it starts; the settle's own tests set it back."""
    monkeypatch.setattr(projector_module, "CATALOG_SETTLE_S", 0.0)


def _def(field_id: str, **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    return AttributeDefinition(key=f"{CONN}/{field_id}", label=field_id, type=AttributeType.KEYWORD,
                               connector_name="JIRA", connector_id=CONN, **kw)


TEAM = _def("team")
SEVERITY = _def("severity")


class Catalog:
    def __init__(self, *definitions: AttributeDefinition) -> None:
        self.definitions = list(definitions)
        self.loads = 0

    async def load_by_scope(self, org_id: str) -> ScopedDefinitions:
        self.loads += 1
        scopes: dict[str, tuple[AttributeDefinition, ...]] = {}
        for d in self.definitions:
            scopes[d.connector_id] = (*scopes.get(d.connector_id, ()), d)
        return ScopedDefinitions(scopes)

    async def load_scopes(self, org_id: str, scopes: Sequence[str]) -> list[AttributeDefinition]:
        self.loads += 1
        return [d for d in self.definitions if d.connector_id in scopes]

    def flip(self, key: str, **changes: Any) -> None:  # noqa: ANN401
        self.definitions = [replace(d, **changes, key_epoch=d.key_epoch + 1) if d.key == key else d
                            for d in self.definitions]


class Coverage(CoverageStore):
    """The real coverage store over an in-memory config: ``held`` is what a reader acts on (the overlay applied), and
    ``history`` holds it after each write."""

    def __init__(self, held: Mapping[str, str] | None = None) -> None:
        self.config = InMemoryConfigService()
        super().__init__(self.config)  # type: ignore[arg-type]
        self.history: list[dict[str, str]] = []
        if held:
            self.config.values[self._doc_key()] = {"connectorId": CONN, "keys": dict(held)}

    @staticmethod
    def _doc_key() -> str:
        return coverage_module._key(ORG, CONN)

    @property
    def held(self) -> dict[str, str]:
        return coverage_module.effective(coverage_module._decode(self.config.values.get(self._doc_key())))

    @property
    def stored(self) -> dict[str, Any]:
        return dict(self.config.values.get(self._doc_key()) or {})

    async def _rewrite(self, org_id: str, connector_id: str, change: Any) -> Any:  # noqa: ANN401
        out = await super()._rewrite(org_id, connector_id, change)
        self.history.append(self.held)
        return out


class CountingWriter(InMemoryIndexWriter):
    """The reference writer, counting what it wrote and refusing to prove ids of ``unproven``."""

    def __init__(self) -> None:
        super().__init__()
        self.written: list[IndexDocumentV2] = []
        self.unproven: set[str] = set()
        self.ensured = 0
        self.purges: list[str | None] = []
        self.unproven_deletes: set[str] = set()
        self.reader = True
        self.startup = StartupCheck(ok=True)

    def capabilities(self) -> WriterCapabilities:
        return WriterCapabilities(serves_readers=self.reader, write_deadline_s=self.write_deadline_s)

    async def ensure_collection(self) -> StartupCheck:
        self.ensured += 1
        return self.startup

    async def delete_fenced(self, org_id: str, connector_id: str, record_ids: Sequence[str], *,
                            deleted_at_ms: int) -> FencedWriteOutcome:
        held = [r for r in record_ids if r in self.unproven_deletes]
        out = await super().delete_fenced(org_id, connector_id, [r for r in record_ids if r not in held],
                                          deleted_at_ms=deleted_at_ms)
        out.unproven |= set(held)
        return out

    async def upsert_attributes_fenced(self, docs: Sequence[IndexDocumentV2], **kw: Any) -> FencedWriteOutcome:  # noqa: ANN401
        held = [d for d in docs if d.record_id in self.unproven]
        out = await super().upsert_attributes_fenced([d for d in docs if d.record_id not in self.unproven], **kw)
        out.unproven |= {d.record_id for d in held}
        self.written.extend(d for d in docs if d.record_id in out.written)
        return out

    async def purge(self, org_id: str, connector_id: str | None) -> int:
        self.purges.append(connector_id)
        return await super().purge(org_id, connector_id)


@pytest.fixture(autouse=True)
def _switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    monkeypatch.setattr(projector_module, "RECORD_INDEX_V2_WRITE", True)


def _rig(*definitions: AttributeDefinition, coverage: Coverage | None = None, steps: Any = None,  # noqa: ANN401
         page_size: int = 3) -> tuple[ProjectionGraph, CountingWriter, InMemoryProjectorState, Catalog, RecordIndexProjector]:
    graph, writer, state = ProjectionGraph(ORG), CountingWriter(), InMemoryProjectorState()
    catalog = Catalog(*(definitions or (TEAM, SEVERITY)))
    projector = RecordIndexProjector(graph, writer, state, catalog, store=STORE, coverage=coverage, steps=steps,
                                     page_size=page_size, clock_ms=lambda: graph.now_ms)
    return graph, writer, state, catalog, projector


class _ContendedLock(asyncio.Lock):
    """A connector's lock that says when something waits on it: the purge reached its barrier, not just ran late."""

    def __init__(self) -> None:
        super().__init__()
        self.contended = asyncio.Event()

    async def acquire(self) -> bool:
        if self.locked():
            self.contended.set()
        return await super().acquire()


def _claims(team: str) -> dict[str, Any]:
    return {"sourceAttributes": {TEAM.key: team}}


async def _docs(writer: InMemoryIndexWriter, *keys: str) -> dict[str, dict[str, Any]]:
    return await writer.read(ORG, list(keys))


async def test_a_projected_graph_read_again_writes_nothing() -> None:
    graph, writer, _, _, projector = _rig()
    for i in range(7):
        graph.put(f"r{i}", CONN, **_claims(f"t{i}"))
    await projector.run_connector(ORG, CONN)
    await projector.run_connector(ORG, CONN)
    assert len(writer.written) == 7 and graph.rv_writes == 7
    report = await projector.run_connector(ORG, CONN)
    assert (report.written, report.rv_written) == (0, 0) and len(writer.written) == 7 and graph.rv_writes == 7
    assert report.read > 0, "the overlap window was read again"



async def test_a_record_that_changed_without_changing_its_values_gets_its_values_at_its_new_revision() -> None:
    # A change no key reads moves attrRev and leaves the values' hash as it was: the stored values must still move to the
    # new revision, or no reader takes them as the record's again.
    graph, _, _, _, projector = _rig()
    graph.put("r1", CONN, **_claims("t1"))
    await projector.run_connector(ORG, CONN)
    graph.now_ms += 1
    graph.put("r1", CONN, title="renamed")
    rev = graph.records["r1"]["attrRev"]
    assert not attr_rev.current_values(graph.rv["r1"], rev)
    await projector.run_connector(ORG, CONN)
    assert attr_rev.current_values(graph.rv["r1"], rev)

async def test_records_written_before_the_switch_reach_the_index_through_the_full_pass() -> None:
    graph, writer, state, _, projector = _rig()
    for i in range(5):
        graph.put(f"old{i}", CONN, bump=False, **_claims("x"))
    assert await graph.get_records_changed_since(ORG, CONN, since_ms=0, after=None, limit=100) == []
    await projector.run_connector(ORG, CONN)
    docs = await _docs(writer, *(f"old{i}" for i in range(5)))
    assert len(docs) == 5 and all(d["fence"] == fence_of(0, 0) for d in docs.values())
    assert (await state.load(ORG, CONN, STORE))["watermark"] is not None
    graph.put("old0", CONN, **_claims("changed"))
    await projector.run_connector(ORG, CONN)
    assert f"{TEAM.key}=changed" in (await _docs(writer, "old0"))["old0"]["attr_kw"]


async def test_a_crash_between_the_index_write_and_the_rv_write_moves_no_watermark_and_the_replay_converges() -> None:
    crash = {"on": True}

    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "index.written" and crash["on"]:
            raise RuntimeError("crash")

    graph, writer, state, _, projector = _rig(steps=steps)
    graph.put("r1", CONN, **_claims("a"))
    with pytest.raises(RuntimeError):
        await projector.run_connector(ORG, CONN)
    assert "r1" in await _docs(writer, "r1") and graph.rv == {}
    held = await state.load(ORG, CONN, STORE)
    assert held is None or (held.get("watermark") is None and not (held.get("full") or {}).get("after"))
    crash["on"] = False
    await projector.run_connector(ORG, CONN)
    assert graph.rv["r1"]["rvFence"] == (await _docs(writer, "r1"))["r1"]["fence"]
    assert (await state.load(ORG, CONN, STORE))["watermark"] is not None


async def test_after_a_definition_flips_to_row_only_no_page_writes_its_value_and_its_holders_are_reprojected() -> None:
    coverage = Coverage({TEAM.key: INDEXED, SEVERITY.key: INDEXED})
    flipped: dict[str, Any] = {}

    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.built" and not flipped:
            catalog.flip(TEAM.key, row_only=True)
            flipped["at"] = len(writer.written)

    graph, writer, _, catalog, projector = _rig(coverage=coverage, steps=steps)
    for i in range(4):
        graph.put(f"r{i}", CONN, **_claims("secret"))
    await projector.run_connector(ORG, CONN)
    await projector.run_connector(ORG, CONN)
    after_flip = writer.written[flipped["at"]:]
    assert all(TEAM.key not in str(d.attributes) for d in after_flip[len(after_flip) - 4:])
    for rid, doc in (await _docs(writer, *(f"r{i}" for i in range(4)))).items():
        assert TEAM.key not in str(doc), rid
        assert TEAM.key not in str(graph.rv[rid])
    assert coverage.held[TEAM.key] == INDEXED and STALE in [h.get(TEAM.key) for h in coverage.history]


async def test_a_key_epoch_bump_at_rest_reprojects_the_keys_holders_at_an_equal_fence() -> None:
    coverage = Coverage({TEAM.key: INDEXED})
    graph, writer, _, catalog, projector = _rig(coverage=coverage)
    graph.put("r1", CONN, **_claims("v"))
    await projector.run_connector(ORG, CONN)
    fence = (await _docs(writer, "r1"))["r1"]["fence"]
    catalog.flip(TEAM.key, row_only=True)
    await projector.run_connector(ORG, CONN)
    doc = (await _docs(writer, "r1"))["r1"]
    assert doc["fence"] == fence and TEAM.key not in str(doc) and TEAM.key not in str(graph.rv["r1"])
    assert coverage.held[TEAM.key] == INDEXED
    before = len(writer.written)
    await projector.run_connector(ORG, CONN)
    assert len(writer.written) == before, "a handled bump is not redone"


TIER = AttributeDefinition(key="*/tier", label="tier", type=AttributeType.KEYWORD, connector_name="",
                           connector_id="*", origin="pack:support")
REGION = AttributeDefinition(key="@org/region", label="region", type=AttributeType.KEYWORD, connector_name="",
                             connector_id="@org", origin="org")


@pytest.mark.parametrize("shared", [TIER, REGION], ids=["pack", "org"])
async def test_a_shared_key_flipped_to_row_only_at_rest_reprojects_its_holders(shared: AttributeDefinition) -> None:
    """Pack, core and org keys sit on every connector's records, so their epochs count for each connector's projection."""
    graph, writer, _, catalog, projector = _rig(TEAM, shared)
    graph.put("r1", CONN, sourceAttributes={shared.key: "gold"})
    await projector.run_connector(ORG, CONN)
    assert shared.key in str((await _docs(writer, "r1"))["r1"])
    catalog.flip(shared.key, row_only=True)
    report = await projector.run_connector(ORG, CONN)
    assert report.mode == "repair"
    assert shared.key not in str((await _docs(writer, "r1"))["r1"]) and shared.key not in str(graph.rv["r1"])


async def test_another_connectors_key_moving_starts_no_repair() -> None:
    other = AttributeDefinition(key="conn-b/team", label="team", type=AttributeType.KEYWORD, connector_name="JIRA",
                                connector_id="conn-b")
    graph, _, _, catalog, projector = _rig(TEAM, other)
    graph.put("r1", CONN, **_claims("v"))
    await projector.run_connector(ORG, CONN)
    catalog.flip(other.key, row_only=True)
    assert (await projector.run_connector(ORG, CONN)).mode == "feed"


async def test_a_key_removed_at_rest_starts_a_repair_that_drops_it_from_the_documents() -> None:
    coverage = Coverage({TEAM.key: INDEXED, SEVERITY.key: INDEXED})
    graph, writer, _, catalog, projector = _rig(coverage=coverage)
    graph.put("r1", CONN, sourceAttributes={TEAM.key: "a", SEVERITY.key: "high"})
    await projector.run_connector(ORG, CONN)
    catalog.definitions = [TEAM]
    report = await projector.run_connector(ORG, CONN)
    assert report.mode == "repair"
    doc = (await _docs(writer, "r1"))["r1"]
    assert SEVERITY.key not in str(doc) and SEVERITY.key not in str(graph.rv["r1"]) and f"{TEAM.key}=a" in str(doc)
    assert (await projector.run_connector(ORG, CONN)).mode == "feed", "a handled removal is not redone"


async def test_a_key_added_at_rest_reprojects_the_records_already_holding_its_values() -> None:
    """A key that comes back (or a pack installed again) finds records whose claims still hold its values."""
    coverage = Coverage({TEAM.key: INDEXED})
    graph, writer, _, catalog, projector = _rig(TEAM, coverage=coverage)
    graph.put("r1", CONN, sourceAttributes={TEAM.key: "a", SEVERITY.key: "high"})
    await projector.run_connector(ORG, CONN)
    assert SEVERITY.key not in str((await _docs(writer, "r1"))["r1"])
    catalog.definitions = [TEAM, replace(SEVERITY, key_epoch=3)]
    assert (await projector.run_connector(ORG, CONN)).mode == "repair"
    assert f"{SEVERITY.key}=high" in str((await _docs(writer, "r1"))["r1"]["attr_kw"])
    assert SEVERITY.key not in coverage.held, "a key with no coverage is not made indexed by the repair"


async def test_a_hard_delete_tombstones_the_document_and_nothing_brings_it_back() -> None:
    graph, writer, _, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.put("r2", CONN, **_claims("b"))
    await projector.run_connector(ORG, CONN)
    stale = await graph.get_nodes_by_field_in("records", "_key", ["r1"], raise_on_error=True)
    graph.delete("r1")
    await projector.run_deletions(ORG)
    doc = (await _docs(writer, "r1"))["r1"]
    assert doc["tombstone"] is True and doc["fence"] == MAX_FENCE
    graph.records["r1"] = stale[0]
    await projector.run_connector(ORG, CONN)
    assert (await _docs(writer, "r1"))["r1"]["tombstone"] is True
    assert (await _docs(writer, "r2"))["r2"]["tombstone"] is False


async def test_a_soft_deleted_record_is_hidden_and_a_restore_shows_it_again() -> None:
    graph, writer, _, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.put("r1", CONN, isDeleted=True)
    await projector.run_connector(ORG, CONN)
    assert (await _docs(writer, "r1"))["r1"]["tombstone"] is True
    graph.put("r1", CONN, isDeleted=False)
    await projector.run_connector(ORG, CONN)
    assert (await _docs(writer, "r1"))["r1"]["tombstone"] is False


async def test_a_connector_purge_is_a_barrier_and_runs_a_second_pass() -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.purge_connector(CONN)
    await projector.run_deletions(ORG)
    assert writer.purges == [CONN] and await writer.read(ORG, ["r1"]) == {}
    assert await state.load(ORG, CONN, STORE) is None, "the purged connector starts over"
    await projector.run_deletions(ORG)
    assert writer.purges == [CONN], "the second pass waits"
    graph.now_ms += projector_module.PURGE_SECOND_PASS_S * 1000
    await projector.run_deletions(ORG)
    assert writer.purges == [CONN, CONN]


async def test_a_purge_waits_for_the_connector_page_in_flight() -> None:
    release = asyncio.Event()
    entered = asyncio.Event()

    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.built":
            entered.set()
            await release.wait()

    graph, writer, _, _, projector = _rig(steps=steps)
    projector._locks[(ORG, CONN)] = lock = _ContendedLock()
    graph.put("r1", CONN, **_claims("a"))
    run = asyncio.create_task(projector.run_connector(ORG, CONN))
    await entered.wait()
    graph.purge_connector(CONN)
    purge = asyncio.create_task(projector.run_deletions(ORG))
    await lock.contended.wait()
    assert not purge.done(), "the purge waits for the page writer"
    release.set()
    await asyncio.gather(run, purge)
    assert await writer.read(ORG, ["r1"]) == {}


async def test_a_node_read_at_another_attr_rev_than_its_cursor_row_is_left_for_the_feed() -> None:
    graph, writer, _, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.put("r1", CONN, **_claims("b"))
    real = graph.get_nodes_by_field_in

    async def torn(*args: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        nodes = await real(*args, **kw)
        return [n | {"attrRev": n["attrRev"] + 1} for n in nodes]

    graph.get_nodes_by_field_in = torn  # type: ignore[method-assign]
    report = await projector.run_connector(ORG, CONN)
    assert report.moved >= 1 and f"{TEAM.key}=a" in (await _docs(writer, "r1"))["r1"]["attr_kw"]
    graph.get_nodes_by_field_in = real  # type: ignore[method-assign]
    await projector.run_connector(ORG, CONN)
    assert f"{TEAM.key}=b" in (await _docs(writer, "r1"))["r1"]["attr_kw"]


async def test_the_watermark_moves_only_over_the_finished_prefix() -> None:
    graph, writer, state, _, projector = _rig(page_size=2)
    for i in range(6):
        graph.put(f"r{i}", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    for i in range(6):
        graph.put(f"r{i}", CONN, **_claims("b"))
    writer.unproven = {"r2"}
    await projector.run_connector(ORG, CONN)
    mark = (await state.load(ORG, CONN, STORE))["watermark"]
    assert mark["key"] == "r1", "the page holding r2 did not finish, so nothing past it counts"
    assert f"{TEAM.key}=b" in (await _docs(writer, "r5"))["r5"]["attr_kw"], "later pages were still written"
    writer.unproven = set()
    await projector.run_connector(ORG, CONN)
    assert (await state.load(ORG, CONN, STORE))["watermark"]["key"] == "r5"


async def test_a_projection_epoch_bump_reprojects_the_connector_at_the_new_epoch() -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    await state.bump_proj_epoch(ORG)
    await projector.run_connector(ORG, CONN)
    assert (await _docs(writer, "r1"))["r1"]["fence"] == fence_of(1, 1)


async def test_an_emptied_index_starts_the_connector_over() -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, bump=False, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    await writer.purge(ORG, None)
    await projector.run_connector(ORG, CONN)
    assert "r1" in await _docs(writer, "r1")


async def test_the_connectors_keys_are_building_until_its_first_full_pass_ends() -> None:
    coverage = Coverage({TEAM.key: INDEXED, SEVERITY.key: BUILDING})
    graph, _, _, _, projector = _rig(coverage=coverage, page_size=1)
    graph.put("r1", CONN, bump=False, **_claims("a"))
    graph.put("r2", CONN, bump=False, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    assert coverage.history[0][TEAM.key] == BUILDING
    assert coverage.held == {TEAM.key: INDEXED, SEVERITY.key: BUILDING}


@pytest.mark.parametrize(("attr_rev_on", "v2_on"), [(False, True), (True, False), (False, False)])
async def test_with_either_switch_off_the_loop_does_not_start_and_nothing_is_created(
        monkeypatch: pytest.MonkeyPatch, attr_rev_on: bool, v2_on: bool) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", attr_rev_on)
    monkeypatch.setattr(projector_module, "RECORD_INDEX_V2_WRITE", v2_on)
    graph, writer, state, catalog, _ = _rig()
    task = await start_projector_loop(graph, writer, state, catalog, store=STORE, org_ids=lambda: [ORG],
                                      connector_ids=lambda org: [CONN])
    assert task is None and writer.ensured == 0


async def test_a_store_no_reader_decides_by_is_not_projected() -> None:
    graph, _, state, catalog, _ = _rig()
    writer = InMemoryIndexWriter()
    task = await start_projector_loop(graph, writer, state, catalog, store=STORE, org_ids=lambda: [ORG],
                                      connector_ids=lambda org: [CONN])
    assert task is None and await writer.read(ORG, ["r1"]) == {}


async def test_with_both_switches_on_the_loop_starts_and_creates_the_collection() -> None:
    graph, writer, state, catalog, _ = _rig()
    graph.put("r1", CONN, **_claims("a"))

    async def orgs() -> list[str]:
        return [ORG]

    async def connectors(org: str) -> list[str]:
        return [CONN]

    task = await start_projector_loop(graph, writer, state, catalog, store=STORE, org_ids=orgs,
                                      connector_ids=connectors, interval_s=0.01)
    assert task is not None
    assert await until(lambda: writer.read(ORG, ["r1"]))
    task.cancel()
    assert writer.ensured == 1 and "r1" in await writer.read(ORG, ["r1"])


async def test_a_full_pass_cut_by_its_page_budget_is_not_taken_as_done(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(projector_module, "MAX_FULL_PASS_PAGES_PER_RUN", 2)
    graph, writer, state, _, projector = _rig(page_size=1)
    for i in range(5):
        graph.put(f"r{i}", CONN, bump=False, **_claims("a"))
    first = await projector.run_connector(ORG, CONN)
    held = await state.load(ORG, CONN, STORE)
    assert not first.finished and held.get("watermark") is None and held["full"]["after"] == "r1"
    await projector.run_connector(ORG, CONN)
    await projector.run_connector(ORG, CONN)
    assert (await state.load(ORG, CONN, STORE))["watermark"] is not None
    assert len(await writer.read(ORG, [f"r{i}" for i in range(5)])) == 5


async def test_an_index_emptied_during_an_unfinished_first_pass_starts_that_pass_again(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A first pass cut by its page budget has saved a cursor and no watermark yet. If the index is emptied then, the
    next run starts the pass from the first record, rather than reading on past the records it had already written."""
    monkeypatch.setattr(projector_module, "MAX_FULL_PASS_PAGES_PER_RUN", 2)
    graph, writer, state, _, projector = _rig(page_size=1)
    ids = [f"r{i}" for i in range(5)]
    for rid in ids:
        graph.put(rid, CONN, bump=False, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    held = await state.load(ORG, CONN, STORE)
    assert held.get("watermark") is None and held["full"]["after"] == "r1"

    await writer.purge(ORG, CONN)
    for _ in range(4):
        await projector.run_connector(ORG, CONN)
    assert (await state.load(ORG, CONN, STORE))["watermark"] is not None
    assert sorted(await writer.read(ORG, ids)) == ids


# ---- org binding, gates -------------------------------------------------------------------------------------------------


@dataclass
class _BoundGraph(ProjectionGraph):
    """Records the org each graph call ran bound to, as a store that keeps each org's rows apart (PostgreSQL) reads it."""

    bound: list[str | None] = field(default_factory=list)

    async def get_connector_record_keys(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self.bound.append(bound_org_id())
        return await super().get_connector_record_keys(*args, **kw)

    async def get_nodes_by_field_in(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self.bound.append(bound_org_id())
        return await super().get_nodes_by_field_in(*args, **kw)

    async def write_resolved_values(self, *args: Any, **kw: Any) -> list[str]:  # noqa: ANN401
        self.bound.append(bound_org_id())
        return await super().write_resolved_values(*args, **kw)


async def test_each_orgs_work_runs_bound_to_that_org_and_the_orgs_are_listed_in_a_system_scope() -> None:
    graph, writer, state = _BoundGraph(ORG), CountingWriter(), InMemoryProjectorState()
    graph.put("r1", CONN, **_claims("a"))
    projector = RecordIndexProjector(graph, writer, state, Catalog(TEAM), store=STORE, clock_ms=lambda: graph.now_ms)
    listed_in: list[str] = []

    async def orgs() -> list[str]:
        listed_in.append(current_or_system().kind)
        return [ORG]

    async def connectors(org: str) -> list[str]:
        return [CONN]

    # A fresh context, as the service's detached task has: nothing bound before the round binds it.
    await asyncio.create_task(project_all_orgs(projector, org_ids=orgs, connector_ids=connectors, store=STORE),
                              context=contextvars.Context())
    assert listed_in == ["system"]
    assert graph.bound and set(graph.bound) == {ORG}
    assert "r1" in await _docs(writer, "r1")


async def test_a_store_with_no_reader_is_refused_before_its_collection_is_created() -> None:
    graph, writer, state, catalog, _ = _rig()
    writer.reader = False
    task = await start_projector_loop(graph, writer, state, catalog, store=STORE, org_ids=lambda: [ORG],
                                      connector_ids=lambda org: [CONN])
    assert task is None and writer.ensured == 0


async def test_a_store_that_refuses_its_collection_is_not_projected() -> None:
    graph, writer, state, catalog, _ = _rig()
    writer.startup = StartupCheck(ok=False, reason="refused")
    graph.put("r1", CONN, **_claims("a"))
    task = await start_projector_loop(graph, writer, state, catalog, store=STORE, org_ids=lambda: [ORG],
                                      connector_ids=lambda org: [CONN])
    assert task is None and writer.ensured == 1 and writer.written == []


# ---- coverage ------------------------------------------------------------------------------------------------------------


class _FlakyState(InMemoryProjectorState):
    def __init__(self) -> None:
        super().__init__()
        self.fail_saves = 0

    async def save(self, org_id: str, connector_id: str, store: str, state: dict[str, Any]) -> None:
        if self.fail_saves:
            self.fail_saves -= 1
            raise StoreWriteFailed("record index projector state was not saved")
        await super().save(org_id, connector_id, store, state)


async def test_a_failed_state_save_after_the_hold_does_not_leave_the_key_stale_for_ever() -> None:
    coverage = Coverage({TEAM.key: INDEXED})
    graph, writer, catalog = ProjectionGraph(ORG), CountingWriter(), Catalog(TEAM, SEVERITY)
    state = _FlakyState()
    projector = RecordIndexProjector(graph, writer, state, catalog, store=STORE, coverage=coverage, page_size=3,
                                     clock_ms=lambda: graph.now_ms)
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    catalog.flip(TEAM.key, label="Team (renamed)")
    state.fail_saves = 1
    with pytest.raises(StoreWriteFailed):
        await projector.run_connector(ORG, CONN)
    assert coverage.held[TEAM.key] == STALE
    report = await projector.run_connector(ORG, CONN)
    assert report.mode == "repair" and report.finished
    assert coverage.held[TEAM.key] == INDEXED


async def test_a_key_indexed_during_the_first_pass_reads_building_until_the_pass_ends() -> None:
    coverage = Coverage({TEAM.key: INDEXED, SEVERITY.key: BUILDING})
    seen: list[str] = []

    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.read" and not seen:
            # The values pass finishes SEVERITY's chunk while the first pass is still writing.
            await coverage.update(ORG, CONN, lambda current: current | {SEVERITY.key: INDEXED})
            seen.append(coverage.held[SEVERITY.key])

    graph, _, _, _, projector = _rig(coverage=coverage, steps=steps, page_size=1)
    graph.put("r1", CONN, bump=False, **_claims("a"))
    graph.put("r2", CONN, bump=False, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    assert seen == [BUILDING]
    assert coverage.held == {TEAM.key: INDEXED, SEVERITY.key: INDEXED}


# ---- empty connectors, epochs during a pass ---------------------------------------------------------------------------


async def test_a_connector_with_no_records_is_not_reset_each_run_and_its_coverage_holds() -> None:
    coverage = Coverage({TEAM.key: INDEXED})
    graph, _, state, _, projector = _rig(coverage=coverage)
    first = await projector.run_connector(ORG, CONN)
    assert first.mode == "full" and (await state.load(ORG, CONN, STORE))["watermark"] is not None
    history = len(coverage.history)
    for _ in range(3):
        assert (await projector.run_connector(ORG, CONN)).mode == "feed"
    assert len(coverage.history) == history and coverage.held == {TEAM.key: INDEXED}


async def test_a_projection_epoch_bump_during_a_full_pass_restarts_it_at_the_new_epoch(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(projector_module, "MAX_FULL_PASS_PAGES_PER_RUN", 2)
    coverage = Coverage({TEAM.key: INDEXED})
    graph, writer, state, _, projector = _rig(coverage=coverage, page_size=1)
    for i in range(5):
        graph.put(f"r{i}", CONN, **_claims("a"))
    # Far past the records' writes: the feed that follows the pass does not read them again.
    graph.now_ms += 10 * FEED_OVERLAP_MS
    await projector.run_connector(ORG, CONN)
    assert len(writer.written) == 2
    await state.bump_proj_epoch(ORG)
    for _ in range(4):
        await projector.run_connector(ORG, CONN)
    docs = await _docs(writer, *(f"r{i}" for i in range(5)))
    assert {d["projEpoch"] for d in docs.values()} == {1}, docs
    assert coverage.held == {TEAM.key: INDEXED}, "the restarted pass still puts back the states the first start held"


async def test_an_epoch_bump_reprojects_records_the_feed_no_longer_reads() -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.now_ms += 10 * FEED_OVERLAP_MS
    await projector.run_connector(ORG, CONN)
    await state.bump_proj_epoch(ORG)
    report = await projector.run_connector(ORG, CONN)
    assert report.mode == "full" and (await _docs(writer, "r1"))["r1"]["fence"] == fence_of(1, 1)


async def test_an_unfinished_pass_resumes_where_it_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(projector_module, "MAX_FULL_PASS_PAGES_PER_RUN", 2)
    graph, _, _, _, projector = _rig(page_size=1)
    for i in range(5):
        graph.put(f"r{i}", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    asked: list[str | None] = []
    real = graph.get_connector_record_keys

    async def keys(*args: Any, after_key: str | None, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        asked.append(after_key)
        return await real(*args, after_key=after_key, **kw)

    graph.get_connector_record_keys = keys  # type: ignore[method-assign]
    await projector.run_connector(ORG, CONN)
    assert asked[0] == "r1"


async def test_an_unfinished_repair_pass_is_resumed_after_its_key_left_the_catalog(
        monkeypatch: pytest.MonkeyPatch) -> None:
    graph, writer, _, catalog, projector = _rig(page_size=1)
    for i in range(5):
        graph.put(f"r{i}", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    monkeypatch.setattr(projector_module, "MAX_FULL_PASS_PAGES_PER_RUN", 2)
    catalog.flip(TEAM.key, row_only=True)
    assert not (await projector.run_connector(ORG, CONN)).finished
    catalog.definitions = [d for d in catalog.definitions if d.key != TEAM.key]
    resumed = await projector.run_connector(ORG, CONN)
    assert resumed.mode != "feed", "the pass the moved key started is finished, not dropped"


# ---- the watermark ----------------------------------------------------------------------------------------------------


async def test_a_page_that_raised_blocks_the_cursor_of_the_pages_after_it() -> None:
    graph, _, state, _, projector = _rig(page_size=1)
    for i in range(3):
        graph.put(f"r{i}", CONN, bump=False, **_claims("a"))
    graph.fail_next["get_nodes_by_field_in"] = RuntimeError("store down")
    with pytest.raises(RuntimeError):
        await projector.run_connector(ORG, CONN)
    held = await state.load(ORG, CONN, STORE)
    assert held["full"]["after"] is None and held.get("watermark") is None


async def test_the_full_pass_hands_the_feed_the_time_it_started_less_the_overlap() -> None:
    later = {"done": False}

    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "rv.written" and not later["done"]:
            later["done"] = True
            graph.now_ms += 3_600_000

    graph, _, state, _, projector = _rig(steps=steps)
    graph.put("r1", CONN, **_claims("a"))
    started = graph.now_ms
    await projector.run_connector(ORG, CONN)
    assert (await state.load(ORG, CONN, STORE))["watermark"]["changedAt"] == started - FEED_OVERLAP_MS


async def test_the_feed_reads_a_write_that_committed_behind_its_watermark() -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.now_ms += 10 * FEED_OVERLAP_MS
    await projector.run_connector(ORG, CONN)
    await projector.run_connector(ORG, CONN)
    mark = (await state.load(ORG, CONN, STORE))["watermark"]["changedAt"]
    # A transaction that read its clock before the watermark and committed after the run that set it.
    node = graph.put("r1", CONN, **_claims("late"))
    node["changedAt"] = mark - 1_000
    await projector.run_connector(ORG, CONN)
    assert f"{TEAM.key}=late" in (await _docs(writer, "r1"))["r1"]["attr_kw"]


# ---- catalog re-check, read age ---------------------------------------------------------------------------------------


async def test_a_definition_that_turns_row_only_while_a_page_is_written_is_out_of_that_run() -> None:
    flipped: dict[str, bool] = {}

    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.built" and not flipped:
            flipped["on"] = True
            catalog.flip(TEAM.key, row_only=True)

    graph, writer, _, catalog, projector = _rig(steps=steps)
    graph.put("r1", CONN, **_claims("secret"))
    report = await projector.run_connector(ORG, CONN)
    assert report.rebuilt_pages == 1
    assert TEAM.key not in str((await _docs(writer, "r1"))["r1"]) and TEAM.key not in str(graph.rv["r1"])


async def test_every_page_in_flight_when_a_definition_turns_row_only_is_rebuilt() -> None:
    built: list[str] = []
    both_built = asyncio.Event()

    async def hold_both(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.built":
            built.append(step)
            if len(built) == 2:
                catalog.flip(TEAM.key, row_only=True)
                both_built.set()
            await asyncio.wait_for(both_built.wait(), 5)

    graph, writer, _, catalog, projector = _rig(steps=hold_both, page_size=1)
    for key in ("r1", "r2"):
        graph.put(key, CONN, **_claims("secret"))
    report = await projector.run_connector(ORG, CONN)
    assert report.rebuilt_pages == 2
    for key, doc in (await _docs(writer, "r1", "r2")).items():
        assert TEAM.key not in str(doc) and TEAM.key not in str(graph.rv[key])


async def test_a_page_built_from_reads_too_old_is_not_written_and_is_read_again() -> None:
    aged = {"done": False}

    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.read" and not aged["done"]:
            aged["done"] = True
            graph.now_ms += (projector_module.MAX_WRITE_READ_AGE_S + 1) * 1000

    graph, writer, state, _, projector = _rig(steps=steps)
    graph.put("r1", CONN, **_claims("a"))
    report = await projector.run_connector(ORG, CONN)
    assert report.unfinished_pages == 1 and writer.written == []
    assert (await state.load(ORG, CONN, STORE)).get("watermark") is None
    await projector.run_connector(ORG, CONN)
    assert "r1" in await _docs(writer, "r1")


# ---- deletes ----------------------------------------------------------------------------------------------------------


async def test_an_unproven_tombstone_holds_the_deletion_watermark() -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.delete("r1")
    writer.unproven_deletes = {"r1"}
    with pytest.raises(PageNotFinished):
        await projector.run_deletions(ORG)
    assert not (await state.load_deletions(ORG, STORE) or {}).get("since")
    writer.unproven_deletes = set()
    await projector.run_deletions(ORG)
    assert (await _docs(writer, "r1"))["r1"]["tombstone"] is True


async def test_an_org_purge_waits_for_every_page_of_the_org_in_flight() -> None:
    release, entered = asyncio.Event(), asyncio.Event()

    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.built":
            entered.set()
            await release.wait()

    graph, writer, _, _, projector = _rig(steps=steps)
    projector._locks[(ORG, CONN)] = lock = _ContendedLock()
    graph.put("r1", CONN, **_claims("a"))
    run = asyncio.create_task(projector.run_connector(ORG, CONN))
    await entered.wait()
    graph.records.clear()
    graph.log.append({"orgId": ORG, "scope": "org", "coll": None, "connectorId": None, "nodeId": None,
                      "deletedAt": graph._tick(), "rowId": str(len(graph.log) + 1)})
    purge = asyncio.create_task(projector.run_deletions(ORG))
    await lock.contended.wait()
    assert not purge.done(), "the org purge waits for the page writer"
    release.set()
    await asyncio.gather(run, purge)
    assert await writer.read(ORG, ["r1"]) == {}


# ---- rv write conflicts -----------------------------------------------------------------------------------------------


async def test_an_rv_write_that_lost_a_write_write_conflict_is_sent_again_in_place() -> None:
    graph, _, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.fail_next["write_resolved_values"] = RuntimeError('{"errorNum": 1200, "errorMessage": "write-write conflict"}')
    report = await projector.run_connector(ORG, CONN)
    assert report.finished and report.rv_written == 1 and "r1" in graph.rv
    assert (await state.load(ORG, CONN, STORE))["watermark"] is not None


async def test_an_rv_write_that_failed_otherwise_is_not_sent_again() -> None:
    graph, _, _, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.fail_next["write_resolved_values"] = RuntimeError("store down")
    with pytest.raises(RuntimeError):
        await projector.run_connector(ORG, CONN)
    assert graph.rv == {}


KB = "kb-1"


@pytest.mark.parametrize("bump", [True, False])
async def test_a_record_moved_to_another_connector_moves_its_document_and_the_new_connector_does_not_reset_again(
        bump: bool) -> None:
    graph, writer, _, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    await projector.run_connector(ORG, KB)  # no records yet: a watermark and no document
    graph.put("r1", CONN, bump=bump, connectorId=KB)
    await projector.run_connector(ORG, KB)
    await projector.run_connector(ORG, CONN)
    assert (await _docs(writer, "r1"))["r1"]["connectorId"] == KB
    assert await writer.holds_any(ORG, KB) and not await writer.holds_any(ORG, CONN)
    again = await projector.run_connector(ORG, KB)
    assert again.mode == "feed"


async def test_a_page_leaves_a_record_that_moved_to_another_connector_to_that_connector() -> None:
    graph, writer, _, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.put("r1", CONN, **_claims("b"))
    read = graph.get_nodes_by_field_in

    async def moved_meanwhile(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        graph.put("r1", CONN, bump=False, connectorId=KB)  # after the page read its keys, at the same attrRev
        graph.get_nodes_by_field_in = read
        return await read(*args, **kwargs)

    graph.get_nodes_by_field_in = moved_meanwhile
    report = await projector.run_connector(ORG, CONN)
    assert report.written == 0 and report.moved == 1
    assert f"{TEAM.key}=a" in (await _docs(writer, "r1"))["r1"]["attr_kw"]
    await projector.run_connector(ORG, KB)
    stored = (await _docs(writer, "r1"))["r1"]
    assert stored["connectorId"] == KB and f"{TEAM.key}=b" in stored["attr_kw"]


async def test_an_app_deleted_on_its_own_purges_its_documents() -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.delete_app(CONN)
    await projector.run_deletions(ORG)
    assert writer.purges == [CONN] and await writer.read(ORG, ["r1"]) == {}
    assert await state.load(ORG, CONN, STORE) is None



@pytest.mark.parametrize("fails", ["page_read", "cursor_save"])
async def test_a_run_that_ends_early_leaves_no_page_writing(fails: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, _, _, projector = _rig()
    started = asyncio.Event()
    spawned: list[asyncio.Task[None]] = []
    real_spawn = projector_module.spawn_in_request

    def spawn(coro: Any) -> asyncio.Task[None]:  # noqa: ANN401
        spawned.append(task := real_spawn(coro))
        return task

    fast_done = asyncio.Event()

    async def page(org_id: str, connector_id: str, epoch: int, catalog: Any, rows: Any, *_: Any, **__: Any) -> None:  # noqa: ANN401
        if rows[0]["_key"] == "slow":
            started.set()
            await asyncio.Event().wait()
        fast_done.set()

    async def pages() -> Any:  # noqa: ANN401
        if fails == "page_read":
            yield [{"_key": "slow"}], {"after": "slow"}
            await started.wait()
            raise RuntimeError("graph read failed")
        yield [{"_key": "fast"}], {"after": "fast"}
        await fast_done.wait()
        await asyncio.sleep(0)          # the page task itself completes after its body
        yield [{"_key": "slow"}], {"after": "slow"}

    async def save(_: Any) -> None:  # noqa: ANN401
        raise RuntimeError("cursor save failed")

    monkeypatch.setattr(projector_module, "spawn_in_request", spawn)
    projector._page = page  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await projector._run_pages(ORG, CONN, 0, None, pages(), save, projector_module.ProjectReport(CONN),  # type: ignore[arg-type]
                                   repair=False, cid="c")
    assert spawned and all(t.done() for t in spawned), "every page was settled before the run returned"


async def test_a_scan_whose_index_is_not_ready_waits_a_round_without_a_failure_line(caplog: pytest.LogCaptureFixture) -> None:
    graph, writer, _, _, projector = _rig()
    graph.put("r1", CONN, **_claims("t1"))

    async def not_ready(*_a: Any, **_k: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        raise GraphIndexNotReady("populating")

    graph.get_connector_record_keys = not_ready  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG):
        await projector.run_org(ORG, [CONN])
    assert writer.written == []
    assert not [r for r in caplog.records if r.getMessage() == "record_index.project.failed"]
    logged_line(caplog.records, logging.DEBUG, "record_index.project.index_not_ready")


# ---- an org being erased ------------------------------------------------------------------------------------------------


async def test_a_page_built_before_the_org_went_inactive_writes_nothing() -> None:
    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.built":
            graph.org_active = False

    graph, writer, _, _, projector = _rig(steps=steps)
    graph.put("r1", CONN, **_claims("a"))
    report = await projector.run_connector(ORG, CONN)
    assert writer.written == [] and graph.rv_writes == 0 and report.unfinished_pages == 1 and not report.finished


async def test_an_rv_write_after_the_org_went_inactive_is_not_sent() -> None:
    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "index.written":
            graph.org_active = False

    graph, writer, _, _, projector = _rig(steps=steps)
    graph.put("r1", CONN, **_claims("a"))
    report = await projector.run_connector(ORG, CONN)
    assert len(writer.written) == 1 and graph.rv_writes == 0 and report.unfinished_pages == 1


@pytest.mark.parametrize("org_active", [False, None])
async def test_an_erasable_org_is_not_projected(org_active: bool | None) -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.delete("r1")
    graph.put("r2", CONN, **_claims("a"))
    graph.org_active = org_active
    await projector.run_org(ORG, [CONN])
    assert writer.written == [] and graph.rv_writes == 0
    assert await state.load(ORG, CONN, STORE) is None and await state.load_deletions(ORG, STORE) is None


async def test_an_unreadable_org_node_writes_nothing() -> None:
    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.built":
            graph.fail_next["get_document"] = RuntimeError("store down")

    graph, writer, _, _, projector = _rig(steps=steps)
    graph.put("r1", CONN, **_claims("a"))
    report = await projector.run_connector(ORG, CONN)
    assert writer.written == [] and graph.rv_writes == 0 and report.unfinished_pages == 1


async def test_a_tombstone_is_not_written_for_an_org_that_went_inactive() -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.delete("r1")
    graph.org_active = False
    with pytest.raises(PageNotFinished):
        await projector.run_deletions(ORG)
    assert not (await _docs(writer, "r1"))["r1"].get("tombstone")
    assert await state.load_deletions(ORG, STORE) is None


# ---- the deletion checkpoint ------------------------------------------------------------------------------------------


def _late_row(graph: ProjectionGraph, key: str, deleted_at: int) -> None:
    """A delete stamped at ``deleted_at`` whose transaction commits only now: its row shows after later ones were read."""
    node = graph.records.pop(key)
    graph.rv.pop(key, None)
    graph.log.append({"orgId": ORG, "scope": "node", "coll": "records", "connectorId": node["connectorId"], "nodeId": key,
                      "deletedAt": deleted_at, "rowId": str(len(graph.log) + 1)})


async def test_a_delete_that_commits_after_a_later_one_is_still_tombstoned() -> None:
    graph, writer, _, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.put("r2", CONN, **_claims("b"))
    await projector.run_connector(ORG, CONN)
    stamped = graph._tick()
    graph.delete("r2")
    await projector.run_deletions(ORG)
    _late_row(graph, "r1", stamped)
    await projector.run_deletions(ORG)
    docs = await _docs(writer, "r1", "r2")
    assert docs["r1"]["tombstone"] is True and docs["r2"]["tombstone"] is True


async def test_the_deletion_checkpoint_never_passes_the_settle_horizon() -> None:
    graph, _, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.delete("r1")
    await projector.run_deletions(ORG)
    held = await state.load_deletions(ORG, STORE)
    assert held["since"] == graph.now_ms - projector_module.DELETION_SETTLE_MS
    assert all(r["deletedAt"] >= held["since"] for r in graph.log), "an unsettled row is read again"
    graph.now_ms += 10 * projector_module.DELETION_SETTLE_MS
    await projector.run_deletions(ORG)
    assert (await state.load_deletions(ORG, STORE))["since"] == graph.now_ms - projector_module.DELETION_SETTLE_MS


async def test_a_replayed_connector_row_purges_once_and_adds_one_second_pass() -> None:
    graph, writer, state, catalog, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.purge_connector(CONN)
    await projector.run_deletions(ORG)
    await projector.run_deletions(ORG)
    restarted = RecordIndexProjector(graph, writer, state, catalog, store=STORE, page_size=3, clock_ms=lambda: graph.now_ms)
    await restarted.run_deletions(ORG)
    assert writer.purges == [CONN]
    assert len((await state.load_deletions(ORG, STORE))["second"]) == 1


async def test_a_restart_applies_the_unsettled_rows_again_and_changes_nothing() -> None:
    graph, writer, state, catalog, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.put("r2", CONN, **_claims("b"))
    await projector.run_connector(ORG, CONN)
    graph.delete("r1")
    assert await projector.run_deletions(ORG) == 1
    assert await projector.run_deletions(ORG) == 0, "this process skips the rows it applied"
    before = await _docs(writer, "r1", "r2")
    restarted = RecordIndexProjector(graph, writer, state, catalog, store=STORE, page_size=3, clock_ms=lambda: graph.now_ms)
    assert await restarted.run_deletions(ORG) == 1
    assert await _docs(writer, "r1", "r2") == before and writer.purges == []


async def test_no_store_clock_applies_no_deletion(caplog: pytest.LogCaptureFixture) -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    graph.delete("r1")
    graph.fail_next["store_time"] = RuntimeError("clock down")
    with caplog.at_level(logging.WARNING):
        assert await projector.run_deletions(ORG) == 0
    assert (await _docs(writer, "r1"))["r1"]["tombstone"] is False
    assert await state.load_deletions(ORG, STORE) is None
    assert any(r.getMessage() == "record_index.project.no_store_clock" for r in caplog.records)


# ---- a trimmed deletion log -------------------------------------------------------------------------------------------


def _trim(graph: ProjectionGraph, state: InMemoryProjectorState) -> None:
    """The trimmer ran past every row: the horizon moved, then the rows went."""
    state.trimmed_before[ORG] = graph.now_ms
    graph.log.clear()


async def test_a_trimmed_deletion_is_found_as_a_gap_and_its_document_is_tombstoned(caplog: pytest.LogCaptureFixture) -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.put("r2", CONN, **_claims("b"))
    await projector.run_connector(ORG, CONN)
    graph.delete("r1")
    _trim(graph, state)
    with caplog.at_level(logging.WARNING):
        await projector.run_deletions(ORG)
    logged_line(caplog.records, logging.WARNING, "record_index.project.deletion_gap")
    docs = await _docs(writer, "r1", "r2")
    assert docs["r1"]["tombstone"] is True and docs["r2"]["tombstone"] is False
    held = await state.load_deletions(ORG, STORE)
    assert held["gap"] is None and held["since"] >= state.trimmed_before[ORG]


async def test_a_gap_sweep_removes_documents_of_a_connector_the_graph_no_longer_lists() -> None:
    graph, writer, state, _, projector = _rig(TEAM, SEVERITY, replace(TEAM, key="conn-b/team", connector_id="conn-b"))
    graph.put("a1", CONN, **_claims("a"))
    graph.put("b1", "conn-b")
    graph.put("b2", "conn-b")
    await projector.run_connector(ORG, CONN)
    await projector.run_connector(ORG, "conn-b")
    graph.purge_connector("conn-b")
    _trim(graph, state)
    await projector.run_deletions(ORG)
    docs = await _docs(writer, "a1", "b1", "b2")
    assert docs["a1"]["tombstone"] is False and docs["b1"]["tombstone"] is True and docs["b2"]["tombstone"] is True


async def test_no_gap_when_the_index_holds_nothing(caplog: pytest.LogCaptureFixture) -> None:
    graph, writer, state, _, projector = _rig()
    state.trimmed_before[ORG] = graph.now_ms
    with caplog.at_level(logging.WARNING):
        await projector.run_deletions(ORG)
    assert not [r for r in caplog.records if r.getMessage() == "record_index.project.deletion_gap"]
    assert (await state.load_deletions(ORG, STORE)).get("gap") is None


async def test_a_lost_checkpoint_on_a_trimmed_log_is_a_gap() -> None:
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    await projector.run_deletions(ORG)
    graph.delete("r1")
    state.deletions.clear()
    _trim(graph, state)
    await projector.run_deletions(ORG)
    assert (await _docs(writer, "r1"))["r1"]["tombstone"] is True


async def test_the_sweep_resumes_from_its_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(projector_module, "MAX_GAP_SWEEP_PAGES_PER_RUN", 1)
    graph, writer, state, _, projector = _rig()
    for i in range(7):
        graph.put(f"r{i}", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    await projector.run_connector(ORG, CONN)
    graph.delete("r1", "r5")
    _trim(graph, state)
    listed: list[str | None] = []
    real = writer.versions

    async def versions(org_id: str, connector_id: str | None, *, after: str | None, limit: int) -> Any:  # noqa: ANN401
        listed.append(after)
        return await real(org_id, connector_id, after=after, limit=limit)

    writer.versions = versions  # type: ignore[method-assign]
    await projector.run_deletions(ORG)
    held = await state.load_deletions(ORG, STORE)
    assert held["gap"]["after"] == "r2" and (await _docs(writer, "r1"))["r1"]["tombstone"] is True
    assert (await _docs(writer, "r5"))["r5"]["tombstone"] is False
    await projector.run_deletions(ORG)
    await projector.run_deletions(ORG)
    assert listed == [None, "r2", "r5"]
    assert (await _docs(writer, "r5"))["r5"]["tombstone"] is True
    assert (await state.load_deletions(ORG, STORE))["gap"] is None


# ---- the catalog settle and the write deadline ----------------------------------------------------------------------


async def test_a_stale_repair_write_from_a_replica_that_dies_is_repaired(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two replicas, no lease. A checks the catalog, then is held inside its write while the key turns row-only; B sees
    the move. A's write and its rv land after B's run, and A dies before it checks again. The repair B starts only after
    the settle is the last write, so no document and no rv keeps the key."""
    monkeypatch.setattr(projector_module, "CATALOG_SETTLE_S", 180.0)
    coverage = Coverage({TEAM.key: INDEXED})
    graph, writer, state, catalog = ProjectionGraph(ORG), CountingWriter(), InMemoryProjectorState(), Catalog(TEAM, SEVERITY)
    mono = [0.0]
    in_write, release, a_wrote = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def held_once() -> None:
        writer.pause = None
        in_write.set()
        await release.wait()

    async def a_dies_after_its_writes(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "rv.written":
            a_wrote.set()
            await asyncio.Event().wait()

    def replica(steps: Any = None) -> RecordIndexProjector:  # noqa: ANN401
        return RecordIndexProjector(graph, writer, state, catalog, store=STORE, coverage=coverage, steps=steps,
                                    page_size=3, clock_ms=lambda: graph.now_ms, monotonic=lambda: mono[0])

    a, b = replica(a_dies_after_its_writes), replica()
    graph.put("r1", CONN, **_claims("secret"))
    await b.run_connector(ORG, CONN)
    graph.put("r1", CONN, **_claims("secret-2"))
    writer.pause = held_once
    a_run = asyncio.create_task(a.run_connector(ORG, CONN))
    await asyncio.wait_for(in_write.wait(), 5)
    catalog.flip(TEAM.key, row_only=True)

    report = await b.run_connector(ORG, CONN)
    assert report.mode == "settling" and coverage.held[TEAM.key] == STALE

    release.set()
    await asyncio.wait_for(a_wrote.wait(), 5)
    a_run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await a_run
    assert TEAM.key in str(graph.rv["r1"]), "A's late rv write landed"

    mono[0] += 179.0
    assert (await b.run_connector(ORG, CONN)).mode == "settling"
    mono[0] += 1.0
    report = await b.run_connector(ORG, CONN)
    assert report.mode == "repair" and report.finished
    assert TEAM.key not in str((await _docs(writer, "r1"))["r1"]) and TEAM.key not in str(graph.rv["r1"])
    assert coverage.held[TEAM.key] == INDEXED


async def test_a_second_move_during_the_settle_waits_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(projector_module, "CATALOG_SETTLE_S", 180.0)
    mono = [0.0]
    graph, writer, state, catalog = ProjectionGraph(ORG), CountingWriter(), InMemoryProjectorState(), Catalog(TEAM, SEVERITY)
    projector = RecordIndexProjector(graph, writer, state, catalog, store=STORE, page_size=3,
                                     clock_ms=lambda: graph.now_ms, monotonic=lambda: mono[0])
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    catalog.flip(TEAM.key, label="Team")
    assert (await projector.run_connector(ORG, CONN)).mode == "settling"
    mono[0] += 100.0
    catalog.flip(SEVERITY.key, label="Severity")
    assert (await projector.run_connector(ORG, CONN)).mode == "settling"
    mono[0] += 100.0
    assert (await projector.run_connector(ORG, CONN)).mode == "settling", "the wait starts again at the second move"
    mono[0] += 80.0
    assert (await projector.run_connector(ORG, CONN)).mode == "repair"


async def test_a_page_rebuilds_before_writing_when_the_catalog_moved_since_the_run_began() -> None:
    flipped: dict[str, bool] = {}

    async def steps(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.read" and not flipped:
            flipped["on"] = True
            catalog.flip(TEAM.key, row_only=True)

    graph, writer, _, catalog, projector = _rig(steps=steps)
    graph.put("r1", CONN, **_claims("secret"))
    report = await projector.run_connector(ORG, CONN)
    assert report.rebuilt_pages == 1
    assert writer.written and all(TEAM.key not in str(d.attributes) for d in writer.written), \
        "the page built with the old catalog was never sent"
    assert TEAM.key not in str(graph.rv["r1"])


class _ReadLog(InMemoryConfigService):
    def __init__(self) -> None:
        super().__init__()
        self.read: list[str] = []
        self.listed: list[str] = []

    async def get_config(self, key: str, default: Any = None, use_cache: bool = True, **kw: Any) -> Any:  # noqa: ANN401
        self.read.append(key)
        return await super().get_config(key, default, use_cache, **kw)

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        self.listed.append(directory)
        return await super().list_keys_in_directory(directory)


async def test_the_page_checks_read_three_scopes_however_many_connectors_the_org_has() -> None:
    config = _ReadLog()
    catalog = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    await catalog.save_scope(ORG, CONN, [TEAM, SEVERITY])
    for i in range(20):
        other = f"conn-{i:02d}"
        await catalog.save_scope(ORG, other, [replace(TEAM, key=f"{other}/team", connector_id=other)])
    graph, writer = ProjectionGraph(ORG), CountingWriter()

    async def after_the_run_began(step: str, **_: Any) -> None:  # noqa: ANN401
        if step == "page.read":
            config.read.clear()
            config.listed.clear()

    projector = RecordIndexProjector(graph, writer, InMemoryProjectorState(), catalog, store=STORE,
                                     steps=after_the_run_began, clock_ms=lambda: graph.now_ms)
    graph.put("r1", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    own = tuple(prefix for scope in (CONN, "any", "@org")
                for prefix in (f"/services/attributeCatalog/v2/{ORG}/{scope}/", f"{V1_ROOT}/{ORG}/{scope}/"))
    catalog_reads = [k for k in config.read if k.startswith("/services/attributeCatalog/")]
    assert catalog_reads and all(k.startswith(own) for k in catalog_reads), catalog_reads
    assert all(d.startswith(own) for d in config.listed if d.startswith("/services/attributeCatalog/")), config.listed
    assert TEAM.key in str((await _docs(writer, "r1"))["r1"])


async def test_an_rv_write_past_its_deadline_leaves_the_page_unfinished() -> None:
    graph, writer, _, _, projector = _rig()
    writer.write_deadline_s = 0.05
    real = graph.write_resolved_values

    async def slow(org_id: str, rows: Any) -> list[str]:  # noqa: ANN401
        await asyncio.sleep(1.0)
        return await real(org_id, rows)

    graph.write_resolved_values = slow  # type: ignore[method-assign]
    graph.put("r1", CONN, **_claims("a"))
    report = await projector.run_connector(ORG, CONN)
    assert report.unfinished_pages == 1 and not report.finished


async def test_a_row_trimmed_while_the_log_is_read_is_a_gap(caplog: pytest.LogCaptureFixture) -> None:
    """The trimmer raises its horizon and removes a row after this run checked the horizon and before it read the row:
    the run must not move its checkpoint past rows it never read."""
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("a"))
    graph.put("r2", CONN, **_claims("b"))
    await projector.run_connector(ORG, CONN)
    await projector.run_deletions(ORG)
    graph.delete("r1")
    stamped = graph.log[-1]["deletedAt"]
    graph.now_ms += 10 * projector_module.DELETION_SETTLE_MS
    real = graph.read_deletion_log

    async def trimmed_first(org_id: str, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        if not state.trimmed_before.get(ORG):
            state.trimmed_before[ORG] = stamped + 1
            graph.log.clear()
        return await real(org_id, **kw)

    graph.read_deletion_log = trimmed_first  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        await projector.run_deletions(ORG)
    assert (await state.load_deletions(ORG, STORE))["gap"] is not None
    await projector.run_deletions(ORG)
    docs = await _docs(writer, "r1", "r2")
    assert docs["r1"]["tombstone"] is True and docs["r2"]["tombstone"] is False
    assert (await state.load_deletions(ORG, STORE))["gap"] is None


async def test_a_sweep_that_outlasts_a_trim_ends(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(projector_module, "MAX_GAP_SWEEP_PAGES_PER_RUN", 1)
    graph, writer, state, _, projector = _rig()
    for i in range(7):
        graph.put(f"r{i}", CONN, **_claims("a"))
    await projector.run_connector(ORG, CONN)
    await projector.run_connector(ORG, CONN)
    graph.delete("r1")
    _trim(graph, state)
    graph.now_ms += 10 * projector_module.DELETION_SETTLE_MS
    for _ in range(3):
        await projector.run_deletions(ORG)
        # The trimmer ticks on while the sweep runs: its horizon passes where the sweep began.
        state.trimmed_before[ORG] += 1_000
    assert (await state.load_deletions(ORG, STORE))["gap"] is None
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await projector.run_deletions(ORG)
    assert not [r for r in caplog.records if r.getMessage() == "record_index.project.deletion_gap"]
    assert (await state.load_deletions(ORG, STORE))["gap"] is None


async def test_each_connectors_tombstones_check_the_org_first() -> None:
    graph, writer, state, _, projector = _rig(TEAM, replace(TEAM, key="conn-b/team", connector_id="conn-b"))
    graph.put("a1", CONN, **_claims("a"))
    graph.put("b1", "conn-b")
    await projector.run_connector(ORG, CONN)
    await projector.run_connector(ORG, "conn-b")
    graph.delete("a1", "b1")
    real = writer.delete_fenced

    async def erased_after_the_first(org_id: str, connector_id: str, record_ids: Sequence[str], *,
                                     deleted_at_ms: int) -> Any:  # noqa: ANN401
        out = await real(org_id, connector_id, record_ids, deleted_at_ms=deleted_at_ms)
        graph.org_active = False
        return out

    writer.delete_fenced = erased_after_the_first  # type: ignore[method-assign]
    with pytest.raises(PageNotFinished):
        await projector.run_deletions(ORG)
    docs = await _docs(writer, "a1", "b1")
    assert [docs[k]["tombstone"] for k in ("a1", "b1")].count(True) == 1


# ---- a catalog scope that cannot be read ----------------------------------------------------------------------------

OTHER = "conn-b"


def _scoped_def(scope: str, field_id: str) -> AttributeDefinition:
    return AttributeDefinition(key=f"{scope}/{field_id}", label=field_id, type=AttributeType.KEYWORD,
                               connector_name="JIRA", connector_id=scope)


async def _catalog_of(config: Any, *scopes: str) -> GenerationalCatalogStore:  # noqa: ANN401
    """A real catalog over ``config``, each scope saved as v2 with one ``team`` key."""
    catalog = GenerationalCatalogStore(config)
    for scope in scopes:
        await catalog.save_scope(ORG, scope, [_scoped_def(scope, "team")])
    return catalog


async def _roll_back(config: Any, scope: str) -> None:  # noqa: ANN401
    """The oldest v1-only build saves ``scope`` after v2 sealed it: the scope reads as ``CatalogRolledBack``."""
    await v1_build(config).save_scope(ORG, scope, [frozen.AttributeDefinition(
        key=f"{scope}/old", label="Old", type=frozen.AttributeType.KEYWORD, connector_name="JIRA", connector_id=scope)])
    with pytest.raises(CatalogRolledBack):
        await GenerationalCatalogStore(config).load_scope(ORG, scope)


def _store_rig(catalog: GenerationalCatalogStore, coverage: Coverage | None = None,
               ) -> tuple[ProjectionGraph, CountingWriter, RecordIndexProjector]:
    graph, writer = ProjectionGraph(ORG), CountingWriter()
    projector = RecordIndexProjector(graph, writer, InMemoryProjectorState(), catalog, store=STORE, coverage=coverage,
                                     clock_ms=lambda: graph.now_ms)
    return graph, writer, projector


async def test_a_rolled_back_scope_of_another_connector_does_not_stop_this_connector(
        caplog: pytest.LogCaptureFixture) -> None:
    config = config_service()
    catalog = await _catalog_of(config, CONN, OTHER)
    await _roll_back(config, OTHER)
    graph, writer, projector = _store_rig(catalog)
    graph.put("r1", CONN, sourceAttributes={f"{CONN}/team": "core"})
    with caplog.at_level(logging.DEBUG):
        await projector.run_org(ORG, [CONN, OTHER])
    assert f"{CONN}/team=core" in (await _docs(writer, "r1"))["r1"]["attr_kw"]
    line = logged_line(caplog.records, logging.WARNING, "record_index.project.scope_unreadable")
    assert line.__dict__["connector_id"] == CONN and line.__dict__["unreadable_scopes"] == 1
    failed = [r for r in caplog.records if r.getMessage() == "record_index.project.failed"]
    assert [r.__dict__["connector_id"] for r in failed] == [OTHER], "only the connector whose scope it is stops"


@pytest.mark.parametrize("scope", [CONN, "*", "@org"])
async def test_a_rolled_back_own_or_shared_scope_stops_the_connector(scope: str) -> None:
    config = config_service()
    catalog = await _catalog_of(config, CONN, OTHER, "*", "@org")
    await _roll_back(config, scope)
    graph, writer, projector = _store_rig(catalog)
    graph.put("r1", CONN, sourceAttributes={f"{CONN}/team": "core"})
    with pytest.raises(CatalogUnreadable):
        await projector.run_connector(ORG, CONN)
    assert writer.written == [] and graph.rv == {}


async def test_a_moved_record_projects_without_the_keys_of_an_unreadable_scope_and_is_never_reported_covered_for_them(
) -> None:
    config = config_service()
    catalog = await _catalog_of(config, CONN, OTHER)
    await _roll_back(config, OTHER)
    coverage = Coverage()
    graph, writer, projector = _store_rig(catalog, coverage)
    # Moved here from the other connector: it still carries that connector's key.
    graph.put("r1", CONN, sourceAttributes={f"{CONN}/team": "core", f"{OTHER}/team": "infra"})
    report = await projector.run_connector(ORG, CONN)
    assert report.finished
    doc = (await _docs(writer, "r1"))["r1"]
    assert f"{CONN}/team=core" in doc["attr_kw"] and f"{CONN}/team" in doc["attr_present"]
    assert not [v for v in (*doc["attr_kw"], *doc["attr_present"], *doc["attr_unknown"]) if v.startswith(f"{OTHER}/")]
    assert not [v for v in graph.rv["r1"].values() if isinstance(v, list) and any(
        str(x).startswith(f"{OTHER}/") for x in v)]
    assert coverage.history, "the first pass held and released this connector's keys"
    assert not [k for held in coverage.history for k in held if k.startswith(f"{OTHER}/")]


@pytest.mark.parametrize("down", [f"/services/attributeCatalog/v2/{ORG}/{OTHER}/", f"{V1_ROOT}/{ORG}/{OTHER}/v2"],
                         ids=["attribute_keys", "seal"])
async def test_a_store_failure_on_another_scope_still_fails_the_run(down: str, caplog: pytest.LogCaptureFixture) -> None:
    """An outage on any key another connector's scope reads, its seal included, is never a scope that cannot be read."""
    config = config_service()
    catalog = await _catalog_of(config, CONN, OTHER)
    real = config.get_config

    async def other_scope_down(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if key.startswith(down):
            raise ConnectionError("store down")
        return await real(key, *args, **kwargs)

    config.get_config = other_scope_down  # type: ignore[method-assign]
    graph, writer, projector = _store_rig(catalog)
    graph.put("r1", CONN, sourceAttributes={f"{CONN}/team": "core"})
    with pytest.raises(ConnectionError):
        await projector.run_connector(ORG, CONN)
    with caplog.at_level(logging.DEBUG):
        await project_all_orgs(projector, org_ids=_async([ORG]), connector_ids=lambda _org: _async([CONN])(),
                               store=STORE)
    assert writer.written == [] and graph.rv == {}
    assert [r for r in caplog.records if r.getMessage() == "record_index.project.failed"]


async def _malformed_pointer(config: Any, scope: str) -> None:  # noqa: ANN401
    key = f"/services/attributeCatalog/v2/{ORG}/{scope}/pointer"
    assert await config.update_config(key, lambda _current: {"gen": 7})


async def _foreign_seal(config: Any, scope: str) -> None:  # noqa: ANN401
    key = f"{V1_ROOT}/{ORG}/{scope}/v2"
    await config.delete_config(key)
    assert await config.create_config_if_absent(key, "not a seal")


@pytest.mark.parametrize("spoil", [_roll_back, _malformed_pointer, _foreign_seal],
                         ids=["rolled_back", "malformed_pointer", "foreign_seal"])
async def test_stored_content_another_scope_cannot_be_read_by_is_contained(spoil: Any) -> None:  # noqa: ANN401
    """Content the store served but that cannot be trusted is contained to its scope; only an outage fails the run."""
    config = config_service()
    catalog = await _catalog_of(config, CONN, OTHER)
    await spoil(config, OTHER)
    with pytest.raises(CatalogUnreadable):
        await GenerationalCatalogStore(config).load_scope(ORG, OTHER)
    graph, writer, projector = _store_rig(catalog)
    graph.put("r1", CONN, sourceAttributes={f"{CONN}/team": "core"})
    assert (await projector.run_connector(ORG, CONN)).finished
    assert f"{CONN}/team=core" in (await _docs(writer, "r1"))["r1"]["attr_kw"]


def _async(value: Any) -> Any:  # noqa: ANN401
    async def answer() -> Any:  # noqa: ANN401
        return value
    return answer


async def test_a_round_reads_each_scope_once() -> None:
    config = config_service()
    connectors = [CONN, OTHER, "conn-c"]
    catalog = await _catalog_of(config, *connectors, "*", "@org")
    pointers: list[str] = []
    real = config.get_config

    async def counted(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if key.startswith("/services/attributeCatalog/v2/") and key.endswith("/pointer"):
            pointers.append(key)
        return await real(key, *args, **kwargs)

    config.get_config = counted  # type: ignore[method-assign]
    graph, _, projector = _store_rig(catalog)
    await projector.run_org(ORG, connectors)
    assert sorted(pointers) == sorted(f"/services/attributeCatalog/v2/{ORG}/{slug}/pointer"
                                      for slug in (*connectors, "any", "@org")), pointers


async def test_after_the_switch_was_off_only_an_emptied_index_brings_back_what_changed_or_was_deleted_meanwhile() -> None:
    """With the switch off, Neo4j and PostgreSQL neither move a changed record's ``attrRev`` nor log a delete. Clearing
    the projector's watermarks starts a full pass, but it writes the changed record at the fence its document already
    holds (skipped as superseded) and never visits the deleted one, so both documents stay as they were. Removing the
    connector's documents from the index does bring both back: the projector reads an emptied index as a reset and
    projects every record still in the graph, and nothing else."""
    graph, writer, state, _, projector = _rig()
    graph.put("r1", CONN, **_claims("before"))
    graph.put("r2", CONN, **_claims("gone"))
    await projector.run_connector(ORG, CONN)
    assert set(await _docs(writer, "r1", "r2")) == {"r1", "r2"}

    graph.put("r1", CONN, bump=False, **_claims("after"))  # written while the switch was off
    graph.records.pop("r2")  # deleted while the switch was off: no deletion log row
    graph.rv.pop("r2", None)

    await state.clear(ORG, CONN, STORE)
    await projector.run_connector(ORG, CONN)
    docs = await _docs(writer, "r1", "r2")
    assert f"{TEAM.key}=before" in docs["r1"]["attr_kw"] and "r2" in docs, "clearing the watermarks is not enough"

    await writer.purge(ORG, CONN)
    await projector.run_connector(ORG, CONN)
    docs = await _docs(writer, "r1", "r2")
    assert set(docs) == {"r1"} and f"{TEAM.key}=after" in docs["r1"]["attr_kw"]

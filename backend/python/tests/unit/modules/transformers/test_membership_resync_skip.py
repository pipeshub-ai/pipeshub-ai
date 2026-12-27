"""The membership resync after a first-index write is skipped only when it would change nothing, and never otherwise.

Drives the real ``sync_vector_membership`` (and ``VectorStore._resync_membership_after_write``) over an in-memory graph, a recording vector
store, an in-memory token store and an in-memory refused-mark graph. A skip writes nothing and sends no bump; every doubt writes, with
exactly one bump."""

# ruff: noqa: ANN401
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.transformers.vectorstore import VectorStore, WriteCoverage
from app.services.permissions.scope_fields import ScopeFields
from app.services.vector_db import membership as membership_mod
from app.services.vector_db import membership_seq as seq
from app.services.vector_db.membership import (
    BoundMembership,
    resolve_virtual_record_state,
    sync_vector_membership,
)
from tests.support.membership_seq import InMemoryMarkGraph, RecordingCounter

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bound_org")]

VRID = "vr-1"
ORG = "org-1"
COLL = "records"
WAIT_S = 5.0   # the bound on every wait for another task: a hang fails the test instead of stalling it


def _record(key: str, connector_id: str) -> dict:
    return {"_key": key, "orgId": ORG, "connectorId": connector_id, "connectorName": "GOOGLE_DRIVE", "recordGroupId": f"rg-{connector_id}"}


def _graph(records: list[dict]) -> AsyncMock:
    gp = AsyncMock()
    gp.get_records_by_virtual_record_id = AsyncMock(return_value=[r["_key"] for r in records])
    by_key = {r["_key"]: r for r in records}
    gp.get_document = AsyncMock(side_effect=lambda key, _c, *a, **k: by_key.get(key))
    gp.get_edges_from_node = AsyncMock(return_value=[])
    return gp


class _Locator:
    def __init__(self, collections: tuple[str, ...] = (COLL,)) -> None:
        self.collections = collections

    def collections_for_records(self, records: Any) -> list[str]:
        return list(self.collections)

    async def all_collections(self, *, fresh: bool = False, strict: bool = False) -> list[str]:
        return list(self.collections)


def _vdb() -> AsyncMock:
    vdb = AsyncMock()
    vdb.filter_collection = AsyncMock(return_value={"f": 1})
    return vdb


async def _bound(gp: AsyncMock, *, token: str | None, mark: str | None, **over: Any) -> BoundMembership:
    state = await resolve_virtual_record_state(gp, VRID, org_id=ORG)
    fields: dict[str, Any] = {
        "vrid": VRID, "org_id": ORG,
        "connector_ids": tuple(state.connector_ids), "record_group_ids": tuple(state.record_group_ids),
        "root_record_group_ids": tuple(state.root_record_group_ids),
        "complete": state.complete, "roots_resolved": state.roots_resolved, "scope": None,
        "sync_token": token, "refused_mark": mark,
    }
    fields.update(over)
    return BoundMembership(**fields)


class World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
        self.gp = _graph([_record("rec-a", "conn-1")])
        self.vdb = _vdb()
        self.locator = _Locator()
        self.marks = InMemoryMarkGraph()
        seq.set_refused_mark_writer(self.marks)  # type: ignore[arg-type]
        self.store = seq.membership_seq()
        self.outcomes = RecordingCounter()
        monkeypatch.setattr(seq, "membership_resync", self.outcomes)
        # scope fields are on: the graph projects one trusted stamp for this record, the one a first-index run binds
        self.scope = ScopeFields.container()
        monkeypatch.setattr(membership_mod, "scope_fields_for_state", AsyncMock(return_value=self.scope))

    async def opened(self, **over: Any) -> BoundMembership:
        """What a first-index run holds after the mint: the mark seeded and read, the token opened, the arrays and the stamp bound."""
        mark = await seq.write_refused_mark()
        token = await self.store.open_token(VRID)
        return await _bound(self.gp, token=token, mark=mark, **{"scope": self.scope, **over})

    async def sync(self, expected: BoundMembership | None, written: str | None = COLL) -> None:
        await sync_vector_membership(self.vdb, self.locator, self.gp, VRID, MagicMock(), expected=expected, written_collection=written)

    def wrote(self) -> bool:
        return self.vdb.set_payload.await_count > 0


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


async def test_a_fresh_full_write_skips_both_writes_and_sends_no_bump(world: World) -> None:
    expected = await world.opened()
    await world.sync(expected)
    assert not world.wrote()
    assert world.store.bumps() == []  # type: ignore[attr-defined]
    assert world.outcomes.count("skipped") == 1


async def test_the_confirm_is_sent_once_and_the_token_is_spent(world: World) -> None:
    expected = await world.opened()
    await world.sync(expected)
    assert [c for c in world.store.calls if c[0] == "confirm"] == [("confirm", (VRID, expected.sync_token))]  # type: ignore[attr-defined]


async def test_with_the_skip_off_the_sync_writes_as_it_always_did(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    expected = await world.opened()
    monkeypatch.delenv(seq.ENV_RESYNC_SKIP)
    await world.sync(expected)
    assert world.wrote()
    assert world.store.bumps() == [(VRID,)]  # type: ignore[attr-defined]


async def test_without_expectation_the_sync_writes_after_one_bump(world: World) -> None:
    await world.sync(None)
    assert world.wrote()
    assert world.store.bumps() == [(VRID,)]  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "difference",
    ["connectors", "groups", "two_collections", "other_collection", "other_org", "incomplete_bind", "roots_unresolved_at_bind",
     "no_token", "no_mark", "other_vrid", "scope_on_but_not_bound"],
)
async def test_any_difference_writes_after_one_bump(world: World, monkeypatch: pytest.MonkeyPatch, difference: str) -> None:
    over: dict[str, Any] = {}
    written: str | None = COLL
    if difference == "connectors":
        over["connector_ids"] = ("conn-1", "conn-2")
    elif difference == "groups":
        over["record_group_ids"] = ("rg-other",)
    elif difference == "two_collections":
        world.locator.collections = (COLL, "second")
    elif difference == "other_collection":
        written = "elsewhere"
    elif difference == "other_org":
        over["org_id"] = "org-2"
    elif difference == "incomplete_bind":
        over["complete"] = False
    elif difference == "roots_unresolved_at_bind":
        over["roots_resolved"] = False
    elif difference == "other_vrid":
        over["vrid"] = "vr-2"
    elif difference == "scope_on_but_not_bound":
        over["scope"] = None
        monkeypatch.setattr(membership_mod, "scope_fields_enabled", lambda: True)
        monkeypatch.setattr(membership_mod, "scope_org_id", lambda: ORG)
        monkeypatch.setattr(membership_mod, "scope_fields_for_state", AsyncMock(return_value=ScopeFields.container()))
        monkeypatch.setattr(membership_mod, "write_scope_fields", AsyncMock())
    expected = await world.opened(**over)
    if difference == "no_token":
        expected = await _bound(world.gp, token=None, mark="m")
    if difference == "no_mark":
        expected = await _bound(world.gp, token=expected.sync_token, mark=None)
    await world.sync(expected, written)
    assert world.wrote(), difference
    assert world.store.bumps() == [(VRID,)], difference  # type: ignore[attr-defined]


async def test_a_scope_equal_and_trusted_skips(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    bound_scope = ScopeFields.container()
    monkeypatch.setattr(membership_mod, "scope_fields_enabled", lambda: True)
    monkeypatch.setattr(membership_mod, "scope_org_id", lambda: ORG)
    monkeypatch.setattr(membership_mod, "write_scope_fields", AsyncMock())
    monkeypatch.setattr(membership_mod, "scope_fields_for_state", AsyncMock(return_value=bound_scope))
    await world.sync(await world.opened(scope=bound_scope))
    assert not world.wrote()


async def test_a_scope_that_changed_since_the_bind_does_not_skip(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(membership_mod, "scope_fields_enabled", lambda: True)
    monkeypatch.setattr(membership_mod, "scope_org_id", lambda: ORG)
    monkeypatch.setattr(membership_mod, "write_scope_fields", AsyncMock())
    monkeypatch.setattr(membership_mod, "scope_fields_for_state", AsyncMock(return_value=ScopeFields.legacy()))
    await world.sync(await world.opened(scope=ScopeFields.container()))
    assert world.wrote()


async def test_with_no_scope_org_the_sync_never_skips_and_its_filter_still_names_the_bound_org(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``scope_org_id()`` and the filter's org are the same ambient org, so None is not expected; if it ever is, the stamp is the stale
    marker (never trusted), nothing is skipped, and the membership write is still pinned to the org of the filter."""
    monkeypatch.setattr(membership_mod, "scope_fields_enabled", lambda: True)
    monkeypatch.setattr(membership_mod, "scope_org_id", lambda: None)
    monkeypatch.setattr(membership_mod, "write_scope_fields", AsyncMock())
    expected = await world.opened(scope=ScopeFields.container())
    await world.sync(expected)
    assert world.wrote()
    must = [c.kwargs.get("must") for c in world.vdb.filter_collection.await_args_list]
    assert {"orgId": ORG, "virtualRecordId": VRID} in must and all(m.get("orgId") for m in must if m)
    membership_mod.write_scope_fields.assert_awaited_once()
    assert membership_mod.write_scope_fields.await_args.args[3] == membership_mod.STALE_SCOPE


async def test_a_bump_between_the_open_and_the_confirm_prevents_the_skip(world: World) -> None:
    # A changed to B and back to A by other operations: the arrays at the end equal the bound ones, but the operation moved the token.
    expected = await world.opened()
    async with seq.bump_before_write([VRID]):
        pass
    await world.sync(expected)
    assert world.wrote()
    assert world.outcomes.count("changed") == 1


async def test_a_restoring_sync_that_fails_after_its_bump_still_prevents_the_skip(world: World) -> None:
    expected = await world.opened()
    failing = _vdb()
    failing.set_payload = AsyncMock(side_effect=RuntimeError("store error after the bump"))
    with pytest.raises(RuntimeError):
        await sync_vector_membership(failing, world.locator, world.gp, VRID, MagicMock())
    await world.sync(expected)
    assert world.wrote()


async def test_a_refused_bump_that_landed_a_mark_prevents_the_skip(world: World) -> None:
    expected = await world.opened()
    world.store.fail_bump = True  # type: ignore[attr-defined]
    async with seq.bump_before_write([VRID]):
        pass
    world.store.fail_bump = False  # type: ignore[attr-defined]
    await world.sync(expected)
    assert world.wrote()
    assert world.outcomes.count("refused_mark") == 1


@pytest.mark.parametrize("how", ["deleted", "unreadable", "none_held"])
async def test_a_missing_or_unreadable_mark_never_matches(world: World, how: str) -> None:
    expected = await world.opened()
    if how == "deleted":
        world.marks.docs.clear()
    elif how == "unreadable":
        world.marks.fail_read = True
    else:
        # the run holds no mark (None) and the graph has none either: None is never equal to None
        world.marks.docs.clear()
        expected = await _bound(world.gp, token=expected.sync_token, mark=None)
    await world.sync(expected)
    assert world.wrote(), how


async def test_absent_then_written_then_deleted_does_not_read_as_equal(world: World) -> None:
    # the run seeded the mark, a refused bump replaced it, and it was deleted before the run's second read
    expected = await world.opened()
    world.store.fail_bump = True  # type: ignore[attr-defined]
    async with seq.bump_before_write(["other"]):
        pass
    world.marks.docs.clear()
    world.store.fail_bump = False  # type: ignore[attr-defined]
    await world.sync(expected)
    assert world.wrote()


async def test_a_store_that_refuses_the_confirm_prevents_the_skip(world: World) -> None:
    expected = await world.opened()
    world.store.fail_confirm = True  # type: ignore[attr-defined]
    await world.sync(expected)
    assert world.wrote()
    assert world.outcomes.count("store_unknown") == 1


async def test_a_confirm_that_hangs_is_cut_and_prevents_the_skip(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seq, "STORE_CALL_TIMEOUT_S", 0.05)
    expected = await world.opened()
    world.store.hang_confirm = True  # type: ignore[attr-defined]
    await asyncio.wait_for(world.sync(expected), 5)
    assert world.wrote()
    assert world.outcomes.count("store_unknown") == 1


async def test_an_unexpected_exception_type_from_the_store_prevents_the_skip(world: World) -> None:
    expected = await world.opened()

    async def boom(vrid: str, token: str) -> bool:
        raise KeyError("client bug")

    world.store.confirm_token = boom  # type: ignore[method-assign]
    await world.sync(expected)
    assert world.wrote()


async def test_a_graph_that_cannot_resolve_declines_with_a_bump_and_never_skips(world: World) -> None:
    expected = await world.opened()
    world.gp.get_document = AsyncMock(return_value=None)  # no document comes back: the state is incomplete
    await world.sync(expected)
    assert world.outcomes.count("skipped") == 0


# ---- the VectorStore's own part of the decision ------------------------------------------------------------------------------------
def _store(world: World) -> VectorStore:
    vs = object.__new__(VectorStore)
    vs.logger = MagicMock()
    vs.graph_provider = world.gp
    vs.vector_db_service = world.vdb
    vs.collection_locator = world.locator  # type: ignore[assignment]
    vs._record_is_gone = AsyncMock(return_value=False)  # type: ignore[method-assign]
    vs._request_membership_repair = AsyncMock()  # type: ignore[method-assign]
    return vs


async def test_the_store_skips_for_a_full_first_write_that_holds_a_token(world: World) -> None:
    vs = _store(world)
    expected = await world.opened()
    tokens = membership_mod.set_membership_context((), (), (), None, expected)
    try:
        await vs._resync_membership_after_write(VRID, "rec-a", coverage=WriteCoverage(VRID, COLL, full=True))
    finally:
        membership_mod.reset_membership_context(tokens)
    assert not world.wrote()


@pytest.mark.parametrize("what", ["no_coverage", "not_full", "other_vrid", "skip_off", "no_bound", "no_token"])
async def test_the_store_resyncs_as_before_unless_every_condition_holds(
    world: World, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    vs = _store(world)
    expected = await world.opened()
    coverage: WriteCoverage | None = WriteCoverage(VRID, COLL, full=True)
    if what == "no_coverage":
        coverage = None
    elif what == "not_full":
        coverage = WriteCoverage(VRID, COLL, full=False)
    elif what == "other_vrid":
        coverage = WriteCoverage("vr-2", COLL, full=True)
    elif what == "skip_off":
        monkeypatch.delenv(seq.ENV_RESYNC_SKIP)
    elif what == "no_token":
        expected = await _bound(world.gp, token=None, mark=None)
    bound = None if what == "no_bound" else expected
    tokens = membership_mod.set_membership_context((), (), (), None, bound)
    try:
        await vs._resync_membership_after_write(VRID, "rec-a", coverage=coverage)
    finally:
        membership_mod.reset_membership_context(tokens)
    assert world.wrote(), what


async def test_a_sync_that_failed_still_asks_for_the_repair_walk(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.transformers import vectorstore as vs_mod

    vs = _store(world)
    monkeypatch.setattr(vs_mod, "sync_vector_membership", AsyncMock(side_effect=RuntimeError("the sync failed")))
    monkeypatch.setattr(vs_mod, "mark_scope_stale", AsyncMock())
    await vs._resync_membership_after_write(VRID, "rec-a", coverage=WriteCoverage(VRID, COLL, full=True))
    vs._request_membership_repair.assert_awaited_once()  # type: ignore[attr-defined]
    vs_mod.mark_scope_stale.assert_awaited()


# ---- upgrade compatibility: nothing new is required of what is already stored --------------------------------------------------------
async def test_a_mark_document_without_a_mark_field_reads_as_absent(world: World) -> None:
    world.marks.docs[("syncPoints", seq.REFUSED_MARK_ID)] = {"id": seq.REFUSED_MARK_ID}
    assert await seq.refused_mark() is None


async def test_a_record_with_no_token_key_or_mark_in_flight_at_the_upgrade_resyncs(world: World) -> None:
    # a run that started before the upgrade holds neither (a bound with no token) and the key store holds nothing for it
    expected = await _bound(world.gp, token=None, mark=None)
    await world.sync(expected)
    assert world.wrote()


async def test_a_second_mark_read_that_hangs_is_cut_counted_and_resyncs(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    expected = await world.opened()
    monkeypatch.setattr(seq, "MARK_READ_TIMEOUT_S", 0.05)

    async def slow(*a: Any, **k: Any) -> Any:
        await asyncio.sleep(5)

    world.marks.get_document = slow  # type: ignore[method-assign]
    await asyncio.wait_for(world.sync(expected), 5)
    assert world.wrote()
    assert world.outcomes.count("mark_timeout") == 1


async def test_a_scope_that_equals_the_bound_one_but_is_not_trusted_does_not_skip(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    untrusted = ScopeFields.legacy()
    assert not untrusted.trusted
    monkeypatch.setattr(membership_mod, "scope_fields_enabled", lambda: True)
    monkeypatch.setattr(membership_mod, "scope_org_id", lambda: ORG)
    monkeypatch.setattr(membership_mod, "write_scope_fields", AsyncMock())
    monkeypatch.setattr(membership_mod, "scope_fields_for_state", AsyncMock(return_value=untrusted))
    await world.sync(await world.opened(scope=untrusted))
    assert world.wrote()


async def test_a_refused_bump_whose_mark_lands_while_the_token_is_being_confirmed_prevents_the_skip(world: World) -> None:
    expected = await world.opened()
    real_confirm = world.store.confirm_token

    async def confirm_then_a_mark_moves(vrid: str, token: str) -> bool:
        ok = await real_confirm(vrid, token)
        await seq.write_refused_mark()   # another process's refused bump lands between the confirm and the decision
        return ok

    world.store.confirm_token = confirm_then_a_mark_moves  # type: ignore[method-assign]
    await world.sync(expected)
    assert world.wrote()
    assert world.outcomes.count("refused_mark") == 1


async def test_a_writer_that_read_the_graph_before_the_skip_has_already_bumped_so_the_run_does_not_skip(world: World) -> None:
    """Another replica resolves the record while the graph still says c0, then pauses; the graph moves to c1 (what the first-index run
    bound) and the run reaches its skip decision. The writer would go on to write c0 after the run skipped. It bumps before it reads the
    graph, so the run's confirm fails and it resyncs instead."""
    bound = await world.opened()            # bound: c1's arrays, read while the graph said c1
    read_old, release = asyncio.Event(), asyncio.Event()
    state = {"first": True, "connector": "conn-0"}

    async def get_document(key: str, collection: str, *a: Any, **k: Any) -> dict[str, Any] | None:
        if collection == "syncPoints":
            return await world.marks.get_document(key, collection)
        if key != "rec-a":
            return None
        doc = _record("rec-a", state["connector"])
        if state["first"]:
            state["first"] = False
            read_old.set()
            state["connector"] = "conn-1"   # the graph moves on after this read (conn-1 is what the run bound)
            await release.wait()
        return doc

    world.gp.get_document = AsyncMock(side_effect=get_document)
    # another replica: its own process holds no lock of this one
    other = asyncio.create_task(membership_mod._sync_vector_membership_locked(world.vdb, world.locator, world.gp, VRID, MagicMock()))
    try:
        ready = asyncio.create_task(read_old.wait())
        try:
            done, _ = await asyncio.wait({ready, other}, timeout=WAIT_S, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel()
        assert done, "the other writer neither read the graph nor finished"
        if other in done:
            other.result()   # an early failure of the other writer is the test's failure
            pytest.fail("the other writer finished before it read the graph")
        await asyncio.wait_for(world.sync(bound), WAIT_S)   # the first-index run decides while the other writer is paused
    finally:
        release.set()
        finished, _ = await asyncio.wait({other}, timeout=WAIT_S)
        if not finished:
            other.cancel()
            await asyncio.gather(other, return_exceptions=True)
    assert finished, "the other writer did not finish after it was released"
    other.result()
    assert world.outcomes.count("skipped") == 0, "the run skipped although a writer had already read the graph"
    assert world.outcomes.count("changed") == 1


async def test_a_refused_skip_writes_the_graph_it_reads_after_its_bump(world: World) -> None:
    """The skip check reads the graph before any bump. When the skip is refused, what gets written is read again after the bump: a write
    of the pre-bump read could persist a state older than one a first-index run confirmed between that read and the bump."""
    bound = await world.opened(sync_token=None)    # refused: no token
    state = {"connector": "conn-0", "bumped": False}

    async def get_document(key: str, collection: str, *a: Any, **k: Any) -> dict[str, Any] | None:
        if collection == "syncPoints":
            return await world.marks.get_document(key, collection)
        return _record("rec-a", state["connector"]) if key == "rec-a" else None

    real_bump = world.store.bump

    async def bump_then_the_graph_moves(vrids: Any) -> None:
        await real_bump(vrids)
        state["bumped"] = True
        state["connector"] = "conn-1"   # a change that lands after the skip check read the graph, before the write

    world.gp.get_document = AsyncMock(side_effect=get_document)
    world.store.bump = bump_then_the_graph_moves  # type: ignore[method-assign]
    await world.sync(bound)
    assert state["bumped"]
    assert world.store.bumps() == [(VRID,)]  # type: ignore[attr-defined]
    written = [c.args[1][membership_mod.CONNECTOR_IDS_FIELD] for c in world.vdb.set_payload.await_args_list]
    assert written == [["conn-1"]], "the refused skip wrote the graph it read before its bump"

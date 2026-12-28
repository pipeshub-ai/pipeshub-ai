"""A log past replaying is caught up with by copying its connectors again in place (``kg/catchup.py``): kg ends as a whole projection of the graph would leave it, the rows the copy
covers go and those written meanwhile stay, and the connector comes back to ``enforce`` through a verify. And what an edge's change costs since kg_0041: it waits under its
connector, whose page takes no other connector's lock, and a principal whose memberships changed does not bring in what it is granted on."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import random

import pytest

from app.core.db import DbTimeout
from app.services.graph_db.postgres.kg import backfill as bf
from app.services.graph_db.postgres.kg import bootstrap, catchup, drainer, restamp
from app.services.graph_db.postgres.kg.drainer import drain_org
from app.services.graph_db.postgres.kg.locks import lock_apps
from tests.support.log_capture import failure_line

from .kg_fresh import differences
from .pg_support import new_org
from .test_kg_backfill import run_in, serves, state
from .test_kg_derivation import ctx, edge, prov
from .test_kg_drain import log_rows
from .test_kg_fences import fat, jobs, marks, narrow
from .test_kg_projection import add_edge, delete_edge, update_node
from .test_kg_projection_races import OPS, world2
from .test_kg_read import _admin
from .test_kg_stamps import dry_diffs

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]


@pytest.fixture(autouse=True)
def projection_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PG_KG_PROJECT", "1")
    monkeypatch.delenv("PG_KG_FLUSH", raising=False)
    monkeypatch.setenv("PG_KG_STRICT", "1")


async def copied(pg_db) -> tuple:
    """Two connectors with a finished, verified copy each, and an empty log."""
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await drain_org(pg_db, org)
    for app in ("app1", "app2"):
        assert (await bf.backfill(pg_db, org, app, page=3)).flipped
    return p, org


async def waiting(db, org: str) -> list[tuple[str, tuple[str, ...]]]:
    async def go(tx) -> list:
        return [(r["app_id"], tuple(sorted(r["ends"]))) for r in await tx.fetch("SELECT app_id, ends FROM kg.graph_changes WHERE org_id = $1 ORDER BY id", org)]
    return await run_in(db, org, go)


@pytest.mark.parametrize("seed", range(20))
async def test_a_catch_up_after_random_writes_leaves_kg_equal_to_a_whole_projection_and_the_log_empty(pg_db, monkeypatch, seed: int) -> None:
    rng = random.Random(seed)
    p, org = await copied(pg_db)
    for _ in range(rng.randint(2, 8)):
        await rng.choice(OPS)(p, org)
    real = catchup.copy_again
    monkeypatch.setattr(catchup, "copy_again", lambda *a, **k: real(*a, page=2, **k))
    await catchup.catch_up(pg_db, org, {""})
    assert await log_rows(p, org) == 0 and drainer.BEHIND == {}
    assert not await differences(p, org), seed


async def test_a_connector_copied_again_takes_its_own_rows_written_before_it_started_and_no_other(pg_db, monkeypatch) -> None:
    p, org = await copied(pg_db)
    await update_node(p, org, "records", "f2", recordName="before")
    await update_node(p, org, "records", "x1", recordName="of the other connector")
    real = catchup.copy_again

    async def late(*a, **k) -> bool:
        assert drainer.BEHIND == {org: {"app1"}}
        await drain_org(pg_db, org)                      # the drain meanwhile: it takes the other connector's row and leaves this one's
        assert await waiting(pg_db, org) == [("app1", ("3:f2",))]
        await update_node(p, org, "records", "f1", recordName="meanwhile")
        return await real(*a, **k)
    monkeypatch.setattr(catchup, "copy_again", late)
    assert await catchup.catch_up(pg_db, org, {"app1"}) == 1
    assert await waiting(pg_db, org) == [("app1", ("3:f1",))]
    await drain_org(pg_db, org)
    assert await log_rows(p, org) == 0 and not await differences(p, org)


async def test_a_request_to_take_a_connector_off_the_readers_outlasts_a_catch_up(pg_db) -> None:
    p, org = await copied(pg_db)
    await update_node(p, org, "records", "f2", recordName="a")

    async def ask(tx) -> None:
        await tx.execute("/* pipeshub:test.demote */ INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES ($1, 'app1', ARRAY['3:@demote'])", org)
    with ctx(org):
        await pg_db.run(ask, write=True)
    assert await catchup.catch_up(pg_db, org, {"app1"}) == 1
    assert await waiting(pg_db, org) == [("app1", ("3:@demote",))]


async def test_a_row_that_cannot_be_read_outlasts_a_catch_up(pg_db) -> None:
    p, org = await copied(pg_db)
    await update_node(p, org, "records", "f2", recordName="a")
    await _admin("INSERT INTO kg.graph_changes (org_id, app_id, ends, txid) VALUES ($1, 'app1', ARRAY['9:f1'], '1'::xid8)", org)      # no service can log it (kg_0022)
    assert await catchup.catch_up(pg_db, org, {"app1"}) == 1
    assert await waiting(pg_db, org) == [("app1", ("9:f1",))]


async def test_only_a_log_past_replaying_is_caught_up_with(pg_db, monkeypatch) -> None:
    p, org = await copied(pg_db)
    for n in range(3):
        await update_node(p, org, "records", "f2", recordName=f"name {n}")
    await update_node(p, org, "records", "x1", recordName="once")
    assert await catchup.run(pg_db, org) == 0
    monkeypatch.setattr(catchup, "REPLAY_MAX", 2)
    assert await catchup.due(pg_db, org) == {"app1"}
    assert await catchup.run(pg_db, org) == 3 and [a for a, _ in await waiting(pg_db, org)] == ["app2"]
    assert await catchup.run(pg_db, org) == 0


async def test_a_copy_that_fails_keeps_its_rows_and_those_of_no_connector(pg_db, monkeypatch) -> None:
    p, org = await copied(pg_db)
    await update_node(p, org, "records", "f2", recordName="a")
    await update_node(p, org, "records", "x1", recordName="b")
    await add_edge(p, org, ("users", "u1"), ("groups", "grp"), "permission", type="USER")
    real = catchup.copy_again

    async def one_fails(db, o, app_id, **k) -> bool:
        if app_id == "app1":
            raise ConnectionError("the database went away")
        return await real(db, o, app_id, **k)
    monkeypatch.setattr(catchup, "copy_again", one_fails)
    assert await catchup.catch_up(pg_db, org, {""}) == 1
    assert sorted(a for a, _ in await waiting(pg_db, org)) == ["", "app1"] and drainer.BEHIND == {}


async def linked(pg_db) -> tuple:
    """Two enforced connectors, a record of the second under a folder of the first, and a change of the first alone that turns that record's stamp."""
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await add_edge(p, org, ("records", "f2"), ("records", "x1"), "nodeRelations", relationshipType="PARENT_CHILD")
    await drain_org(pg_db, org)
    while await bootstrap.bring_to_enforce(pg_db, org, {}):
        pass
    assert await serves(pg_db, org, "app1") and await serves(pg_db, org, "app2")
    await delete_edge(p, org, ("recordGroups", "g1"), ("records", "f2"), "nodeRelations", relationshipType="PARENT_CHILD")
    assert {a for a, _ in await waiting(pg_db, org)} == {"app1"}
    assert not await serves(pg_db, org, "app2")
    return p, org


async def test_a_connector_linked_to_one_copied_again_is_not_served_from_its_old_stamps(pg_db) -> None:
    p, org = await linked(pg_db)
    await catchup.catch_up(pg_db, org, {"app1"})
    assert await log_rows(p, org) == 0 and drainer.BEHIND == {}
    assert not await serves(pg_db, org, "app2")
    while await bootstrap.bring_to_enforce(pg_db, org, {}):
        pass
    assert await serves(pg_db, org, "app2") and await dry_diffs(p, org, "app2") == []


async def test_a_change_waits_until_the_linked_connectors_are_copied_too(pg_db, monkeypatch) -> None:
    _, org = await linked(pg_db)
    real = catchup.copy_again

    async def one_fails(db, o, app_id, **k) -> bool:
        if app_id == "app2":
            raise ConnectionError("the database went away")
        return await real(db, o, app_id, **k)
    monkeypatch.setattr(catchup, "copy_again", one_fails)
    assert await catchup.catch_up(pg_db, org, {"app1"}) == 0
    assert {a for a, _ in await waiting(pg_db, org)} == {"app1"} and not await serves(pg_db, org, "app2")


@pytest.mark.parametrize("app", ["app1", "app2"])
async def test_no_other_process_serves_drains_or_promotes_a_connector_while_it_is_copied_again(pg_db, monkeypatch, app: str) -> None:
    p, org = await linked(pg_db)
    await add_edge(p, org, ("users", "u1"), ("groups", "grp"), "permission", type="USER")
    waits = await waiting(pg_db, org)
    real, pages, looks = catchup.project, [], []

    async def beside(*a, **k) -> object:
        st = await real(*a, **k)
        pages.append(1)
        return st

    async def other() -> None:
        """What a second replica's worker does, which knows nothing of this one's ``BEHIND``."""
        with monkeypatch.context() as m:
            m.setattr(drainer, "BEHIND", {})
            await drain_org(pg_db, org)
            await bootstrap.bring_to_enforce(pg_db, org, {})
            served = tuple([a for a in ("app1", "app2") if await serves(pg_db, org, a)])
            looks.append((await waiting(pg_db, org) == waits, served))
            if looks[-1] == (True, ()):
                assert await catchup.catch_up(pg_db, org, {""}) == 0
    unit = catchup._unit

    async def looked_at(*a, **k) -> object:
        got = await unit(*a, **k)
        if pages:
            pages.clear()
            await other()
        return got
    monkeypatch.setattr(catchup, "project", beside)
    monkeypatch.setattr(catchup, "_unit", looked_at)
    copy = catchup.copy_again
    monkeypatch.setattr(catchup, "copy_again", lambda *a, **k: copy(*a, page=2, **k))
    monkeypatch.setattr(catchup, "LANES", 1)
    dropped = await catchup.catch_up(pg_db, org, {""})
    assert set(looks) == {(True, ())} and dropped == len(waits)
    assert await jobs(pg_db, org) == [] and not await serves(pg_db, org, app)
    while await bootstrap.bring_to_enforce(pg_db, org, {}):
        pass
    assert await serves(pg_db, org, app) and await dry_diffs(p, org, app) == [] and not await differences(p, org)


async def test_a_catch_up_taken_for_dead_writes_no_more_and_its_connector_comes_back_through_a_verify(pg_db, monkeypatch) -> None:
    p, org = await linked(pg_db)
    take, taken = catchup._Fence.take, []

    async def stalls(*a) -> bool:
        got = await take(*a)
        taken.append(await restamp.claim(pg_db, org, "other", stale_ms=-60_000))
        return got
    monkeypatch.setattr(catchup._Fence, "take", stalls)
    waits = await waiting(pg_db, org)
    assert await catchup.catch_up(pg_db, org, {"app1"}) == 0 and taken[0] is not None
    assert await waiting(pg_db, org) == waits and (await state(pg_db, org, "app1"))[:2] == ("done", "legacy")
    assert [j.id for j in await jobs(pg_db, org)] == [taken[0].id]      # the other's now
    await run_in(pg_db, org, lambda tx: restamp.KgWriter(tx).queue_release(taken[0].id, "other"), write=True)
    await restamp.run_jobs(pg_db, org, "other")
    while await bootstrap.bring_to_enforce(pg_db, org, {}):
        pass
    assert await serves(pg_db, org, "app1") and await dry_diffs(p, org, "app1") == [] and not await differences(p, org)


async def test_a_connector_copied_again_shows_nothing_hidden_and_comes_back_through_a_verify(pg_db, monkeypatch) -> None:
    monkeypatch.setenv("PG_KG_INLINE_MAX", "3")
    p, org = prov(pg_db), new_org()
    await fat(p, org)
    await drain_org(pg_db, org)
    assert await bootstrap.bring_to_enforce(pg_db, org, {}) == 1 and (await state(pg_db, org, "app1"))[1] == "enforce"
    await narrow(p, org)
    await drain_org(pg_db, org)
    assert await marks(p, org) and await jobs(pg_db, org)
    assert await catchup.copy_again(pg_db, org, "app1", page=5)
    assert await marks(p, org) == 0 and await jobs(pg_db, org) == []
    assert (await state(pg_db, org, "app1"))[:2] == ("done", "legacy")
    assert await bootstrap.bring_to_enforce(pg_db, org, {}) == 1 and (await state(pg_db, org, "app1"))[1] == "enforce"
    assert await dry_diffs(p, org, "app1") == []


async def test_a_later_restamp_of_a_whole_connector_takes_the_place_of_the_earlier_ones_nobody_holds(pg_db) -> None:
    p, org = await copied(pg_db)

    async def enqueue(tx) -> list[int]:
        sks = {i: await tx.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = $2", org, i) for i in ("app1", "app2")}
        return [await restamp.enqueue_app(tx, org, sks[i], "app") for i in ("app1", "app2", "app1", "app1")]
    held = await restamp.claim(pg_db, org, "w0")
    assert held is None
    first = await run_in(pg_db, org, enqueue, write=True)
    taken = await restamp.claim(pg_db, org, "w1")
    assert taken is not None and taken.id == first[1]                                       # the oldest left: app2's only job
    assert [j.id for j in await jobs(pg_db, org)] == [first[1], first[3]]                  # of app1's three the last one covers the others
    mine = await restamp.claim(pg_db, org, "w2")
    assert mine is not None and mine.id == first[3]
    later = await run_in(pg_db, org, enqueue, write=True)
    assert (await restamp.claim(pg_db, org, "w3")).id == later[1]
    assert [j.id for j in await jobs(pg_db, org)] == [first[1], first[3], later[1], later[3]]     # a job in another worker's hands is left to it


async def test_a_page_of_a_connector_waits_for_no_other_connectors_lock(pg_db) -> None:
    p, org = await copied(pg_db)
    opened, release = asyncio.Event(), asyncio.Event()

    async def hold(tx) -> None:
        await lock_apps(tx, org, {"app2"}, org_wide=False)
        opened.set()
        await asyncio.wait_for(release.wait(), 60)
    holder = asyncio.create_task(run_in(pg_db, org, hold, write=True))
    await asyncio.wait_for(opened.wait(), 15)
    try:
        await update_node(p, org, "records", "f2", recordName="renamed")
        await add_edge(p, org, ("records", "fold"), ("records", "f2"), "nodeRelations", relationshipType="PARENT_CHILD")      # an edge's change took the whole organisation's lock
        await delete_edge(p, org, ("users", "u1"), ("records", "f1"), "permission", type="USER")
        assert {a for a, _ in await waiting(pg_db, org)} == {"app1"}
        await asyncio.wait_for(drain_org(pg_db, org), 15)
        assert await log_rows(p, org) == 0
    finally:
        release.set()
        await holder
    assert not await differences(p, org)


async def test_a_connector_whose_page_fails_holds_up_no_other(pg_db, monkeypatch, caplog) -> None:
    p, org = await copied(pg_db)
    await update_node(p, org, "records", "f2", recordName="a")
    await update_node(p, org, "records", "x1", recordName="b")
    real = drainer.project

    async def fails(tx, o, focus, **k) -> object:
        if ("records", "f2") in focus:
            raise RuntimeError("kept reaching connectors it had not locked")
        return await real(tx, o, focus, **k)
    monkeypatch.setattr(drainer, "project", fails)
    with pytest.raises(RuntimeError):                    # once nothing but the failing page is left
        await drain_org(pg_db, org)
    assert [a for a, _ in await waiting(pg_db, org)] == ["app1"]
    failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.WARNING, "kept reaching connectors")      # it is tried again: no error
    assert not [x for x in caplog.records if x.levelno >= logging.ERROR]
    monkeypatch.setattr(drainer, "project", real)
    await drain_org(pg_db, org)
    assert await log_rows(p, org) == 0 and not await differences(p, org)


async def test_a_connector_whose_pages_keep_outlasting_their_budget_gets_smaller_ones_and_is_then_copied_again(pg_db, monkeypatch) -> None:
    p, org = await copied(pg_db)
    await update_node(p, org, "records", "f2", recordName="a")
    await update_node(p, org, "records", "x1", recordName="b")
    real, limits = drainer._take, []

    async def slow(tx, o, app_id, limit, page) -> object:
        if app_id == "app1":
            limits.append(limit)
            raise DbTimeout("canceling statement due to statement timeout")
        return await real(tx, o, app_id, limit, page)
    monkeypatch.setattr(drainer, "_take", slow)
    monkeypatch.setattr(drainer, "OUTLASTED_MAX", 3)
    for n in range(3):
        assert await catchup.due(pg_db, org) == set(), n
        with contextlib.suppress(DbTimeout):
            await drain_org(pg_db, org, page=100, max_rows=1)
    assert limits == [100, 50, 25] and [a for a, _ in await waiting(pg_db, org)] == ["app1"]
    assert await catchup.run(pg_db, org) == 1 and await log_rows(p, org) == 0 and not await differences(p, org)
    assert not drainer.OUTLASTED


async def test_a_node_of_no_connector_kg_learnt_of_from_the_log_alone_is_derived_by_the_catch_up(pg_db, monkeypatch) -> None:
    p, org = await copied(pg_db)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": f"lone{n}", "recordName": "L", "orgId": org, "recordType": "FILE", "origin": "UPLOAD", **({"connectorId": ""} if n else {})} for n in range(2)], "records")
        await p.batch_upsert_nodes([{"_key": "lone-g", "groupName": "G", "orgId": org}], "recordGroups")
    monkeypatch.setattr(catchup, "SCAN", 2)
    await catchup.catch_up(pg_db, org, {""})
    assert await log_rows(p, org) == 0 and not await differences(p, org)

    async def lone(tx) -> list[str]:
        return [r["id"] for r in await tx.fetch("SELECT id FROM kg.records WHERE org_id = $1 AND app_sk IS NULL AND id LIKE 'lone%' ORDER BY id COLLATE \"C\"", org)]
    assert await run_in(pg_db, org, lone) == ["lone-g", "lone0", "lone1"]


async def test_a_membership_change_derives_its_principal_and_none_of_the_records_it_is_granted_on(pg_db, monkeypatch) -> None:
    p, org = await copied(pg_db)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": f"m{i}", "recordName": f"m{i}", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for i in range(5)], "records")
        await p.batch_create_edges([edge("u1", "users", f"m{i}", "records", type="USER", role="READER") for i in range(5)], "permission")
    await drain_org(pg_db, org)
    seen: set = set()
    real = drainer.project

    async def spy(tx, o, focus, **k) -> object:
        st = await real(tx, o, focus, **k)
        seen.update(st.keys)
        return st
    monkeypatch.setattr(drainer, "project", spy)
    await add_edge(p, org, ("users", "u1"), ("groups", "grp"), "permission", type="USER")
    assert await waiting(pg_db, org) == [("", ("4:u1",))]
    await drain_org(pg_db, org)
    assert ("users", "u1") in seen and not {k for k in seen if k[0] in ("records", "recordGroups")}, seen
    assert await log_rows(p, org) == 0 and not await differences(p, org)

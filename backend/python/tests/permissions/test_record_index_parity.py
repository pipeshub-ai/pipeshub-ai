# ruff: noqa: ANN401
"""Record index exact-or-checked answers equal the graph's for every viewer, on settled worlds and in every in-flight permission state.

States (each audited for every viewer of the world, with the product rule `app_is_served` and with the stricter hide by pending roots):

* settled after the back-fill; after a grant or membership change (no stamp changes, the viewer's scopes do);
* a structural change committed (security level set, record moved, inheritance broken): rewrite pending, connector not current;
* the rewrite held after the commit and before the release step, released with roots pending, before its record index step, before it
  takes the roots off; then settled;
* a whole-connector change during the full back-fill, held between every two pages;
* a sync running (with a grant changed during it);
* a document of a new record inserted during a rewrite (the insert seqlock), and the sweep that stamps it after;
* random structural sequences committed mid-rewrite (a change between a job's read and its write).

The record index here is `InMemoryRecordIndex` (the reference semantics); `tests/integration/record_index/test_record_index_parity_qdrant.py`
runs the same states on a real Qdrant server.
"""

from __future__ import annotations

import asyncio
import random
from typing import Any

import pytest

from app.services.permissions.scope_fields import ScopeFields
from app.services.vector_db.record_index import RecordIndexDocument
from app.services.vector_db.scope_backfill import DONE, ScopeBackfill
from app.services.vector_db.scope_rewrite import ScopeRewriteJob
from app.services.vector_db.scope_sweep import ScopeSweep
from tests.support.in_memory_record_index import InMemoryRecordIndex
from tests.support.stepped_workers import SteppedWorkers

from . import mutations
from .index_parity import ParityLog, index_audit
from .model import Mutation as M
from .rewrite_kit import (
    PREFIX,
    Env,
    FencedMemoryVectorDB,
    advancing_clock,
    log,
    random_change,
    registration,
)
from .scenario import WorldStore
from .stamp_world import ORG

pytestmark = pytest.mark.timeout(300)
W = WorldStore()
GOLDEN = ["golden/confluence_hr", "golden/confluence_mixed", "golden/drive_q4", "golden/sharepoint_tree", "golden/onedrive_drive",
          "golden/linear_teams", "golden/slack_workspace", "golden/kb_support"]


REWRITE_STEPS = ("rewrite.start", "rewrite.released", "rewrite.index", "rewrite.finish")


class IndexedMemoryVectorDB(FencedMemoryVectorDB):
    def __init__(self) -> None:
        super().__init__()
        self.index = InMemoryRecordIndex()

    def record_index(self) -> InMemoryRecordIndex:
        return self.index


async def make(name: str = "golden/confluence_hr", vdb: Any = None) -> Env:
    return await Env.make(W.world(name), vdb or IndexedMemoryVectorDB())


async def audit_both(env: Env, into: ParityLog, state: str) -> None:
    await index_audit(env, into, served=True, state=f"{state}/served")
    await index_audit(env, into, served=False, state=f"{state}/hidden")


async def held_at(run: asyncio.Task, steps: SteppedWorkers, step: str, times: int = 1) -> bool:
    """Whether the job is held at ``step`` (its ``times``-th arrival), or False once it has finished without reaching it."""
    arrived = asyncio.create_task(steps.arrived(step, times))
    done, _ = await asyncio.wait({run, arrived}, return_when=asyncio.FIRST_COMPLETED)
    if arrived in done:
        arrived.result()
        return True
    arrived.cancel()
    return False


def structural(world: Any) -> list[M]:
    """One change of each structural kind this world can take."""
    rng, out, kinds = random.Random(11), [], set()
    for _ in range(200):
        change = random_change(world, rng)
        if change is None or change.kind in kinds or not registration(world, mutations.apply_all(world, (change,)), (change,))[0]:
            continue
        kinds.add(change.kind)
        out.append(change)
    return out


@pytest.mark.parametrize("name", GOLDEN)
async def test_settled_worlds_answer_what_the_graph_answers_and_reach_t1(name: str) -> None:
    await check_settled(make, name)


async def check_settled(make: Any, name: str) -> None:
    env, seen = await make(name), ParityLog()
    await audit_both(env, seen, "settled")
    assert seen.clean(), seen.summary()
    records = sorted(r for recs in env.loaded.records.values() for r in recs)
    refused = [d for d in (await env.vdb.record_index().read_scope(ORG, records)).values() if d["scopeStamp"] == "legacy"]
    if refused:      # a record the stamp rules refuse is undecided for every viewer: the graph admits it
        assert seen.undecided_seen >= len(refused), seen.summary()
    else:      # every record stamped: every viewer is answered from the stamps alone
        assert seen.t1 == seen.answers, seen.summary()


@pytest.mark.parametrize("name", GOLDEN)
async def test_grant_and_membership_changes_need_no_rewrite_and_keep_parity(name: str) -> None:
    env, seen = await make(name), ParityLog()
    world = env.world
    users = world.users()
    records = [n for n in world.nodes if n.kind == "record" and n.connector and not n.deleted and not n.placeholder]
    groups = [n for n in world.nodes if n.kind == "group"]
    changes = [M("grant_added", records[0].id, ref=users[0], value="USER")] if records and users else []
    if groups and users:
        changes.append(M("grant_added", groups[-1].id, ref=users[-1], value="USER"))
    for change in changes:
        try:
            await env.change((change,))
        except Exception as exc:      # (a world whose model refuses this grant: nothing to check)
            pytest.skip(f"{change}: {exc}")
        await audit_both(env, seen, f"viewer-only {change.kind}")
        await env.settle()
        await audit_both(env, seen, f"settled after {change.kind}")
    assert seen.clean(), seen.summary()


@pytest.mark.parametrize("name", GOLDEN)
async def test_every_step_of_a_rewrite_keeps_parity(name: str) -> None:
    await check_rewrite_steps(make, name)


async def check_rewrite_steps(make: Any, name: str) -> None:
    base = W.world(name)
    changes = structural(base)
    if not changes:
        pytest.skip("no structural change registers a root in this world")
    seen = ParityLog()
    for change in changes:
        env = await make(name)
        await env.change((change,))
        await audit_both(env, seen, f"{change.kind}: committed")
        steps = SteppedWorkers(held=frozenset(REWRITE_STEPS))
        job = ScopeRewriteJob(env.graph, env.vdb, env.loaded.locator, settle_seconds=env.job._settle, clock=advancing_clock(), steps=steps)
        apps = [a for a in env.apps if env.pending(a.removeprefix(PREFIX))]
        for app in apps:
            run = asyncio.create_task(job.run_connector(ORG, app))
            audited = []
            for step in REWRITE_STEPS:
                if not await held_at(run, steps, step):
                    break
                await audit_both(env, seen, f"{change.kind}: at {step}")
                audited.append(step)
                await steps.allow(step, 1_000)
            await steps.free()
            result = await run
            # Every change here registers subtree roots (`structural`), so its rewrite runs and each step is audited. A rewrite that handed
            # itself to the full pass, or skipped a step, would otherwise pass: the settle below recovers through the back-fill.
            assert result.state == "done" and tuple(audited) == REWRITE_STEPS, (change, app, result.state, audited)
        await env.settle()
        await audit_both(env, seen, f"{change.kind}: settled")
        assert not await env.problems(), change
        env.close()
    assert seen.clean(), seen.summary()


@pytest.mark.parametrize("name", ["golden/confluence_hr", "golden/drive_q4", "golden/sharepoint_tree"])
async def test_a_whole_connector_change_during_the_full_back_fill_keeps_parity_between_every_two_pages(name: str) -> None:
    await check_whole_backfill(make, name)


async def check_whole_backfill(make: Any, name: str) -> None:
    env, seen = await make(name), ParityLog()
    change = structural(env.world)[:1]
    if not change:
        pytest.skip("no structural change in this world")
    await env.change(tuple(change), whole=True)
    await audit_both(env, seen, "whole change committed")
    steps = SteppedWorkers(held=frozenset({"backfill.page"}))
    backfill = ScopeBackfill(env.graph, env.vdb, env.loaded.locator, log, page_size=2, clock=advancing_clock(), steps=steps)
    for app in env.apps:
        run = asyncio.create_task(backfill.run_connector(ORG, app, max_pages=10_000))
        pages = 0
        while True:
            if not await held_at(run, steps, "backfill.page", pages + 1):
                break
            await audit_both(env, seen, f"back-fill page {pages}")
            pages += 1
            await steps.allow("backfill.page")
        assert run.result().state == DONE
    await env.settle()
    await audit_both(env, seen, "settled")
    assert seen.clean(), seen.summary()
    assert not await env.problems()


@pytest.mark.parametrize("name", ["golden/confluence_hr", "golden/drive_q4"])
async def test_a_running_sync_sends_its_connector_to_graph_admission_and_keeps_parity(name: str) -> None:
    await check_sync_running(make, name)


async def check_sync_running(make: Any, name: str) -> None:
    env, seen = await make(name), ParityLog()
    for app in env.apps:
        env.app_doc(app.removeprefix(PREFIX))["status"] = "SYNCING"
    users = env.world.users()
    record = next(n for n in env.world.nodes if n.kind == "record" and n.connector and not n.deleted and not n.placeholder)
    await audit_both(env, seen, "sync running")
    await env.change((M("grant_added", record.id, ref=users[-1], value="USER"),))      # (written by the sync; the viewer-scope bump lands at its end)
    await audit_both(env, seen, "sync running, grant written")
    served = ParityLog()
    await index_audit(env, served, served=True, state="sync running")
    assert served.t1 == 0 and served.undecided_seen > 0, served.summary()      # every match of a syncing connector is undecided
    assert seen.clean(), seen.summary()


async def test_a_document_inserted_during_a_rewrite_is_stale_until_the_sweep_stamps_it_and_parity_holds_throughout() -> None:
    vdb = IndexedMemoryVectorDB()
    env, seen = await make(vdb=vdb), ParityLog()
    newcomer = sorted(r for recs in env.loaded.records.values() for r in recs)[-1]
    await vdb.index.delete(ORG, [newcomer])      # (as if the record had just been synced: no document yet)
    change = structural(env.world)[0]
    await env.change((change,))

    async def insert_with_seqlock() -> None:
        # what `RecordIndexBackfill` does for a page: the structure read before and after the scope part, the stale marker when they differ or
        # a root is pending (`test_access_and_backfill.py` holds the writer itself to this)
        vdb.index.before_write = None
        node = env.graph.stamps.node_map[newcomer]
        app = env.graph.app_docs[node.connector_id]
        pending = bool(app.get("scopeProjectionPendingRoots"))
        fields = ScopeFields.stale() if pending else ScopeFields.container()
        await vdb.index.upsert([RecordIndexDocument(ORG, newcomer, 1, node.connector_id, "TEST", "TICKET", access={
            "connectorIds": [node.connector_id], "recordGroupIds": list(node.groups), "rootRecordGroupIds": [], **fields.to_payload()})],
            fence=10**15)
        await audit_both(env, seen, "new document during the rewrite")

    vdb.index.before_write = insert_with_seqlock
    await env.settle()
    await audit_both(env, seen, "rewrite done, document still stale")
    held = (await vdb.index.read_scope(ORG, [newcomer]))[newcomer]
    assert held["scopeFieldsVersion"] == 0      # a stale insert waits for the sweep
    sweep = ScopeSweep(env.graph, env.vdb, env.loaded.locator, clock=advancing_clock())

    async def get_org_apps(org: str, **kw: Any) -> list[dict]:
        return [env.graph.app_docs[a] for a in env.apps]

    env.graph.get_org_apps = get_org_apps      # type: ignore[attr-defined]
    rows = await sweep.run_once(ORG)
    assert any(r.action == "documents" for r in rows), rows
    assert (await vdb.index.read_scope(ORG, [newcomer]))[newcomer]["scopeFieldsVersion"] != 0
    await audit_both(env, seen, "swept")
    assert seen.clean(), seen.summary()


@pytest.mark.parametrize("seed", range(6))
async def test_random_sequences_committed_between_a_jobs_read_and_its_write_keep_parity(seed: int) -> None:
    await check_random_midflight(make, seed)


async def check_random_midflight(make: Any, seed: int) -> None:
    rng = random.Random(seed)
    name = GOLDEN[seed % len(GOLDEN)]
    env, seen = await make(name), ParityLog()
    queue: list[M] = []
    world = env.world
    for _ in range(4):
        change = random_change(world, rng)
        if change is not None and registration(world, mutations.apply_all(world, (change,)), (change,))[0]:
            queue.append(change)
            world = mutations.apply_all(world, (change,))
    if not queue:
        pytest.skip("no structural change in this world")
    await env.change((queue.pop(0),))

    async def between_read_and_write() -> None:
        await audit_both(env, seen, "mid-write")
        if queue:
            await env.change((queue.pop(0),))
            await audit_both(env, seen, "committed mid-write")

    index = env.vdb.record_index()
    env.before_write = between_read_and_write
    if isinstance(index, InMemoryRecordIndex):
        index.before_write = between_read_and_write
    try:
        while True:
            await env.settle()
            if not queue:
                break
            await env.change((queue.pop(0),))
    finally:
        env.before_write = None
        if isinstance(index, InMemoryRecordIndex):
            index.before_write = None
    await audit_both(env, seen, "settled")
    assert seen.clean(), (name, seed, seen.summary())


async def _after_change_without_index_rewrite(monkeypatch: pytest.MonkeyPatch, name: str) -> tuple[Env, ParityLog]:
    async def skipped(self: Any, org: str, connector: str, ids: Any) -> Any:
        from app.modules.record_index.scope_target import StampCount

        return StampCount()

    env, seen = await make(name), ParityLog()
    monkeypatch.setattr(ScopeRewriteJob, "stamp_index", skipped)
    for change in structural(env.world):
        await env.change((change,))
        await env.settle()
        await audit_both(env, seen, f"{change.kind}: settled, documents not rewritten")
    return env, seen


@pytest.mark.parametrize("name", ["golden/confluence_hr", "golden/sharepoint_tree"])
async def test_positive_control_a_rewrite_that_skips_the_record_index_is_caught(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _, seen = await _after_change_without_index_rewrite(monkeypatch, name)
    assert seen.leaks or seen.missing, seen.summary()


@pytest.mark.parametrize("name", ["golden/confluence_hr", "golden/sharepoint_tree"])
async def test_positive_control_stamps_read_while_not_current_are_caught(name: str) -> None:
    seen = ParityLog()
    for change in structural(W.world(name)):
        env = await make(name)
        await env.change((change,))
        for app in env.apps:      # read as if the connector were current: the old stamps decide while the rewrite is pending
            env.graph.app_docs[app]["scopeBackfillStructureGeneration"] = env.graph.app_docs[app].get("scopeProjectionGeneration")
            env.graph.app_docs[app]["scopeProjectionPendingRoots"] = None
        await index_audit(env, seen, served=True, state=f"{change.kind}: not current, read as current")
    assert seen.leaks or seen.missing, seen.summary()

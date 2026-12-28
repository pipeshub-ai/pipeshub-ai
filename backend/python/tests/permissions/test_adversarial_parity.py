# ruff: noqa: ANN401
"""Adversarial worlds for permission stamps, held to the oracle on the record index and the points: deep trees, moves of deep subtrees, group
membership changes, direct shares, an app-level (KB) grant, a deleted parent, and concurrent syncs, rewrites and the full pass with revokes
committing between a job's read and its write."""

from __future__ import annotations

import asyncio
import random
from typing import Any

import pytest

from app.core import org_context as oc
from app.services.vector_db.membership import sync_vector_membership
from app.services.vector_db.scope_backfill import ConnectorBusy
from app.services.vector_db.scope_rewrite import ScopeRewriteJob
from tests.support.in_memory_record_index import InMemoryRecordIndex

from .index_parity import ParityLog, index_audit
from .model import Mutation as M
from .model import Node, Parent, WorldBuilder
from .rewrite_kit import Env, FencedMemoryVectorDB, Log, advancing_clock, log
from .stamp_world import ORG

pytestmark = pytest.mark.timeout(600)
DEPTH = 9


class IndexedDB(FencedMemoryVectorDB):
    def __init__(self) -> None:
        super().__init__()
        self.index = InMemoryRecordIndex()

    def record_index(self) -> InMemoryRecordIndex:
        return self.index


def deep_drive():  # noqa: ANN201
    b = WorldBuilder()
    for p in ("ann", "bob", "cat", "dan", "eve"):
        b.principal(p)
    for g in ("g:team", "g:other"):
        b.principal(g, "group")
    b.node(Node("app", "app", app_type="GOOGLE_DRIVE"))
    for sd in ("sdrive:X", "sdrive:Y"):
        b.node(Node(sd, "group", connector="app", rule="OPEN", parents=(Parent("app"),), belongs=("app",)))
    prev = "sdrive:X"
    for i in range(1, DEPTH + 1):
        f = f"f{i}"
        b.node(Node(f, "record", connector="app", rule="OPEN", parents=(Parent(prev),), inherits=(prev,), belongs=("sdrive:X",)))
        b.node(Node(f"d{i}", "record", connector="app", rule="OPEN", parents=(Parent(f),), inherits=(f,), belongs=("sdrive:X",)))
        prev = f
    b.node(Node("y1", "record", connector="app", rule="OPEN", parents=(Parent("sdrive:Y"),), inherits=("sdrive:Y",), belongs=("sdrive:Y",)))
    b.node(Node("yd", "record", connector="app", rule="OPEN", parents=(Parent("y1"),), inherits=("y1",), belongs=("sdrive:Y",)))
    b.grant("g:team", "sdrive:X")
    b.grant("g:other", "sdrive:Y")
    b.grant("ann", "f5")      # a direct share of a deep folder
    b.grant("eve", "d8")      # a direct share of one file
    b.member("bob", "g:team")
    b.member("cat", "g:other")
    b.member("dan", "g:team")
    for u in ("ann", "bob", "cat", "dan", "eve"):
        b.gate(u, "app")
    return b.build()


def deep_kb():  # noqa: ANN201
    b = WorldBuilder()
    for p in ("ann", "bob", "cat"):
        b.principal(p)
    b.node(Node("kb", "app", app_type="KB", model="APP_LEVEL"))
    prev = "kb"
    for i in range(1, 7):
        b.node(Node(f"k{i}", "record", connector="kb", parents=(Parent(prev),), inherits=(prev,), belongs=("kb",)))
        prev = f"k{i}"
    b.gate("ann", "kb")
    b.gate("bob", "kb")
    b.grant("cat", "k4")
    return b.build()


async def make(world: Any) -> Env:
    return await Env.make(world, IndexedDB())


async def commit(env: Env, muts: tuple[M, ...]) -> None:
    """The sync transaction commits: the graph changes and its roots are registered (a deleted record is one, `rewrite_kit.registration`)."""
    await env.change(muts)


async def audit_all(env: Env, seen: ParityLog, pts: Log, state: str, *, exact: bool = True) -> None:
    await index_audit(env, seen, served=True, state=f"{state}/served")
    await index_audit(env, seen, served=False, state=f"{state}/hidden")
    await env.audit(pts, exact=exact)


def clean(seen: ParityLog, pts: Log) -> bool:
    return seen.clean() and not pts.leaks and not pts.pending_admits and not pts.inexact


DRIVE_CHANGES = [
    (M("moved", "f3", ref="y1", value="sdrive:Y"),),                     # a deep subtree moved to another drive
    (M("moved", "f7", ref="f1"),),                                      # moved up inside the tree
    (M("member_removed", "g:team", ref="bob"),),                        # group membership revoked
    (M("member_added", "g:other", ref="bob"),),
    (M("grant_removed", "f5", ref="ann"),),                             # direct share revoked
    (M("grant_removed", "d8", ref="eve"),),
    (M("grant_added", "d9", ref="cat"),),                               # direct share granted deep
    (M("deleted", "f2"),),                                              # a deleted parent
    (M("inherit_set", "f6", ref="f5", value="false"),),                 # inheritance broken deep
    (M("rule_set", "f4", value="RESTRICTED"),),
    (M("grant_removed", "sdrive:X", ref="g:team"),),                    # container grant revoked
    (M("gate_withdrawn", "dan", ref="app"),),                           # app gate revoked
    (M("user_removed", "ann"),),
]

KB_CHANGES = [
    (M("gate_withdrawn", "bob", ref="kb"),),                            # app-level grant revoked
    (M("grant_removed", "k4", ref="cat"),),
    (M("deleted", "k2"),),
    (M("moved", "k5", ref="k1"),),
    (M("rule_set", "k3", value="RESTRICTED"),),
]


@pytest.mark.parametrize(("world", "change"), [("drive", c) for c in DRIVE_CHANGES] + [("kb", c) for c in KB_CHANGES],
                         ids=lambda x: x if isinstance(x, str) else f"{x[0].kind}:{x[0].node}")
async def test_each_change_keeps_parity_committed_and_settled(world: str, change: tuple[M, ...]) -> None:
    env = await make(deep_drive() if world == "drive" else deep_kb())
    seen, pts = ParityLog(), Log()
    await audit_all(env, seen, pts, "settled")
    assert clean(seen, pts), (seen.summary(), pts.leaks[:3], pts.inexact[:3])
    await commit(env, change)
    await audit_all(env, seen, pts, "committed", exact=False)
    await env.settle()
    await env.backfill.run_connector(ORG, env.apps[0], restart=True)
    await audit_all(env, seen, pts, "settled after")
    assert clean(seen, pts), (seen.summary(), pts.leaks[:3], pts.pending_admits[:3], pts.inexact[:3])
    assert not await env.problems()
    env.close()


def _revoke_heavy(world: Any, rng: random.Random) -> M | None:
    from .rewrite_kit import random_change

    kind = rng.choice(["structural", "member_removed", "member_added", "grant_removed", "grant_added", "deleted"])
    if kind == "structural":
        return random_change(world, rng)
    if kind == "member_removed" and world.memberships:
        m = rng.choice(world.memberships)
        return M("member_removed", m.group, ref=m.member)
    if kind == "member_added":
        groups = [p.id for p in world.principals if p.kind == "group"]
        return M("member_added", rng.choice(groups), ref=rng.choice(world.users())) if groups else None
    if kind == "grant_removed" and world.grants:
        g = rng.choice(world.grants)
        return M("grant_removed", g.node, ref=g.grantee)
    recs = [n for n in world.nodes if n.kind == "record" and not n.deleted]
    if kind == "grant_added" and recs:
        return M("grant_added", rng.choice(recs).id, ref=rng.choice(world.users()))
    if kind == "deleted" and recs:
        return M("deleted", rng.choice(recs).id)
    return None


@pytest.mark.parametrize("seed", range(8))
async def test_concurrent_syncs_rewrites_and_full_pass_with_revokes_mid_write(seed: int) -> None:
    rng = random.Random(1000 + seed)
    env = await make(deep_drive() if seed % 2 == 0 else deep_kb())
    seen, pts = ParityLog(), Log()
    queue: list[M] = []
    w = env.world
    for _ in range(8):
        c = _revoke_heavy(w, rng)
        if c is None:
            continue
        try:
            from . import mutations
            w = mutations.apply_all(w, (c,))
        except Exception:
            continue
        queue.append(c)
    lock = asyncio.Lock()

    async def between() -> None:
        async with lock:
            await index_audit(env, seen, served=True, state="mid")
            await env.audit(pts, exact=False)
            if queue and rng.random() < 0.5:
                await commit(env, (queue.pop(0),))

    env.before_write = between
    env.vdb.index.before_write = between
    job2 = ScopeRewriteJob(env.graph, env.vdb, env.loaded.locator, settle_seconds=0.2, clock=advancing_clock())
    try:
        with oc.for_org(ORG, job="adversarial-live"):
            for _ in range(4):
                if queue:
                    await commit(env, (queue.pop(0),))
                outcomes = await asyncio.gather(
                    *(env.job.run_connector(ORG, a) for a in env.apps),
                    *(job2.run_connector(ORG, a) for a in env.apps),
                    *(env.backfill.run_connector(ORG, a, restart=True) for a in env.apps),
                    *(sync_vector_membership(env.vdb, env.loaded.locator, env.graph, v, log) for v in env.loaded.records),
                    return_exceptions=True,
                )
                # Gathered so that one worker's failure does not cancel the others mid-write; a failure is still a failure. Only the
                # back-fill's refusal of a connector another worker holds is contention, not an error.
                unexpected = [o for o in outcomes if isinstance(o, BaseException) and not isinstance(o, ConnectorBusy)]
                assert not unexpected, (seed, [f"{type(o).__name__}: {o}" for o in unexpected[:3]])
    finally:
        env.before_write = None
        env.vdb.index.before_write = None
    while queue:
        await commit(env, (queue.pop(0),))
    await env.settle()
    for a in env.apps:
        await env.backfill.run_connector(ORG, a, restart=True)
    await audit_all(env, seen, pts, "settled")
    assert clean(seen, pts), (seed, seen.summary(), pts.leaks[:3], pts.pending_admits[:3], pts.inexact[:3])
    env.close()


def belongs_chain(top_deleted: bool = False):  # noqa: ANN201
    """Record groups chained 5 deep by BELONGS_TO only (no hierarchy edge between them): the step's frontier must follow `groups`."""
    b = WorldBuilder()
    for p in ("ann", "bob"):
        b.principal(p)
    b.node(Node("app", "app", app_type="CONFLUENCE"))
    b.node(Node("G5", "group", connector="app", rule="OPEN", parents=(Parent("app"),), belongs=("app",), deleted=top_deleted))
    for i in (4, 3, 2, 1):
        b.node(Node(f"G{i}", "group", connector="app", rule="OPEN", belongs=(f"G{i + 1}",)))
    b.node(Node("page", "record", connector="app", rule="OPEN", parents=(Parent("G1"),), inherits=("G1",), belongs=("G1",)))
    b.grant("ann", "G5")
    b.grant("bob", "G1")
    b.gate("ann", "app")
    b.gate("bob", "app")
    return b.build()


class _NodesOnly:
    def __init__(self, g: Any) -> None:
        self._g = g

    async def app(self, org: str, app: str) -> Any:
        return await self._g.app(org, app)

    async def nodes(self, org: str, ids: Any) -> Any:
        return await self._g.nodes(org, ids)


@pytest.mark.parametrize("top_deleted", [False, True])
async def test_a_group_chain_deeper_than_one_step_by_belongs_only(top_deleted: bool) -> None:
    from app.services.permissions.projector import ScopeProjector

    from .stamp_world import stamp_graph

    world = belongs_chain(top_deleted)
    g = stamp_graph(world, "", org=ORG)
    step = await ScopeProjector(g).project(ORG, "app", ["page"])
    walk = await ScopeProjector(_NodesOnly(g)).project(ORG, "app", ["page"])
    assert (step["page"].fields, step["page"].refused, step["page"].roots) == (walk["page"].fields, walk["page"].refused, walk["page"].roots)
    env = await make(world)
    seen, pts = ParityLog(), Log()
    await audit_all(env, seen, pts, "settled")
    assert clean(seen, pts), (seen.summary(), pts.leaks[:3], pts.inexact[:3])
    env.close()


async def test_a_rewrite_whose_documents_end_stale_keeps_its_root_pending() -> None:
    """The handoff's claim: "the root stays pending if a document ends stale". Fenced writes never land here (only the marker does)."""
    from app.services.vector_db.record_index import WriteOutcome

    env = await make(deep_drive())
    idx = env.vdb.index
    real = idx.write_scope

    async def only_marker(org_id: str, payloads: Any, *, fence: int | None) -> WriteOutcome:
        if fence is None:
            return await real(org_id, payloads, fence=fence)
        return WriteOutcome(completed=True, written=0, status="completed")

    idx.write_scope = only_marker
    await commit(env, (M("moved", "f3", ref="y1", value="sdrive:Y"),))
    assert env.pending("app")
    from app.services.vector_db.scope_rewrite import RewriteIncomplete

    for a in env.apps:
        with pytest.raises(RewriteIncomplete):
            await env.job.run_connector(ORG, a)
    assert env.pending("app"), "the root was released though record index documents were left on the stale marker"
    env.close()


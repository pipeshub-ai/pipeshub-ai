"""The root browse's facts are kept per kg epoch (``grant_marks.root_facts``, ``kg.read.ROOT_FACTS_KEPT``): the rows behind the grants a root judges, its judges' rows, nothing of
a viewer (which rows a group hides is decided per request, row by row, never kept). Its judges' classes are judged from the connector's kept class index (``kg.read.CLASSES_KEPT``) when it holds them. For many viewers, by id and by kg key, a root lists the same rows whatever the process keeps (nothing, part, all); after every kind of
write it lists what a process that keeps nothing lists; a grant or a membership changes the answer without moving the epoch; a unit of an older epoch neither keeps nor uses
facts; the cap and the checks that turn kg's judging off hold."""
from __future__ import annotations

import dataclasses
import os
import random
from collections import Counter
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from app import platform_events
from app.services.graph_db.postgres import kh_browse
from app.services.graph_db.postgres.kg import grant_marks
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.drainer import drain_org

from .pg_support import new_org, statements
from .test_kg_derivation import ctx, edge
from .test_kg_grant_marks import _flag, _rec, _shown
from .test_kg_read import _admin, flip

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

VIEWERS = [f"u{i:02d}" for i in range(56)]
FOLDERS = [f"f{i}" for i in range(8)]
FILES = [f"k{i:02d}" for i in range(40)]
# every kind of judge the root decides: open and closed groups, a group that hides, one that carries access only, a placeholder folder, a deleted one, a fenced one, an id
# held in two collections, another connector's App (a connector node), and files of two parents and of no group
ODD = ["kp", "kd", "kf", "ks", "kx", "kh", "kz", "kn", "kc", "kw"]
# viewers whose roots the link writes change (neither holds g2): u51's kc is opened by f1 until that link goes; u54's k20 is a chain-top until it is linked under f6
FIXED = {"u51": ["f1", "kc"], "u54": ["f6", "k20"]}


async def _world(p, db, org: str) -> None:
    """app1 (a drive) with g1 (open to team1, the even viewers'), g2 (closed), gh (hides its children) and ga (carries access only); app2 another drive, gated to the
    viewers divisible by 3. In g2 folders f0-f7 of five files each, a placeholder folder fp, a folder fd (deleted later), ff (fenced later) and fs (a record group's id too).
    kx hangs from app2's App, kh from gh's folder fh, kz from ga, kn is of no group, kc has two parents (f0 and f1), kw is in g1 too. Each viewer holds a fixed random share of
    the files, a few folders, and some of them g2."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": a, "name": a, "type": "DRIVE", "orgId": org} for a in ("app1", "app2")], "apps")
        await p.batch_upsert_nodes([{"_key": org, "name": "Org"}], "organizations")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "g1", "connectorId": "app1", "orgId": org}, {"_key": "g2", "groupName": "g2", "connectorId": "app1", "orgId": org},
                                    {"_key": "gh", "groupName": "gh", "connectorId": "app1", "orgId": org, "hideChildren": True},
                                    {"_key": "ga", "groupName": "ga", "connectorId": "app1", "orgId": org, "accessOnly": True},
                                    {"_key": "fs", "groupName": "fs", "connectorId": "app1", "orgId": org}], "recordGroups")
        folders = [*FOLDERS, "fp", "fd", "ff", "fs", "fh"]
        await p.batch_upsert_nodes([*(_rec(org, f, folder=True) for f in folders if f != "fp"), _rec(org, "fp", folder=True, isPlaceholder=True),
                                    *(_rec(org, k) for k in [*FILES, *ODD])], "records")
        tree = [("app1", "apps", "g1", "recordGroups"), ("app1", "apps", "g2", "recordGroups"), ("app1", "apps", "gh", "recordGroups"),
                ("app2", "apps", "kx", "records"), ("ga", "recordGroups", "kz", "records"), ("gh", "recordGroups", "fh", "records"), ("fh", "records", "kh", "records"),
                *(("g2", "recordGroups", f, "records") for f in folders if f != "fh"),
                *((FOLDERS[i // 5], "records", k, "records") for i, k in enumerate(FILES)),
                *((f, "records", k, "records") for f, k in (("fp", "kp"), ("fd", "kd"), ("ff", "kf"), ("fs", "ks"), ("f0", "kc"), ("f2", "kn"), ("f3", "kw")))]
        await p.batch_create_edges([*(edge(*t, relationshipType="PARENT_CHILD") for t in tree), edge("f1", "records", "kc", "records", relationshipType="ATTACHMENT")],
                                   "nodeRelations")
        groups = {**dict.fromkeys([*folders, *FILES, *ODD], "g2"), "fh": "gh", "kh": "gh", "kz": "ga"}
        del groups["kn"]
        await p.batch_create_edges([*(edge(k, "records", g, "recordGroups") for k, g in groups.items()), edge("kw", "records", "g1", "recordGroups"),
                                    *(edge(g, "recordGroups", "app1", "apps") for g in ("g1", "g2", "gh", "ga")),
                                    *(edge(u, "users", org, "organizations") for u in VIEWERS)], "belongsTo")
        await p.batch_upsert_nodes([{"_key": u, "orgId": org, "email": f"{u}@example.com"} for u in VIEWERS], "users")
        await p.batch_upsert_nodes([{"_key": "team1", "orgId": org}], "teams")
        grants = []
        for n, u in enumerate(VIEWERS):
            rng = random.Random(n)
            held = rng.sample([*FILES, *ODD], 12) + rng.sample([*FOLDERS, "fp", "fd", "ff", "fs"], 2) + FIXED.get(u, [])
            grants += [edge(u, "users", k, "records", type="USER", role="READER") for k in held]
            if n % 5 == 0:
                grants.append(edge(u, "users", "g2", "recordGroups", type="USER", role="READER"))
        await p.batch_create_edges([*(edge(u, "users", "team1", "teams", type="USER") for u in VIEWERS[::2]),
                                    edge("team1", "teams", "g1", "recordGroups", type="TEAM", role="READER"), *grants], "permission")
        await p.batch_create_edges([*(edge(u, "users", "app1", "apps") for u in VIEWERS), *(edge(u, "users", "app2", "apps") for u in VIEWERS[::3])], "userAppRelation")
    assert (await flip(db, org))[0] == 2
    await _flag(org, "fd", "true")
    await drain_org(db, org)
    await _admin("UPDATE kg.records SET fence_job = 1 WHERE org_id = $1 AND coll = 3 AND id = 'ff'", org)


async def _root(p, org: str, user: str, *, by_key: bool, ungated: tuple[str, ...] = ()) -> tuple:
    """The viewer's root (rows, arrows, counts), from its grants as ids or from kg's own grants (kg keys); ``ungated``: connectors the request is not gated to."""
    with ctx(org):
        acc = await p.get_knowledge_hub_access_v3(user, org)
        return _shown(await p.get_knowledge_hub_connector_page_v3("app1", org, limit=100, flatten=False, start_id="app1", start_type="app", grantee_ids=acc["grantee_ids"],
                                                                   gated_app_ids=[g for g in acc["gated_app_ids"] if g not in ungated], grants_by_connector=None if by_key else acc["by_connector"], user_key=user))


async def _roots(p, org: str, users: list[str] = VIEWERS, **kw: Any) -> dict[tuple[str, bool], tuple]:  # noqa: ANN401
    return {(u, k): await _root(p, org, u, by_key=k, **kw) for u in users for k in (False, True)}


async def _uncached(p, org: str, monkeypatch, users: list[str] = VIEWERS, **kw: Any) -> dict[tuple[str, bool], tuple]:  # noqa: ANN401
    """What a process that keeps no root facts and no class index lists (each read in full, the judges' classes by id)."""
    with monkeypatch.context() as m:
        m.setattr(kg_read, "ROOT_FACTS_MAX", 0)
        m.setattr(kg_read, "ROOT_FACTS_KEPT", kg_read._root_facts_kept())
        m.setattr(kg_read, "ROOT_SEEN", {})
        m.setattr(kg_read, "CLASS_CACHE_MAX", 0)
        m.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
        return await _roots(p, org, users, **kw)


@pytest.fixture
def counted(monkeypatch) -> Iterator[Counter]:
    """The root facts counter by result, and every validation's differences under ``differ``, with PG_KG_ROOT_FACTS_VALIDATE=1: every kept fact used is read again, and every
    class verdict of the kept index is judged again from the classes read by id. ``indexed``: the roots whose judges a kept class index judged."""
    seen: Counter = Counter()

    def count(_name: str, payload: Any) -> None:  # noqa: ANN401
        seen[payload["result"]] += payload["count"]
    unsubscribe = platform_events.on("knowledge_graph.root_facts.looked_up", count)
    monkeypatch.setenv("PG_KG_ROOT_FACTS_VALIDATE", "1")
    real = grant_marks._validate

    async def validate(*a: Any) -> int:  # noqa: ANN401
        seen["validated"] += 1
        return await real(*a)
    monkeypatch.setattr(grant_marks, "_validate", validate)
    decide = grant_marks.decide_sks

    async def decide_sks(*a: Any, **kw: Any) -> Any:  # noqa: ANN401
        seen["indexed"] += kw.get("classes") is not None
        return await decide(*a, **kw)
    monkeypatch.setattr(grant_marks, "decide_sks", decide_sks)
    yield seen
    unsubscribe()


async def _epoch(db, org: str) -> int:
    with ctx(org):
        return await db.run(lambda tx: tx.fetchval(kg_read.EPOCH, org))


async def test_every_viewers_root_is_the_same_cold_partly_and_fully_warm(pg_db, monkeypatch, counted) -> None:
    """56 viewers, by id and by kg key: the root a process with nothing kept lists, one that keeps the facts of half the viewers (their second browse at the epoch keeps
    them), and one that keeps everyone's. Every kept fact used is read again in the same snapshot and none differs."""
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)
    want = await _uncached(p, org, monkeypatch)
    assert sum(len(v[0]) for v in want.values()) > 3 * len(want), "the viewers' roots list chain-tops"
    assert len({repr(v) for v in want.values()}) > 20, "the viewers see different roots"
    counted.clear()
    # cold: the first browse at the epoch keeps nothing, of its groups or of the rest; the second keeps its groups', and the rest with them
    assert await _roots(p, org) == want
    assert counted["miss"] == 3 and kg_read.ROOT_FACTS_KEPT.by_key, counted
    kg_read.ROOT_FACTS_KEPT.by_key.clear()
    half = VIEWERS[: len(VIEWERS) // 2]
    await _roots(p, org, half)
    assert await _roots(p, org) == want                                                  # partly warm
    assert counted["partial"] > 0 and counted["hit"] > 0, counted
    hits = counted["hit"]
    assert await _roots(p, org) == want                                                  # fully warm
    assert counted["hit"] - hits == 2 * len(want), counted                               # each root's groups, then the rest
    assert counted["validated"] > len(want) and counted["differ"] == 0, counted
    assert counted["indexed"] > len(want), counted                                       # the kept class index judged the warm roots' classes
    assert counted["full"] == 0


async def test_a_kept_fact_that_differs_from_the_rows_is_counted_by_the_check(pg_db, monkeypatch, counted) -> None:
    """The check itself: a kept judge whose fact no longer matches kg's rows (planted here) is found and counted."""
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)
    await _roots(p, org, VIEWERS[:2])
    await _roots(p, org, VIEWERS[:2])
    (key, (epoch, facts)), = kg_read.ROOT_FACTS_KEPT.by_key.items()
    sk, fact = next((sk, f) for sk, f in facts.judges.items() if f is not None and f.verdict == grant_marks.CLASS)
    kg_read.ROOT_FACTS_KEPT.by_key[key] = (epoch, grant_marks.RootFacts(facts.chains, {**facts.judges, sk: fact._replace(verdict=grant_marks.DENY)}))
    await _roots(p, org, VIEWERS[:2])
    assert counted["differ"] >= 1, counted


async def test_a_kept_class_index_that_judges_otherwise_is_counted_by_the_check(pg_db, monkeypatch, counted) -> None:
    """The class check: a kept index of the judges' classes that meets no clause (planted here) denies the judges the classes read by id admit, and each one is counted."""
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)
    await _roots(p, org)
    await _roots(p, org)
    assert counted["differ"] == 0 and counted["indexed"], counted
    (key, (epoch, facts)), = kg_read.ROOT_FACTS_KEPT.by_key.items()
    assert facts.classes is not None and facts.classes.ids
    kg_read.ROOT_FACTS_KEPT.by_key[key] = (epoch, dataclasses.replace(facts, classes=dataclasses.replace(facts.classes, always=(), anchors={})))
    await _roots(p, org)
    assert counted["differ"] >= 1, counted


async def _move(p, org: str) -> None:
    with ctx(org):
        await p.delete_edge("f0", "records", "k00", "records", "nodeRelations")
        await p.batch_create_edges([edge("f5", "records", "k00", "records", relationshipType="PARENT_CHILD")], "nodeRelations")


async def _link_added(p, org: str) -> None:
    with ctx(org):
        await p.batch_create_edges([edge("f6", "records", "k20", "records", relationshipType="ATTACHMENT")], "nodeRelations")


async def _link_removed(p, org: str) -> None:
    with ctx(org):
        await p.delete_edge("f1", "records", "kc", "records", "nodeRelations")


async def _deleted(p, org: str) -> None:
    await _flag(org, "f4", "true")


async def _restored(p, org: str) -> None:
    await _flag(org, "fd", "false")


async def _open_folder(p, org: str) -> None:
    """f6 opens to the whole org: its class is restamped."""
    with ctx(org):
        await p.batch_create_edges([edge(org, "organizations", "f6", "records", type="ORG", role="READER")], "permission")


async def _unhidden(p, org: str) -> None:
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "gh", "groupName": "gh", "connectorId": "app1", "orgId": org, "hideChildren": False}], "recordGroups")


async def _fence_lifted(p, org: str) -> None:
    await _admin("UPDATE kg.records SET fence_job = NULL WHERE org_id = $1 AND coll = 3 AND id = 'ff'", org)


# Each writes kg.records or kg.links once projected, so the epoch moves and the kept facts are read again.
WRITES = {"record_moved": _move, "link_added": _link_added, "link_removed": _link_removed, "record_deleted": _deleted, "record_restored": _restored,
          "class_restamped": _open_folder, "hider_changed": _unhidden, "fence_lifted": _fence_lifted}


@pytest.mark.parametrize("write", sorted(WRITES))
async def test_after_every_write_the_root_is_what_a_process_that_keeps_nothing_lists(pg_db, monkeypatch, counted, write) -> None:
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)
    users = [*VIEWERS[:10], "u51", "u54"]
    await _roots(p, org, users)
    before = await _roots(p, org, users)
    e0 = await _epoch(pg_db, org)
    await WRITES[write](p, org)
    await drain_org(pg_db, org)
    assert await _epoch(pg_db, org) > e0
    after = await _roots(p, org, users)
    assert after == await _roots(p, org, users) == await _uncached(p, org, monkeypatch, users)
    if write != "fence_lifted":      # a fenced judge is the check's, which answers as kg does once the fence goes
        assert after != before, "the write changes some viewer's root"
    assert counted["differ"] == 0, counted


def _sk(con_rows, key: str) -> int:
    return next(r["sk"] for r in con_rows if r["id"] == key)


# Rows of kg.scope_members and kg.principal_closure: no write mark counts them, so the epoch stays and the kept facts answer; the viewer's grants are read per request.
@pytest.mark.parametrize("change", ["grant_removed", "grant_added", "membership_removed", "membership_added"])
async def test_a_grant_or_membership_changes_the_root_without_moving_the_epoch(pg_db, monkeypatch, counted, change) -> None:
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        keys = await con.fetch("SELECT id, sk FROM kg.node_keys WHERE org_id = $1", org)
        u = "u00" if change.startswith("membership") else "u02"      # both in team1 (g1); u00 holds g2, u02 does not
        if change.startswith("grant"):
            # a chain-top of u02's root, by the grant on it
            node = next(i for i, _ in (await _root(p, org, u, by_key=True))[0] if i.startswith("k"))
            row = await con.fetchrow("SELECT * FROM kg.scope_members WHERE org_id = $1 AND principal_sk = $2 AND node_sk = $3", org, _sk(keys, u), _sk(keys, node))
            undo = ("DELETE FROM kg.scope_members WHERE org_id = $1 AND principal_sk = $2 AND node_sk = $3", (org, _sk(keys, u), _sk(keys, node)))
        else:
            row = await con.fetchrow("SELECT * FROM kg.principal_closure WHERE org_id = $1 AND user_sk = $2 AND principal_sk = $3", org, _sk(keys, u), _sk(keys, "team1"))
            undo = ("DELETE FROM kg.principal_closure WHERE org_id = $1 AND user_sk = $2 AND principal_sk = $3", (org, _sk(keys, u), _sk(keys, "team1")))
        assert row is not None
        redo = (f"INSERT INTO kg.{'scope_members' if change.startswith('grant') else 'principal_closure'} ({', '.join(row.keys())}) "
                f"VALUES ({', '.join(f'${i + 1}' for i in range(len(row)))})", tuple(row.values()))
        if change.endswith("added"):
            await con.execute(undo[0], *undo[1])
        await _root(p, org, u, by_key=True)
        before = await _root(p, org, u, by_key=True)
        e0 = await _epoch(pg_db, org)
        sql, args = undo if change.endswith("removed") else redo
        await con.execute(sql, *args)
        assert await _epoch(pg_db, org) == e0
        used = counted["hit"] + counted["partial"]
        after = await _root(p, org, u, by_key=True)
        # the kept facts answered (a grant added may name a judge none of them holds), for the groups and for the rest, and match the rows
        assert counted["hit"] + counted["partial"] == used + 2 and counted["differ"] == 0, counted
        assert after != before
        assert after == (await _uncached(p, org, monkeypatch, [u]))[(u, True)]
    finally:
        await con.close()


@pytest.mark.parametrize("mode", ["off", "ungated"])
async def test_a_connector_turned_off_or_ungated_moves_no_epoch_and_is_judged_per_request(pg_db, monkeypatch, counted, mode) -> None:
    """kx's judge is app2's App: admitted for a viewer gated to app2, denied for a request that is not; with app2 off (not served), the access check decides it. Neither moves
    the epoch, and the kept facts answer both."""
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)
    users = [u for u in VIEWERS if u in VIEWERS[::3]][:8]
    await _roots(p, org, users)
    before = await _roots(p, org, users)
    e0 = await _epoch(pg_db, org)
    if mode == "off":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk = (SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app2')",
                     org)
    ungated = ("app2",) if mode == "ungated" else ()
    assert await _epoch(pg_db, org) == e0
    hits = counted["hit"]
    after = await _roots(p, org, users, ungated=ungated)
    assert counted["hit"] == hits + 2 * 2 * len(users) and counted["differ"] == 0, counted      # by id and by kg key, the groups and the rest
    assert after == await _uncached(p, org, monkeypatch, users, ungated=ungated)
    if mode == "ungated":
        assert after != before


async def test_a_unit_of_an_older_epoch_neither_keeps_nor_uses_facts_and_a_newer_one_drops_them(pg_db) -> None:
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)

    async def facts(epoch_shift: int) -> grant_marks.RootFacts:
        async def go(tx) -> grant_marks.RootFacts:
            app_sk = await tx.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
            slow = [r["sk"] for r in await tx.fetch("SELECT sk FROM kg.records WHERE org_id = $1 AND app_sk = $2 AND coll = 3 AND NOT folder", org, app_sk)]
            epoch = await tx.fetchval(kg_read.EPOCH, org) + epoch_shift
            return (await grant_marks.root_facts(tx, org, app_sk, epoch, slow, set()))[0]
        with ctx(org):
            return await pg_db.run(go, isolation="repeatable_read")
    first = await facts(0)
    assert not kg_read.ROOT_FACTS_KEPT.by_key                       # the first read at an epoch keeps nothing
    assert await facts(0) == first and len(kg_read.ROOT_FACTS_KEPT.by_key) == 1     # the second keeps
    (key, (epoch, kept)), = kg_read.ROOT_FACTS_KEPT.by_key.items()
    assert kept == first and kept.chains and kept.judges
    await facts(-1)                                                 # older: not used, and the kept epoch's facts stay
    assert kg_read.ROOT_FACTS_KEPT.by_key[key] == (epoch, kept)
    planted = grant_marks.RootFacts({}, {})
    kg_read.ROOT_FACTS_KEPT.by_key[key] = (epoch, planted)
    assert (await facts(-1)).chains != planted.chains               # an older unit reads its own
    await facts(1)                                                  # newer: the older epoch's facts go, and its first read keeps nothing
    assert key not in kg_read.ROOT_FACTS_KEPT.by_key


async def test_past_the_cap_nothing_more_is_kept_and_the_roots_are_the_same(pg_db, monkeypatch, counted) -> None:
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)
    users = VIEWERS[:10]
    want = await _uncached(p, org, monkeypatch, users)
    monkeypatch.setattr(kg_read, "ROOT_FACTS_MAX", 40)
    assert await _roots(p, org, users) == want and await _roots(p, org, users) == want
    assert counted["full"] > 0, counted
    assert kg_read.ROOT_FACTS_KEPT.used <= 40


async def test_a_warm_root_reads_none_of_the_rows_behind_its_judging(pg_db, monkeypatch) -> None:
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)
    for _ in range(2):
        await _roots(p, org, ["u01"])

    async def by_id(*a: Any) -> Any:  # noqa: ANN401
        raise AssertionError("a judge's class read by id")
    monkeypatch.setattr(grant_marks, "_by_classes", by_id)      # the judges' classes come from the kept index
    for by_key in (False, True):
        with statements(monkeypatch) as seen:
            await _root(p, org, "u01", by_key=by_key)
        assert not {s for s in ("kg.root_judges", "kg.root_judge_shared_ids", "kg.root_judge_apps", "kg.chain_by_sk", "kg.root_chain") if seen[s]}, dict(seen)
        # grants given as ids: the marked grants left to list are mapped per request; kg's own grants never are
        assert seen["kg.keys_of"] == (0 if by_key else 1), dict(seen)


@pytest.mark.parametrize("why", ["callers_transaction", "probe", "system"])
async def test_a_root_kg_does_not_judge_never_touches_the_kept_facts(pg_db, monkeypatch, why) -> None:
    """A caller's own transaction (not one snapshot), a probe and the system role: the access check judges, and the facts are neither read nor kept."""
    p, org = pg_db_provider(pg_db), new_org()
    await _world(p, pg_db, org)
    want = await _root(p, org, "u01", by_key=False)
    touched: list[bool] = []
    kept = kg_read.ROOT_FACTS_KEPT      # this test's own keeper (the autouse fixture's): it must stay in place for the whole browse

    async def no_facts(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        touched.append(True)
        raise AssertionError("root facts read")
    monkeypatch.setattr(grant_marks, "root_facts", no_facts)
    if why == "callers_transaction":
        with ctx(org):
            acc = await p.get_knowledge_hub_access_v3("u01", org)
            tid = await p.begin_transaction([], [])
            try:
                got = _shown(await p.get_knowledge_hub_connector_page_v3("app1", org, limit=100, flatten=False, start_id="app1", start_type="app", transaction=tid,
                                                                          grantee_ids=acc["grantee_ids"], gated_app_ids=acc["gated_app_ids"], grants_by_connector=acc["by_connector"],
                                                                          user_key="u01"))
            finally:
                await p.rollback_transaction(tid)
        assert got == want
    else:
        asked: list[str] = []

        def spied(name: str) -> Any:  # noqa: ANN401
            real = getattr(kh_browse.KhBrowseMixin, name)

            async def spy(self, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
                asked.append(name)
                *head, access, transaction = args
                if why == "probe":
                    checked = type(self).check_access

                    class _None:
                        node_ids = frozenset()

                    async def check(*a: Any, **k: Any) -> Any:  # noqa: ANN401
                        return _None()
                    monkeypatch.setattr(type(self), "check_access", check)
                    try:
                        return await real(self, *head, {**access, "probe": True}, transaction, **kw)
                    finally:
                        monkeypatch.setattr(type(self), "check_access", checked)

                class _System:
                    kind = "system"
                with monkeypatch.context() as m:      # only this patch ends with the call: the fixtures' patches stay for the rest of the browse
                    m.setattr(kh_browse, "current_or_system", lambda: _System())
                    return await real(self, *head, access, transaction, **kw)
            return spy
        judged = ("_kh_open_groups", "_kh_root_tops")      # what the root asks: which of its groups are open, then the rest
        for name in judged:
            monkeypatch.setattr(kh_browse.KhBrowseMixin, name, spied(name))
        await _root(p, org, "u01", by_key=False)
        assert set(asked) == set(judged), asked
    assert kg_read.ROOT_FACTS_KEPT is kept and not touched and not kept.by_key


def pg_db_provider(db) -> Any:  # noqa: ANN401
    from .test_kh_listing_flat import prov
    return prov(db)

"""The access check answered from the typed graph (``kg.read``, defaults on) equals the walk and the oracle, and takes the walk wherever it may not answer.

Every world of the permission corpus and of the generated worlds is stored in an org of its own, its connectors are copied into kg, verified and promoted to ``enforce``, and then every
viewer x node pair is asked with the switch on and with it off: 0 over-admits and 0 under-admits against the walk, and against the oracle. The rest of the file breaks one thing at a
time (the switch, the connector's state, a stamp, a literal, the database) and requires the walk's answer, and that nothing of another org is ever returned.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import time
from collections import Counter
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from app.core.db import DbConfig, KernelDB
from app.core.org_context import OrgContext, bind
from app.plugins.telemetry.modules import kg_metrics
from app.services.graph_db.postgres.kg import backfill as bf
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.drainer import drain_org
from tests.permissions import gen
from tests.permissions.graph import Namespace
from tests.permissions.runner import ConformanceRunner, targets
from tests.permissions.runner import vrids as world_vrids
from tests.permissions.scenario import load_all
from tests.support import plan_gate

from .pg_support import read_statuses, statements
from .test_conformance import CHUNK, PgLayer, _describe

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


def _hex(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()[:24]


def _bound(org: str):  # noqa: ANN202
    return bind(OrgContext(org, None, "job", "job:test", "t"))


def _replace(monkeypatch: pytest.MonkeyPatch, name: str, old: str, new: str) -> None:
    """Patch a statement of ``kg_read`` by replacing text in it, and fail when nothing was replaced: a statement that changed would otherwise run unpatched and test nothing."""
    original = getattr(kg_read, name)
    patched = original.replace(old, new)
    assert patched != original, f"kg_read.{name} no longer contains {old!r}"
    monkeypatch.setattr(kg_read, name, patched)


@pytest.fixture(autouse=True)
def _projection_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PG_KG_PROJECT", raising=False)           # the defaults: the projection and the read are on
    monkeypatch.delenv("PG_KG_FLUSH", raising=False)
    monkeypatch.delenv("PG_KG_READ", raising=False)


@contextlib.contextmanager
def _switch(value: str | None):  # noqa: ANN202
    old = os.environ.get("PG_KG_READ")
    if value is None:
        os.environ.pop("PG_KG_READ", None)
    else:
        os.environ["PG_KG_READ"] = value
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("PG_KG_READ", None)
        else:
            os.environ["PG_KG_READ"] = old


async def flip(db, org: str) -> tuple[int, int]:
    """Copy every connector of the org into kg, verify it and promote it to enforce. Returns (promoted, connectors). A world with a value the projection refuses (an access rule that is
    not one of the four) stays on the walk, which is itself a case the check must answer equally."""
    async def apps(tx) -> list[str]:
        return [r["id"] for r in await tx.fetch("SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' ORDER BY id", org)]
    with _bound(org):
        ids = await db.run(apps)
    done = 0
    await read_statuses(db, org)
    try:
        await drain_org(db, org)
        for a in ids:
            if (await bf.backfill(db, org, a, page=50)).flipped:
                with contextlib.suppress(bf.Refused):
                    await bf.promote(db, org, a)
                    done += 1
    except asyncpg.exceptions.InvalidParameterValueError:
        pass
    return done, len(ids)


KG_TABLES = ("records", "links", "scope_members", "principal_closure", "scope_classes", "class_literals", "scopes", "restamp_queue", "graph_changes", "projection_state", "node_keys", "counts")      # counts after records: deleting records adds counter deltas


class KgLayer(PgLayer):
    """``PgLayer`` whose worlds are copied into kg and promoted after they are stored."""

    def __init__(self, provider, db) -> None:
        super().__init__(provider, db)
        self.promoted = Counter()

    async def _wipe(self, org: str) -> None:
        await super()._wipe(org)
        for t in KG_TABLES:      # what an earlier run of the same world left
            await _admin(f"DELETE FROM kg.{t} WHERE org_id = $1", org)

    async def preload(self, worlds) -> None:
        new = [w for w in dict.fromkeys(worlds) if w not in self._prefix]
        await super().preload(new)
        for w in new:
            done, total = await flip(self._db, _hex(Namespace(self._prefix[w]).org))
            self.promoted.update(promoted=done, connectors=total)


@pytest.fixture
async def layer(pg_provider, pg_db) -> AsyncIterator[KgLayer]:
    lay = KgLayer(pg_provider, pg_db)
    yield lay
    await lay.release(list(lay._prefix))


@pytest.fixture
def decided(monkeypatch: pytest.MonkeyPatch) -> Counter:
    """What the reader decided itself (admitted, denied) and what it left to the walk, over the test."""
    seen: Counter = Counter()
    orig = kg_read.decide

    async def spy(*a: object, **k: object) -> kg_read.Decision:
        d = await orig(*a, **k)
        seen.update(admit=len(d.admit), denied=d.denied, walk=len(d.walk))
        return d
    monkeypatch.setattr(kg_read, "decide", spy)
    return seen


async def _ask(prov, org: str, uid: str, ids: list[str], access: dict, switch: str | None, vrids: list[str] | None = None) -> dict[str, dict]:
    with _switch(switch), _bound(org):
        return {r["id"]: r for r in await prov._kh_v3_accessible_rows(uid, org, ids, vrids or [], access=access, transaction=None)}


async def _gate(layer: KgLayer, prov, worlds: list, tag: str, decided: Counter, *, need_kg: bool = True) -> None:
    """``need_kg`` False: the worlds may hold a value the projection refuses (the adversarial generator's unknown access rule), so a chunk may be answered by the walk alone."""
    await layer.preload(worlds)
    runner = ConformanceRunner(layer)
    over: list[str] = []
    under: list[str] = []
    rows: list[str] = []
    per_node: list[str] = []
    per_vrid: list[str] = []
    pairs = 0
    for i, w in enumerate(worlds):
        ns = await layer._ns(w)
        org = _hex(ns.org)
        ids = [ns.id(n) for n in targets(w)]
        vrids = [ns.id(v) for v in world_vrids(w)]
        for viewer in w.users():
            uid = ns.id(viewer)
            with _bound(org):
                access = await prov.get_knowledge_hub_access_v3(uid, org)
                gate = await prov._q(lambda tx, u=uid, o=org: prov._check_gate(tx, o, u), None)      # the access a check reads when given none: grants read per node
            walk = await _ask(prov, org, uid, ids, access, "0")
            got = await _ask(prov, org, uid, ids, access, None)
            for switch in ("0", None):
                probed = await _ask(prov, org, uid, ids, gate, switch)
                per_node += [f"{tag}{i} {viewer} {switch} {x}" for x in sorted({*probed, *walk}) if probed.get(x) != walk.get(x)]
            for asked in ([], ids[::2]):                                   # by virtual record id alone, and with some of the nodes asked by id too
                by_walk, by_kg = [await _ask(prov, org, uid, asked, gate, switch, vrids) for switch in ("0", None)]
                per_vrid += [f"{tag}{i} {viewer} {len(asked)} {x}" for x in sorted({*by_walk, *by_kg}) if by_walk.get(x) != by_kg.get(x)]
                decided["by_vrid"] += len(by_kg)
            pairs += len(ids)
            over += [f"{tag}{i} {viewer} {x}" for x in sorted(set(got) - set(walk))]
            under += [f"{tag}{i} {viewer} {x}" for x in sorted(set(walk) - set(got))]
            rows += [f"{tag}{i} {viewer} {x}" for x in sorted(set(got) & set(walk)) if got[x] != walk[x]]
        report = await runner.check_world(w, f"{tag}{i}")            # the oracle, answered with the switch on
        assert not report.over_admits, f"{tag}{i}: over-admit against the oracle\n{_describe(report)}"
        assert not report.findings, f"{tag}{i}\n{_describe(report)}"
    if os.environ.get("KG_READ_REPORT"):
        with open(os.environ["KG_READ_REPORT"], "a") as f:
            f.write(f"{tag}: worlds {len(worlds)} pairs {pairs} promoted {dict(layer.promoted)} kg {dict(decided)} over {len(over)} under {len(under)} rows {len(rows)}\n")
    assert over == [], over[:10]
    assert under == [], under[:10]
    assert rows == [], rows[:10]
    assert per_node == [], per_node[:10]
    assert per_vrid == [], per_vrid[:10]
    assert decided["by_vrid"] > 0 or not need_kg      # over the test's chunks so far, as below: the last one may be a single world nobody reads
    assert pairs > 0
    assert not need_kg or (decided["admit"] > 0 and decided["denied"] > 0), f"kg decided too little to prove anything: {dict(decided)}"


@pytest.mark.parametrize("tier", ["rules", "golden"])
async def test_the_corpus_answered_from_kg_equals_the_walk_and_the_oracle(layer, pg_provider, decided, tier) -> None:
    worlds = [s.final_world() for s in load_all() if ("rules" in s.tags) == (tier == "rules")]
    for start in range(0, len(worlds), CHUNK):
        chunk = worlds[start:start + CHUNK]
        await _gate(layer, pg_provider, chunk, f"{tier}{start}x", decided)
        await layer.release(chunk)


@pytest.mark.parametrize("kind", sorted(gen.GENERATORS))
async def test_generated_worlds_answered_from_kg_equal_the_walk_and_the_oracle(layer, pg_provider, decided, kind) -> None:
    for seed in gen.seeds():
        worlds = gen.generate(kind, seed, gen.world_count())
        for start in range(0, len(worlds), CHUNK):
            chunk = worlds[start:start + CHUNK]
            await _gate(layer, pg_provider, chunk, f"{kind}{seed}x{start}x", decided, need_kg=kind == "proptest")
            await layer.release(chunk)


@pytest.mark.parametrize("kind", ["scenarios", *sorted(gen.GENERATORS)])
async def test_linked_source_accounts_answered_from_kg_equal_the_walk_and_the_oracle(layer, pg_provider, decided, kind) -> None:
    """The worlds that link a user to a source account, the account stored as a SourceAccount node: kg (its stamps take the account's grants as
    literals) answers as the walk and the oracle do."""
    layer.variant = "accounts"
    worlds = ([s.final_world() for s in load_all() if s.final_world().links] if kind == "scenarios"
              else [w for name, w in gen.linked_cover(proptest=25) if name.startswith(f"{kind}-")])
    assert worlds
    for start in range(0, len(worlds), CHUNK):
        chunk = worlds[start:start + CHUNK]
        await _gate(layer, pg_provider, chunk, f"acct-{kind}x{start}x", decided, need_kg=kind != "adversarial")
        await layer.release(chunk)


# ---- targeted cases -----------------------------------------------------------------------------------------------------------------------

class Case:
    """A world in kg where one viewer is admitted, by a class with a literal, to a node ``x``; ``lit`` is that literal's sk and ``lit_kind`` its kind."""
    def __init__(self, **kw) -> None:
        self.__dict__.update(kw)


async def _admin(sql: str, *args) -> None:
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.skip("PG_ADMIN_URL is not set (an owner DSN: this test plants rows no service role may write)")
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute(sql, *args)
    finally:
        await con.close()


async def _decide(db, org: str, ids: list[str], access: dict) -> kg_read.Decision:
    async def go(tx) -> kg_read.Decision:
        await tx.fetchval(kg_read.PROFILE)
        return await kg_read.decide(tx, org, ids, access)
    with _bound(org):
        return await db.run(go, isolation="repeatable_read", custom_plan=True)


async def _case(layer: KgLayer, prov, db, *, literal_kind: int | None = None) -> Case:
    """The first (viewer, node) of the generated worlds that kg admits; with ``literal_kind``, one whose class names a literal of that kind.
    The worlds are stored and promoted one at a time, in order, until one holds such a case: the case found is the one a store of every world finds
    first, and the test pays for the worlds up to it, not for all of them (storing and promoting 30 worlds cost each test about 16 s)."""
    for seed in (20261030, 7, 11):
        worlds = gen.generate("proptest", seed, 30)
        for w in worlds:
            await layer.preload([w])
            ns = await layer._ns(w)
            org = _hex(ns.org)
            ids = [ns.id(n) for n in targets(w)]
            for viewer in w.users():
                uid = ns.id(viewer)
                with _bound(org):
                    access = await prov.get_knowledge_hub_access_v3(uid, org)
                d = await _decide(db, org, ids, access)
                for x in sorted(d.admit):
                    async def info(tx, x=x, org=org) -> tuple[Any, dict]:
                        r = await tx.fetchrow("SELECT r.sk, r.class_id, r.kind, r.app_sk FROM kg.records r WHERE r.org_id = $1 AND r.coll = ANY('{1,2,3}'::smallint[]) AND r.id = $2", org, x)
                        c = await tx.fetchval("SELECT clauses FROM kg.scope_classes WHERE org_id = $1 AND id = $2", org, r["class_id"]) if r["class_id"] else None
                        lits = sorted({v for cl in (json.loads(c) if isinstance(c, str) else c or []) for v in cl if v != kg_read.SELF})
                        kinds = {k["sk"]: k["kind"] for k in await tx.fetch("SELECT sk, kind FROM kg.records WHERE org_id = $1 AND sk = ANY($2::bigint[])", org, lits)}
                        return r, kinds
                    with _bound(org):
                        r, kinds = await db.run(info)
                    for lit, kind in kinds.items():
                        if literal_kind is None or kind == literal_kind:
                            return Case(world=w, ns=ns, org=org, uid=uid, ids=ids, access=access, x=x, x_sk=r["sk"], app_sk=r["app_sk"], lit=lit, lit_kind=kind)
    raise AssertionError("no generated world has a viewer admitted by a class with such a literal")


async def _same_as_walk(prov, c: Case) -> None:
    assert await _ask(prov, c.org, c.uid, c.ids, c.access, None) == await _ask(prov, c.org, c.uid, c.ids, c.access, "0")


async def test_a_virtual_record_id_is_decided_from_kg(layer, pg_provider, pg_db, monkeypatch) -> None:
    c = await _case(layer, pg_provider, pg_db)
    vrids = [c.ns.id(v) for v in world_vrids(c.world)]
    want = await _ask(pg_provider, c.org, c.uid, [], c.access, "0", vrids)
    left: list[int] = []
    orig = kg_read._read

    async def spy(*a: object, **k: object) -> tuple:
        got = await orig(*a, **k)
        left.append(len(got[2]))
        return got
    monkeypatch.setattr(kg_read, "_read", spy)
    assert await _ask(pg_provider, c.org, c.uid, [], c.access, None, vrids) == want
    assert left and left[0] < len(vrids)                                 # not all of them were left to the walk
    left.clear()
    assert await _ask(pg_provider, c.org, c.uid, [], c.access, None, [*vrids, "v" * 201]) == want
    assert left == [len(vrids) + 1]                                      # an id the vetted read refuses: the walk answers for all


async def test_only_a_file_outside_every_app_is_a_chat_file_whoever_answers(orgs, pg_provider, pg_db, monkeypatch) -> None:
    """``chatFile`` through the real entry: the walk answers for a chat's upload and for an artifact, which are in no app, and marks them; kg answers for the records of a
    served app, an artifact among them, and marks none, as the walk does."""
    made = orgs()
    org = made.org
    app, upload, artifact, doc, app_artifact = (f"{n}-{org}" for n in ("app", "upload", "artifact", "doc", "app-artifact"))
    outside, inside = [upload, artifact], [doc, app_artifact]
    with _bound(org):
        await made.nodes("users", {"_key": f"u-{org}"})
        await made.nodes("apps", {"_key": app, "type": "CONNECTOR", "isActive": True})
        await made.edge("permission", ("users", f"u-{org}"), ("apps", app), type="USER", role="READER")
        await made.nodes(
            "records",
            {"_key": upload, "recordType": "FILE", "origin": "UPLOAD", "connectorId": f"attachments_{org}", "connectorName": "ATTACHMENTS"},
            {"_key": artifact, "recordType": "ARTIFACT", "origin": "UPLOAD", "connectorId": f"sandbox_{org}", "connectorName": "CODING_SANDBOX"},
            {"_key": doc, "recordType": "FILE", "origin": "CONNECTOR", "connectorId": app, "accessRule": "OPEN"},
            {"_key": app_artifact, "recordType": "ARTIFACT", "origin": "UPLOAD", "connectorId": app, "accessRule": "OPEN"},
        )
        for r in inside:
            await made.child(("apps", app), ("records", r), inherits=False)
        for r in (*outside, *inside):
            await made.edge("permission", ("users", f"u-{org}"), ("records", r), type="USER", role="READER")
        access = await pg_provider.get_knowledge_hub_access_v3(f"u-{org}", org)
    try:
        assert await flip(pg_db, org) == (1, 1)
        reasons: list[str] = []
        monkeypatch.setattr(kg_read.platform_events, "emit", lambda name, **k: reasons.append(k["reason"]) if name == "knowledge_graph.access.fell_back" else None)
        d = await _decide(pg_db, org, [*outside, *inside], access)
        assert (d.admit, sorted(d.walk)) == (set(inside), sorted(outside))
        assert reasons == ["no_app"] * len(outside)
        got = {switch: await _ask(pg_provider, org, f"u-{org}", [*outside, *inside], access, switch) for switch in (None, "0")}
        assert got[None] == got["0"]                                      # kg first, then the walk; and the walk alone
        assert {i: r["chatFile"] for i, r in got[None].items()} == {**dict.fromkeys(outside, True), **dict.fromkeys(inside, False)}
    finally:
        for t in KG_TABLES:
            await _admin(f"DELETE FROM kg.{t} WHERE org_id = $1", org)


async def test_a_record_the_source_deleted_asked_by_virtual_record_id_takes_the_walk(layer, pg_provider, pg_db) -> None:
    c = await _case(layer, pg_provider, pg_db)
    vrids = [c.ns.id(v) for v in world_vrids(c.world)]
    by_kg = await _ask(pg_provider, c.org, c.uid, [], c.access, None, vrids)
    assert by_kg
    x = sorted(by_kg)[0]
    await _admin("UPDATE graph.nodes SET doc = doc || '{\"isDeletedAtSource\": true}'::jsonb WHERE org_id = $1 AND coll = 'records' AND id = $2", c.org, x)
    want = await _ask(pg_provider, c.org, c.uid, [], c.access, "0", vrids)
    assert x in want                    # the walk keeps a record the source deleted when it is asked by its virtual record id
    assert await _ask(pg_provider, c.org, c.uid, [], c.access, None, vrids) == want


@pytest.mark.parametrize("value", [None, "", "1"])
async def test_the_read_is_on_by_default_and_with_one(layer, pg_provider, pg_db, monkeypatch, value) -> None:
    c = await _case(layer, pg_provider, pg_db)
    calls = Counter()
    orig = kg_read.decide

    async def spy(*a: object, **k: object) -> kg_read.Decision:
        calls["decide"] += 1
        return await orig(*a, **k)
    monkeypatch.setattr(kg_read, "decide", spy)
    with _switch(value):
        assert kg_read.enabled() is True
        got = await _ask(pg_provider, c.org, c.uid, c.ids, c.access, value)
    assert calls["decide"] == 1
    assert got == await _ask(pg_provider, c.org, c.uid, c.ids, c.access, "0")


async def test_with_the_switch_at_zero_nothing_reads_kg(layer, pg_provider, pg_db, monkeypatch) -> None:
    c = await _case(layer, pg_provider, pg_db)

    async def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("kg was read with PG_KG_READ=0")
    monkeypatch.setattr(kg_read, "decide", boom)
    assert kg_read.enabled() is True
    with _switch("0"):
        assert kg_read.enabled() is False
        assert await _ask(pg_provider, c.org, c.uid, c.ids, c.access, "0")


async def test_a_connector_that_is_not_enforced_or_not_current_takes_the_walk(layer, pg_provider, pg_db, monkeypatch) -> None:
    c = await _case(layer, pg_provider, pg_db)
    assert (await _decide(pg_db, c.org, c.ids, c.access)).admit
    # shadow: kg is only compared with the walk, never read
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", c.org)
    d = await _decide(pg_db, c.org, c.ids, c.access)
    assert not d.admit and d.denied == 0 and set(d.walk) == set(c.ids)
    await _same_as_walk(pg_provider, c)
    # legacy: the way back
    await _admin("UPDATE kg.projection_state SET mode = 'legacy' WHERE org_id = $1 AND app_sk <> 0", c.org)
    d = await _decide(pg_db, c.org, c.ids, c.access)
    assert not d.admit and d.denied == 0 and set(d.walk) == set(c.ids)
    await _same_as_walk(pg_provider, c)
    # a projection written by another code version
    await _admin("UPDATE kg.projection_state SET mode = 'enforce', code_epoch = code_epoch + 1 WHERE org_id = $1 AND app_sk <> 0", c.org)
    d = await _decide(pg_db, c.org, c.ids, c.access)
    assert not d.admit and d.denied == 0
    await _same_as_walk(pg_provider, c)


async def test_a_connector_with_a_change_waiting_takes_the_walk_until_it_is_drained(layer, pg_provider, pg_db, monkeypatch) -> None:
    c = await _case(layer, pg_provider, pg_db)
    before = await _decide(pg_db, c.org, c.ids, c.access)
    answered = set(c.ids) - set(before.walk)
    assert c.x in answered
    monkeypatch.setenv("PG_KG_FLUSH", "async")                         # the next write only logs: its connector is not current until it is drained
    local = dict(zip(c.ids, targets(c.world), strict=True))[c.x]
    app = c.world.node(local).connector or local
    rec = next((n for n in c.world.nodes if n.kind == "record" and n.connector == app), None)
    assert rec is not None, "the connector of x has no record to change"
    with _bound(c.org):
        await pg_provider.batch_upsert_nodes([{"id": c.ns.id(rec.id), "recordName": "renamed"}], "records")
    d = await _decide(pg_db, c.org, c.ids, c.access)
    assert c.x in d.walk and c.x not in d.admit            # the connector of x waits for its change; another connector of the org is still answered
    await _same_as_walk(pg_provider, c)
    await drain_org(pg_db, c.org)
    assert c.x in (await _decide(pg_db, c.org, c.ids, c.access)).admit


@pytest.mark.parametrize(("column", "value", "reason"), [("fence_job", "99999", "hidden"), ("path", "NULL", "no_path"), ("r13", "NULL", "r13"), ("r13", "true", "r13"),
                                                          ("placeholder", "true", "placeholder"), ("class_id", "NULL", "legacy")])
async def test_a_node_that_is_hidden_unstamped_or_refused_takes_the_walk_and_the_rest_does_not(layer, pg_provider, pg_db, column, value, reason) -> None:
    c = await _case(layer, pg_provider, pg_db)
    base = await _decide(pg_db, c.org, c.ids, c.access)
    others = set(base.admit) - {c.x}
    await _admin(f"UPDATE kg.records SET {column} = {value} WHERE org_id = $1 AND sk = $2", c.org, c.x_sk)
    d = await _decide(pg_db, c.org, c.ids, c.access)
    assert c.x in d.walk and c.x not in d.admit, reason
    assert others <= d.admit                                            # nothing else is lost
    await _same_as_walk(pg_provider, c)


async def test_a_literal_kg_cannot_vouch_for_never_admits_and_the_node_takes_the_walk(layer, pg_provider, pg_db, monkeypatch) -> None:
    """The class of ``x`` names a record ``lit`` the viewer holds a grant on. If ``lit``'s ``leaf`` is unknown (NULL) or says it is a leaf, or ``lit`` has lost its last child in kg while
    its flag still says it has one (a stale False), the class is not trusted: ``x`` is left to the walk instead of being admitted (or denied) from it."""
    c = await _case(layer, pg_provider, pg_db, literal_kind=3)
    assert c.x in (await _decide(pg_db, c.org, c.ids, c.access)).admit
    for leaf in ("NULL", "true"):
        await _admin(f"UPDATE kg.records SET leaf = {leaf} WHERE org_id = $1 AND sk = $2", c.org, c.lit)
        d = await _decide(pg_db, c.org, c.ids, c.access)
        assert c.x in d.walk and c.x not in d.admit, leaf
        await _same_as_walk(pg_provider, c)
        await _admin("UPDATE kg.records SET leaf = false WHERE org_id = $1 AND sk = $2", c.org, c.lit)
    # a stale False: the record has no child in kg any more but its flag was not updated
    await _admin("UPDATE kg.records SET parent_sk = NULL WHERE org_id = $1 AND parent_sk = $2", c.org, c.lit)
    await _admin("DELETE FROM kg.links WHERE org_id = $1 AND parent_sk = $2 AND kind = 1", c.org, c.lit)
    d = await _decide(pg_db, c.org, c.ids, c.access)
    assert c.x in d.walk and c.x not in d.admit
    await _same_as_walk(pg_provider, c)
    # without the child check the flag alone admits (what the earlier read did): the check is what stops it. Nothing was written since, so the answers kept for this
    # epoch would hide the patched statement: they go first.
    _replace(monkeypatch, "LITERALS", "(r.kind <> 3 OR coalesce(", "(true OR coalesce(")
    kg_read.LITERALS_KEPT.by_org.clear()
    assert c.x in (await _decide(pg_db, c.org, c.ids, c.access)).admit


async def test_a_decision_reads_its_nodes_grants_with_its_literals_and_no_sort_setting_of_its_own(layer, pg_provider, pg_db) -> None:
    """A viewer whose grants the check reads per node (the gate, ``access.Grants``), admitted to ``x`` by a class with a literal: the grants of the asked nodes are read in
    the statement that reads the literals' (one, not one each), and the decision sets no sort setting of its own, as its unit's PROFILE has sorts off already. It
    decides as before, and as the walk."""
    c = await _case(layer, pg_provider, pg_db, literal_kind=3)
    with _bound(c.org):
        gate = await pg_provider._q(lambda tx: pg_provider._check_gate(tx, c.org, c.uid), None)
    kg_read.LITERALS_KEPT.by_org.clear()
    seen: Counter = Counter()
    real = kg_read.access_sql.Grants.see

    async def see(self, tx, org, ids) -> None:
        seen["see"] += 1
        await real(self, tx, org, ids)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(kg_read.access_sql.Grants, "see", see)
        with statements(m) as sent:
            d = await _decide(pg_db, c.org, c.ids, gate)
    assert c.x in d.admit
    assert seen["see"] == 1 and sent["graph.access_grants_of"] == 1, (seen, sent)
    assert sent["kg.read_sorts_off"] == sent["kg.read_sorts_back"] == 0, sent
    assert await _ask(pg_provider, c.org, c.uid, c.ids, gate, None) == await _ask(pg_provider, c.org, c.uid, c.ids, gate, "0")


async def test_a_check_reads_each_thing_in_one_statement(layer, pg_provider, pg_db) -> None:
    """A check of nodes kg decides, or of their virtual record ids, whose classes and literals are kept for the epoch: the gate, the rows, who serves (with the epoch), the grants (with the
    nodes granted) and the admitted rows (with their record groups). It answers as the walk does, record groups included."""
    c = await _case(layer, pg_provider, pg_db, literal_kind=3)
    admit = sorted((await _decide(pg_db, c.org, c.ids, c.access)).admit)
    vrids = sorted({r["vrid"] for r in (await _ask(pg_provider, c.org, c.uid, admit, None, None)).values() if r["vrid"]})
    assert admit and vrids
    for ids, vs, read in ((admit, [], "graph.access_admitted"), ([], vrids, "graph.records_by_virtual_id")):
        want = await _ask(pg_provider, c.org, c.uid, ids, None, "0", vs)
        assert await _ask(pg_provider, c.org, c.uid, ids, None, None, vs) == want
        with pytest.MonkeyPatch.context() as m, statements(m) as sent:
            assert await _ask(pg_provider, c.org, c.uid, ids, None, None, vs) == want
        once = ("graph.access_gate_one", "kg.read_rows", "kg.serving_state", read)
        assert all(sent[t] == 1 for t in once) and sent["graph.access_grants_of"] == 1, sent
        assert not any(sent[t] for t in ("kg.read_epoch", "kg.read_classes", "kg.read_literals", "graph.access_groups")), sent


async def _epoch(db, org: str) -> int:
    with _bound(org):
        return await db.run(lambda tx: tx.fetchval(kg_read.EPOCH, org))


class _CommitsBeforeLiterals:
    """A read unit whose LITERALS statement runs only after ``write`` has committed from another connection: a write between the epoch and the literals."""

    def __init__(self, tx: Any, write: str, *args: Any) -> None:  # noqa: ANN401
        self._tx, self._write, self._args = tx, write, args

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._tx, name)

    async def fetchrow(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if sql == kg_read.LITERALS:
            await _admin(self._write, *self._args)
        return await self._tx.fetchrow(sql, *args)


async def test_the_literals_are_read_once_per_epoch_and_again_after_any_write_to_the_records_or_the_links(layer, pg_provider, pg_db, monkeypatch) -> None:
    """kg_0034: what kg vouches for of a literal is kept per org for the epoch of the org's kg writes. At the same epoch a decision reads no literal again (a statement
    that cannot run is never run) and decides as before; a write to kg.records or to kg.links alone moves the epoch, and the next decision reads them again."""
    c = await _case(layer, pg_provider, pg_db, literal_kind=3)
    kg_read.LITERALS_KEPT.by_org.clear()
    first = await _decide(pg_db, c.org, c.ids, c.access)
    assert c.x in first.admit
    kept = dict(kg_read.LITERALS_KEPT.at(c.org, await _epoch(pg_db, c.org)))
    assert c.lit in kept and kept[c.lit] is not None
    broken = "/* pipeshub:test.literals_never */ SELECT 1 / 0 WHERE $1::text IS NOT NULL AND $2::bigint[] IS NOT NULL"
    with monkeypatch.context() as m:
        m.setattr(kg_read, "LITERALS", broken)
        again = await _decide(pg_db, c.org, c.ids, c.access)
    assert (again.admit, again.deny, again.walk) == (first.admit, first.deny, first.walk)
    await _admin("INSERT INTO kg.links (org_id, parent_sk, kind, child_sk) VALUES ($1, $2, 1, 99000001) ON CONFLICT DO NOTHING", c.org, c.lit)
    for table, write in (("links", "UPDATE kg.links SET kind = kind WHERE org_id = $1 AND parent_sk = $2"),
                         ("records", "UPDATE kg.records SET leaf = leaf WHERE org_id = $1 AND sk = $2")):
        assert c.x in (await _decide(pg_db, c.org, c.ids, c.access)).admit           # read and kept at the current epoch
        before = await _epoch(pg_db, c.org)
        await _admin(write, c.org, c.lit)
        assert await _epoch(pg_db, c.org) > before, table
        with monkeypatch.context() as m:
            m.setattr(kg_read, "LITERALS", broken)
            with pytest.raises(asyncpg.DivisionByZeroError):      # the literals are read again
                await _decide(pg_db, c.org, c.ids, c.access)
    await _admin("DELETE FROM kg.links WHERE org_id = $1 AND parent_sk = $2 AND child_sk = 99000001", c.org, c.lit)
    unchanged = await _epoch(pg_db, c.org)
    await _admin("UPDATE kg.records SET leaf = leaf WHERE org_id = $1 AND sk = -1", c.org)      # a statement that touches no row
    assert await _epoch(pg_db, c.org) == unchanged


async def test_a_write_committed_between_the_epoch_and_the_literals_is_never_kept_under_the_older_epoch(layer, pg_provider, pg_db) -> None:
    """A unit that reads each statement at a new commit (read committed) can read the literals after a write the epoch it read did not see: the answer it read is
    used, never kept under that epoch. In one snapshot the same write is not seen by either read, so the answer is kept under the epoch it belongs to."""
    c = await _case(layer, pg_provider, pg_db, literal_kind=3)
    kg_read.LITERALS_KEPT.by_org.clear()
    stale = "UPDATE kg.records SET leaf = NULL WHERE org_id = $1 AND sk = $2"

    async def ask(tx) -> tuple[int, dict]:
        e = await tx.fetchval(kg_read.EPOCH, c.org)
        return e, await kg_read.literals(_CommitsBeforeLiterals(tx, stale, c.org, c.lit), c.org, [c.lit])
    with _bound(c.org):
        epoch, got = await pg_db.run(ask)
    assert got[c.lit] is None                                            # read committed: the literals saw the write
    assert c.lit not in kg_read.LITERALS_KEPT.at(c.org, epoch)           # and were not kept under the epoch before it
    assert await _epoch(pg_db, c.org) > epoch
    assert c.x in (await _decide(pg_db, c.org, c.ids, c.access)).walk
    await _admin("UPDATE kg.records SET leaf = false WHERE org_id = $1 AND sk = $2", c.org, c.lit)
    kg_read.LITERALS_KEPT.by_org.clear()
    with _bound(c.org):
        epoch, got = await pg_db.run(ask, isolation="repeatable_read")
    assert got[c.lit] is not None                                         # one snapshot: the write is not seen
    assert kg_read.LITERALS_KEPT.at(c.org, epoch).get(c.lit) == got[c.lit]        # kept under the epoch that snapshot read
    assert c.x in (await _decide(pg_db, c.org, c.ids, c.access)).walk        # a later unit reads the new epoch, and the literals again
    await _admin("UPDATE kg.records SET leaf = false WHERE org_id = $1 AND sk = $2", c.org, c.lit)
    assert c.x in (await _decide(pg_db, c.org, c.ids, c.access)).admit


async def test_a_class_row_that_is_missing_takes_the_walk(layer, pg_provider, pg_db) -> None:
    c = await _case(layer, pg_provider, pg_db)

    async def go(tx) -> int:
        return await tx.fetchval("SELECT class_id FROM kg.records WHERE org_id = $1 AND sk = $2", c.org, c.x_sk)
    with _bound(c.org):
        cid = await pg_db.run(go)
    await _admin("DELETE FROM kg.scope_classes WHERE org_id = $1 AND id = $2", c.org, cid)
    kg_read.LITERALS_KEPT.by_org.clear()                                 # the classes read above are kept for the epoch, and a delete by hand moves no epoch
    d = await _decide(pg_db, c.org, c.ids, c.access)
    assert c.x in d.walk and c.x not in d.admit
    await _same_as_walk(pg_provider, c)


async def test_an_explicit_transaction_the_system_role_and_a_failing_read_take_the_walk(layer, pg_provider, pg_db, monkeypatch) -> None:
    c = await _case(layer, pg_provider, pg_db)
    want = await _ask(pg_provider, c.org, c.uid, c.ids, c.access, "0")
    assert want

    async def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("kg must not be read here")
    monkeypatch.setattr(kg_read, "decide", boom)
    with _bound(c.org):
        tid = await pg_provider.begin_transaction([], [])
        try:
            got = {r["id"]: r for r in await pg_provider._kh_v3_accessible_rows(c.uid, c.org, c.ids, [], access=c.access, transaction=tid)}
        finally:
            await pg_provider.rollback_transaction(tid)
    assert got == want

    async def fail(*_a: object, **_k: object) -> None:
        raise RuntimeError("kg is down")
    monkeypatch.setattr(kg_read, "decide", fail)
    assert await _ask(pg_provider, c.org, c.uid, c.ids, c.access, None) == want       # fails closed to the walk, not to nothing


@pytest.mark.pg_table_lock           # LOCK TABLE kg.records
async def test_a_blocked_or_slow_read_hands_the_call_to_the_walk_at_once(layer, pg_provider, pg_db, monkeypatch) -> None:
    c = await _case(layer, pg_provider, pg_db)
    want = await _ask(pg_provider, c.org, c.uid, c.ids, c.access, "0")
    holder = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    lock = holder.transaction()
    await lock.start()
    try:
        await holder.execute("LOCK TABLE kg.records IN ACCESS EXCLUSIVE MODE")      # a rewrite or a reindex
        t0 = time.perf_counter()
        got = await _ask(pg_provider, c.org, c.uid, c.ids, c.access, None)
        waited = time.perf_counter() - t0
    finally:
        await lock.rollback()
        await holder.close()
    assert got == want
    assert waited < 1.5, f"the read waited {waited:.1f} s on the lock"
    # a read that runs past the statement limit
    _replace(monkeypatch, "PROFILE", "'2s'", "'100ms'")
    _replace(monkeypatch, "CLASSES", "WHERE k.org_id = $1", "WHERE (SELECT pg_sleep(2)) IS NOT NULL AND k.org_id = $1")
    kg_read.LITERALS_KEPT.by_org.clear()                                 # the classes kept above would leave the slow statement unsent
    fell: list[tuple[str, ...]] = []
    monkeypatch.setattr(kg_metrics.READ_FALLBACKS, "inc", SimpleNamespace(inc=lambda *labels, value=1.0: fell.append(labels)).inc)
    t0 = time.perf_counter()
    got = await _ask(pg_provider, c.org, c.uid, c.ids, c.access, None)
    assert got == want
    assert time.perf_counter() - t0 < 1.5
    assert ("error",) in fell, f"the read did not run past its limit, so the walk took nothing over ({fell})"


async def test_a_read_never_returns_another_orgs_rows(layer, pg_provider, pg_db) -> None:
    """The org is the session's: an org asked for that is not the session's reads nothing, and kg's own rows are only those of the session's org (row-level security)."""
    c = await _case(layer, pg_provider, pg_db)
    other = _hex("another-org-of-the-test")
    assert other != c.org
    with _bound(other):
        assert await pg_provider._kh_v3_accessible_rows(c.uid, c.org, c.ids, [], access=c.access, transaction=None) == []      # asked for an org that is not the session's
        got = await pg_provider._kh_v3_accessible_rows(c.uid, other, c.ids, [], access=c.access, transaction=None)              # the session's org holds none of these ids
        assert got == []

        async def go(tx) -> tuple[kg_read.Decision, list]:
            d = await kg_read.decide(tx, other, c.ids, c.access)
            seen = await tx.fetch(kg_read.BY_ID, c.org, c.ids)                   # another org's org id, under this session
            return d, seen
        d, seen = await pg_db.run(go)
    assert not d.admit and d.denied == 0 and set(d.walk) == set(c.ids)
    assert list(seen) == []


N = 12_000
TABLES = ("kg.records", "kg.node_keys", "kg.scope_classes", "kg.links")
UNJUDGED = "fetched from the heap"     # the seek check's words for a measurement taken on pages not all-visible
UNJUDGED_TRIES = 3                    # measurements of a statement, each after a VACUUM, before heap fetches fail the gate
VACUUM_WAIT_S = 120      # how long the plan gate waits for an older snapshot (an autovacuum's ANALYZE of a large table) to end
# The key column of each index a statement of the reader may use: a probe of one is bounded by the org and that key.
KEY_OF = {"records_id": "id", "records_pkey": "sk", "records_parent": "parent_sk", "links_pkey": "parent_sk", "node_keys_org_id_sk_key": "sk", "scope_classes_pkey": "id"}


def _not_seeks(plan: dict[str, Any], indexes: set[str], levels: dict[str, int]) -> list[str]:
    """What in an ``EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`` plan is not a seek: a scan of a kg table that is not one of ``indexes``, whose index condition does not bound
    the key column, that returns or filters out more than one row per probe, or that reads more pages per probe than a descent of the index (``levels``: its btree
    level), the next leaf and one more page (the row's heap page, or an index-only scan's visibility map page); and an index of ``indexes`` the plan never uses.
    The bound holds on vacuumed tables, which the gate measures (EXPLAIN counts buffers, not which of them are the index's): an index-only scan that still fetched
    from the heap ran on pages not all-visible, a measurement the bound cannot judge, and is reported as such."""
    found: list[str] = []
    used: set[str] = set()

    for node in plan_gate.scans(plan, ("records", "node_keys", "scope_classes", "links")):
        if node.get("Schema", "kg") != "kg" or node["Relation Name"] not in ("records", "node_keys", "scope_classes", "links"):
            continue
        loops = node.get("Actual Loops", 0)
        pages = (node.get("Shared Hit Blocks", 0) + node.get("Shared Read Blocks", 0)) / max(loops, 1)
        fetches = node.get("Heap Fetches", 0) / max(loops, 1)
        removed = node.get("Rows Removed by Filter", 0) + node.get("Rows Removed by Index Recheck", 0)
        bounds = plan_gate.bounds(node)
        used.update(index for index, _ in bounds)
        seen = f"{node['Actual Rows']} rows, {removed} filtered out, {pages:.1f} pages ({fetches:.1f} heap fetches) per probe ({loops} probes)"
        if not bounds or any(index not in indexes for index, _ in bounds):
            found.append(f"{node['Node Type']} {[index for index, _ in bounds]} on {node['Relation Name']}")
        elif bad := [(index, cond) for index, cond in bounds if "org_id = " not in cond or not re.search(rf"\b{KEY_OF[index]}( = | >= |, )", cond)]:
            found.append(f"the index condition does not bound the key: {bad}")
        elif loops and (node["Actual Rows"] > 1 or removed > 1):
            found.append(f"{bounds[0][0]}: {seen}")
        elif loops and node["Node Type"] == "Index Only Scan" and fetches:
            found.append(f"{bounds[0][0]}: {UNJUDGED}, so its pages were not all-visible when measured (vacuum first): {seen}")
        elif loops and pages > levels[bounds[0][0]] + 3:
            found.append(f"{bounds[0][0]}: more pages than a descent of its {levels[bounds[0][0]] + 1} levels, the next leaf and one heap or visibility map page: {seen}")
    return found + [f"{i} is not used" for i in sorted(indexes - used)]


async def _vacuum_all_visible(tables: tuple[str, ...]) -> None:
    """VACUUM ``tables`` until every page of them is all-visible, so that a probe counts only its own pages: the rows earlier tests deleted (this file stores the same
    worlds, so the same keys) would leave dead index entries in the probes' ranges and heap fetches on their pages. INDEX_CLEANUP ON: with dead rows on under 2 % of
    a table's pages a VACUUM leaves the indexes alone (PostgreSQL 14+), and those pages and entries with it. A snapshot older than the deletes keeps VACUUM from
    removing them until it ends, so the VACUUM is repeated until none is left."""
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        deadline = time.monotonic() + VACUUM_WAIT_S
        while True:
            await con.execute(f"VACUUM (INDEX_CLEANUP ON) {', '.join(tables)}")
            short = await con.fetch("SELECT oid::regclass::text AS rel, relpages, relallvisible FROM pg_class WHERE oid = ANY($1::regclass[]) AND relallvisible < relpages",
                                    list(tables))
            if not short:
                return
            if time.monotonic() > deadline:
                held = await con.fetch("SELECT pid, backend_type, state, backend_xmin::text, left(query, 120) AS query FROM pg_stat_activity "
                                       "WHERE backend_xmin IS NOT NULL AND pid <> pg_backend_pid()")
                pytest.fail(f"pages still not all-visible after {VACUUM_WAIT_S} s of VACUUM: {[dict(r) for r in short]}; snapshots held: {[dict(r) for r in held]}")
            await asyncio.sleep(0.5)
    finally:
        await con.close()


async def _writers() -> list[dict[str, Any]]:
    """The other sessions with a write transaction open: what can take a page's all-visible bit away after a VACUUM."""
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        return [dict(r) for r in await con.fetch("SELECT pid, application_name, backend_type, state, left(query, 160) AS query FROM pg_stat_activity "
                                                 "WHERE backend_xid IS NOT NULL AND pid <> pg_backend_pid()")]
    finally:
        await con.close()


async def _btree_levels(indexes: set[str]) -> dict[str, int]:
    """Each kg index's btree level (0: the root is a leaf), from its metapage (pageinspect, dropped again if this added it). pageinspect is for superusers only,
    so ``PG_ADMIN_URL`` must name one here (``scripts/prepare_pg_test_db.sh`` takes a superuser's DSN); an owner that is not one skips the test, saying so."""
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        if not await con.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
            pytest.skip("PG_ADMIN_URL is not a superuser: the reader plan gate reads each index's btree level with pageinspect, which only a superuser may use")
        had = await con.fetchval("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pageinspect')")
        await con.execute("CREATE EXTENSION IF NOT EXISTS pageinspect")
        try:
            return {i: await con.fetchval("SELECT (bt_metap($1)).level", f"kg.{i}") for i in sorted(indexes)}
        finally:
            if not had:
                await con.execute("DROP EXTENSION pageinspect")
    finally:
        await con.close()


def test_the_seek_check_bounds_rows_and_pages_on_vacuumed_tables() -> None:
    """A probe is judged by its shape: one row, nothing filtered out, and no more pages than a descent of the index, the next leaf and one more page. An index-only
    scan that fetched from the heap was measured on pages not all-visible: buffers do not say how many of its pages were the index's, so it is not passed."""
    def scan(kind: str = "Index Only Scan", **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"Plan": {"Node Type": kind, "Schema": "kg", "Relation Name": "records", "Index Name": "records_parent",
                         "Index Cond": "((org_id = r.org_id) AND (parent_sk >= r.sk))", "Actual Loops": 1, "Actual Rows": 1, **kw}}
    levels = {"records_parent": 2}
    assert _not_seeks(scan(**{"Shared Hit Blocks": 5}), {"records_parent"}, levels) == []                     # 3 levels, the next leaf, the visibility map
    assert _not_seeks(scan("Index Scan", **{"Shared Hit Blocks": 5}), {"records_parent"}, levels) == []       # 3 levels, the next leaf, the row's heap page
    assert len(_not_seeks(scan(**{"Shared Hit Blocks": 6}), {"records_parent"}, levels)) == 1
    assert len(_not_seeks(scan(**{"Shared Hit Blocks": 9, "Heap Fetches": 5}), {"records_parent"}, levels)) == 1      # 7 index pages could hide in these 9
    assert len(_not_seeks(scan(**{"Actual Rows": 40, "Shared Hit Blocks": 4}), {"records_parent"}, levels)) == 1
    assert len(_not_seeks(scan(**{"Rows Removed by Filter": 300, "Shared Hit Blocks": 4}), {"records_parent"}, levels)) == 1


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
async def test_every_statement_of_the_reader_is_answered_by_index_searches(layer, pg_provider, pg_db) -> None:
    """EXPLAIN gate: on an org of 12,000 records, as the reader's unit runs the statements (custom plans, bitmap scans off), never analysed and then analysed, each is bounded by its
    inputs: no sequential scan, and the index conditions (a bitmap heap scan's are its bitmap index scans') are the org and the key asked. Run as well (EXPLAIN ANALYZE), every scan of a kg table is a seek: the statement's
    key index, bounded by the key, at most one row and a few pages per probe. Run on every PostgreSQL version of the suite."""
    c = await _case(layer, pg_provider, pg_db, literal_kind=3)
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, leaf) SELECT $1, 50000000 + g, 3, 'plans-r' || g, 3, $2, true FROM generate_series(1, $3) g", c.org, c.app_sk, N)
    await _admin("INSERT INTO kg.links (org_id, parent_sk, kind, child_sk) SELECT $1, 50000000 + g, 1, 60000000 + g FROM generate_series(1, $2) g", c.org, N)
    await _vacuum_all_visible(TABLES)
    ids = [*c.ids, *(f"plans-r{j}" for j in range(1, N, 240))]
    sks = [c.lit, c.x_sk, *(50000000 + j for j in range(1, N, 240))]
    wants = {
        "by id": (kg_read.BY_ID, [ids], ("records_id", "Index Cond: ((org_id = ", "id = q.id", "coll = 1"), {"records_id", "node_keys_org_id_sk_key"}),
        "classes": (kg_read.CLASSES, [[1, 2, 3]], ("scope_classes_pkey", "Index Cond: ((org_id = ", "id = q.id"), {"scope_classes_pkey"}),
        # records_id: the seeks of a literal's id in the other collections
        "literals": (kg_read.LITERALS, [sks], ("records_pkey", "Index Cond: ((org_id = ", "sk = q.sk", "records_parent", "links_pkey", "records_id"),
                     {"records_pkey", "records_parent", "links_pkey", "records_id"}),
    }
    levels = await _btree_levels(set(KEY_OF))
    for state in ("fresh", "analysed"):
        if state == "analysed":
            await _admin("ANALYZE kg.records; ANALYZE kg.node_keys; ANALYZE kg.scope_classes; ANALYZE kg.links")
        for name, (sql, args, must, indexes) in wants.items():
            async def go(tx, sql=sql, args=args) -> tuple[str, dict[str, Any]]:
                await tx.fetchval(kg_read.PROFILE)
                text = "\n".join(r[0] for r in await tx.fetch("EXPLAIN (COSTS OFF) " + sql, c.org, *args))
                ran = await tx.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, c.org, *args)
                return text, (json.loads(ran) if isinstance(ran, str) else ran)[0]
            for attempt in range(1, UNJUDGED_TRIES + 1):
                with _bound(c.org):
                    plan, ran = await pg_db.run(go, custom_plan=True)
                if "Seq Scan" in plan or any(t not in plan for t in must):
                    pytest.fail(f"{state} {name}: a scan the ids do not bound, or an index condition missing ({must})\n{plan}")
                bad = _not_seeks(ran, indexes, levels)
                # Heap fetches say a page the probe read lost its all-visible bit after the VACUUM (a write to the table, of any org, may land in the
                # free space the VACUUM left beside the case's rows): only the bound on pages is unjudged, so the tables are vacuumed and the statement measured again.
                if not bad or attempt == UNJUDGED_TRIES or not all(UNJUDGED in b for b in bad):
                    break
                await _vacuum_all_visible(TABLES)
            if bad:
                pytest.fail(f"{state} {name}: not a seek per key: {bad}\nwriting sessions: {await _writers()}\n{plan}")


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
async def test_a_chunk_of_asked_ids_is_read_without_compiling_the_statement(layer, pg_provider, pg_db) -> None:
    """The reader's statements are seeks, never worth compiling: under the reader's profile a full chunk of ids (``CHUNK``) is read without JIT, even with ``jit_above_cost``
    at 0 (whatever the version's cost model makes of the estimate: on PostgreSQL 17 it passes the default threshold at a full chunk, on 18 it does not). Without the profile
    the same statement is compiled, when the server has JIT at all."""
    c = await _case(layer, pg_provider, pg_db)
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, leaf) SELECT $1, 80000000 + g, 3, 'jit-r' || g, 3, $2, true FROM generate_series(1, $3) g",
                 c.org, c.app_sk, kg_read.CHUNK)
    await _admin("ANALYZE kg.records")
    ids = [f"jit-r{j}" for j in range(1, kg_read.CHUNK + 1)]

    async def plan(tx, *, profiled: bool) -> tuple[bool, dict[str, Any]]:
        await tx.fetchval("/* pipeshub:test.jit_always */ SELECT set_config('jit_above_cost', '0', true), set_config('jit_inline_above_cost', '0', true)")
        if profiled:
            await tx.fetchval(kg_read.PROFILE)
        ran = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + kg_read.BY_ID, c.org, ids)
        return await tx.fetchval("SELECT pg_jit_available()"), (json.loads(ran) if isinstance(ran, str) else ran)[0]
    with _bound(c.org):
        available, bare = await pg_db.run(lambda tx: plan(tx, profiled=False), custom_plan=True)
        _, read = await pg_db.run(lambda tx: plan(tx, profiled=True), custom_plan=True)
    assert "JIT" not in read, read["JIT"]
    assert ("JIT" in bare) == available, bare.get("JIT")      # the forcing works: the profile is what keeps it off


async def test_the_read_profile_ends_with_the_read_on_its_pooled_connection(pg_required: None, monkeypatch) -> None:
    """PROFILE (sorts and bitmap scans off, short lock and statement limits) is the read's own: after a read that succeeds and one that fails, run as a unit of its own or in a
    savepoint of a longer transaction, the settings are back in that transaction and in the next one on the same pooled connection."""
    monkeypatch.setenv("PG_POOL_MAX", "1")                       # one connection: every unit below runs on it
    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    org, access = _hex("read-profile-scope"), {"gated_app_ids": [], "by_connector": {}}

    async def settings(tx) -> dict[str, Any]:
        return dict(await tx.fetchrow("/* pipeshub:test.read_settings */ SELECT pg_backend_pid() AS pid, current_setting('enable_sort') AS sort, "
                                      "current_setting('enable_bitmapscan') AS bitmap, current_setting('statement_timeout') AS statement, current_setting('lock_timeout') AS lock, "
                                      "current_setting('jit') AS jit, current_setting('plan_cache_mode') AS plans"))

    async def walk(ids, vrids, acc) -> list:
        return []

    async def failing(tx, org, ids, access) -> kg_read.Decision:
        raise RuntimeError("the read failed")

    def unit(fn):  # noqa: ANN202
        return db.run(fn, isolation="repeatable_read", custom_plan=True)

    async def profiled(tx) -> dict[str, Any]:
        await tx.fetchval(kg_read.PROFILE)
        return await settings(tx)

    try:
        with _bound(org):
            before = await db.run(settings)
            assert (await db.run(profiled))["sort"] == "off" and (await db.run(profiled))["jit"] == "off"           # in force while the read runs
            assert (await db.run(profiled))["plans"] == "force_custom_plan" and before["plans"] != "force_custom_plan"
            for broken in (False, True):
                with monkeypatch.context() as m:
                    if broken:
                        m.setattr(kg_read, "decide", failing)          # fails after the profile was set
                    assert await kg_read.accessible_rows(unit, org, ["no-such-node"], [], access, walk) == []
                    assert await db.run(settings) == before

                    async def longer(tx) -> dict[str, Any]:
                        await kg_read.accessible_rows(lambda fn: kg_read.in_savepoint(tx, fn, profiled=True), org, ["no-such-node"], [], access, walk)
                        return await settings(tx)
                    assert await db.run(longer) == before
                    assert await db.run(settings) == before

                    async def listing(tx) -> dict[str, Any]:                 # the knowledge-hub listing: class_verdicts with no PROFILE
                        await kg_read.class_verdicts(tx, org, {1: [[50000001]]}, set())
                        return await settings(tx)
                    if broken:
                        m.setattr(kg_read, "LITERALS", "/* pipeshub:test.literals_fail */ SELECT 1 / 0 WHERE $1::text IS NOT NULL AND $2::bigint[] IS NOT NULL")
                        kg_read.LITERALS_KEPT.by_org.clear()          # the answer the read above kept for this epoch would hide the failing statement
                        with pytest.raises(asyncpg.DivisionByZeroError):
                            await db.run(listing)
                    else:
                        assert await db.run(listing) == before
                    assert await db.run(settings) == before
    finally:
        await db.close()

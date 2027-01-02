"""The record query on PostgreSQL: what only this store can get wrong. The answers themselves are held against the other stores' in ``../test_record_query_real_backends.py`` and
against a reference of their own in ``test_record_query_reference_pg.py``; here:

- wherever a scan starts from (the typed copy, a condition's edges, a container's pages, the organisation's records) and however small its windows, it finds the same records;
- the typed copy only narrows: a record changed, moved, restored or created after the copy, whose change still waits in the log, is found, and one of an unfinished copy too;
- another organisation's rows, and rows whose document names another organisation, are nobody's here;
- a count that stops at its cap or its time says "at least" of records the person can read, and shows nothing of the others;
- a role is noted with its edge and rolls back with it, and an ordinary batch leaves the connector's row alone.

Needs a migrated database: PG_CORE_URL (a ``pipeshub_connectors_login`` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
from collections import Counter
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from app.agents.actions.knowledge_graph.ops.record_query import render
from app.config.constants.arangodb import CollectionNames as C
from app.core.db import DbTimeout, uow
from app.modules.retrieval.entity_permissions import (
    AdmittedIds,
    EntityAccessError,
    get_entity_access_context,
)
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.folded import RowFields
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import (
    Pushdown,
    PushedFacts,
    PushedLinks,
    PushedPeople,
)
from app.services.graph_db.postgres import record_query as pg
from app.services.graph_db.postgres.kg.drainer import drain_org, lag
from app.utils import clock
from tests.integration.graph_db.postgres.pg_support import (
    OrgBound,
    copy_kg_of_org,
    new_org,
    statements,
)
from tests.integration.real_graph import connect_postgres

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("record-query-pg")
APPS = ("app-a", "app-b", "app-c")
TYPES = ("TICKET", "FILE", "MAIL", "WEBPAGE")
STATUSES = ("COMPLETED", "NOT_STARTED", "FAILED", "SKIPPED", None)


class Store:
    """One org on PostgreSQL: whole documents written and read as rows, and the provider bound to the org."""

    def __init__(self, graph: OrgBound, db: Any) -> None:  # noqa: ANN401
        self.graph, self.db, self.org = graph, db, graph.org

    async def sql(self, statement: str, *args: Any) -> list[Any]:  # noqa: ANN401
        return await self.graph._q(lambda tx: tx.fetch(statement, self.org, *args), None, write=True)

    async def nodes(self, coll: str, *docs: dict[str, Any]) -> None:
        await self.sql("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, $2, d->>'id', jsonb_strip_nulls(d) FROM jsonb_array_elements($3::jsonb) AS d
            ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = EXCLUDED.doc""", coll, json.dumps([{"orgId": self.org, **d} for d in docs]))

    async def edges(self, coll: str, *rows: tuple[str, str, str, str, dict[str, Any]]) -> None:
        await self.graph.batch_create_edges([{"from_collection": fc, "from_id": fi, "to_collection": tc, "to_id": ti, **props} for fc, fi, tc, ti, props in rows], coll)

    async def scan(self, pushed: Pushdown, *, apps: tuple[str, ...] = APPS, cap: int = 100_000, **kw: Any) -> list[str]:  # noqa: ANN401
        found = await self.graph.get_record_query_candidates(self.org, connector_ids=list(apps), pushdown=pushed, scan_cap=cap, timeout_seconds=60, **kw)
        assert not found.capped
        return [k.id for k in found.keys]


@contextmanager
def sent_by(monkeypatch: pytest.MonkeyPatch) -> Iterator[Counter[str]]:
    """:func:`statements`, undone at its end: a test may count many times."""
    with monkeypatch.context() as patch, statements(patch) as sent:
        yield sent


@pytest.fixture
async def s() -> AsyncIterator[Store]:
    async with connect_postgres(logger) as (graph, db, _org):
        store = Store(graph, db)
        await store.nodes("apps", *({"id": a, "name": a, "type": "JIRA", "appGroup": "JIRA", "scope": "team", "isActive": True} for a in APPS))
        yield store


def record(i: str, rng: random.Random, **props: Any) -> dict[str, Any]:  # noqa: ANN401
    """A record as a sync stores one, some of them trashed, placeholders or internal."""
    return {"id": i, "recordName": i, "externalRecordId": i, "connectorId": rng.choice(APPS), "connectorName": rng.choice(("JIRA", "LINEAR")), "recordType": rng.choice(TYPES),
            "recordGroupId": rng.choice(("top", "mid", "low", None)), "sourceLastModifiedTimestamp": rng.choice((None, rng.randrange(10**6))), "updatedAtTimestamp": rng.randrange(10**6),
            "sourceCreatedAtTimestamp": rng.choice((None, rng.randrange(10**6))), "extractionStatus": rng.choice(STATUSES), "indexingStatus": "COMPLETED",
            "isDeleted": rng.random() < 0.1 or None, "isPlaceholder": rng.random() < 0.05 or None, "isInternal": rng.random() < 0.05 or None, **props}


async def populate(s: Store, rng: random.Random, n: int = 120) -> list[str]:
    """Records in nested groups, tickets with a state and labels, and people, companies, topics and links between them."""
    ids = [f"r{i:03d}" for i in range(n)]
    docs = [record(i, rng) for i in ids]
    await s.nodes("records", *docs)
    await s.nodes("tickets", *({"id": d["id"], "stateCategory": rng.choice(("open", "done", None)), "labels": rng.choice((["web"], ["core", "web"], [], None))}
                               for d in docs if d["recordType"] == "TICKET"))
    await s.edges(C.IS_OF_TYPE.value, *(("records", d["id"], "tickets", d["id"], {}) for d in docs if d["recordType"] == "TICKET"))
    await s.nodes("recordGroups", *({"id": g, "connectorId": "app-a"} for g in ("top", "mid", "low")))
    await s.edges(C.NODE_RELATIONS.value, ("recordGroups", "top", "recordGroups", "mid", {"relationshipType": "PARENT_CHILD"}),
                  ("recordGroups", "mid", "recordGroups", "low", {"relationshipType": "PARENT_CHILD"}))
    await s.edges(C.BELONGS_TO.value, *(("records", d["id"], "recordGroups", d["recordGroupId"], {}) for d in docs if d["recordGroupId"]))
    await s.nodes("users", {"id": "ann", "fullName": "Ann", "email": "ann@x.test"}, {"id": "bob", "fullName": "Bob", "email": "bob@x.test"})
    await s.nodes("person", {"id": "pete", "fullName": "Pete", "email": "pete@y.test"})
    await s.nodes("organizations", {"id": "acme", "name": "Acme", "isExternal": True, "parentOrgId": s.org})
    await s.nodes("topics", {"id": "payroll", "name": "Payroll"})
    people = [("records", i, "person" if who == "pete" else "users", who, role) for i in ids for who, role in
              ((rng.choice(("ann", "bob", "pete")), "ASSIGNED_TO"), (rng.choice(("ann", "bob", "pete")), "REPORTED_BY")) if rng.random() < 0.6]
    await s.graph.batch_create_entity_relations([
        *({"_from": f"{fc}/{fi}", "_to": f"{tc}/{ti}", "edgeType": role, "createdAtTimestamp": 1} for fc, fi, tc, ti, role in people),
        *({"_from": f"users/{rng.choice(('ann', 'bob'))}", "_to": f"records/{i}", "edgeType": "MENTIONED_IN", "createdAtTimestamp": 1} for i in rng.sample(ids, 20)),
        *({"_from": f"records/{i}", "_to": "organizations/acme", "edgeType": rng.choice(("FOR_ACCOUNT", "MENTIONS")), "createdAtTimestamp": 1} for i in rng.sample(ids, 30))])
    await s.edges(C.BELONGS_TO_TOPIC.value, *(("records", i, "topics", "payroll", {}) for i in rng.sample(ids, 30)))
    await s.edges(C.RECORD_LINKS.value, *(("records", a, "records", b, {"relationshipType": rng.choice(("BLOCKS", "RELATED"))}) for a, b in (rng.sample(ids, 2) for _ in range(60))))
    return ids


def questions(rng: random.Random, ids: list[str]) -> list[Pushdown]:
    """One pushdown for every place a scan can start from, and some that join two."""
    role = [PushedPeople(edges=["ASSIGNED_TO"], ids=["ann", "pete"])]
    topic, near = [{"type": "topic", "id": "payroll"}], [PushedLinks(ids=rng.sample(ids, 5), relation=rng.choice((None, "BLOCKS")))]
    return [Pushdown(), Pushdown(record_types=["TICKET", "FILE"]), Pushdown(record_types=["TICKET"], state_categories=[["open"]]), Pushdown(sources=["LINEAR"]),
            Pushdown(updated=[None, 500_000]), Pushdown(created=[250_000, None]), Pushdown(role_missing=[["ASSIGNED_TO"]]), Pushdown(people=role),
            Pushdown(people=[*role, PushedPeople(edges=["REPORTED_BY", "MENTIONED_IN"], ids=["bob"])]), Pushdown(entities=topic), Pushdown(entities=[*topic, {"type": "person", "id": "bob"}]),
            Pushdown(entities=[{"type": "record", "id": ids[0]}]), Pushdown(organizations=[["acme"]]), Pushdown(links=near), Pushdown(links=near, record_types=["MAIL"]),
            Pushdown(containers=[["mid"]]), Pushdown(containers=[["top"], ["mid", "low"]]), Pushdown(containers=[["top"]], entities=topic), Pushdown(records=[rng.sample(ids, 40), rng.sample(ids, 60)]),
            Pushdown(lists=[{"property": "labels", "values": ["CORE"]}], record_types=["TICKET"])]


@pytest.mark.parametrize("seed", range(3))
async def test_every_start_and_every_window_size_find_the_same_records(s: Store, monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    rng = random.Random(seed)
    ids = await populate(s, rng)
    asked = questions(rng, ids)
    within = [None, [{"apps": ["app-a"], "groups": ["low"], "records": rng.sample(ids, 10)}]]
    want = [[await s.scan(q, within=limit) for limit in within] for q in asked]
    assert sum(bool(found[0]) for found in want) >= len(asked) - 2, "a question that finds nothing tests no start"
    used: Counter[str] = Counter()

    async def as_before(label: str) -> None:
        with sent_by(monkeypatch) as sent:
            for q, before in zip(asked, want, strict=True):
                for limit, found in zip(within, before, strict=True):
                    assert await s.scan(q, within=limit) == found, (label, q, limit)
        used.update(sent)

    monkeypatch.setattr(pg, "WINDOW_FIRST", 3)
    monkeypatch.setattr(pg, "WINDOW_MAX", 9)
    monkeypatch.setattr(pg, "PAGE", 4)
    await as_before("small windows")
    await copy_kg_of_org(s.db, s.org)
    assert not used["kg.record_query_seed"], "nothing was copied yet"
    await as_before("the typed copy")
    assert used["kg.record_query_seed"] and used["graph.record_query_seed_groups"] and used["graph.record_query_seed_undecided"]
    monkeypatch.setenv("PG_KG_READ", "0")
    before = used["kg.record_query_seed"]
    await as_before("the typed copy switched off")
    assert used["kg.record_query_seed"] == before
    monkeypatch.delenv("PG_KG_READ")
    monkeypatch.setattr(pg, "SEED_MAX", 3)      # nothing is narrow: the organisation's records are read whatever is asked
    used.clear()
    await as_before("no start is narrow enough")
    assert used["graph.record_query_in_org"] > used["graph.record_query_by_ids"]


async def test_a_record_whose_type_the_typed_copy_leaves_empty_is_still_found_by_it(s: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy refuses a type longer than its column takes and keeps the row without one, so it is not exact for that connector: a scan does not start from it."""
    long, live = "T" * 65, {"isDeleted": None, "isPlaceholder": None, "isInternal": None}
    await s.nodes("records", *(record(i, random.Random(3), recordType=kind, **live) for i, kind in (("odd", long), ("plain", "TICKET"))))
    assert await s.scan(Pushdown(record_types=[long])) == ["odd"]
    await copy_kg_of_org(s.db, s.org)
    assert [(r["id"], r["record_type"]) for r in await s.sql("SELECT id, record_type FROM kg.records WHERE org_id = $1 AND kind = 3 ORDER BY id")] == [("odd", None), ("plain", "TICKET")]
    with sent_by(monkeypatch) as sent:
        assert await s.scan(Pushdown(record_types=[long])) == ["odd"]
        assert await s.scan(Pushdown(record_types=["TICKET"])) == ["plain"]
    assert sent["graph.record_query_in_org"] == 2 and not sent["kg.record_query_seed"]


# ---- the typed copy narrows and never decides ------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(4))
async def test_a_change_that_still_waits_for_the_typed_copy_is_seen_at_once(s: Store, monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    """A random history of records written, moved, trashed, restored, retyped and deleted, the log drained now and then and in part: after every step the scan that starts from
    the typed copy finds what the scan of the documents finds."""
    rng = random.Random(seed)
    ids = [f"r{i:02d}" for i in range(30)]
    await s.nodes("records", *(record(i, rng) for i in ids[:20]))
    await copy_kg_of_org(s.db, s.org)
    asked = [Pushdown(), Pushdown(record_types=["TICKET"]), Pushdown(record_types=["TICKET", "MAIL"])]
    changes = ({"isDeleted": True}, {"isDeleted": False}, {"isPlaceholder": True}, {"isPlaceholder": False}, {"isInternal": False}, *({"connectorId": a} for a in (*APPS, None, "app-later")),
               *({"recordType": t} for t in TYPES), {"recordName": "renamed"})
    waited = started_from_the_copy = 0
    for step in range(60):
        roll = rng.random()
        if roll < 0.2:
            await s.nodes("records", record(rng.choice(ids), rng))
        elif roll < 0.7:
            some = rng.sample(ids, rng.choice((1, 1, 2, 5)))
            await s.sql("UPDATE graph.nodes SET doc = jsonb_strip_nulls(doc || $3::jsonb) WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])", some, json.dumps(rng.choice(changes)))
        elif roll < 0.8:
            await s.sql("DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = $2", rng.choice(ids))
        elif roll < 0.85:      # a connector whose records were there first
            await s.nodes("apps", {"id": "app-later", "name": "later", "type": "JIRA", "isActive": True})
        else:
            await drain_org(s.db, s.org, max_rows=rng.choice((1, 3, None)))
        waited += bool(await lag(s.db, s.org))
        for q in asked:
            for apps in (APPS, APPS[:1], (*APPS, "app-later")):
                with monkeypatch.context() as off:
                    off.setenv("PG_KG_READ", "0")
                    want = await s.scan(q, apps=apps)
                with sent_by(monkeypatch) as sent:
                    assert await s.scan(q, apps=apps) == want, (step, q, apps)
                started_from_the_copy += sent["kg.record_query_seed"]
    assert waited > 20 and started_from_the_copy > 200, (waited, started_from_the_copy)


async def test_a_copy_of_another_shape_or_not_finished_is_not_read(s: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await s.nodes("records", {"id": "r1", "connectorId": "app-a", "recordType": "FILE"}, {"id": "r2", "connectorId": "app-b", "recordType": "FILE"})
    await copy_kg_of_org(s.db, s.org)

    async def starts() -> Counter[str]:
        with sent_by(monkeypatch) as sent:
            assert set(await s.scan(Pushdown())) == {"r1", "r2"}
        return sent
    assert (await starts())["kg.record_query_seed"] == 1
    owner = await asyncpg.connect(os.environ["PG_ADMIN_URL"])      # no service may write this table
    try:
        for column, value, undo in (("backfill_cursor", "'r1'", "'done'"), ("code_epoch", "code_epoch - 1", "code_epoch + 1")):
            state = "UPDATE kg.projection_state s SET {} = {} FROM kg.node_keys k WHERE s.org_id = $1 AND k.org_id = $1 AND k.coll = 1 AND k.id = 'app-b' AND s.app_sk = k.sk"
            assert await owner.execute(state.format(column, value), s.org) == "UPDATE 1"
            sent = await starts()
            assert not sent["kg.record_query_seed"] and sent["graph.record_query_in_org"] == 1, column
            with sent_by(monkeypatch) as sent:      # the other connector's copy is finished all the same
                assert await s.scan(Pushdown(), apps=("app-a",)) == ["r1"]
            assert sent["kg.record_query_seed"] == 1, column
            await owner.execute(state.format(column, undo), s.org)
    finally:
        await owner.close()
    assert (await starts())["kg.record_query_seed"] == 1


# ---- another organisation ----------------------------------------------------------------------------------------------------------------------------------

async def test_another_organisation_holds_the_same_ids_and_neither_sees_the_others(s: Store) -> None:
    other = Store(OrgBound(s.graph._p, new_org()), s.db)
    try:
        for store, name in ((s, "ours"), (other, "theirs")):
            await store.nodes("apps", *({"id": a, "name": a, "type": "JIRA", "isActive": True} for a in APPS))
            await store.nodes("records", *({"id": i, "recordName": f"{name} {i}", "connectorId": "app-a", "recordType": "TICKET"} for i in ("r1", "r2", f"only-{name}")))
            await store.nodes("users", {"id": "ann", "fullName": f"Ann of {name}"})
            await store.graph.batch_create_entity_relations([
                {"_from": f"records/{i}", "_to": "users/ann", "edgeType": "ASSIGNED_TO", "createdAtTimestamp": 1} for i in ("r1", f"only-{name}")])
        asked = Pushdown(people=[PushedPeople(edges=["ASSIGNED_TO"], ids=["ann"])])
        for store, name in ((s, "ours"), (other, "theirs")):
            await copy_kg_of_org(store.db, store.org)
            assert set(await store.scan(Pushdown())) == {"r1", "r2", f"only-{name}"}
            assert set(await store.scan(asked)) == {"r1", f"only-{name}"}
            rows = await store.graph.get_record_query_rows(store.org, admitted=AdmittedIds.for_system_job(store.org, ["r1", "r2", "only-ours", "only-theirs"]), pushdown=Pushdown())
            assert {r["_key"]: r["recordName"] for r in rows} == {i: f"{name} {i}" for i in ("r1", "r2", f"only-{name}")}
            assert {p["name"] for r in rows for p in r["people"]} == {f"Ann of {name}"}
            counted = await store.graph.count_record_query_rows(
                store.org, admitted=AdmittedIds.for_system_job(store.org, ["r1", "r2", "only-ours", "only-theirs"]), pushdown=Pushdown(facts=PushedFacts(person_edges=["ASSIGNED_TO"])),
                fields=RowFields((("recordName", "recordName"),), person=("role", "id", "name")))
            assert {row["recordName"]: n for row, n in counted} == {f"{name} {i}": 1 for i in ("r1", "r2", f"only-{name}")}
            assert {p["name"] for row, _ in counted for p in row["people"]} == {f"Ann of {name}"}
            assert await store.graph.backfill_role_carriers(store.org, "app-a") is True
        await s.nodes("apps", {"id": "app-theirs", "orgId": other.org, "name": "x", "type": "JIRA"})
        assert await s.graph.get_role_carriers(s.org, ["app-a", "app-theirs"]) == {"app-a": frozenset({"TICKET:ASSIGNED_TO"})}
    finally:
        for table in ("edges", "nodes"):
            await other.sql(f"DELETE FROM graph.{table} WHERE org_id = $1")


async def test_a_row_whose_document_names_another_organisation_is_in_no_part_of_an_answer(s: Store) -> None:
    """No writer leaves one, and none is counted: a record, a person, a company, a linked record and a parent of another organisation."""
    theirs = {"orgId": "elsewhere"}
    await s.nodes("records", {"id": "ours", "connectorId": "app-a", "recordType": "WEBPAGE"}, {"id": "stray", "connectorId": "app-a", "recordType": "WEBPAGE", **theirs})
    await s.nodes("users", {"id": "zed", "fullName": "Zed", **theirs})
    await s.nodes("person", {"id": "xena", "fullName": "Xena", **theirs})
    await s.nodes("organizations", {"id": "rival", "name": "Rival", "isExternal": True, "parentOrgId": "elsewhere"}, {"id": "own", "name": "Own", "isExternal": False, "parentOrgId": s.org})
    await s.graph.batch_create_entity_relations([
        {"_from": f"records/{r}", "_to": to, "edgeType": role, "createdAtTimestamp": 1} for r in ("ours", "stray") for to, role in
        (("users/zed", "ASSIGNED_TO"), ("users/zed", "COMMENTED_BY"), ("person/xena", "REPORTED_BY"), ("organizations/rival", "FOR_ACCOUNT"), ("organizations/own", "MENTIONS"))])
    await s.edges(C.RECORD_LINKS.value, ("records", "ours", "records", "stray", {"relationshipType": "BLOCKS"}))
    await s.edges(C.NODE_RELATIONS.value, ("records", "stray", "records", "ours", {"relationshipType": "PARENT_CHILD"}))
    (row,) = await s.graph.get_record_query_rows(s.org, admitted=AdmittedIds.for_system_job(s.org, ["ours", "stray"]), pushdown=Pushdown(facts=PushedFacts(parents=True, all_organizations=True)))
    assert (row["_key"], row["people"], row["organizations"], row["links"], row["parentIds"]) == ("ours", [], [], [], [])
    counted = await s.graph.count_record_query_rows(
        s.org, admitted=AdmittedIds.for_system_job(s.org, ["ours", "stray"]), fields=RowFields((("recordType", "recordType"),), person=("role", "id"), commenter_edges=True),
        pushdown=Pushdown(facts=PushedFacts(people=["zed", "xena"], person_edges=["ASSIGNED_TO", "REPORTED_BY"])))
    assert counted == [({"recordType": "WEBPAGE", "commenterEdges": 0, "people": []}, 1)]
    for copied in (False, True):
        if copied:
            await copy_kg_of_org(s.db, s.org)
        assert await s.scan(Pushdown()) == ["ours"]
        # To this organisation nobody holds the role, and no condition on a stranger finds a record.
        assert await s.scan(Pushdown(role_missing=[["ASSIGNED_TO", "REPORTED_BY"]])) == ["ours"]
        for q in (Pushdown(people=[PushedPeople(edges=["ASSIGNED_TO"], ids=["zed"])]), Pushdown(people=[PushedPeople(edges=["REPORTED_BY"], ids=["xena"])]),
                  Pushdown(entities=[{"type": "person", "id": "zed"}]), Pushdown(links=[PushedLinks(ids=["stray"], relation=None)]), Pushdown(records=[["stray"]])):
            assert await s.scan(q) == [], q
        # "ours" is not classified yet, so a company it may still name is unknown, never a match.
        assert await s.scan(Pushdown(organizations=[["rival"]])) == ["ours"]
        walk = Pushdown(walk={"ids": ["stray"], "link_relations": [], "depth": 2, "record_types": ["WEBPAGE"]})
        found = await s.graph.get_record_query_candidates(s.org, connector_ids=list(APPS), pushdown=walk, scan_cap=100)
        assert (found.keys, found.walk) == ([], ())


# ---- a count that stops ------------------------------------------------------------------------------------------------------------------------------------

HIDDEN = "zz-hidden-canary"


async def shared_world(s: Store, *, readable: int, hidden: int) -> None:
    """Tickets of app-a that Ann may read one by one, and more that she may not: every one of those is newer, belongs to a person, a company and a state of its own."""
    await s.nodes("apps", {"id": "app-a", "name": "Tracker", "type": "JIRA", "appGroup": "JIRA", "scope": "team", "isActive": True, "permissionModel": "RECORD_LEVEL"})
    await s.nodes("users", {"id": "ann", "userId": "ann", "fullName": "Ann", "email": "ann@x.test", "isActive": True},
                  {"id": "hid", "userId": "hid", "fullName": f"{HIDDEN} person", "email": f"{HIDDEN}@x.test", "isActive": True})
    ours, theirs = [f"m{i:04d}" for i in range(readable)], [f"{'a' if i % 2 else 'z'}{i:04d}" for i in range(hidden)]      # before and after ours by key
    await s.nodes("records", *({"id": i, "recordName": i if i in ours else f"{HIDDEN} {i}", "connectorId": "app-a", "recordType": "TICKET", "extractionStatus": "COMPLETED", "indexingStatus": "COMPLETED",
                                "sourceLastModifiedTimestamp": n if i in ours else 10**6 + n} for n, i in enumerate((*ours, *theirs))))
    await s.nodes("tickets", *({"id": i, "status": "OPEN" if i in ours else "DONE", "sourceStatus": "Open" if i in ours else f"{HIDDEN} status", "labels": ["web"] if i in ours else [HIDDEN],
                                "storyPoints": 1 if i in ours else 1000, "stateCategory": "open"} for i in (*ours, *theirs)))
    await s.edges(C.IS_OF_TYPE.value, *(("records", i, "tickets", i, {}) for i in (*ours, *theirs)))
    await s.edges(C.USER_APP_RELATION.value, ("users", "ann", "apps", "app-a", {"syncState": "COMPLETED"}))
    await s.edges(C.PERMISSION.value, *(("users", "ann", "records", i, {"type": "USER", "role": "READER"}) for i in ours))
    await s.graph.batch_create_entity_relations([{"_from": f"records/{i}", "_to": "users/ann" if i in ours else "users/hid", "edgeType": "ASSIGNED_TO", "createdAtTimestamp": 1} for i in (*ours, *theirs)])


async def ask(s: Store, query: dict[str, Any], *, named: bool = False, **kw: Any) -> tuple[Any, str]:  # noqa: ANN401
    """The answer Ann gets and the text the assistant reads, with nothing of a hidden ticket in either. ``named``: her question holds the hidden word itself."""
    q = RecordQuery.model_validate({"where": [{"field": "record_type", "in": ["TICKET"]}], "top": 20, "limit": 50, **query})
    context = await get_entity_access_context(s.graph, org_id=s.org, user_id="ann")
    result = await engine.run_record_query(s.graph, context, q, people_and_companies=True, **kw)
    text = render(q, result)
    assert named or HIDDEN not in result.model_dump_json() + repr(result.matched_ids) + text
    assert all(str(r["record_id"]).startswith("m") for r in result.rows)
    assert (result.value or 0) <= len(result.matched_ids) == result.total      # a hidden ticket has 1000 points
    return result, text


GROUPED: tuple[dict[str, Any], ...] = ({"group_by": {"field": "status"}}, {"group_by": {"field": "source_status"}}, {"group_by": {"field": "labels"}}, {"group_by": {"person_role": "assignee"}},
                                       {"group_by": {"by_person": True}}, {"aggregate": {"op": "sum", "field": "points"}}, {"sort": "updated desc"})


@pytest.mark.parametrize("copied", [False, True])
async def test_the_records_a_person_cannot_read_are_in_no_total_group_sum_or_row(s: Store, *, copied: bool) -> None:
    await shared_world(s, readable=7, hidden=60)
    if copied:
        await copy_kg_of_org(s.db, s.org)
    for query in GROUPED:
        result, text = await ask(s, query, window=10)
        assert (result.total, result.approximate, len(result.rows)) == (7, False, 7), query
        assert "7 matching records you can open (exact)" in text
        assert {g.count for g in result.groups} <= {7} and sum(g.count for g in [*result.groups, *result.unassigned]) == (7 if result.groups else 0)
    # What only hidden tickets hold is not there at all.
    for where in ({"field": "source_status", "in": [f"{HIDDEN} status"]}, {"field": "labels", "in": [HIDDEN]}, {"person": {"role": "assignee", "ids": ["hid"]}}):
        result, _ = await ask(s, {"where": [where]}, named=True)
        assert (result.total, result.approximate, result.unjudged) == (0, False, 0), where


async def test_a_count_cut_off_by_its_cap_says_at_least_of_the_readable_records_alone(s: Store) -> None:
    await shared_world(s, readable=7, hidden=60)
    told = set()
    for cap in (3, 10, 25, 40, 66, 67, 200):
        for query in GROUPED:
            result, text = await ask(s, query, window=5, scan_cap=cap, candidate_ceiling=cap)
            assert result.total <= 7 and all(g.count <= 7 for g in result.groups)
            whole = result.total == 7 and not result.approximate
            if result.approximate:
                assert f"at least {result.total}" in text.lower(), text
            elif not whole:      # stopped among records none of which Ann can read: that is all it says
                assert result.stopped_before_any and result.total == 0 and "(exact)" not in text
            told.add((result.approximate, result.stopped_before_any))
    assert told >= {(False, False), (True, False), (False, True)}


async def test_a_count_whose_time_is_up_between_two_windows_says_at_least_of_the_readable_records_alone(s: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await shared_world(s, readable=7, hidden=60)
    monkeypatch.setattr(pg, "_next_window", lambda _size, _seconds: 10)
    monkeypatch.setattr(pg, "WINDOW_FIRST", 10)
    now, slow = [0.0], [0.0]
    real = uow.Tx.fetch

    async def fetch(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if "graph.record_query_in_org" in sql:
            now[0] += slow[0]      # what a window costs
        return await real(self, sql, *args)
    monkeypatch.setattr(uow.Tx, "fetch", fetch)
    totals = {}
    with clock.use_monotonic(lambda: now[0]):
        for cost in (0.0, 2.0, 4.0, 6.0, 9.0, 30.0):
            slow[0] = cost
            for query in GROUPED:
                result, text = await ask(s, query, window=100)
                totals[cost] = result.total
                assert result.approximate is (0 < result.total and cost > 2.0), (cost, text)
                if cost > 2.0:      # 7 windows: more than 20 seconds
                    assert not result.checked_all and "(exact)" not in text and result.stopped_before_any is (result.total == 0), (cost, text)
    assert totals[0.0] == totals[2.0] == 7 and totals[30.0] == 0 and sorted(totals.values(), reverse=True) == list(totals.values()), totals


async def test_a_scan_the_store_ends_is_an_error_and_never_an_answer(s: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await shared_world(s, readable=3, hidden=3)
    monkeypatch.setattr(pg, "_IN_ORG", pg._IN_ORG.replace("SELECT r.id,", "SELECT pg_sleep(30)::text || r.id AS id,"))
    with pytest.raises(DbTimeout):
        await s.graph.get_record_query_candidates(s.org, connector_ids=["app-a"], pushdown=Pushdown(), scan_cap=10, timeout_seconds=0.3)
    monkeypatch.setattr(engine, "_SERVER_GRACE_SECONDS", 0.3)
    with pytest.raises(EntityAccessError):
        await ask(s, {}, deadline_seconds=0.1)


# ---- the containers' pages, the order and odd values -------------------------------------------------------------------------------------------------------

async def test_a_container_key_the_vetted_page_refuses_is_read_all_the_same(s: Store) -> None:
    wide = "g" * 300
    await s.nodes("recordGroups", {"id": wide, "connectorId": "app-a"})
    await s.nodes("records", {"id": "r1", "connectorId": "app-a", "recordGroupId": wide}, {"id": "r2", "connectorId": "app-a", "recordGroupId": "other"})
    assert await s.scan(Pushdown(containers=[[wide]])) == ["r1"]


async def test_a_page_that_ends_with_a_key_the_vetted_page_refuses_is_followed_by_the_rest(s: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page goes on after the last id of the one before it, and the function takes no longer one than ``KEY_MAX``."""
    monkeypatch.setattr(pg, "PAGE", 2)
    longest, longer = [f"{i}{'r' * (pg.KEY_MAX - 1)}" for i in range(5)], [f"{i}{'r' * pg.KEY_MAX}" for i in range(5)]
    for group, ids in (("fits", longest), ("does-not", longer)):
        await s.nodes("recordGroups", {"id": group, "connectorId": "app-a"})
        await s.nodes("records", *({"id": i, "connectorId": "app-a", "recordGroupId": group} for i in ids))
        assert await s.scan(Pushdown(containers=[[group]])) == ids, group


async def test_the_pages_of_a_container_and_the_levels_of_a_walk_end_with_the_time_and_say_so(s: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Either takes many statements, of which each may run for 5 seconds. What is read once the time is up is one window, and a cut answer holds no record that is no match."""
    await s.nodes("recordGroups", {"id": "team", "connectorId": "app-a"})
    await s.nodes("records", *({"id": f"r{i:02d}", "connectorId": "app-a", "recordGroupId": "team" if i % 2 else "other", "recordType": "TICKET"} for i in range(60)))
    await s.edges(C.NODE_RELATIONS.value, *(("records", f"r{i:02d}", "records", f"r{i + 1:02d}", {"relationshipType": "PARENT_CHILD"}) for i in range(9)))
    monkeypatch.setattr(pg, "PAGE", 4)
    monkeypatch.setattr(pg, "WINDOW_FIRST", 10)
    now, cost, sent = [0.0], [0.0], []
    real = uow.Tx.fetch

    async def fetch(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if (tag := re.search(r"record_query_(seed_groups|walk)", sql)) is not None:
            sent.append(tag[1])
            now[0] += cost[0]
        return await real(self, sql, *args)
    monkeypatch.setattr(uow.Tx, "fetch", fetch)
    walk = Pushdown(walk={"ids": ["r00"], "link_relations": [], "depth": 8, "record_types": ["TICKET"], "link_direction": "any"})
    with clock.use_monotonic(lambda: now[0]):
        for pushed, whole, statements in ((Pushdown(containers=[["team"]]), {f"r{i:02d}" for i in range(1, 60, 2)}, 8), (walk, {f"r{i:02d}" for i in range(1, 9)}, 9)):
            for seconds, reads in ((0.0, statements), (7.0, 3)):      # 22 seconds are given, and it stops at 20
                cost[0] = seconds
                sent.clear()
                found = await s.graph.get_record_query_candidates(s.org, connector_ids=["app-a"], pushdown=pushed, scan_cap=1_000, timeout_seconds=22)
                ids = {k.id for k in found.keys} if pushed is not walk else {e.id for e in found.walk if e.id in whole}
                assert len(sent) == reads and (found.capped or found.walk_capped) is (seconds > 0) and ids <= whole and (ids == whole) is (seconds == 0), (sent, sorted(ids))


async def test_an_uploads_time_is_the_oldest_where_the_deployment_says_so(s: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await s.nodes("records", {"id": "upload", "connectorId": "app-a", "sourceLastModifiedTimestamp": 900, "sourceTimestampOrigin": "upload"},
                  {"id": "dated", "connectorId": "app-a", "sourceLastModifiedTimestamp": 5}, {"id": "synced", "connectorId": "app-a", "updatedAtTimestamp": 7})
    assert await s.scan(Pushdown()) == ["upload", "synced", "dated"]
    monkeypatch.setattr(pg, "upload_times_undated", lambda: True)
    assert await s.scan(Pushdown()) == ["synced", "dated", "upload"]


async def test_a_value_of_another_kind_than_a_sync_writes_fails_no_scan(s: Store) -> None:
    await s.nodes("records", {"id": "r1", "connectorId": "app-a", "recordType": "TICKET", "sourceLastModifiedTimestamp": "yesterday", "updatedAtTimestamp": {"at": 1}, "sourceCreatedAtTimestamp": [1],
                              "sourceAttributes": {"a": 1}, "extractionStatus": 7, "isDeleted": "no", "recordGroupId": 5, "valuesAsOf": 3})
    await s.nodes("tickets", {"id": "r1", "labels": "web", "stateCategory": 5})
    await s.edges(C.IS_OF_TYPE.value, ("records", "r1", "tickets", "r1", {}))
    # A date that is none is not compared and not guessed at; a list that is none is not judged by the store.
    assert await s.scan(Pushdown(created=[5, 10])) == [] == await s.scan(Pushdown(updated=[5, 10]))
    assert await s.scan(Pushdown(lists=[{"property": "labels", "values": ["CORE"]}])) == ["r1"]
    assert await s.scan(Pushdown(attributes=[{"needle": '"a"', "values": ["1"], "chunk": 1}])) == ["r1"]
    (row,) = await s.graph.get_record_query_rows(s.org, admitted=AdmittedIds.for_system_job(s.org, ["r1"]), pushdown=Pushdown())
    assert row["ticket"]["labels"] == "web" and row["updatedAt"] == "yesterday"


# ---- role carriers -----------------------------------------------------------------------------------------------------------------------------------------

def assigned(i: str, role: str = "ASSIGNED_TO") -> dict[str, Any]:
    return {"_from": f"records/{i}", "_to": "users/ann", "edgeType": role, "createdAtTimestamp": 1}


async def test_a_role_is_noted_with_its_edge_and_an_ordinary_batch_leaves_the_connector_alone(s: Store) -> None:
    await s.nodes("records", *({"id": i, "connectorId": "app-a", "recordType": "TICKET"} for i in ("r1", "r2")), {"id": "stray", "recordType": "TICKET"})
    await s.nodes("users", {"id": "ann", "fullName": "Ann"})

    async def row() -> tuple[Any, ...]:
        (r,) = await s.sql("SELECT xmin::text AS version, doc->'roleCarriers' AS pairs FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = 'app-a'")
        return r["version"], json.loads(r["pairs"] or "[]")
    untouched, _ = await row()
    txn = await s.graph.begin_transaction(read=[], write=[])
    await s.graph.batch_create_entity_relations([assigned("r1")], txn)
    await s.graph.rollback_transaction(txn)
    assert await row() == (untouched, [])      # neither the edge nor the note
    await s.graph.batch_create_entity_relations([assigned("r1"), assigned("stray"), assigned("not-there")])
    noted, pairs = await row()
    assert noted != untouched and pairs == ["TICKET:ASSIGNED_TO"]
    await s.graph.batch_create_entity_relations([assigned("r1"), assigned("r2")])
    await s.graph.replace_record_entity_relations("r2", ["users"], "INFERRED", [assigned("r2")])
    assert await row() == (noted, pairs)       # nothing new: the connector's row is not written, nor locked
    await s.graph.replace_records_entity_relations({"r1": [assigned("r1", "REPORTED_BY")], "r2": [assigned("r2")]}, ["users"], "INFERRED")
    assert (await row())[1] == ["TICKET:ASSIGNED_TO", "TICKET:REPORTED_BY"]


async def test_the_pairs_of_a_graph_copied_from_another_store_are_read_and_kept(s: Store) -> None:
    from app.services.graph_db.common.utils import role_carriers_version

    await s.nodes("apps", {"id": "app-a", "roleCarrier:TICKET:ASSIGNED_TO": True, "roleCarriersVersion": role_carriers_version()})
    assert await s.graph.get_role_carriers(s.org, ["app-a"]) == {"app-a": frozenset({"TICKET:ASSIGNED_TO"})}
    await s.nodes("records", {"id": "d1", "connectorId": "app-a", "recordType": "DEAL"})
    await s.nodes("users", {"id": "ann"})
    await s.graph.batch_create_entity_relations([assigned("d1", "OWNED_BY")])
    assert await s.graph.get_role_carriers(s.org, ["app-a"]) == {"app-a": frozenset({"TICKET:ASSIGNED_TO", "DEAL:OWNED_BY"})}


async def test_a_backfill_asked_for_more_than_a_page_reads_every_record(s: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "PAGE", 5)
    await s.nodes("records", *({"id": f"r{i:02d}", "connectorId": "app-a", "recordType": "TICKET"} for i in range(17)))
    await s.nodes("users", {"id": "ann"})
    await s.edges(C.ENTITY_RELATIONS.value, ("records", "r16", "users", "ann", {"edgeType": "ASSIGNED_TO"}))      # by the generic writer, which notes nothing
    pages = 1
    while not await s.graph.backfill_role_carriers(s.org, "app-a", limit=500):
        assert await s.graph.get_role_carriers(s.org, ["app-a"]) == {"app-a": None}
        pages += 1
    assert pages == 4 and await s.graph.get_role_carriers(s.org, ["app-a"]) == {"app-a": frozenset({"TICKET:ASSIGNED_TO"})}

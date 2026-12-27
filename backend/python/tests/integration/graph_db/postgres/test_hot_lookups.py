"""The code graph's hot lookups (blocks by record or by connector and name, code files by path) and the pages of one connector's records on PostgreSQL: they are served by the vetted
reads of graph_0003 and graph_0006 (row-level security keeps a plain statement from the expression indexes), and answer exactly what the plain statements answered.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

import pytest

from app.core.db.uow import Tx
from app.core.org_context import OrgContext, bind

from .pg_support import OrgBound, StandInProvider, new_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

# The statements as the provider sent them before the vetted reads (a null filter also matches an absent key in the first).
OLD_FILTERS = """SELECT n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2
    AND NOT EXISTS (SELECT 1 FROM unnest($3::text[], $4::text[]) f(k, v)
        WHERE CASE WHEN f.v = 'null' THEN coalesce(n.doc->f.k, 'null'::jsonb) <> 'null'::jsonb ELSE n.doc->f.k IS DISTINCT FROM f.v::jsonb END)"""
OLD_PAGE = """SELECT n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.id > $3)
    AND NOT EXISTS (SELECT 1 FROM unnest($6::text[], $7::text[]) f(k, v) WHERE n.doc->f.k IS DISTINCT FROM f.v::jsonb)
    ORDER BY n.id OFFSET $4 LIMIT $5"""


@pytest.fixture
async def world(pg_db) -> AsyncIterator[tuple[OrgBound, OrgBound]]:
    a, b = OrgBound(StandInProvider(logging.getLogger("hot"), pg_db), new_org()), OrgBound(StandInProvider(logging.getLogger("hot"), pg_db), new_org())
    for p in (a, b):                     # the same ids and keys in both orgs
        blocks = [{"_key": f"b{i:04d}", "orgId": p.org, "recordId": "r1" if i < 1500 else "r2", "connectorId": "c1" if i % 5 else "c2",
                   "nameFolded": f"n{i % 7}", "qualifiedName": f"m::f{i}", **({"flag": None} if i % 11 == 0 else {})} for i in range(1600)]
        blocks.append({"_key": "bx", "orgId": p.org, "recordId": "r1", "connectorId": "c1"})            # no nameFolded, qualifiedName
        await p.batch_upsert_nodes(blocks, "blocks")
        await p.batch_upsert_nodes([{"_key": f"f{i}", "orgId": p.org, "filePath": f"src/p{i % 3}/f{i}.py"} for i in range(30)], "codeFiles")
        # two connectors' records, their keys interleaved; 40 of c1's 2,000 are queued, the last of them past its first page of 1,000
        await p.batch_upsert_nodes([{"_key": f"r{i:04d}", "orgId": p.org, "connectorId": "c2" if i % 6 == 5 else "c1", "indexingStatus": "QUEUED" if i % 60 == 0 else "COMPLETED",
                                     **({"reason": None} if i % 9 == 0 else {})} for i in range(2400)], "records")
        await p.batch_upsert_nodes([{"_key": f"m{i}", "threadId": f"t{i % 3}", "conversationIndex": f"i{i}"} for i in range(9)], "mails")
    # a block of A alone, a code file of A alone
    await a.batch_upsert_nodes([{"_key": "only-a", "orgId": a.org, "recordId": "r1", "connectorId": "c1", "nameFolded": "n1"}], "blocks")
    await a.batch_upsert_nodes([{"_key": "fa", "orgId": a.org, "filePath": "src/only-a.py"}], "codeFiles")
    yield a, b
    for p in (a, b):
        with bind(OrgContext(p.org, None, "job", "job:test", "t")):
            await pg_db.run(lambda tx, o=p.org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


async def old(pg_db, org, sql, *args) -> list:
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        return await pg_db.run(lambda tx: tx.fetch(sql, org, *args))


def keys(docs) -> list[str]:
    return sorted(d["_key"] if "_key" in d else d["id"] for d in docs)


def row_ids(rows) -> list[str]:
    return [json.loads(r["doc"])["id"] if isinstance(r["doc"], str) else r["doc"]["id"] for r in rows]


def raw_keys(rows) -> list[str]:
    return sorted(row_ids(rows))


def shapes(org) -> list[tuple[str, dict]]:
    return [
        ("blocks", {"orgId": org, "recordId": "r1", "qualifiedName": "m::f3", "connectorId": "c1"}),
        ("blocks", {"orgId": org, "recordId": "r1", "connectorId": "c1"}),                         # more than a page of 1000 blocks
        ("blocks", {"orgId": org, "recordId": "r1"}),
        ("blocks", {"orgId": org, "recordId": "r1", "flag": None}),                                # a null filter matches an absent or null field
        ("blocks", {"orgId": org, "recordId": "r1", "nameFolded": None}),
        ("blocks", {"orgId": org, "recordId": "r2", "flag": False}),
        ("blocks", {"orgId": org, "recordId": "nope", "connectorId": "c1"}),                        # a record with no blocks
        ("blocks", {"orgId": "someone-else", "recordId": "r1"}),                                    # another org's value in the filter
        ("blocks", {"orgId": org, "connectorId": "c1", "nameFolded": "n1"}),
        ("blocks", {"orgId": org, "connectorId": "c2", "nameFolded": "n3"}),
        ("blocks", {"connectorId": "c1", "nameFolded": "n1", "recordId": "r2"}),
        ("blocks", {"orgId": org, "connectorId": "c1", "nameFolded": "absent"}),
        ("codeFiles", {"orgId": org, "filePath": "src/p1/f4.py"}),
        ("codeFiles", {"orgId": org, "filePath": "src/only-a.py"}),
        ("codeFiles", {"orgId": org, "filePath": "src/none.py"}),
        ("mails", {"threadId": "t1"}),
        ("mails", {"threadId": "t1", "conversationIndex": "i4"}),
        ("blocks", {"orgId": org, "qualifiedName": "m::f3"}),                                       # no indexed key: the plain statement
        ("blocks", {"recordId": 5}),                                                               # not a string: the plain statement
        ("apps", {"orgId": org}),
        ("records", {"connectorId": "c1"}),
        ("records", {"orgId": org, "connectorId": "c1", "indexingStatus": "QUEUED"}),               # few of many: the page goes on through the connector
        ("records", {"orgId": org, "connectorId": "c2", "indexingStatus": "COMPLETED"}),
        ("records", {"orgId": org, "connectorId": "c1", "indexingStatus": "FAILED"}),
        ("records", {"orgId": org, "connectorId": "c1", "reason": None}),
        ("records", {"orgId": "someone-else", "connectorId": "c1"}),
        ("records", {"orgId": org, "indexingStatus": "QUEUED"}),                                    # no connector: the plain statement
        ("records", {"orgId": org, "connectorId": None}),
    ]


async def test_get_nodes_by_filters_answers_what_the_plain_statement_answered(world, pg_db) -> None:
    for p in world:
        for coll, f in shapes(p.org):
            expected = await old(pg_db, p.org, OLD_FILTERS, coll, list(f), [json.dumps(v) for v in f.values()])
            got = await p.get_nodes_by_filters(coll, f, raise_on_error=True)
            assert keys(got) == raw_keys(expected), (p.org, coll, f)
    a, b = world
    # both directions, spelled out: A's own rows are found and none of them leaks into B's answer
    assert "only-a" in keys(await a.get_nodes_by_filters("blocks", {"recordId": "r1", "connectorId": "c1"}))
    assert "only-a" not in keys(await b.get_nodes_by_filters("blocks", {"recordId": "r1", "connectorId": "c1"}))
    assert await b.get_nodes_by_filters("codeFiles", {"filePath": "src/only-a.py"}) == []
    assert len(await a.get_nodes_by_filters("blocks", {"recordId": "r1"})) == 1502        # past one page of the vetted read


async def test_get_documents_paginated_answers_what_the_plain_statement_answered(world, pg_db) -> None:
    for p in world:
        for coll, f in shapes(p.org):
            for skip, limit, after in ((0, 50, None), (3, 10, None), (0, 1000, None), (0, 2000, None), (10, 20, "b0100"), (0, 5, "zzzz")):
                expected = await old(pg_db, p.org, OLD_PAGE, coll, after, skip, limit, list(f), [json.dumps(v) for v in f.values()])
                got = await p.get_documents_paginated(coll, skip=skip, limit=limit, filters=f, sort_field="_key", after_key=after, raise_on_error=True)
                assert [d["_key"] for d in got] == row_ids(expected), (p.org, coll, f, skip, limit, after)


async def test_a_hot_lookup_is_sent_to_its_vetted_read(world, monkeypatch) -> None:
    sent: list[str] = []
    real = Tx.fetch

    async def spy(self, sql, *args) -> list:
        sent.append(sql)
        return await real(self, sql, *args)
    monkeypatch.setattr(Tx, "fetch", spy)
    a, _ = world
    await a.get_nodes_by_filters("codeFiles", {"orgId": a.org, "filePath": "src/p1/f4.py"})
    await a.get_nodes_by_filters("blocks", {"orgId": a.org, "recordId": "r1", "qualifiedName": "m::f3", "connectorId": "c1"})
    await a.get_documents_paginated("blocks", limit=5, filters={"orgId": a.org, "connectorId": "c1", "nameFolded": "n1"}, sort_field="_key")
    await a.get_nodes_by_filters("mails", {"threadId": "t1", "conversationIndex": "i4"})
    await a.get_nodes_by_filters("blocks", {"orgId": a.org, "qualifiedName": "m::f3"})
    served = ("code_files_by_path", "blocks_by_record", "blocks_by_name", "mails_by_thread", "records_page_by_connector")
    assert [next((n for n in served if n in s), "plain") for s in sent if "graph." in s] == ["code_files_by_path", "blocks_by_record", "blocks_by_name", "mails_by_thread", "plain"]
    sent.clear()        # one connector's records: its own pages, as many as the matches take, never a walk of the organisation's records
    got = await a.get_documents_paginated("records", limit=200, filters={"orgId": a.org, "connectorId": "c1", "indexingStatus": "QUEUED"}, sort_field="_key")
    assert len(got) == 40 and {next((n for n in served if n in s), "plain") for s in sent if "graph." in s} == {"records_page_by_connector"} and len(sent) == 3
    sent.clear()        # rows to skip are dropped inside the database, by the plain statement
    await a.get_documents_paginated("records", skip=200, limit=200, filters={"orgId": a.org, "connectorId": "c1"}, sort_field="_key")
    assert [next((n for n in served if n in s), "plain") for s in sent if "graph." in s] == ["plain"]


async def test_a_long_after_key_is_read_by_the_plain_statement_and_a_full_page_by_the_next_page_of_the_vetted_read(world, pg_db, monkeypatch) -> None:
    """An ``after_key`` over the function's bound would be refused (and ``get_nodes_by_filters`` would answer nothing). More matches than one page are
    read page after page by the vetted read, in one repeatable-read unit (one snapshot): the plain statement reads every document of the collection."""
    a, _ = world
    f = {"orgId": a.org, "recordId": "r1"}
    for coll, by in (("blocks", f), ("records", {"orgId": a.org, "connectorId": "c1"})):
        expected = await old(pg_db, a.org, OLD_PAGE, coll, "a" * 300, 0, 5, list(by), [json.dumps(v) for v in by.values()])
        got = await a.get_documents_paginated(coll, limit=5, filters=by, sort_field="_key", after_key="a" * 300, raise_on_error=True)
        assert [d["_key"] for d in got] == row_ids(expected) and len(got) == 5, coll
    sent: list[str] = []
    real = Tx.fetch

    async def spy(self, sql, *args) -> list:
        sent.append(sql)
        return await real(self, sql, *args)
    monkeypatch.setattr(Tx, "fetch", spy)
    assert len(await a.get_nodes_by_filters("blocks", f, raise_on_error=True)) == 1502
    assert [next(n for n in ("blocks_by_record", "get_nodes_by_filters") if n in s) for s in sent if "graph." in s] == ["blocks_by_record", "blocks_by_record"]
    sent.clear()
    paths = [{"_key": f"g{i:04d}", "orgId": a.org, "filePath": "src/common.py"} for i in range(2000)]      # one path in 2000 repositories
    await a.batch_upsert_nodes(paths, "codeFiles")
    got = await a.get_nodes_by_filters("codeFiles", {"orgId": a.org, "filePath": "src/common.py"}, return_fields=["_key"], raise_on_error=True)
    assert sorted(d["_key"] for d in got) == [p["_key"] for p in paths]
    assert [next(n for n in ("code_files_by_path", "get_nodes_by_filters") if n in s) for s in sent if "graph." in s] == ["code_files_by_path"] * 3
    sent.clear()
    assert len(await a.get_nodes_by_filters("blocks", {**f, "qualifiedName": "m::f3"}, raise_on_error=True)) == 1       # fewer than a page: the vetted read alone
    assert [("blocks_by_record" in s) for s in sent if "graph." in s] == [True]


async def test_the_pages_of_a_lookup_read_one_snapshot(world, monkeypatch) -> None:
    """A row another session commits between two pages, with a key past the cursor, is not in the answer: every page reads the snapshot of the first."""
    import os

    import asyncpg

    from app.services.graph_db.postgres import core

    a, _ = world
    f = {"orgId": a.org, "recordId": "r1"}
    before = sorted(d["_key"] for d in await a.get_nodes_by_filters("blocks", f, raise_on_error=True))
    assert len(before) == 1502
    real, pages = core._hot_rows, []

    async def first_page_then_a_commit(*args: object, **kw: object) -> list:
        rows = await real(*args, **kw)
        pages.append(len(rows))
        if len(pages) == 1:          # another session commits a match past the cursor before the second page is read
            con = await asyncpg.connect(os.environ["PG_CORE_URL"])          # the service login the fixture already needs, as the app uses it
            try:
                async with con.transaction():
                    await con.execute("SELECT set_config('role', 'pipeshub_connectors', true), set_config('app.org_id', $1, true)", a.org)
                    await con.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'blocks', 'zzzz', $2::jsonb)", a.org,
                                      json.dumps({"id": "zzzz", "orgId": a.org, "recordId": "r1", "connectorId": "c1"}))
            finally:
                await con.close()
        return rows
    monkeypatch.setattr(core, "_hot_rows", first_page_then_a_commit)
    got = sorted(d["_key"] for d in await a.get_nodes_by_filters("blocks", f, raise_on_error=True))
    assert pages[:2] == [1000, 502] and got == before, (pages, len(got), "zzzz" in got)
    monkeypatch.undo()
    assert "zzzz" in [d["_key"] for d in await a.get_nodes_by_filters("blocks", f, raise_on_error=True)]       # committed: the next read sees it

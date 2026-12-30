"""``get_person_nodes`` on PostgreSQL, against a real database: the members and outsiders of one email are one person, an id of
another org names no one, a member and an outsider sharing an id both come back told apart by their collection, and the email
mates are read through the vetted read of graph_0006 (row-level security keeps a plain statement from the email indexes), the plain
statement only past the function's bounds. The record-query methods refuse here (``test_postgres_provider.py`` pins that).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from app.core.db.uow import Tx
from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres.base import NotImplementedInPostgres

from .pg_support import OrgBound, StandInProvider, new_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


async def seed(p: OrgBound) -> None:
    await p.batch_upsert_nodes([
        {"_key": "u-ann", "orgId": p.org, "userId": "x1", "email": "Ann@X.com", "fullName": "Ann Lee", "isActive": True},
        {"_key": "u-ann-zd", "orgId": p.org, "userId": "x2", "email": "ann@x.com", "fullName": "", "isActive": True},
        {"_key": "u-bob", "orgId": p.org, "userId": "x3", "email": "bob@x.com", "fullName": "Bob Stone", "isActive": True},
        {"_key": "same", "orgId": p.org, "userId": "x4", "email": "cy@x.com", "fullName": "Cy Member", "isActive": True},
        {"_key": "u-noemail", "orgId": p.org, "userId": "x5", "fullName": "No Email", "isActive": True},
    ], "users")
    await p.batch_upsert_nodes([
        {"_key": "p-ann", "orgId": p.org, "fullName": "Ann Lee", "email": "ANN@x.com"},
        {"_key": "same", "orgId": p.org, "fullName": "Ola Outsider", "email": "ola@ext.io"},
    ], "person")


@pytest.fixture
async def world(pg_db) -> AsyncIterator[tuple[OrgBound, OrgBound]]:
    a = OrgBound(StandInProvider(logging.getLogger("pn"), pg_db), new_org())
    b = OrgBound(StandInProvider(logging.getLogger("pn"), pg_db), new_org())
    try:          # a seed that fails part way still leaves nothing behind
        await seed(a)
        await b.batch_upsert_nodes([{"_key": "only-b", "orgId": b.org, "userId": "y1", "email": "ann@x.com", "fullName": "Ann Elsewhere",
                                     "isActive": True}], "users")
        yield a, b
    finally:
        from app.core.org_context import OrgContext, bind
        for p in (a, b):
            with bind(OrgContext(p.org, None, "job", "job:test", "t")):
                await pg_db.run(lambda tx, o=p.org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


def spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    real = Tx.fetch

    async def wrap(self, sql, *args) -> object:
        if "pipeshub:graph." in sql:
            sent.append(sql.split("pipeshub:graph.")[1].split(" ")[0])
        return await real(self, sql, *args)
    monkeypatch.setattr(Tx, "fetch", wrap)
    return sent


def _keys(rows: list[dict]) -> list[tuple[str, str]]:
    return [(r["collection"], r["id"]) for r in rows]


async def test_the_members_and_outsiders_of_one_email_are_one_person(world, monkeypatch: pytest.MonkeyPatch) -> None:
    a, _ = world
    sent = spy(monkeypatch)
    rows = await a.get_person_nodes(a.org, ["u-ann"])
    assert _keys(rows) == [("person", "p-ann"), ("users", "u-ann"), ("users", "u-ann-zd")]
    assert {r["id"]: (r["name"], r["email"]) for r in rows}["u-ann"] == ("Ann Lee", "Ann@X.com")
    assert sent == ["get_person_nodes", "get_person_nodes_by_email_vetted"]
    assert _keys(await a.get_person_nodes(a.org, ["p-ann"])) == _keys(rows)          # from the outsider's side too


async def test_an_id_of_another_org_or_of_no_node_names_no_one(world) -> None:
    a, b = world
    assert await a.get_person_nodes(a.org, ["only-b", "no-such-node"]) == []
    assert _keys(await b.get_person_nodes(b.org, ["only-b"])) == [("users", "only-b")]          # the same email in b is b's alone
    assert await b.get_person_nodes(a.org, ["u-ann"]) == []          # an org argument other than the ambient org reads nothing


async def _take_out_of_the_org(pg_db, org: str, other: str) -> None:
    """Rows of ``org``: ``u-ann-zd`` names ``other`` as its own orgId, ``p-ann`` has none. Both have the email of ``u-ann``."""
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        await pg_db.run(lambda tx: tx.execute(
            "UPDATE graph.nodes SET doc = doc || jsonb_build_object('orgId', $2::text) WHERE org_id = $1 AND id = 'u-ann-zd'", org, other), write=True)
        await pg_db.run(lambda tx: tx.execute("UPDATE graph.nodes SET doc = doc - 'orgId' WHERE org_id = $1 AND id = 'p-ann'", org), write=True)


async def test_a_node_whose_own_org_id_is_not_this_org_is_nobody_by_its_id(world, pg_db) -> None:
    a, b = world
    await _take_out_of_the_org(pg_db, a.org, b.org)
    assert await a.get_person_nodes(a.org, ["u-ann-zd", "p-ann"]) == []


@pytest.mark.parametrize("page", [None, 0], ids=["vetted read", "plain statement"])
async def test_a_node_whose_own_org_id_is_not_this_org_does_not_join_a_person_by_email(world, pg_db, monkeypatch: pytest.MonkeyPatch, page: int | None) -> None:
    a, b = world
    if page is not None:
        monkeypatch.setattr("app.services.graph_db.postgres.identity._PRINCIPALS_PAGE", page)
    await _take_out_of_the_org(pg_db, a.org, b.org)
    assert _keys(await a.get_person_nodes(a.org, ["u-ann"])) == [("users", "u-ann")]


async def test_a_member_and_an_outsider_sharing_an_id_both_come_back_apart(world) -> None:
    a, _ = world
    rows = await a.get_person_nodes(a.org, ["same"])
    assert _keys(rows) == [("person", "same"), ("users", "same")]
    assert {r["collection"]: r["email"] for r in rows} == {"person": "ola@ext.io", "users": "cy@x.com"}


async def test_a_node_without_an_email_is_a_person_on_its_own_and_the_limit_holds(world, monkeypatch: pytest.MonkeyPatch) -> None:
    a, _ = world
    sent = spy(monkeypatch)
    assert _keys(await a.get_person_nodes(a.org, ["u-noemail"])) == [("users", "u-noemail")]
    assert sent == ["get_person_nodes"]          # no email asked, so no email read
    assert _keys(await a.get_person_nodes(a.org, ["u-ann"], limit=2)) == [("person", "p-ann"), ("users", "u-ann")]


async def test_a_full_page_of_email_mates_is_read_by_the_plain_statement(world, monkeypatch: pytest.MonkeyPatch) -> None:
    a, _ = world
    monkeypatch.setattr("app.services.graph_db.postgres.identity._PRINCIPALS_PAGE", 0)      # a page can never be short
    sent = spy(monkeypatch)
    assert _keys(await a.get_person_nodes(a.org, ["u-ann"])) == [("person", "p-ann"), ("users", "u-ann"), ("users", "u-ann-zd")]
    assert sent == ["get_person_nodes", "get_person_nodes_by_email_vetted", "get_person_nodes_by_email"]


async def test_the_record_query_refuses_on_postgresql(world) -> None:
    a, _ = world
    with pytest.raises(NotImplementedInPostgres):
        await a.get_record_query_rows(a.org, admitted=None, pushdown=None)


async def test_the_asked_nodes_and_their_email_mates_are_read_in_one_snapshot(world, monkeypatch: pytest.MonkeyPatch) -> None:
    # An email moving between two reads would join two people into one.
    a, _ = world
    isolations: list[str] = []
    real = a._p._db.run

    async def run(fn, **kw) -> object:
        isolations.append(kw.get("isolation", "read_committed"))
        return await real(fn, **kw)
    monkeypatch.setattr(a._p._db, "run", run)
    sent = spy(monkeypatch)
    assert _keys(await a.get_person_nodes(a.org, ["u-ann"])) == [("person", "p-ann"), ("users", "u-ann"), ("users", "u-ann-zd")]
    assert sent == ["get_person_nodes", "get_person_nodes_by_email_vetted"]
    assert isolations == ["repeatable_read"]


@pytest.mark.parametrize("full_page", [False, True], ids=["by_the_function", "by_the_plain_statement"])
async def test_a_node_of_this_orgs_rows_that_names_another_org_names_no_one(
    world, pg_db, monkeypatch: pytest.MonkeyPatch, full_page: bool,
) -> None:
    """Asked for by id, or found by a member's email: such a node is in neither answer."""
    from app.core.org_context import OrgContext, bind

    a, b = world
    if full_page:
        monkeypatch.setattr("app.services.graph_db.postgres.identity._PRINCIPALS_PAGE", 0)
    stray = """UPDATE graph.nodes SET doc = doc || jsonb_build_object('orgId', $2::text)
        WHERE org_id = $1 AND coll = 'users' AND id = 'u-ann-zd'"""
    with bind(OrgContext(a.org, None, "job", "job:test", "t")):
        await pg_db.run(lambda tx: tx.execute(stray, a.org, b.org), write=True)
    assert _keys(await a.get_person_nodes(a.org, ["u-ann"])) == [("person", "p-ann"), ("users", "u-ann")]
    assert await a.get_person_nodes(a.org, ["u-ann-zd"]) == []

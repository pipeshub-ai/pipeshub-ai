"""kg while one connector of the org is deleted: the other connectors are still read from it, a change to one of theirs is left to the worker, and the copy of the connector that is
going is neither verified nor made again."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

import app.services.graph_db.postgres.delete as delete_module
from app.services.graph_db.postgres.kg import bootstrap, net
from app.services.graph_db.postgres.kg.drainer import drain_org, serving_apps

from .kg_fresh import difference_lines
from .pg_support import new_org
from .test_kg_derivation import ctx, edge, prov
from .test_kg_net import no_jitter as no_jitter
from .test_kg_service import _defaults  # noqa: F401

if TYPE_CHECKING:
    from app.core.db import Tx

pytestmark = [pytest.mark.integration, pytest.mark.timeout(240)]


async def world(pg_db, *, across: bool = False) -> tuple[Any, str]:
    """``gone``: a folder with two files, in a record group that a group with one member may read; ``stays``: one record (``across``: a child of that folder too). kg serves both."""
    p, org = prov(pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": org, "name": "Org"}], "organizations")
        await p.batch_upsert_nodes([{"_key": a, "name": a, "type": "DRIVE", "orgId": org} for a in ("gone", "stays")], "apps")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u1@example.com"}], "users")
        await p.batch_upsert_nodes([{"_key": "members", "orgId": org, "connectorId": "gone"}], "groups")
        await p.batch_upsert_nodes([{"_key": "space", "groupName": "Space", "connectorId": "gone", "orgId": org}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": r, "recordName": r, "connectorId": "stays" if r == "s1" else "gone", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}
                                    for r in ("a-folder", "f1", "f2", "s1")], "records")
        await p.batch_create_edges([edge("u1", "users", a, "apps") for a in ("gone", "stays")], "userAppRelation")
        await p.batch_create_edges([edge("space", "recordGroups", "gone", "apps"), *(edge(r, "records", "space", "recordGroups") for r in ("a-folder", "f1", "f2"))], "belongsTo")
        await p.batch_create_edges([edge("a-folder", "records", r, "records", relationshipType="PARENT_CHILD") for r in ("f1", "f2", *(["s1"] if across else []))], "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", "members", "groups", type="USER"), edge("members", "groups", "space", "recordGroups", type="GROUP", role="READER"),
                                    edge("u1", "users", "f1", "records", type="USER", role="READER"), edge("u1", "users", "s1", "records", type="USER", role="READER")], "permission")
    due: dict = {}
    for _ in range(40):
        await bootstrap.bring_to_enforce(pg_db, org, due)
        if await modes(p, org) == {"gone": "enforce", "stays": "enforce"}:
            return p, org
    raise AssertionError("not enforced")


async def modes(p, org: str) -> dict[str, str]:
    with ctx(org):
        rows = await p._q(lambda tx: tx.fetch("""SELECT k.id, s.mode FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk
            WHERE s.org_id = $1 AND k.coll = 1""", org), None)
    return {r["id"]: r["mode"] for r in rows}


async def stop_after_the_folder(p, org: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The delete of ``gone`` has removed the folder and stopped: its files are still there."""
    real = delete_module._remove_records

    async def once(tx: Tx, org_: str, ids: list[str]) -> int:
        if ids != ["a-folder"]:
            raise RuntimeError("worker killed")
        return await real(tx, org_, ids)
    monkeypatch.setattr(delete_module, "_CHUNK", 1)
    monkeypatch.setattr(delete_module, "_remove_records", once)
    with ctx(org):
        await p.update_node("gone", "apps", {"status": "DELETING"})
        assert (await p.delete_connector_instance("gone", org))["partial"] is True
    monkeypatch.setattr(delete_module, "_remove_records", real)


async def test_the_other_connectors_are_read_from_kg_all_through_the_delete(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker is far behind and takes only what it must for the others, the changes of the group's members: nothing else that the delete logs takes another connector off."""
    p, org = await world(pg_db)
    monkeypatch.setattr(delete_module, "_CHUNK", 1)
    real = p._q
    served: list[bool] = []

    async def unit(fn: Any, transaction: str | None, **kw: Any) -> Any:      # noqa: ANN401
        out = await real(fn, transaction, **kw)
        if await real(lambda tx: tx.fetchval("SELECT EXISTS (SELECT 1 FROM kg.graph_changes WHERE org_id = $1 AND app_id = '' AND '4:u1' = ANY(ends))", org), None):
            await drain_org(pg_db, org)
        served.append("stays" in await real(lambda tx: serving_apps(tx, org, ["stays"]), None))
        return out
    monkeypatch.setattr(p, "_q", unit)
    with ctx(org):
        assert (await p.delete_connector_instance("gone", org))["success"] is True
    assert len(served) > 10 and all(served)
    await drain_org(pg_db, org)
    assert await difference_lines(p, org) == []


async def test_a_change_to_a_record_of_another_connector_waits_for_the_worker(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    p, org = await world(pg_db, across=True)
    await stop_after_the_folder(p, org, monkeypatch)
    with ctx(org):
        named = await p._q(lambda tx: tx.fetchval("SELECT count(*) FROM kg.graph_changes WHERE org_id = $1 AND app_id = 'stays' AND '3:s1' = ANY(ends)", org), None)
        assert named == 1 and (await p.delete_connector_instance("gone", org))["success"] is True
    await drain_org(pg_db, org)
    assert await difference_lines(p, org) == []          # s1 has no parent any more


async def test_the_copy_of_a_connector_that_is_going_is_neither_verified_nor_made_again(pg_db, no_jitter, monkeypatch: pytest.MonkeyPatch) -> None:
    p, org = await world(pg_db)
    await stop_after_the_folder(p, org, monkeypatch)
    await drain_org(pg_db, org)
    assert await net.verify_due(pg_db, org, {}) == 1 and await modes(p, org) == {"gone": "enforce", "stays": "enforce"}
    await net.demote(pg_db, org, ["gone"], source="test", why="taken off")
    for _ in range(3):
        await bootstrap.bring_to_enforce(pg_db, org, {})
    assert await modes(p, org) == {"gone": "legacy", "stays": "enforce"}

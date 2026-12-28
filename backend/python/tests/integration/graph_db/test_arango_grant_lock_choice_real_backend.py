"""Two writers of one record's grants lock one document, whatever changes while they run: ArangoDB.

A record's grants are locked by its app's document, or by its org's when the app has none (``_LOCK_NODES_AQL``). What decides that may not
change between two writers, or each locks its own document and both commit: a replace that left both sets, a revocation lost. So an app
document made or removed while a writer holds the lock waits for it (``_lock_orgs_of_apps``); a writer that cannot see a record another one
is creating inserts no grant into it (the creator locks by what it wrote); and records moved to another app hold their old app's document
from the move's start. In each case A replaces the grants under the lock and holds it, the change comes, B replaces them, and A commits:
the record holds one writer's grants. Runs in backend-matrix's ArangoDB job. Environment: ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.core.org_context import for_org
from app.exceptions.graph_db_exceptions import GraphWriteError
from app.services.graph_db import attr_rev
from app.services.graph_db.arango import arango_http_provider
from app.services.graph_db.deletion_log import DELETION_LOG
from tests.integration.graph_db import grant_writers_support as gw
from tests.integration.real_graph import backend_unavailable, connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(180)]

R, U, P, A, ORGS = gw.R, gw.U, gw.P, gw.A, "organizations"
WRITE = [R, P, A, ORGS, U]
JOB = "grant-writers"


@pytest.fixture
async def arango() -> AsyncIterator[Any]:
    try:
        provider = await connect_arango(logging.getLogger("arango-lock-choice-it"), "grant_writers_it")
    except Exception as exc:
        backend_unavailable("arango", exc)
    yield provider
    await provider.disconnect()


def _app(w: gw.World, key: str | None = None, **fields: Any) -> dict:  # noqa: ANN401
    key = key or w.conn
    return {"_key": key, "id": key, "name": "gw", "type": "DRIVE", "appGroup": "Google", "scope": "team", "orgId": w.org, "isActive": True,
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **fields}


async def _logged(arango: Any, org: str, key: str) -> list[dict[str, Any]]:  # noqa: ANN401
    """The deletion log rows of the node ``key``."""
    return await arango.http_client.execute_aql(
        f"FOR r IN {DELETION_LOG} FILTER r.orgId == @org AND r.nodeId == @key RETURN KEEP(r, 'coll', 'scope', 'connectorId')", {"org": org, "key": key})


async def _remove_and_unlog(arango: Any, w: gw.World) -> None:  # noqa: ANN401
    try:
        await gw.remove(arango, w)
    finally:      # after it: its deletes write rows too
        await arango.http_client.execute_aql(f"FOR r IN {DELETION_LOG} FILTER r.orgId == @org REMOVE r IN {DELETION_LOG}", {"org": w.org})


async def _begin(arango: Any) -> str:  # noqa: ANN401
    txn = await arango.begin_transaction([R, P], WRITE)
    await arango.http_client.execute_aql("RETURN 1", {}, txn_id=txn)      # its snapshot
    return txn


async def _replace(arango: Any, txn: str, rec: str, user: str) -> BaseException | None:  # noqa: ANN401
    """B's replace: the error it met (its transaction then rolled back), or None (it wrote and holds its transaction open)."""
    try:
        await arango.replace_edges_to(rec, R, [gw._grant(user, rec)], P, txn)
    except Exception as exc:      # the outcome under test
        await arango.rollback_transaction(txn)
        return exc
    return None


async def _holders(arango: Any, rec: str) -> list[str]:  # noqa: ANN401
    return sorted(gw._holder(e) for e in await arango.get_edges_to_node(f"{R}/{rec}", P, raise_on_error=True))


@pytest.fixture
def lock_met(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Set once a write of the provider met a lock another transaction holds."""
    met, is_conflict = asyncio.Event(), arango_http_provider._is_write_conflict

    def told(exc: Exception) -> bool:
        conflict = is_conflict(exc)
        if conflict:
            met.set()
        return conflict

    monkeypatch.setattr(arango_http_provider, "_is_write_conflict", told)
    return met


async def _went_at_once(task: asyncio.Task, lock_met: asyncio.Event) -> bool:
    """Whether ``task`` finished without meeting a held lock; returns as soon as either is known."""
    met = asyncio.create_task(lock_met.wait())
    try:
        await asyncio.wait([task, met], timeout=60, return_when=asyncio.FIRST_COMPLETED)
        assert task.done() or lock_met.is_set(), "the write neither finished nor met a lock"
        return not lock_met.is_set()
    finally:
        met.cancel()


async def test_an_app_document_made_while_a_writer_holds_the_orgs_lock_waits_for_it(arango: Any, lock_met: asyncio.Event) -> None:  # noqa: ANN401
    """The record's app has no document, so A locks the org's. Made at once, the app would be B's lock and B's replace would add to A's."""
    w = await gw.seed(arango, 3, 1)
    rec, u1, u2 = w.shared, w.users[1], w.users[2]
    try:
        with for_org(w.org, job=JOB):
            await arango.http_client.execute_aql("FOR d IN apps FILTER d._key == @k REMOVE d IN apps", {"k": w.conn})
            a = await _begin(arango)
            await arango.replace_edges_to(rec, R, [gw._grant(u1, rec)], P, a)
            made = asyncio.create_task(arango.batch_upsert_nodes([_app(w)], A))
            made_at_once = await _went_at_once(made, lock_met)
            b = await _begin(arango)
            refused = await _replace(arango, b, rec, u2)
            await arango.commit_transaction(a)
            await asyncio.wait_for(made, 90)
            if refused is None:
                await arango.commit_transaction(b)
            got = await _holders(arango, rec)
        assert got in ([u1], [u2]), f"both writers' grants (the app was made at once: {made_at_once}): {got}"
        assert not made_at_once, "the app document was made while a writer held its org's lock"
        assert await arango.get_document(w.conn, A) is not None
    finally:
        await gw.remove(arango, w)


async def test_an_app_document_removed_while_a_writer_holds_its_lock_waits_for_it(arango: Any, lock_met: asyncio.Event) -> None:  # noqa: ANN401
    """A locks the app's document. Removed at once, the org's would be B's lock and B's replace would add to A's."""
    w = await gw.seed(arango, 3, 1)
    rec, u1, u2 = w.shared, w.users[1], w.users[2]
    try:
        with for_org(w.org, job=JOB):
            a = await _begin(arango)
            await arango.replace_edges_to(rec, R, [gw._grant(u1, rec)], P, a)
            gone = asyncio.create_task(arango.delete_nodes([w.conn], A))
            gone_at_once = await _went_at_once(gone, lock_met)
            b = await _begin(arango)
            refused = await _replace(arango, b, rec, u2)
            await arango.commit_transaction(a)
            removal = (await asyncio.gather(gone, return_exceptions=True))[0]
            if refused is None:
                await arango.commit_transaction(b)
            got = await _holders(arango, rec)
        assert got in ([u1], [u2]), f"both writers' grants (the app was removed at once: {gone_at_once}): {got}"
        assert not gone_at_once, f"the app document's removal did not wait for the writer that holds it: {removal!r}"
        assert removal is True
    finally:
        try:
            with for_org(w.org, job=JOB):
                if await arango.get_document(w.conn, A) is None:
                    await arango.batch_upsert_nodes([_app(w)], A)
        finally:
            await gw.remove(arango, w)


async def test_a_writer_that_cannot_see_a_record_another_is_creating_inserts_no_grant_into_it(arango: Any) -> None:  # noqa: ANN401
    """A creates the record and replaces its grants (locking its app's document); B began before and cannot see the record."""
    w = await gw.seed(arango, 3, 1)
    rec, u1, u2 = f"{w.conn}-new", w.users[1], w.users[2]
    w.records.append(rec)
    try:
        with for_org(w.org, job=JOB):
            a = await _begin(arango)
            b = await _begin(arango)
            await arango.batch_upsert_nodes([gw._record(rec, 9, w)], R, a)
            await arango.replace_edges_to(rec, R, [gw._grant(u1, rec)], P, a)
            refused = await _replace(arango, b, rec, u2)
            await arango.commit_transaction(a)
            if refused is None:
                await arango.commit_transaction(b)
            got = await _holders(arango, rec)
        assert got in ([u1], [u2]), f"both writers' grants: {got}"
        assert isinstance(refused, GraphWriteError), refused
        assert "no document" in str(refused)
    finally:
        await gw.remove(arango, w)


async def test_a_revoke_on_a_node_with_no_document_still_runs(arango: Any) -> None:  # noqa: ANN401
    """Grants can outlive their node: deleting them needs no document (the bound org's is the lock); only an insert is refused."""
    w = await gw.seed(arango, 3, 1)
    rec, u1 = w.shared, w.users[1]
    try:
        with for_org(w.org, job=JOB):
            await arango.batch_create_edges([gw._grant(u1, rec)], P)
            await arango.http_client.execute_aql("FOR d IN records FILTER d._key == @k REMOVE d IN records", {"k": rec})
            with pytest.raises(GraphWriteError, match="no document"):
                await arango.batch_create_edges([gw._grant(w.users[2], rec)], P)
            await arango.delete_edge(u1, U, rec, R, P)
            assert await _holders(arango, rec) == []
    finally:
        await gw.remove(arango, w)


async def test_records_moved_to_another_app_take_turns_with_a_writer_that_locked_the_old_one(
    arango: Any, lock_met: asyncio.Event, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    """A legacy knowledge base's records move from the shared hub app to the knowledge base's own (``migrate_legacy_kb_to_app``). Moved
    while A holds the hub's document, the new app would be B's lock and B's replace would add to A's; the move waits for A. The record group
    it removes leaves its deletion log row."""
    w = await gw.seed(arango, 3, 1)
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)      # the switch the log is written behind
    hub, kb, rec, u1, u2 = f"knowledgeBase_{w.org}", f"{w.conn}-kb", f"{w.conn}-kbr", w.users[1], w.users[2]
    group = {"_key": kb, "id": kb, "groupName": "kb", "orgId": w.org, "connectorId": hub, "connectorName": "KB", "groupType": "KB",
             "externalGroupId": kb, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    w.records.append(rec)
    try:
        with for_org(w.org, job=JOB):
            await arango.batch_upsert_nodes([_app(w, hub, type="KB", appGroup="Local Storage")], A)
            await arango.batch_upsert_nodes([group], "recordGroups")
            await arango.batch_upsert_nodes([{**gw._record(rec, 8, w), "connectorId": hub, "externalGroupId": kb}], R)
            a = await _begin(arango)
            await arango.replace_edges_to(rec, R, [gw._grant(u1, rec)], P, a)
            moved = asyncio.create_task(arango.migrate_legacy_kb_to_app(group, w.org, None))
            moved_at_once = await _went_at_once(moved, lock_met)
            b = await _begin(arango)
            refused = await _replace(arango, b, rec, u2)
            await arango.commit_transaction(a)
            result = await asyncio.wait_for(moved, 90)
            if refused is None:
                await arango.commit_transaction(b)
            got = await _holders(arango, rec)
            now = await arango.get_document(rec, R)
        assert got in ([u1], [u2]), f"both writers' grants (moved at once: {moved_at_once}): {got}"
        assert not moved_at_once, f"the records moved while a writer held their old app's document: {result}"
        assert result.get("success") is True, result
        assert now["connectorId"] == kb
        assert await _logged(arango, w.org, kb) == [{"coll": "recordGroups", "scope": "node", "connectorId": hub}]
    finally:
        try:
            with for_org(w.org, job=JOB):
                for key in (kb, hub):
                    await arango.delete_edges_to(key, A, P)
                await arango.http_client.execute_aql("FOR d IN recordGroups FILTER d._key == @k REMOVE d IN recordGroups", {"k": kb})
                await arango.delete_nodes([kb, hub], A)
        finally:
            await _remove_and_unlog(arango, w)


async def test_a_hub_app_whose_removal_meets_a_held_lock_keeps_its_links(arango: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """The legacy hub app goes with its organization and user links, or stays with them (``delete_kb_hub_app``).
    Its deletion log row is written only when it goes."""
    w = await gw.seed(arango, 3, 1)
    hub, u1 = f"knowledgeBase_{w.org}", w.users[1]
    links = {"orgAppRelation": (w.org, ORGS), "userAppRelation": (u1, U)}

    async def linked() -> dict[str, list[str]]:
        return {c: await arango.http_client.execute_aql(f"FOR e IN {c} FILTER e._to == @hub RETURN e._from", {"hub": f"{A}/{hub}"}) for c in links}

    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)      # the switch the log is written behind
    monkeypatch.setattr(arango_http_provider, "_LOCK_WAIT_SECONDS", 1.0)
    try:
        with for_org(w.org, job=JOB):
            await arango.batch_upsert_nodes([_app(w, hub, type="KB", appGroup="Local Storage")], A)
            for collection, holder in links.items():
                extra = {"syncState": "NOT_STARTED", "lastSyncUpdate": 1} if collection == "userAppRelation" else {}
                assert await arango.batch_create_edges([{"from_id": holder[0], "from_collection": holder[1], "to_id": hub, "to_collection": A,
                                                         "createdAtTimestamp": 1, **extra}], collection)
            before = await linked()
            assert before == {c: [f"{coll}/{key}"] for c, (key, coll) in links.items()}
            a = await _begin(arango)
            await arango.http_client.execute_aql("FOR o IN organizations FILTER o._key == @k REPLACE o WITH o IN organizations", {"k": w.org}, txn_id=a)
            refused = await arango.delete_kb_hub_app(w.org)
            await arango.rollback_transaction(a)
            assert refused is False
            assert await linked() == before
            assert await arango.get_document(hub, A) is not None
            assert await _logged(arango, w.org, hub) == []
            assert await arango.delete_kb_hub_app(w.org) is True
            assert not any((await linked()).values())
            assert await arango.get_document(hub, A) is None
            assert await _logged(arango, w.org, hub) == [{"coll": A, "scope": "node", "connectorId": hub}]
    finally:
        try:
            with for_org(w.org, job=JOB):
                for collection in links:
                    await arango.delete_edges_to(hub, A, collection)
                await arango.delete_nodes([hub], A)
        finally:
            await _remove_and_unlog(arango, w)

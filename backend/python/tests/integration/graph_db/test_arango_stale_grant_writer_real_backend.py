"""A grant writer whose snapshot is older than the last holder's commit never writes from it under the grant lock: ArangoDB.

T_late begins (its snapshot is taken), T_holder writes a grant of the record under the lock and commits, then T_late writes under the lock.
With the lock an empty update (``UPDATE … WITH {}``), T_late took it and wrote from its old snapshot: the grant twice, or a replace that
left both sets. The lock replaces its document by itself (``_lock_docs_aql``), so T_late conflicts, and its runner runs it again from a fresh
snapshot. Runs in backend-matrix's ArangoDB job. Environment: ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.core.org_context import for_org
from tests.integration.graph_db import grant_writers_support as gw
from tests.integration.real_graph import backend_unavailable, connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(120)]

R, U, P = gw.R, gw.U, gw.P
WRITE = [R, P, "apps", "organizations", U]


@pytest.fixture
async def arango() -> AsyncIterator[Any]:
    try:
        provider = await connect_arango(logging.getLogger("arango-stale-it"), "grant_writers_it")
    except Exception as exc:
        backend_unavailable("arango", exc)
    yield provider
    await provider.disconnect()


async def _drop(arango: Any, coll: str, key: str) -> None:  # noqa: ANN401
    await arango.http_client.execute_aql(f"FOR d IN {coll} FILTER d._key == @k REMOVE d IN {coll}", {"k": key})


@pytest.mark.parametrize("app", ["with-app", "no-app-document"])
@pytest.mark.parametrize("write", ["add", "replace"])
async def test_a_writer_that_began_before_the_last_holders_commit_is_refused(arango: Any, write: str, app: str) -> None:  # noqa: ANN401
    """With no app document for the record's connector (a connector removed while its records stay), the org's document is the lock."""
    w = await gw.seed(arango, 2, 1, app_document=app == "with-app")
    rec, first, second = w.shared, gw._grant(w.users[0], w.shared), gw._grant(w.users[0 if write == "add" else 1], w.shared)
    try:
        with for_org(w.org, job="grant-writers"):
            late = await arango.begin_transaction([R, P], WRITE)
            await arango.http_client.execute_aql("RETURN 1", {}, txn_id=late)      # its snapshot
            holder = await arango.begin_transaction([R, P], WRITE)
            if write == "add":
                await arango.batch_create_edges([first], P, holder)
            else:
                await arango.replace_edges_to(rec, R, [first], P, holder)
            await arango.commit_transaction(holder)
            with pytest.raises(Exception, match="1200"):
                if write == "add":
                    await arango.batch_create_edges([second], P, late)
                else:
                    await arango.replace_edges_to(rec, R, [second], P, late)
            await arango.rollback_transaction(late)
            assert sorted(gw._holder(e) for e in await arango.get_edges_to_node(f"{R}/{rec}", P, raise_on_error=True)) == [w.users[0]]
    finally:
        await gw.remove(arango, w)


async def test_a_grant_into_a_node_with_no_lock_document_is_refused(arango: Any) -> None:  # noqa: ANN401
    """Neither the record's app nor its org has a document: the grant is not written, unlocked or otherwise."""
    from app.exceptions.graph_db_exceptions import GraphWriteError

    w = await gw.seed(arango, 2, 1)
    try:
        await _drop(arango, "apps", w.conn)
        await _drop(arango, "organizations", w.org)
        with for_org(w.org, job="grant-writers"), pytest.raises(GraphWriteError, match="not written"):
            await arango.batch_create_edges([gw._grant(w.users[0], w.shared)], P)
        with for_org(w.org, job="grant-writers"):
            assert await arango.get_edges_to_node(f"{R}/{w.shared}", P, raise_on_error=True) == []
    finally:
        await gw.remove(arango, w)


@pytest.mark.parametrize("remove", ["from-the-holder", "to-the-node", "one", "batch"])
async def test_a_grant_into_a_node_with_no_lock_document_can_still_be_removed(arango: Any, remove: str) -> None:  # noqa: ANN401
    """An account's grants go even when one of its nodes has neither its app nor its org any more: that node must not keep the others."""
    w, healthy = await gw.seed(arango, 2, 1), None
    try:
        healthy = await gw.seed(arango, 2, 1)
        user = w.users[0]
        for world in (w, healthy):
            with for_org(world.org, job="grant-writers"):
                await arango.batch_create_edges([gw._grant(user, world.shared)], P)
        await _drop(arango, "apps", w.conn)
        await _drop(arango, "organizations", w.org)
        both = [gw._grant(user, w.shared), gw._grant(user, healthy.shared)]
        with for_org(w.org, job="grant-writers"):
            if remove == "from-the-holder":
                await arango.delete_edges_from(user, U, P)
            elif remove == "batch":
                await arango.batch_delete_edges(both, P)
            else:
                for world in (w, healthy):
                    await (arango.delete_edges_to(world.shared, R, P) if remove == "to-the-node" else arango.delete_edge(user, U, world.shared, R, P))
            for world in (w, healthy):
                assert await arango.get_edges_to_node(f"{R}/{world.shared}", P, raise_on_error=True) == []
    finally:
        for world in (w, healthy):
            if world is not None:
                await gw.remove(arango, world)

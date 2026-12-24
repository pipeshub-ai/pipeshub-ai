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


@pytest.mark.parametrize("write", ["add", "replace"])
async def test_a_writer_that_began_before_the_last_holders_commit_is_refused(arango: Any, write: str) -> None:  # noqa: ANN401
    w = await gw.seed(arango, 2, 1)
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

"""One active owner stays on a collection when its owners give up the role at the same moment, on Neo4j and ArangoDB.

The two requests write different permission edges, so the collection they both lock is all they can collide on. That
has to hold too when the other request committed after this one's transaction began and before it took the lock.
The PostgreSQL twin is postgres/test_kb_last_owner.py.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD;
without them each case skips.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.kb_last_owner_support import (
    OwnedCollection,
    the_last_owner_stays_when_the_other_left_after_the_transaction_began,
    the_same_owner_changed_twice_at_once_is_no_refusal,
    two_owners_who_leave_at_once_leave_one,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300), pytest.mark.parametrize("how", ["update", "remove"])]

ARANGO_DB = "kb_last_owner_it"

logger = logging.getLogger("kb-last-owner-it")


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[OwnedCollection]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            cleanup.push_async_callback(disconnect)
        owned = OwnedCollection(graph, "")
        owned.org_id = f"org-owned-{owned.run}"

        async def remove() -> None:
            for collection, keys in owned.keys().items():
                with contextlib.suppress(Exception):
                    await graph.delete_nodes_and_edges(keys, collection)

        cleanup.push_async_callback(remove)
        yield owned


async def test_the_last_owner_stays_when_the_other_left_after_the_transaction_began(
    world: OwnedCollection, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    await the_last_owner_stays_when_the_other_left_after_the_transaction_began(world, monkeypatch, how)


async def test_two_owners_who_leave_at_once_leave_one(world: OwnedCollection, how: str) -> None:
    await two_owners_who_leave_at_once_leave_one(world, how)


async def test_the_same_owner_changed_twice_at_once_is_no_refusal(
    world: OwnedCollection, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    await the_same_owner_changed_twice_at_once_is_no_refusal(world, monkeypatch, how)

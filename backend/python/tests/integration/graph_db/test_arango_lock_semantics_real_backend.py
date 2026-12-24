"""What ArangoDB does with a document two stream transactions write, which its grant lock (``common.grant_locks``) is built on.

- A key another transaction holds is refused at once ("timeout waiting to lock key"), never waited for.
- An empty update is no change: a transaction that began before such a lock's holder committed takes the same lock afterwards.
  A replace by itself is a change: that transaction conflicts instead, so it cannot write from a snapshot older than the holder's commit.
- A statement that fails keeps what it wrote earlier in the transaction, so it cannot simply be sent again.

If an ArangoDB upgrade changes one of these, ``_lock_docs_aql``, ``_app_lock_aql`` and ``_begin_holding`` in ``arango_http_provider.py`` must be looked at again.
Runs in backend-matrix's ArangoDB job. Environment: ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from tests.integration.real_graph import backend_unavailable, connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(120)]

A, ORG = CollectionNames.APPS.value, CollectionNames.ORGS.value
EMPTY = f"FOR d IN {A} FILTER d._key == @k UPDATE d WITH {{}} IN {A} RETURN 1"
SAME = f'FOR d IN {A} FILTER d._key == @k REPLACE d WITH UNSET(d, "_id", "_key", "_rev") IN {A} OPTIONS {{ skipDocumentValidation: true }} RETURN 1'


@pytest.fixture
async def arango() -> AsyncIterator[tuple[Any, str, str]]:
    try:
        p = await connect_arango(logging.getLogger("arango-lock-it"), "grant_writers_it")
    except Exception as exc:
        backend_unavailable("arango", exc)
    org, app = uuid.uuid4().hex[:24], f"lock-it-{uuid.uuid4().hex[:8]}"
    await p.batch_upsert_nodes([{"_key": org, "id": org, "name": "lock-it", "accountType": "individual", "isActive": True,
                                 "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], ORG)
    await p.batch_upsert_nodes([{"_key": app, "id": app, "name": "lock-it", "type": "DRIVE", "appGroup": "Google", "scope": "team",
                                 "orgId": org, "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], A)
    yield p, org, app
    await p.delete_nodes([app], A)
    await p.delete_nodes([org], ORG)
    await p.disconnect()


async def _begin(p: Any) -> str:  # noqa: ANN401
    return await p.http_client.begin_transaction([A, ORG], [A, ORG])


async def _run(p: Any, txn: str, query: str, app: str) -> str:  # noqa: ANN401
    """"ok", or the server's error text."""
    try:
        await p.http_client.execute_aql(query, {"k": app}, txn_id=txn)
    except Exception as exc:      # the answer under test
        return str(exc)
    return "ok"


async def test_a_held_key_is_refused_at_once(arango: tuple[Any, str, str]) -> None:
    p, _, app = arango
    holder, other = await _begin(p), await _begin(p)
    assert await _run(p, holder, EMPTY, app) == "ok"
    t = time.monotonic()
    answer = await _run(p, other, EMPTY, app)
    assert "timeout waiting to lock key" in answer
    assert time.monotonic() - t < 0.9      # the server's key-lock wait is a second; a stream transaction does not wait it
    for txn in (holder, other):
        await p.http_client.abort_transaction(txn)


@pytest.mark.parametrize(("lock", "conflicts"), [(EMPTY, False), (SAME, True)], ids=["empty-update", "replace-by-itself"])
async def test_only_a_lock_that_changes_the_document_stops_a_writer_that_began_before_its_holder_committed(
    arango: tuple[Any, str, str], lock: str, conflicts: bool,
) -> None:
    p, _, app = arango
    late, holder = await _begin(p), await _begin(p)
    assert await _run(p, late, f'RETURN DOCUMENT("{A}", @k)._key', app) == "ok"      # its snapshot is taken
    assert await _run(p, holder, lock, app) == "ok"
    await p.http_client.commit_transaction(holder)
    answer = await _run(p, late, lock, app)
    assert ("write-write conflict" in answer) is conflicts, answer
    await p.http_client.abort_transaction(late)


async def test_a_failed_statement_keeps_what_it_wrote_in_the_transaction(arango: tuple[Any, str, str]) -> None:
    p, org, app = arango
    holder, other = await _begin(p), await _begin(p)
    assert await _run(p, holder, EMPTY, app) == "ok"
    both = (f'LET o = (FOR d IN {ORG} FILTER d._key == "{org}" UPDATE d WITH {{name: "written"}} IN {ORG} RETURN 1) '
            f"LET a = (FOR d IN {A} FILTER d._key == @k UPDATE d WITH {{}} IN {A} RETURN 1) RETURN 1")
    assert "timeout waiting to lock key" in await _run(p, other, both, app)
    kept = await p.http_client.execute_aql(f'RETURN DOCUMENT("{ORG}/{org}").name', {}, txn_id=other)
    assert kept == ["written"]
    for txn in (holder, other):
        await p.http_client.abort_transaction(txn)

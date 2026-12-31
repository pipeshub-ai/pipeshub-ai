"""What turning ``attr_rev.ATTR_REV_WRITE`` on costs the connector's batch upsert, on a real Neo4j, ArangoDB and PostgreSQL.

A re-upsert of N typed records (Jira tickets: a record and its type row each) with the switch on asks the store for at most
``MAX_RATIO`` times the work it asks with it off, and sends no more requests or statements, with and without a caller
transaction. The bump was once a request per record on ArangoDB and a nested update per type row on PostgreSQL, which made the
cost grow faster than the batch.

The cost is work the store counts, not time, so a busy host does not move it (timed, the fastest of five rounds still went over
the bound on a shared runner). Each statement the upsert sent is run again where it changes nothing:

- Neo4j: the database hits of each statement under PROFILE, rolled back. 104 a record, and 108 with the switch on (1.04); the
  bound, 1.05, fails on one more lookup a record (110: 1.06).
- ArangoDB: the requests the upsert sends, the documents its document requests carry, and for each AQL statement the
  documents it writes, looks up and scans and the rows of each plan node (``extra.stats`` of the statement run again with
  ``profile`` 2 in a stream transaction that is aborted). 17 a record either way: the computed values bump attrRev inside the
  writes the upsert makes anyway. The bound, 1.05, fails on one more row, read or write a record (18: 1.06) and on a request a
  record.
- PostgreSQL: the tuples read and written by the upsert's statements run again in one transaction that is rolled back (the
  table counters of that transaction, ``pg_stat_xact_user_tables``, which count what triggers do too). 6 a record, and 7 with the
  switch on: the type-row bump reads each record once (1.17). The bound, 1.25, fails on one more tuple read or written a record
  (8: 1.33); a nested update per type row is far over it. The number of scans is not counted: the plan of the bump's update
  moved between one index scan and one a record from run to run, reading the same tuples. EXPLAIN's buffer counts were not used
  either: they moved by 5% between runs of the same statement and leave out the work of an AFTER trigger.

Every off round must leave each record's ``attrRev`` where it was and every on round must move it by one; otherwise the ratio
compares two runs of the same work and passes whatever the bump costs.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import logging
import uuid

import aiohttp
import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db import attr_rev
from tests.integration.graph_db.test_claim_writes_real_backends import (
    _ticket,
    store_with_claims,
)

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.timeout(3600)]
logger = logging.getLogger("attr-rev-write-cost")

MAX_RATIO = {"neo4j": 1.05, "arango": 1.05, "postgres": 1.25}
_TXN_COLLECTIONS = [CollectionNames.RECORDS.value, CollectionNames.TICKETS.value, CollectionNames.IS_OF_TYPE.value,
                    CollectionNames.CODE_FILES.value, CollectionNames.RECORD_GROUPS.value, "deletionLog"]
_ARANGO_STATS = ("writesExecuted", "documentLookups", "scannedIndex", "scannedFull")
_PG_TABLE_WORK = ("/* pipeshub:test.attr_rev_cost */ SELECT coalesce(sum(seq_tup_read + coalesce(idx_tup_fetch, 0) "
                  "+ n_tup_ins + n_tup_upd + n_tup_del), 0)::bigint FROM pg_stat_xact_user_tables")


async def _upsert(provider: object, org: str, keys: list[str], *, caller_txn: bool, name: str) -> None:
    records = [_ticket(org, k, name=name) for k in keys]
    if caller_txn:
        txn = await provider.begin_transaction([], _TXN_COLLECTIONS)
        try:
            await provider.batch_upsert_records(records, transaction=txn)
        except BaseException:
            await provider.rollback_transaction(txn)
            raise
        await provider.commit_transaction(txn)
    else:
        await provider.batch_upsert_records(records)


def _hits(plan: dict) -> int:
    return plan.get("dbHits", 0) + sum(_hits(child) for child in plan.get("children", []))


async def _neo4j_work(provider: object, org: str, keys: list[str], monkeypatch: pytest.MonkeyPatch, *, caller_txn: bool, name: str) -> tuple[int, int]:
    """The database hits of the statements one upsert sends, and how many it sends: each is run again under PROFILE and rolled back."""
    sent: list[tuple[str, dict]] = []
    run = provider.client.execute_query

    async def recorded(query: str, parameters: dict | None = None, *args: object, **kw: object) -> list[dict]:
        sent.append((query, parameters or {}))
        return await run(query, parameters, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(provider.client, "execute_query", recorded)
        await _upsert(provider, org, keys, caller_txn=caller_txn, name=name)
    assert sent, "the upsert sent no statement through the client"
    hits = 0
    async with provider.client.driver.session(database=provider.client.database) as session:
        for query, parameters in sent:
            txn = await session.begin_transaction()
            summary = await (await txn.run(f"PROFILE {query}", parameters)).consume()
            await txn.rollback()
            hits += _hits(summary.profile)
    assert hits, "PROFILE reported no database hits"
    return hits, len(sent)


async def _arango_work(provider: object, org: str, keys: list[str], monkeypatch: pytest.MonkeyPatch, *, caller_txn: bool, name: str) -> tuple[int, int]:
    """The work one upsert asks of ArangoDB (its requests, the documents its document requests carry, and what each AQL
    statement writes, looks up and scans, run again in a stream transaction that is aborted), and how many requests it sends."""
    client = provider.http_client
    session = await client._get_session()
    sent: list[tuple[str, str, object]] = []
    request = aiohttp.ClientSession._request

    def recorded(self: aiohttp.ClientSession, method: str, url: object, *args: object, **kw: object) -> object:
        if self is session:
            sent.append((method, str(url), kw.get("json")))
        return request(self, method, url, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(aiohttp.ClientSession, "_request", recorded)
        await _upsert(provider, org, keys, caller_txn=caller_txn, name=name)
    assert sent, "the upsert sent no request"
    written = sorted({*_TXN_COLLECTIONS, *(c for _, url, body in sent if url.endswith("/_api/transaction/begin")
                                           for c in body["collections"]["write"])})
    work = len(sent)
    for method, url, body in sent:
        if "/_api/document/" in url:
            work += len(body) if isinstance(body, list) else 1
        elif method == "POST" and url.endswith("/_api/cursor"):
            txn = await client.begin_transaction([], written)
            try:
                # profile 2 adds each plan node's rows: a DOCUMENT() call is in no store counter, only in its node's rows
                profiled = {**body, "options": {**body.get("options", {}), "profile": 2}}
                async with session.post(url, json=profiled, headers={"x-arango-trx-id": txn}) as resp:
                    assert resp.status == 201, f"statement not run again (HTTP {resp.status})"
                    stats = (await resp.json())["extra"]["stats"]
            finally:
                await client.abort_transaction(txn)
            work += sum(stats.get(k, 0) for k in _ARANGO_STATS) + sum(node["items"] for node in stats["nodes"])
    return work, len(sent)


class _RolledBack(Exception):
    """Ends the unit that ran the statements again, so it rolls back."""


async def _postgres_work(provider: object, org: str, keys: list[str], monkeypatch: pytest.MonkeyPatch, *, caller_txn: bool, name: str) -> tuple[int, int]:
    """The tuples one upsert's statements read and write, run again in one transaction that is rolled back, and how many
    statements it sends."""
    from app.core.db.uow import Tx
    from app.services.graph_db.postgres.kg import flush

    sent: list[tuple[str, str, tuple]] = []
    run = Tx._run

    async def recorded(self: Tx, op: str, sql: str, *args: object, internal: bool = False) -> object:
        if not internal:
            sent.append((op, sql, args))
        return await run(self, op, sql, *args, internal=internal)

    with monkeypatch.context() as patch:
        # A unit that writes the graph wakes the projection worker with a NOTIFY, at most one per process in this time: whether the
        # upsert sends it depends on how long ago the last one was, not on the switch. With no gap each upsert sends it.
        patch.setattr(flush, "WAKE_GAP_S", 0.0)
        patch.setattr(Tx, "_run", recorded)
        # A unit that wrote the graph also wakes the projection worker, at most once per WAKE_GAP_S per process: with a gap, whether an
        # upsert's count holds that statement depends on how long ago the one before it ran. Without one, every upsert sends it.
        patch.setattr(flush, "WAKE_GAP_S", 0.0)
        await _upsert(provider, org, keys, caller_txn=caller_txn, name=name)
    assert sent, "the upsert sent no statement"
    work: list[int] = []

    async def again(tx: Tx) -> None:
        before = await tx.fetchval(_PG_TABLE_WORK)
        for op, sql, args in sent:
            for row in (args[0] if op == "executemany" else [args]):
                await tx.execute(sql, *row)
        work.append(await tx.fetchval(_PG_TABLE_WORK) - before)
        raise _RolledBack

    with pytest.raises(_RolledBack):
        await provider._db.run(again, write=True)
    assert work[0], "the statements read and wrote nothing"
    return work[0], len(sent)


_WORK = {"neo4j": _neo4j_work, "arango": _arango_work, "postgres": _postgres_work}


async def _revs(provider: object, org: str) -> dict[str, object]:
    """Each of ``org``'s records' ``attrRev``, read outside the measured upserts."""
    nodes = await provider.get_nodes_by_filters(CollectionNames.RECORDS.value, {"orgId": org}, raise_on_error=True)
    return {n["_key"]: n.get("attrRev") for n in nodes}


async def _arango_computed_values(provider: object, *, put: list | None = None) -> list:
    """The records collection's computed values; with ``put``, set them first. Outside the measured upserts: a properties change
    takes the collection's exclusive lock."""
    client = provider.http_client
    url = f"{client.base_url}/_db/{client.database}/_api/collection/{CollectionNames.RECORDS.value}/properties"
    session = await client._get_session()
    if put is not None:
        async with session.put(url, json={"computedValues": put}) as resp:
            assert resp.status == 200, f"computed values not set (HTTP {resp.status})"
    async with session.get(url) as resp:
        assert resp.status == 200, f"collection properties not read (HTTP {resp.status})"
        return list((await resp.json()).get("computedValues") or [])


async def _switch(provider: object, backend: str, on: bool, monkeypatch: pytest.MonkeyPatch, original: list) -> None:
    """The release switch as a release ships it: off, ArangoDB has no attrRev or changedAt computed values either (the
    Python flag alone leaves the store-side work in both measurements)."""
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", on)
    if backend == "arango":
        ours = {cv["name"] for cv in attr_rev.ATTR_REV_COMPUTED_VALUES}
        others = [cv for cv in original if cv.get("name") not in ours]
        await _arango_computed_values(provider, put=others + attr_rev.ATTR_REV_COMPUTED_VALUES if on else others)


@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
@pytest.mark.parametrize("n", [100, 300, 500])
@pytest.mark.parametrize("backend", ["neo4j", "arango", "postgres"])
async def test_the_switch_costs_the_batch_upsert_at_most_the_ratio(
        backend: str, n: int, caller_txn: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    async with store_with_claims(backend, monkeypatch) as (provider, org):
        keys = [str(uuid.uuid4()) for _ in range(n)]
        # The same way as the measured upserts, so a store's one-time set-up (ArangoDB checks its collections and indexes at
        # the first transaction) is not counted as the first measured upsert's work.
        await _upsert(provider, org, keys, caller_txn=caller_txn, name="seed")
        original = await _arango_computed_values(provider) if backend == "arango" else []
        costs: dict[bool, int] = {}
        sent: dict[bool, int] = {}
        try:
            for switch in (False, True):
                await _switch(provider, backend, switch, monkeypatch, original)
                before = await _revs(provider, org)
                costs[switch], sent[switch] = await _WORK[backend](provider, org, keys, monkeypatch, caller_txn=caller_txn, name=f"n{switch}")
                after = await _revs(provider, org)
                assert sorted(before) == sorted(after) == sorted(keys)
                moved = {k: (before[k], after[k]) for k in keys if after[k] != (before[k] + 1 if switch else before[k])}
                assert not moved, f"{backend} switch={switch}: attrRev (before, after) {list(moved.items())[:3]}"
        finally:
            if backend == "arango":
                await _arango_computed_values(provider, put=original)
        off, on = costs[False], costs[True]
        logger.warning("attr_rev.write_cost backend=%s n=%d caller_txn=%s off=%d on=%d ratio=%.3f sent_off=%d sent_on=%d",
                       backend, n, caller_txn, off, on, on / off, sent[False], sent[True])
        assert on <= off * MAX_RATIO[backend], f"{backend} n={n} caller_txn={caller_txn}: work off {off}, on {on}"
        assert sent[True] <= sent[False], f"the switch sends more requests or statements: {sent}"

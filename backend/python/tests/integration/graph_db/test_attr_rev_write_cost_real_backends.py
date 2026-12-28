"""What turning ``attr_rev.ATTR_REV_WRITE`` on costs the connector's batch upsert, on a real Neo4j, ArangoDB and PostgreSQL.

A re-upsert of N typed records (Jira tickets: a record and its type row each) with the switch on does at most ``MAX_WORK`` times
the work it does with it off, with and without a caller transaction. The bump was once a request per record on ArangoDB and a
nested update per type row on PostgreSQL, which made the cost grow faster than the batch.

Work is counted, not timed: the same upsert counts the same on a busy host.

- Neo4j: the statements an upsert sends and their database hits (104 a record, and 108 with the switch on: 1.04; one more
  lookup a record is 110: 1.06).
- ArangoDB: the requests, the documents they carry, and what the queries among them report reading and writing.
- PostgreSQL: the rows the upsert's transaction writes and reads, what its triggers do included. The bump looks each record up
  once: 3 rows read a record, and 4 with the switch on (1.34); one more would be 5 (1.67).

The time is a check for a quiet host before the release that turns the switch on: ``ATTR_REV_COST_TIMED=1`` adds it, the median
of ``ROUNDS`` alternating rounds against ``MAX_TIME_RATIO``. The fastest of five rounds, which this file once compared on every
run, was over 1.15 in 6 to 43 % of samples on a busy host, where the medians of 30 to 40 rounds were 0.97 to 1.09.

Every off round must leave each record's ``attrRev`` where it was and every on round must move it by one; otherwise the ratio
compares two runs of the same work and passes whatever the bump costs.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import logging
import os
import statistics
import time
import uuid
from collections import Counter
from typing import TYPE_CHECKING

import aiohttp
import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db import attr_rev
from tests.integration.graph_db.test_claim_writes_real_backends import (
    _ticket,
    store_with_claims,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.timeout(3600)]
logger = logging.getLogger("attr-rev-write-cost")

#: The most work with the switch on, as a multiple of the work with it off, by what is counted. What is not named may not grow.
MAX_WORK = {"db hits": 1.05, "rows read": 1.34}
MAX_TIME_RATIO = 1.15
ROUNDS = 15
MEASURES = ["work", *(["time"] if os.environ.get("ATTR_REV_COST_TIMED") else [])]
_TXN_COLLECTIONS = [CollectionNames.RECORDS.value, CollectionNames.TICKETS.value, CollectionNames.IS_OF_TYPE.value,
                    CollectionNames.CODE_FILES.value, CollectionNames.RECORD_GROUPS.value, "deletionLog"]


async def _upsert_seconds(provider: object, org: str, keys: list[str], *, caller_txn: bool, name: str) -> float:
    records = [_ticket(org, k, name=name) for k in keys]
    started = time.perf_counter()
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
    return time.perf_counter() - started


def _hits(plan: dict) -> int:
    return plan.get("dbHits", 0) + sum(_hits(child) for child in plan.get("children", []))


async def _neo4j_work(provider: object, upsert: Callable[[], Awaitable[float]], patch: pytest.MonkeyPatch) -> Counter:
    """The statements one upsert sends and their database hits: each is run again under PROFILE and rolled back."""
    sent: list[tuple[str, dict]] = []
    run = provider.client.execute_query

    async def recorded(query: str, parameters: dict | None = None, *args: object, **kw: object) -> list[dict]:
        sent.append((query, parameters or {}))
        return await run(query, parameters, *args, **kw)

    patch.setattr(provider.client, "execute_query", recorded)
    await upsert()
    work = Counter({"statements": len(sent)})
    async with provider.client.driver.session(database=provider.client.database) as session:
        for query, parameters in sent:
            txn = await session.begin_transaction()
            summary = await (await txn.run(f"PROFILE {query}", parameters)).consume()
            await txn.rollback()
            work["db hits"] += _hits(summary.profile)
    return work


async def _arango_work(provider: object, upsert: Callable[[], Awaitable[float]], patch: pytest.MonkeyPatch) -> Counter:
    """The requests one upsert sends, the documents in their bodies, and what the queries among them read and wrote."""
    work: Counter = Counter()
    request = aiohttp.ClientSession._request

    async def recorded(session: aiohttp.ClientSession, method: str, url: object, **kw: object) -> aiohttp.ClientResponse:
        response = await request(session, method, url, **kw)
        work["requests"] += 1
        body = kw.get("json")
        if isinstance(body, list):
            work["documents sent"] += len(body)
        elif isinstance(body, dict) and "query" in body:
            stats = (await response.json()).get("extra", {}).get("stats", {})        # aiohttp keeps the body for the client's own read
            work["query writes"] += stats.get("writesExecuted", 0)
            work["query reads"] += sum(stats.get(k, 0) for k in ("scannedFull", "scannedIndex", "documentLookups"))
        return response

    patch.setattr(aiohttp.ClientSession, "_request", recorded)
    await upsert()
    return work


async def _postgres_work(provider: object, upsert: Callable[[], Awaitable[float]], patch: pytest.MonkeyPatch) -> Counter:
    """The rows one upsert's transaction writes and reads in the graph's tables, read from the transaction's own counters."""
    work: Counter = Counter()
    run = provider._q

    async def counters(tx: object) -> Counter:
        row = await tx.fetchrow("""SELECT coalesce(sum(n_tup_ins + n_tup_upd + n_tup_del), 0)::bigint AS written,
            coalesce(sum(seq_tup_read + coalesce(idx_tup_fetch, 0)), 0)::bigint AS read
            FROM pg_stat_xact_user_tables WHERE schemaname = 'graph'""")
        return Counter({"rows written": row["written"], "rows read": row["read"]})

    async def recorded(fn: Callable[[object], Awaitable[object]], *args: object, **kw: object) -> object:
        async def counted(tx: object) -> object:
            before = await counters(tx)
            result = await fn(tx)
            work.update(await counters(tx) - before)
            return result

        return await run(counted, *args, **kw)

    patch.setattr(provider, "_q", recorded)
    await upsert()
    return work


WORK = {"neo4j": _neo4j_work, "arango": _arango_work, "postgres": _postgres_work}


async def _revs(provider: object, org: str) -> dict[str, object]:
    """Each of ``org``'s records' ``attrRev``, read outside the timed upserts."""
    nodes = await provider.get_nodes_by_filters(CollectionNames.RECORDS.value, {"orgId": org}, raise_on_error=True)
    return {n["_key"]: n.get("attrRev") for n in nodes}


async def _arango_computed_values(provider: object, *, put: list | None = None) -> list:
    """The records collection's computed values; with ``put``, set them first. Outside the timed upserts: a properties change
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


@pytest.mark.parametrize("measure", MEASURES)
@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
@pytest.mark.parametrize("n", [100, 300, 500])
@pytest.mark.parametrize("backend", ["neo4j", "arango", "postgres"])
async def test_the_switch_costs_the_batch_upsert_at_most_the_ratio(
        backend: str, n: int, caller_txn: bool, measure: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async with store_with_claims(backend, monkeypatch) as (provider, org):
        keys = [str(uuid.uuid4()) for _ in range(n)]
        await provider.batch_upsert_records([_ticket(org, k) for k in keys])
        original = await _arango_computed_values(provider) if backend == "arango" else []
        costs: dict[bool, list[Counter]] = {False: [], True: []}
        try:
            # What only the first upsert of a connection does (reading schemas, planning) belongs to neither side.
            await _upsert_seconds(provider, org, keys, caller_txn=caller_txn, name="warm")
            for i in range(ROUNDS if measure == "time" else 1):
                for switch in (False, True):
                    await _switch(provider, backend, switch, monkeypatch, original)
                    before = await _revs(provider, org)

                    async def upsert(name: str = f"n{i}{switch}") -> float:
                        return await _upsert_seconds(provider, org, keys, caller_txn=caller_txn, name=name)

                    if measure == "time":
                        costs[switch].append(Counter(seconds=await upsert()))
                    else:
                        with monkeypatch.context() as patch:
                            costs[switch].append(await WORK[backend](provider, upsert, patch))
                    after = await _revs(provider, org)
                    assert sorted(before) == sorted(after) == sorted(keys)
                    moved = {k: (before[k], after[k]) for k in keys if after[k] != (before[k] + 1 if switch else before[k])}
                    assert not moved, f"{backend} switch={switch}: attrRev (before, after) {list(moved.items())[:3]}"
        finally:
            if backend == "arango":
                await _arango_computed_values(provider, put=original)
        off, on = ({what: statistics.median(c[what] for c in costs[switch]) for what in costs[False][0] | costs[True][0]}
                   for switch in (False, True))
        logger.warning("attr_rev.write_cost backend=%s n=%d caller_txn=%s off=%s on=%s", backend, n, caller_txn, off, on)
        assert sum(off.values()) >= (0 if measure == "time" else n), f"{backend}: the upsert's work was not counted: {off}"
        bounds = {"seconds": MAX_TIME_RATIO, **MAX_WORK}
        over = {what: (off[what], on[what]) for what in on if on[what] > off[what] * bounds.get(what, 1.0)}
        assert not over, f"{backend} n={n} caller_txn={caller_txn}: (off, on) {over}"

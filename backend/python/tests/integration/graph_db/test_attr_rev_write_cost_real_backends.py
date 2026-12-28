"""What turning ``attr_rev.ATTR_REV_WRITE`` on costs the connector's batch upsert, on a real Neo4j, ArangoDB and PostgreSQL.

A re-upsert of N typed records (Jira tickets: a record and its type row each) with the switch on costs at most
a set ratio of what it costs with it off, with and without a caller transaction. The bump was once a request per record on
ArangoDB and a nested update per type row on PostgreSQL, which made the cost grow faster than the batch.

On PostgreSQL the cost is time: each side is timed ``ROUNDS`` times, alternating, and the fastest of each is compared, so a
busy host slows both alike. On ArangoDB it is the documents an upsert's requests carry and its queries read and write, no more
with the switch on than off, and no more requests. The bump there is a computed value of a document the server writes anyway;
what the server spends on computing it is in the upsert's time, which is logged and not judged. On Neo4j it is the database hits
of the statements an upsert sends, at most
``MAX_HITS_RATIO``, and no more statements than with the switch off. The hits hardly move between runs (104 a record, and
108 with the switch on: 1.04), so the bound can be close enough to fail on one more lookup a record (110: 1.06). The fastest
of five timed rounds was over ``MAX_RATIO`` in 1 of 9 comparisons of that same bump.

Every off round must leave each record's ``attrRev`` where it was and every on round must move it by one; otherwise the ratio
compares two runs of the same work and passes whatever the bump costs. Run on a quiet host before the release that turns the
switch on.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import json
import logging
import time
import uuid

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db import attr_rev
from tests.integration.graph_db.test_claim_writes_real_backends import (
    _ticket,
    store_with_claims,
)

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.timeout(3600)]
logger = logging.getLogger("attr-rev-write-cost")

MAX_RATIO = 1.15
MAX_HITS_RATIO = 1.05
ROUNDS = 5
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


async def _upsert_db_hits(provider: object, org: str, keys: list[str], monkeypatch: pytest.MonkeyPatch, *, caller_txn: bool, name: str) -> tuple[int, int]:
    """The database hits of the statements one upsert sends, and how many it sends: each is run again under PROFILE and rolled back."""
    sent: list[tuple[str, dict]] = []
    run = provider.client.execute_query

    async def recorded(query: str, parameters: dict | None = None, *args: object, **kw: object) -> list[dict]:
        sent.append((query, parameters or {}))
        return await run(query, parameters, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(provider.client, "execute_query", recorded)
        await _upsert_seconds(provider, org, keys, caller_txn=caller_txn, name=name)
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


async def _upsert_documents(provider: object, org: str, keys: list[str], monkeypatch: pytest.MonkeyPatch, *, caller_txn: bool, name: str) -> tuple[int, int]:
    """The documents one upsert's requests to ArangoDB carry and its queries read and write, and how many requests it sends."""
    documents = requests = 0
    session = await provider.http_client._get_session()
    send = session._request

    async def counted(method: str, url: str, **kw: object) -> object:
        nonlocal documents, requests
        response = await send(method, url, **kw)
        requests += 1
        if str(url).endswith("/_api/cursor"):
            stats = json.loads(await response.read())["extra"]["stats"]
            documents += sum(stats[k] for k in ("writesExecuted", "scannedFull", "scannedIndex", "documentLookups"))
        elif isinstance(kw.get("json"), list):
            documents += len(kw["json"])
        return response

    with monkeypatch.context() as patch:
        patch.setattr(session, "_request", counted, raising=False)
        seconds = await _upsert_seconds(provider, org, keys, caller_txn=caller_txn, name=name)
    logger.info("attr_rev.write_time switch=%s n=%d caller_txn=%s s=%.3f", attr_rev.ATTR_REV_WRITE, len(keys), caller_txn, seconds)
    assert documents >= len(keys), f"{documents} documents counted for {len(keys)} records"
    return documents, requests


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


@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
@pytest.mark.parametrize("n", [100, 300, 500])
@pytest.mark.parametrize("backend", ["neo4j", "arango", "postgres"])
async def test_the_switch_costs_the_batch_upsert_at_most_the_ratio(
        backend: str, n: int, caller_txn: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    async with store_with_claims(backend, monkeypatch) as (provider, org):
        keys = [str(uuid.uuid4()) for _ in range(n)]
        await provider.batch_upsert_records([_ticket(org, k) for k in keys])
        original = await _arango_computed_values(provider) if backend == "arango" else []
        costs: dict[bool, list[float]] = {False: [], True: []}
        statements: dict[bool, int] = {}
        try:
            count = {"neo4j": _upsert_db_hits, "arango": _upsert_documents}.get(backend)
            for i in range({"neo4j": 1, "arango": 2}.get(backend, ROUNDS)):      # ArangoDB's first upsert also sets its client up
                for switch in (False, True):
                    await _switch(provider, backend, switch, monkeypatch, original)
                    before = await _revs(provider, org)
                    if count:
                        work, statements[switch] = await count(provider, org, keys, monkeypatch, caller_txn=caller_txn, name=f"n{i}{switch}")
                        costs[switch].append(work)
                    else:
                        costs[switch].append(await _upsert_seconds(provider, org, keys, caller_txn=caller_txn, name=f"n{i}{switch}"))
                    after = await _revs(provider, org)
                    assert sorted(before) == sorted(after) == sorted(keys)
                    moved = {k: (before[k], after[k]) for k in keys if after[k] != (before[k] + 1 if switch else before[k])}
                    assert not moved, f"{backend} switch={switch}: attrRev (before, after) {list(moved.items())[:3]}"
        finally:
            if backend == "arango":
                await _arango_computed_values(provider, put=original)
        off, on = min(costs[False]), min(costs[True])
        unit, bound = {"neo4j": ("db hits", MAX_HITS_RATIO), "arango": ("documents", 1.0)}.get(backend, ("s", MAX_RATIO))
        logger.warning("attr_rev.write_cost backend=%s n=%d caller_txn=%s off=%.3f on=%.3f unit=%s ratio=%.3f",
                       backend, n, caller_txn, off, on, unit, on / off)
        assert on <= off * bound, f"{backend} n={n} caller_txn={caller_txn}: off {off:.3f} {unit}, on {on:.3f} {unit}"
        assert statements.get(True, 0) <= statements.get(False, 0), f"the switch sends more: {statements}"

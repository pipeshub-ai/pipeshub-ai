"""What turning ``attr_rev.ATTR_REV_WRITE`` on costs the connector's batch upsert, on a real Neo4j, ArangoDB and PostgreSQL.

A re-upsert of N typed records (Jira tickets: a record and its type row each) with the switch on takes at most
``MAX_RATIO`` times as long as with it off, with and without a caller transaction. The bump was once a request per record on
ArangoDB and a nested update per type row on PostgreSQL, which made the cost grow faster than the batch.

Each side is timed ``ROUNDS`` times, alternating, and the fastest of each is compared, so a busy host slows both alike. Every
off round must leave each record's ``attrRev`` where it was and every on round must move it by one; otherwise the ratio
compares two runs of the same work and passes whatever the bump costs. Run on a quiet host before the release that turns the
switch on.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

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
        times: dict[bool, list[float]] = {False: [], True: []}
        try:
            for i in range(ROUNDS):
                for switch in (False, True):
                    await _switch(provider, backend, switch, monkeypatch, original)
                    before = await _revs(provider, org)
                    times[switch].append(await _upsert_seconds(provider, org, keys, caller_txn=caller_txn, name=f"n{i}{switch}"))
                    after = await _revs(provider, org)
                    assert sorted(before) == sorted(after) == sorted(keys)
                    moved = {k: (before[k], after[k]) for k in keys if after[k] != (before[k] + 1 if switch else before[k])}
                    assert not moved, f"{backend} switch={switch}: attrRev (before, after) {list(moved.items())[:3]}"
        finally:
            if backend == "arango":
                await _arango_computed_values(provider, put=original)
        off, on = min(times[False]), min(times[True])
        logger.warning("attr_rev.write_cost backend=%s n=%d caller_txn=%s off_s=%.3f on_s=%.3f ratio=%.2f",
                       backend, n, caller_txn, off, on, on / off)
        assert on <= off * MAX_RATIO, f"{backend} n={n} caller_txn={caller_txn}: off {off:.3f}s, on {on:.3f}s"

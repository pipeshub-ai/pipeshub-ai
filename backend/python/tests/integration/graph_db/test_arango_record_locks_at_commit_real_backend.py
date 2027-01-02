"""The record locks ArangoDB takes at commit, on a real server: what a change made meanwhile does to the commit, and that no
commit rests on a stale read.

Runs in backend-matrix's ArangoDB jobs. Environment: ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import asyncio
import logging
import random
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.services.graph_db.attr_rev import STORE_SET_FIELDS
from tests.integration.graph_db.stale_record_writes_contract import world
from tests.integration.real_graph import backend_unavailable, connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

logger = logging.getLogger("record-commit-locks-it")
R = CollectionNames.RECORDS.value
pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(600)]
SEED = 20261226  # the random schedules below are the same on every run


@pytest.fixture
async def g() -> AsyncIterator[Any]:
    try:
        provider = await connect_arango(logger, "record_commit_locks_it")
    except Exception as exc:
        backend_unavailable("arango", exc)
    yield provider
    await provider.disconnect()


@pytest.fixture
def org_id() -> str:
    return uuid.uuid4().hex[:24]


async def _doc(g, key) -> dict:
    return await g.http_client.get_document(R, key, raise_on_error=True)


async def _running(g) -> list:
    s = await g.http_client._get_session()
    async with s.get(f"{g.http_client.base_url}/_db/{g.http_client.database}/_api/transaction") as r:
        return (await r.json())["transactions"]


async def _several(g, org, n) -> tuple[Any, list[str]]:
    processor, first = await world(g, org)
    base = await _doc(g, first)
    base = {k: v for k, v in base.items() if k not in ("_id", "_rev", "_key", "id")}
    keys = [uuid.uuid4().hex for _ in range(n)]
    await g.http_client.execute_aql("FOR d IN @d INSERT d INTO records", {"d": [
        {**base, "_key": k, "externalRecordId": k, "version": 1} for k in keys]})
    return processor, keys


def _pending(g) -> dict:
    return g.__dict__.get("_records_to_lock", {})


@pytest.mark.parametrize("change", ["update", "delete", "other-org", "replaced-by-a-new-row", "before-the-first-read"])
async def test_a_change_meanwhile_refuses_the_commit_and_it_can_run_again(g, org_id, change) -> None:
    processor, (a, b) = await _several(g, org_id, 2)
    store = GraphDataStore(logger, g)
    caught = None
    try:
        async with store.transaction(explicit=True) as tx:
            if change != "before-the-first-read":
                assert await g.get_document(a, R, transaction=tx.txn)
            await g.update_node(b, R, {"recordName": "mine"}, transaction=tx.txn)
            if change in ("update", "before-the-first-read"):
                await g.update_node(a, R, {"recordName": "theirs"})
            elif change == "other-org":
                await g.http_client.execute_aql("UPDATE @k WITH {orgId: 'elsewhere'} IN records", {"k": a})
            else:
                await g.http_client.execute_aql("REMOVE @k IN records", {"k": a})
                if change == "replaced-by-a-new-row":
                    d = await _doc(g, b)
                    await g.http_client.execute_aql("INSERT @d INTO records", {"d": {**{k: v for k, v in d.items() if k not in ("_id", "_rev", "id")}, "_key": a, "externalRecordId": a}})
            seen = await g.get_document(a, R, transaction=tx.txn)
            await g.lock_records({a: org_id}, transaction=tx.txn)
    except Exception as e:
        caught = e
    if caught is None:
        assert change == "before-the-first-read" and seen["recordName"] == "theirs", (change, seen)
        return
    assert g.is_transient_error(caught), caught
    assert caught.commit_not_sent is True and not hasattr(caught, "commit_outcome_unknown")
    assert (await _doc(g, b))["recordName"] != "mine"
    assert not _pending(g) and not await _running(g)
    assert await g.update_node(b, R, {"recordName": "free"}) is True


async def test_what_the_transaction_itself_did_to_a_locked_row(g, org_id) -> None:
    _, (a, b, c) = await _several(g, org_id, 3)
    store = GraphDataStore(logger, g)
    async with store.transaction(explicit=True) as tx:
        await g.lock_records({a: org_id, b: org_id, c: org_id, "missing": org_id}, transaction=tx.txn)
        await g.http_client.execute_aql("REMOVE @k IN records", {"k": a}, txn_id=tx.txn)
        await g.update_node(b, R, {"recordName": "mine"}, transaction=tx.txn)
    assert await g.http_client.get_document(R, a) is None and await g.http_client.get_document(R, "missing") is None
    assert (await _doc(g, b))["recordName"] == "mine"


async def test_a_row_of_another_org_is_not_touched(g, org_id) -> None:
    _, (a,) = await _several(g, uuid.uuid4().hex[:24], 1)
    before = await _doc(g, a)
    async with GraphDataStore(logger, g).transaction(explicit=True) as tx:
        await g.lock_records({a: org_id}, transaction=tx.txn)
        await g.update_node(a, R, {"recordName": "theirs"})
    after = await _doc(g, a)
    assert after["recordName"] == "theirs" and after["orgId"] == before["orgId"]
    await g.lock_records({a: org_id})
    assert (await _doc(g, a))["_rev"] == after["_rev"]


async def test_a_lock_changes_nothing_but_the_revision_and_the_record_clock(g, org_id) -> None:
    _, (a,) = await _several(g, org_id, 1)
    before = await _doc(g, a)
    async with GraphDataStore(logger, g).transaction(explicit=True) as tx:
        await g.lock_records({a: org_id}, transaction=tx.txn)
    after = await _doc(g, a)
    moved = {"_rev", *STORE_SET_FIELDS}
    assert {k: v for k, v in before.items() if k not in moved} == {k: v for k, v in after.items() if k not in moved}
    assert before["_rev"] != after["_rev"]


async def test_cancelled_while_the_locks_are_written(g, org_id, monkeypatch) -> None:
    _, (a, b) = await _several(g, org_id, 2)
    write, inside = g._write_record_locks, asyncio.Event()

    async def slow(*args) -> None:
        await write(*args)
        inside.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(g, "_write_record_locks", slow)

    async def save() -> None:
        async with GraphDataStore(logger, g).transaction(explicit=True) as tx:
            await g.update_node(b, R, {"recordName": "mine"}, transaction=tx.txn)
            await g.lock_records({a: org_id}, transaction=tx.txn)

    task = asyncio.create_task(save())
    await inside.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await _doc(g, b))["recordName"] != "mine"
    assert not _pending(g) and not await _running(g)
    assert await g.update_node(a, R, {"recordName": "free"}) is True


async def test_a_writer_between_the_locks_and_the_commit(g, org_id, monkeypatch) -> None:
    _, (a, b) = await _several(g, org_id, 2)
    commit, rival = g.http_client.commit_transaction, {}

    async def late(txn) -> None:
        rival["task"] = asyncio.create_task(g.update_node(a, R, {"recordName": "theirs"}))
        rival["early"], _ = await asyncio.wait({rival["task"]}, timeout=0.05)
        await commit(txn)

    monkeypatch.setattr(g.http_client, "commit_transaction", late)
    async with GraphDataStore(logger, g).transaction(explicit=True) as tx:
        await g.update_node(b, R, {"recordName": "mine"}, transaction=tx.txn)
        await g.lock_records({a: org_id}, transaction=tx.txn)
    out = (await asyncio.gather(rival["task"], return_exceptions=True))[0]
    assert not (rival["early"] and out is True)
    assert (await _doc(g, b))["recordName"] == "mine"
    assert ((await _doc(g, a))["recordName"] == "theirs") == (out is True)


async def test_two_that_read_both_and_write_one_each(g, org_id) -> None:
    """Each keeps the two names different on the strength of what it read: only one may commit."""
    for _ in range(20):
        _, (a, b) = await _several(g, org_id, 2)
        store, gate = GraphDataStore(logger, g), asyncio.Barrier(2)

        async def one(target, store=store, gate=gate, a=a, b=b) -> None:
            async with store.transaction(explicit=True) as tx:
                await g.lock_records({a: org_id, b: org_id}, transaction=tx.txn)
                names = [(await g.get_document(k, R, transaction=tx.txn))["recordName"] for k in (a, b)]
                await gate.wait()
                if "x" not in names:
                    await g.update_node(target, R, {"recordName": "x"}, transaction=tx.txn)

        for failed in await asyncio.gather(one(a), one(b), return_exceptions=True):
            assert failed is None or g.is_transient_error(failed, explicit=True), failed  # refused for the other, nothing else
        assert [(await _doc(g, k))["recordName"] for k in (a, b)].count("x") <= 1


async def test_random_schedules_equal_the_serial_order_of_their_commits(g, org_id) -> None:
    """Up to four transactions read, lock what they read and write sums, their steps interleaved at random with plain writes
    of others. The rows end as if the committed ones had run one after the other, in the order of their commits."""
    rng, committed, refused = random.Random(SEED), 0, 0
    for _ in range(60):
        _, keys = await _several(g, org_id, 5)
        model = dict.fromkeys(keys, 1)
        open_: list[dict] = []
        for _ in range(rng.randrange(12, 40)):
            step = rng.random()
            if step < 0.2 and len(open_) < 4:
                txn = await g.begin_transaction([], [R], explicit=True)
                open_.append({"txn": txn, "reads": {}, "writes": {}})
            elif step < 0.35:
                k, v = rng.choice(keys), rng.randrange(1000)
                try:
                    ok = await asyncio.wait_for(g.update_node(k, R, {"version": v}), 20)
                except Exception:
                    ok = False
                if ok is True:
                    model[k] = v
            elif open_:
                t = rng.choice(open_)
                if step < 0.65:
                    k = rng.choice(keys)
                    await g.lock_records({k: org_id}, transaction=t["txn"])
                    seen = (await g.get_document(k, R, transaction=t["txn"], raise_on_error=True))["version"]
                    if k in t["writes"]:
                        assert seen == t["writes"][k]
                    else:
                        t["reads"].setdefault(k, seen)
                elif step < 0.82 and t["reads"]:
                    k = rng.choice(keys)
                    v = (sum(t["reads"].values()) + rng.randrange(9)) % 100000
                    try:
                        await g.update_node(k, R, {"version": v}, transaction=t["txn"])
                        t["writes"][k] = v
                    except Exception as e:
                        assert g.is_transient_error(e), e
                        await g.rollback_transaction(t["txn"])
                        open_.remove(t)
                        refused += 1
                elif rng.random() < 0.6:
                    open_.remove(t)
                    try:
                        await g.commit_transaction(t["txn"])
                    except Exception as e:
                        assert g.is_transient_error(e), e
                        await g.rollback_transaction(t["txn"])
                        refused += 1
                        continue
                    committed += 1
                    stale = {k: (v, model[k]) for k, v in t["reads"].items() if v != model[k]}
                    assert not stale, f"seed {SEED}: committed on a stale read {stale}"
                    model.update(t["writes"])
        for t in open_:
            await g.rollback_transaction(t["txn"])
        assert {k: (await _doc(g, k))["version"] for k in keys} == model, f"seed {SEED}"
    assert committed > 30 and refused > 30, f"seed {SEED}: the schedules met too rarely ({committed} committed, {refused} refused)"

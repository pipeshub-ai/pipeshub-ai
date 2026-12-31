"""A record's resolved values on a real Neo4j, ArangoDB and PostgreSQL: where each store keeps them, and what its writers and
deletes do to them (``attr_rev.RESOLVED_VALUE_PROPERTIES``).

Nothing in the app writes them yet, so the tests write them in each store's own form, as the record index projection will: the
``rv`` column of the record's ``graph.nodes`` row on PostgreSQL, a ``recordValues`` document keyed by the record on ArangoDB, and
the fixed ``rv_*`` properties of the record node on Neo4j, set by a statement without the bump.

- Writing them moves neither ``attrRev`` nor ``changedAt``.
- A whole-record replacement and an upsert of the record keep them; a record read and written back is accepted.
- Every delete of a record removes them with it, with and without a caller transaction, and a rolled-back delete keeps them;
  a connector purge and the org erase remove them, and on ArangoDB also any a record's delete left behind.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.attributes.claims import STRIPPED
from app.services.graph_db import attr_rev
from tests.integration.graph_db.test_claim_writes_real_backends import (
    _ticket,
    store_with_claims,
)
from tests.integration.graph_db.test_deletion_log_real_backends import (
    PRIMITIVES,
    _app,
    _coll,
    _connector,
    _in_transaction,
    _on_every_store,
    _records,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

RECORDS = CollectionNames.RECORDS.value
VALUES = {"rv_kw": ["priority=high", "team=core"], "rv_nk": ["story_points"], "rv_nv": [5], "rv_dk": ["due"],
          "rv_dv": [1_766_000_000_000], "rv_unknown": ["severity"], "rv_draft": [], "rv_extracted": ["team"],
          "rv_corrected": [], "rvFence": (3 << 32) | 4, "rvHash": "h1"}


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, str]]:
    async with store_with_claims(request.param, monkeypatch) as store:
        yield store


def _store(provider: Any) -> str:  # noqa: ANN401
    return {"Neo4jProvider": "neo4j", "ArangoHTTPProvider": "arango"}.get(type(provider).__name__, "postgres")


async def _write_values(provider: Any, org: str, key: str, values: dict[str, Any] = VALUES) -> None:  # noqa: ANN401
    """The resolved values of record ``key``, written in the store's own form and without the bump."""
    store = _store(provider)
    if store == "neo4j":
        sets = ", ".join(f"r.{name} = $v.{name}" for name in attr_rev.RESOLVED_VALUE_PROPERTIES)
        rows = await provider.client.execute_query(f"MATCH (r:Record {{id: $key}}) SET {sets} RETURN count(r) AS n",
                                                   parameters={"key": key, "v": values})
        assert rows[0]["n"] == 1
    elif store == "arango":
        await provider._ensure_deletion_log()
        await provider.http_client.execute_aql(
            f"UPSERT {{_key: @key}} INSERT MERGE({{_key: @key, orgId: @org, connectorId: @connector}}, @v) UPDATE @v "
            f"IN {attr_rev.RECORD_VALUES}", {"key": key, "org": org, "connector": _connector(org), "v": values})
    else:
        written = await provider._q(lambda tx: tx.fetchval(
            "WITH u AS (UPDATE graph.nodes SET rv = $3::jsonb WHERE org_id = $1 AND coll = 'records' AND id = $2 RETURNING 1) "
            "SELECT count(*) FROM u", org, key, json.dumps(values)), None, write=True)
        assert written == 1


async def _read_values(provider: Any, org: str, key: str) -> dict[str, Any] | None:  # noqa: ANN401
    store = _store(provider)
    if store == "neo4j":
        rows = await provider.client.execute_query(
            "MATCH (r:Record {id: $key}) RETURN r {" + ", ".join(f".{n}" for n in attr_rev.RESOLVED_VALUE_PROPERTIES) + "} AS v",
            parameters={"key": key})
        found = rows[0]["v"] if rows else None
        return None if not found or found.get("rvHash") is None else dict(found)
    if store == "arango":
        await provider._ensure_deletion_log()
        rows = await provider.http_client.execute_aql(
            # a delete leaves a tombstone, which holds none of the values (the TTL index removes it)
            f"FOR v IN {attr_rev.RECORD_VALUES} FILTER v._key == @key AND v.goneAt == null "
            "RETURN UNSET(v, '_key', '_id', '_rev', 'orgId', 'connectorId')",
            {"key": key})
        return rows[0] if rows else None
    raw = await provider._q(lambda tx: tx.fetchval(
        "SELECT rv FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = $2", org, key), None)
    return json.loads(raw) if isinstance(raw, str) else raw


async def _values_of_org(provider: Any, org: str) -> int:  # noqa: ANN401
    """How many resolved values the store still holds for ``org``, wherever they are."""
    store = _store(provider)
    if store == "neo4j":
        rows = await provider.client.execute_query(
            "MATCH (r:Record) WHERE r.orgId = $org AND r.rvHash IS NOT NULL RETURN count(r) AS n", parameters={"org": org})
        return int(rows[0]["n"])
    if store == "arango":
        await provider._ensure_deletion_log()
        rows = await provider.http_client.execute_aql(
            f"RETURN LENGTH(FOR v IN {attr_rev.RECORD_VALUES} FILTER v.orgId == @org RETURN 1)", {"org": org})
        return int(rows[0])
    return int(await provider._q(lambda tx: tx.fetchval(
        "SELECT count(*) FROM graph.nodes WHERE org_id = $1 AND rv IS NOT NULL", org), None))


async def _record(provider: Any, key: str) -> dict[str, Any]:  # noqa: ANN401
    node = await provider.get_document(key, RECORDS)
    assert node is not None
    return node


async def _new_record(provider: Any, org: str) -> str:  # noqa: ANN401
    key = str(uuid.uuid4())
    await provider.batch_upsert_records([_ticket(org, key)])
    return key


async def test_writing_them_moves_neither_attr_rev_nor_changed_at(graph) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    before = await _record(provider, key)
    assert before["attrRev"] >= 1
    await asyncio.sleep(0.01)
    await _write_values(provider, org, key)
    after = await _record(provider, key)
    assert (after["attrRev"], after["changedAt"]) == (before["attrRev"], before["changedAt"])
    assert await _read_values(provider, org, key) == VALUES


async def test_a_whole_record_replacement_keeps_them(graph) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    await _write_values(provider, org, key)
    before = await _record(provider, key)
    payload = {k: v for k, v in before.items()
               if k not in STRIPPED and k not in attr_rev.CLAIM_FIELDS and k != "_id"} | {"recordName": "Replaced"}
    assert await provider.update_node_if_match(key, RECORDS, payload, "recordName", "Issue")
    after = await _record(provider, key)
    assert after["recordName"] == "Replaced" and after["attrRev"] == before["attrRev"] + 1
    assert await _read_values(provider, org, key) == VALUES


async def test_an_upsert_of_the_record_keeps_them(graph) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    await _write_values(provider, org, key)
    await provider.batch_upsert_records([_ticket(org, key, name="Renamed")])
    assert (await _record(provider, key))["recordName"] == "Renamed"
    assert await _read_values(provider, org, key) == VALUES


@pytest.mark.parametrize("writer", ["update_node", "batch_upsert_nodes"])
async def test_a_record_read_and_written_back_is_accepted(graph, writer: str) -> None:
    """On Neo4j the values are properties of the record node, so a read-modify-write carries them: the record schema
    must accept them, or the write is refused."""
    provider, org = graph
    key = await _new_record(provider, org)
    await _write_values(provider, org, key)
    # ArangoDB's read adds its own document fields, and an ``id`` that an update does not take back (an upsert keys on it)
    own = {"_id", "_rev", *(["id"] if writer == "update_node" else [])} if _store(provider) == "arango" else {"_id"}
    doc = {k: v for k, v in (await _record(provider, key)).items()
           if k not in attr_rev.STORE_SET_FIELDS and k not in attr_rev.CLAIM_FIELDS and k not in own} | {"recordName": "Again"}
    if writer == "update_node":
        assert await provider.update_node(key, RECORDS, doc)
    else:
        assert await provider.batch_upsert_nodes([doc], RECORDS)
    assert (await _record(provider, key))["recordName"] == "Again"
    assert await _read_values(provider, org, key) == VALUES


RECORD_DELETES = _on_every_store({name: how for name, how in PRIMITIVES.items() if _coll(name) == RECORDS})


@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
@pytest.mark.parametrize(("graph", "primitive"), RECORD_DELETES, indirect=["graph"])
async def test_every_delete_of_a_record_removes_them(graph, primitive: str, caller_txn: bool) -> None:
    provider, org = graph
    setup, delete = PRIMITIVES[primitive]
    keys = await setup(provider, org)
    for key in keys:
        await _write_values(provider, org, key)
    if caller_txn:
        await _in_transaction(provider, lambda txn: delete(provider, org, keys, txn), commit=True)
    else:
        await delete(provider, org, keys, None)
    assert [await provider.get_document(k, RECORDS) for k in keys] == [None] * len(keys)
    assert [await _read_values(provider, org, k) for k in keys] == [None] * len(keys)


@pytest.mark.parametrize(("graph", "primitive"), RECORD_DELETES, indirect=["graph"])
async def test_a_rolled_back_delete_keeps_them(graph, primitive: str) -> None:
    provider, org = graph
    setup, delete = PRIMITIVES[primitive]
    keys = await setup(provider, org)
    for key in keys:
        await _write_values(provider, org, key)
    await _in_transaction(provider, lambda txn: delete(provider, org, keys, txn), commit=False)
    assert [await _read_values(provider, org, k) for k in keys] == [VALUES] * len(keys)


async def _orphan(provider: Any, org: str) -> None:  # noqa: ANN401
    """On ArangoDB, values whose record is gone (a delete while the release switch was off leaves them)."""
    if _store(provider) == "arango":
        await _write_values(provider, org, f"gone-{uuid.uuid4()}")


@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
async def test_a_connector_purge_removes_them(graph, caller_txn: bool) -> None:
    provider, org = graph
    connector = await _app(provider, org)
    keys = await _records(provider, org, 3)
    for key in keys:
        await _write_values(provider, org, key)
    await _orphan(provider, org)
    if caller_txn:
        result = await _in_transaction(provider, lambda txn: provider.delete_connector_instance(connector, org, txn), commit=True)
    else:
        result = await provider.delete_connector_instance(connector, org)
    assert result.get("success"), result
    assert await _values_of_org(provider, org) == 0


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
async def test_values_built_from_a_read_before_a_connectors_delete_do_not_outlive_it(graph) -> None:
    """On ArangoDB the values are a document of their own, and a write of them only reads the record. The delete takes a
    connector's records a page at a time: each page has to meet such a write as a conflict, as any delete of a record does."""
    provider, org = graph
    (key,) = await _records(provider, org, 1)
    await provider._ensure_record_values()
    late = await provider.begin_transaction([], [attr_rev.RECORD_VALUES])
    try:
        assert await provider.http_client.execute_aql("RETURN DOCUMENT(@@records, @key) != null", {"@records": RECORDS, "key": key}, txn_id=late) == [True]
        assert await provider._remove_keys(RECORDS, [key]) == 1      # what a page of the delete does; all of it can outlast the open transaction
        with pytest.raises(Exception) as lost:
            await provider.http_client.execute_aql(
                "UPSERT {_key: @key} INSERT MERGE(@v, {_key: @key, orgId: @org, connectorId: @connector}) REPLACE @v IN @@values",
                {"@values": attr_rev.RECORD_VALUES, "key": key, "org": org, "connector": _connector(org), "v": VALUES}, txn_id=late,
            )
        assert provider.is_write_conflict(lost.value), lost.value
    finally:
        await provider.rollback_transaction(late)
    assert await _read_values(provider, org, key) is None


async def test_the_org_erase_removes_them(graph) -> None:
    from app.services.graph_db.common.org_delete import sweep_org_page

    provider, org = graph
    keys = await _records(provider, org, 2)
    for key in keys:
        await _write_values(provider, org, key)
    await _orphan(provider, org)
    for _ in range(50):
        if not await sweep_org_page(provider, org, 1_000):
            break
    assert await _values_of_org(provider, org) == 0


@pytest.mark.arango_only
async def test_the_org_erase_and_its_count_work_on_arango_before_the_collection_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process that has run no schema step and no logged delete, against a store that has no ``recordValues`` yet (right after
    an upgrade), with the release switch off: the org erase pages every node collection, ``recordValues`` among them."""
    import logging

    from app.services.graph_db.common.org_delete import (
        count_org_nodes_generic,
        sweep_org_page,
    )
    from tests.integration.graph_db.test_claim_writes_real_backends import ARANGO_DB
    from tests.integration.real_graph import connect_arango

    async with store_with_claims("arango", monkeypatch) as (provider, org):
        monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
        if await provider.http_client.collection_exists(attr_rev.RECORD_VALUES, raise_on_error=True):
            assert await provider.http_client.delete_collection(attr_rev.RECORD_VALUES)
        fresh = await connect_arango(logging.getLogger("rv-it"), ARANGO_DB)
        try:
            assert await count_org_nodes_generic(fresh, org) == 0
            assert await sweep_org_page(fresh, org, 1_000) == 0
        finally:
            await fresh.disconnect()

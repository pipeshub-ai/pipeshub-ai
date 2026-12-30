"""The deletion log on a real Neo4j, ArangoDB and PostgreSQL.

Every provider primitive that can remove a ``records``, ``recordGroups`` or ``apps`` node writes a row per removed node in
the statement or transaction that removes it; a connector or org purge writes one row of its scope. Each primitive runs
with and without a caller transaction: a caller's rollback takes the rows back with the delete, and a commit keeps both.
ArangoDB runs as a single server here: cluster mode is not covered.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames, DeleteSource
from app.services.graph_db.arango.arango_http_provider import (
    EDGE_COLLECTIONS,
    NODE_COLLECTIONS,
)
from app.services.graph_db.deletion_log import (
    DELETION_LOG,
    LOGGED_COLLECTIONS,
    ROW_FIELDS,
)
from tests.integration.graph_db.test_claim_writes_real_backends import (
    _ticket,
    store_with_claims,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.RECORD_GROUPS.value
APPS = CollectionNames.APPS.value
USER = "deletion-log-it-user"


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, str]]:
    async with store_with_claims(request.param, monkeypatch) as store:
        yield store


def _connector(org: str) -> str:
    return f"conn-{org}"


async def _records(provider: Any, org: str, n: int = 2) -> list[str]:  # noqa: ANN401
    keys = [str(uuid.uuid4()) for _ in range(n)]
    await provider.batch_upsert_records([_ticket(org, k) for k in keys])
    return keys


async def _app(provider: Any, org: str) -> str:  # noqa: ANN401
    key = _connector(org)
    assert await provider.batch_upsert_nodes([{
        "_key": key, "name": "Jira", "type": "JIRA", "orgId": org, "appGroup": "Atlassian", "scope": "team",
        "isActive": True, "createdAtTimestamp": int(time.time() * 1000)}], APPS)
    return key


async def _group(provider: Any, org: str) -> str:  # noqa: ANN401
    key = str(uuid.uuid4())
    assert await provider.batch_upsert_nodes([{
        "_key": key, "orgId": org, "groupName": "Space", "externalGroupId": f"g-{key}", "connectorName": "JIRA",
        "connectorId": _connector(org), "groupType": "PROJECT", "createdAtTimestamp": int(time.time() * 1000),
        "updatedAtTimestamp": int(time.time() * 1000)}], GROUPS)
    return key


async def _log(provider: Any, org: str, since: int) -> list[dict[str, Any]]:  # noqa: ANN401
    rows = await provider.read_deletion_log(org, since_ms=since, limit=10_000)
    for row in rows:
        assert set(row) == set(ROW_FIELDS)
        assert row["orgId"] == org
    return rows


async def _gone(provider: Any, keys: list[str], coll: str) -> bool:  # noqa: ANN401
    return all([await provider.get_document(k, coll) is None for k in keys])


async def _all_kept(provider: Any, keys: list[str], coll: str) -> bool:  # noqa: ANN401
    # Not ``not _gone``: that holds while any one node is left, so a rollback that lost one of two would pass.
    return all([await provider.get_document(k, coll) is not None for k in keys])


async def _groups(provider: Any, org: str) -> list[str]:  # noqa: ANN401
    return [await _group(provider, org), await _group(provider, org)]


async def _one_group(provider: Any, org: str) -> list[str]:  # noqa: ANN401
    return [await _group(provider, org)]


def _coll(primitive: str) -> str:
    # PostgreSQL refuses these two on records (their type documents would stay behind); a group shows the same statement
    return GROUPS if primitive in ("delete_nodes", "delete_node_if_match") else RECORDS


def _nodes(rows: list[dict[str, Any]], coll: str = RECORDS) -> set[str]:
    return {r["nodeId"] for r in rows if r["scope"] == "node" and r["coll"] == coll}


async def _in_transaction(provider: Any, body: Callable[[str], Awaitable[Any]], *, commit: bool) -> Any:  # noqa: ANN401
    # ArangoDB refuses a statement on a collection its stream transaction did not declare, and the deletes clean up
    # edges of every kind: declare them all
    every = [name for name, _ in (*NODE_COLLECTIONS, *EDGE_COLLECTIONS)]
    txn = await provider.begin_transaction([], every)
    try:
        out = await body(txn)
    except BaseException:
        await provider.rollback_transaction(txn)
        raise
    if commit:
        await provider.commit_transaction(txn)
    else:
        await provider.rollback_transaction(txn)
    return out


async def _soft_deleted(provider: Any, org: str) -> list[str]:  # noqa: ANN401
    keys = await _records(provider, org)
    await provider.soft_delete_records(keys, _connector(org), delete_source=DeleteSource.CONNECTOR.value,
                                       batch_id=str(uuid.uuid4()), deleted_by_user_id=None)
    return keys


# Each primitive: (setup, delete). setup makes the records and returns their keys; delete removes them in ``txn``.
PRIMITIVES: dict[str, tuple[Callable[..., Awaitable[list[str]]], Callable[..., Awaitable[Any]]]] = {
    "delete_nodes": (_groups, lambda p, org, keys, txn: p.delete_nodes(keys, GROUPS, transaction=txn)),
    "delete_nodes_and_edges": (_records, lambda p, org, keys, txn: p.delete_nodes_and_edges(keys, RECORDS, transaction=txn)),
    "delete_node_if_match": (_one_group,
                             lambda p, org, keys, txn: p.delete_node_if_match(keys[0], GROUPS, {"groupName": "Space"}, transaction=txn)),
    "remove_nodes_by_field": (_records, lambda p, org, keys, txn: p.remove_nodes_by_field(
        RECORDS, "connectorId", field_value=_connector(org), transaction=txn)),
    "delete_records_and_relations": (lambda p, org: _records(p, org, 1),
                                     lambda p, org, keys, txn: p.delete_records_and_relations(keys[0], hard_delete=True, transaction=txn)),
    "delete_record": (lambda p, org: _records(p, org, 1), lambda p, org, keys, txn: p.delete_record(
        keys[0], USER, org, txn, delete_source=DeleteSource.CONNECTOR)),
    "delete_record_by_external_id": (lambda p, org: _records(p, org, 1), lambda p, org, keys, txn: p.delete_record_by_external_id(
        _connector(org), f"ext-{keys[0]}", USER, txn)),
    "delete_records_recursive": (_records, lambda p, org, keys, txn: p.delete_records_recursive(keys, _connector(org), transaction=txn)),
    "purge_trashed_records": (_soft_deleted, lambda p, org, keys, txn: p.purge_trashed_records(
        keys, org, int(time.time() * 1000) + 60_000, transaction=txn)),
}
#: Primitives that take no caller transaction: each runs as one unit of its own.
NO_TRANSACTION: dict[str, tuple[Callable[..., Awaitable[list[str]]], Callable[..., Awaitable[Any]]]] = {
    "delete_nodes_if": (_records, lambda p, org, keys, txn: p.delete_nodes_if(RECORDS, keys)),
}


def _on_every_store(primitives: dict[str, Any]) -> list[tuple[str, str]]:
    """(store, primitive) for each primitive the store takes on these records. The CI jobs fail on a skip, so the others are not collected."""
    #: ArangoDB routes these by connector and refuses JIRA records: test_deletion_log_arango_real_backends.py runs them on a Drive record its user owns
    routed = {"delete_record", "delete_record_by_external_id"}
    return [(store, primitive) for store in ("neo4j", "arango", "postgres")
            for primitive in sorted(set(primitives) - (routed if store == "arango" else set()))]


@pytest.mark.parametrize(("graph", "primitive", "caller_txn"), [
    pytest.param(store, primitive, caller_txn, id=f"{store}-{primitive}-{'caller' if caller_txn else 'own'}")
    for store, primitive in _on_every_store({**PRIMITIVES, **NO_TRANSACTION}) for caller_txn in (False, True)
    if not (caller_txn and primitive in NO_TRANSACTION)
], indirect=["graph"])
async def test_every_delete_primitive_logs_each_record_it_removes(graph, primitive: str, caller_txn: bool) -> None:
    provider, org = graph
    setup, delete = {**PRIMITIVES, **NO_TRANSACTION}[primitive]
    keys = await setup(provider, org)
    since = int(time.time() * 1000) - 5_000
    if caller_txn:
        await _in_transaction(provider, lambda txn: delete(provider, org, keys, txn), commit=True)
    else:
        await delete(provider, org, keys, None)
    coll = _coll(primitive)
    assert await _gone(provider, keys, coll), "the primitive removed the nodes"
    rows = await _log(provider, org, since)
    assert _nodes(rows, coll) >= set(keys)
    for row in rows:
        if row["nodeId"] in keys:
            assert row["connectorId"] == _connector(org)
            assert since <= row["deletedAt"] <= int(time.time() * 1000) + 5_000


@pytest.mark.parametrize(("graph", "primitive"), _on_every_store(PRIMITIVES), indirect=["graph"])
async def test_a_rolled_back_delete_leaves_no_row(graph, primitive: str) -> None:
    provider, org = graph
    setup, delete = PRIMITIVES[primitive]
    keys = await setup(provider, org)
    since = int(time.time() * 1000) - 5_000
    await _in_transaction(provider, lambda txn: delete(provider, org, keys, txn), commit=False)
    assert await _all_kept(provider, keys, _coll(primitive))
    assert not _nodes(await _log(provider, org, since), _coll(primitive)) & set(keys)


@pytest.mark.parametrize("coll", [GROUPS, APPS])
async def test_a_removed_record_group_or_app_is_logged(graph, coll: str) -> None:
    provider, org = graph
    key = await (_group(provider, org) if coll == GROUPS else _app(provider, org))
    since = int(time.time() * 1000) - 5_000
    assert await provider.delete_nodes([key], coll)
    rows = await _log(provider, org, since)
    assert key in _nodes(rows, coll)
    if coll == APPS:
        assert next(r for r in rows if r["nodeId"] == key)["connectorId"] == key


async def test_a_node_of_another_collection_is_not_logged(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 1)
    since = int(time.time() * 1000) - 5_000
    assert await provider.delete_nodes(keys, CollectionNames.TICKETS.value)
    assert not await _log(provider, org, since)


@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
async def test_a_connector_purge_writes_one_connector_row_for_its_records(graph, caller_txn: bool) -> None:
    provider, org = graph
    connector = await _app(provider, org)
    keys = await _records(provider, org, 3)
    since = int(time.time() * 1000) - 5_000
    if caller_txn:
        result = await _in_transaction(provider, lambda txn: provider.delete_connector_instance(connector, org, txn), commit=True)
    else:
        result = await provider.delete_connector_instance(connector, org)
    assert result.get("success"), result
    assert await _gone(provider, keys, RECORDS)
    rows = await _log(provider, org, since)
    scoped = [r for r in rows if r["scope"] == "connector"]
    assert scoped and all(r["connectorId"] == connector for r in scoped)
    # a reader drops the connector's whole index on that row: no per-record row is owed, though one is harmless
    assert min(r["deletedAt"] for r in scoped) <= min((r["deletedAt"] for r in rows if r["scope"] == "node"), default=1 << 62)


async def test_an_org_purge_writes_an_org_row_and_its_end_removes_every_row(graph) -> None:
    provider, org = graph
    await _records(provider, org, 2)
    since = int(time.time() * 1000) - 5_000
    assert await provider.delete_org_data_page(org, 1)
    rows = await _log(provider, org, since)
    assert any(r["scope"] == "org" and r["connectorId"] is None for r in rows)
    while await provider.delete_org_data_page(org, 1_000):
        pass
    assert await _log(provider, org, 0) == []


async def test_the_shared_org_sweep_removes_every_row_once_the_org_is_gone(graph) -> None:
    from app.services.graph_db.common.org_delete import sweep_org_page

    provider, org = graph
    await _records(provider, org, 2)
    assert await sweep_org_page(provider, org, 1)
    assert any(r["scope"] == "org" for r in await _log(provider, org, 0))
    while await sweep_org_page(provider, org, 1_000):
        pass
    assert await _log(provider, org, 0) == []


async def test_trim_removes_only_rows_older_than_the_cutoff_oldest_first_in_pages(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 3)
    for key in keys:
        await provider.delete_nodes_and_edges([key], RECORDS)
    rows = await _log(provider, org, 0)
    assert len(rows) == 3
    assert await provider.trim_deletion_log(org, before_ms=rows[0]["deletedAt"], limit=10) == 0
    assert await provider.trim_deletion_log(org, before_ms=int(time.time() * 1000) + 60_000, limit=2) == 2
    left = await _log(provider, org, 0)
    assert [r["nodeId"] for r in left] == [rows[-1]["nodeId"]]
    assert await provider.trim_deletion_log(org, before_ms=int(time.time() * 1000) + 60_000, limit=2) == 1
    assert await _log(provider, org, 0) == []


async def test_purge_removes_every_row_of_the_org(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 2)
    await provider.delete_nodes_and_edges(keys, RECORDS)
    await provider.log_scope_deletion(org, "connector", _connector(org))
    assert len(await _log(provider, org, 0)) == 3
    assert await provider.purge_deletion_log(org) == 3
    assert await _log(provider, org, 0) == []


async def test_with_the_release_switch_off_no_delete_writes_a_row(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db import attr_rev

    provider, org = graph
    connector = await _app(provider, org)
    keys = await _records(provider, org, 2)
    group = await _group(provider, org)
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    await provider.delete_nodes_and_edges(keys[:1], RECORDS)
    assert await provider.delete_nodes([group], GROUPS)
    await provider.log_scope_deletion(org, "org")
    result = await provider.delete_connector_instance(connector, org)
    assert result.get("success"), result
    assert await _gone(provider, keys, RECORDS)
    assert await _log(provider, org, 0) == []


async def _seed_rows(provider: Any, org: str, at: int, nodes: list[str]) -> None:  # noqa: ANN401
    """Rows of ``nodes`` all stamped ``at``, as one statement that deletes many nodes leaves them."""
    params = {"org": org, "at": at, "nodes": nodes, "conn": _connector(org)}
    name = type(provider).__name__
    if name == "Neo4jProvider":
        await provider.client.execute_query(
            "UNWIND $nodes AS n CREATE (:DeletionLog {orgId: $org, scope: 'node', coll: 'records', connectorId: $conn, "
            "nodeId: n, deletedAt: $at})", parameters=params)
    elif name == "ArangoHTTPProvider":
        await provider._ensure_deletion_log()
        await provider.http_client.execute_aql(
            f"FOR n IN @nodes INSERT {{orgId: @org, scope: 'node', coll: 'records', connectorId: @conn, nodeId: n, "
            f"deletedAt: @at}} INTO {DELETION_LOG}", params)
    else:
        await provider._q(lambda tx: tx.execute(
            "INSERT INTO graph.deletion_log (org_id, scope, coll, connector_id, node_id, deleted_at) "
            "SELECT $1, 'node', 'records', $2, n, $3 FROM unnest($4::text[]) AS n", org, _connector(org), at, nodes),
            None, write=True)


async def _read_all(provider: Any, org: str, since: int, limit: int) -> list[dict[str, Any]]:  # noqa: ANN401
    out: list[dict[str, Any]] = []
    after: str | None = None
    for _ in range(100):
        page = await provider.read_deletion_log(org, since_ms=since, limit=limit, after_row=after)
        assert len(page) <= limit
        if not page:
            return out
        out.extend(page)
        since, after = page[-1]["deletedAt"], page[-1]["rowId"]
    raise AssertionError("the reader never reached the end of the log")


@pytest.mark.parametrize("limit", [1, 3, 7])
async def test_a_reader_pages_through_more_rows_than_its_limit_on_one_timestamp(graph, limit: int) -> None:
    provider, org = graph
    at = int(time.time() * 1000) - 60_000
    same = [f"same-{i}" for i in range(10)]
    await _seed_rows(provider, org, at - 1, ["before"])
    await _seed_rows(provider, org, at, same)
    await _seed_rows(provider, org, at + 1, ["after-0", "after-1"])
    rows = await _read_all(provider, org, at, limit)
    assert [r["nodeId"] for r in rows if r["deletedAt"] == at] != [], "the run on one timestamp was read"
    assert sorted(r["nodeId"] for r in rows) == sorted([*same, "after-0", "after-1"]), "every row once, none before since"
    assert [r["deletedAt"] for r in rows] == sorted(r["deletedAt"] for r in rows)
    assert len({r["rowId"] for r in rows}) == len(rows)


async def test_after_row_starts_inside_the_run_and_since_alone_starts_at_its_head(graph) -> None:
    provider, org = graph
    at = int(time.time() * 1000) - 60_000
    await _seed_rows(provider, org, at, [f"n-{i}" for i in range(5)])
    whole = await provider.read_deletion_log(org, since_ms=at, limit=100)
    assert len(whole) == 5
    rest = await provider.read_deletion_log(org, since_ms=at, limit=100, after_row=whole[1]["rowId"])
    assert [r["rowId"] for r in rest] == [r["rowId"] for r in whole[2:]]
    assert await provider.read_deletion_log(org, since_ms=at, limit=100, after_row=whole[-1]["rowId"]) == []
    if type(provider).__name__ == "PostgresGraphProvider":
        with pytest.raises(ValueError, match="rowId"):
            await provider.read_deletion_log(org, since_ms=at, limit=100, after_row="not-a-row")


def test_the_logged_collections_are_the_subjects_of_the_record_index() -> None:
    assert set(LOGGED_COLLECTIONS) == {RECORDS, GROUPS, APPS}
    assert DELETION_LOG == "deletionLog"

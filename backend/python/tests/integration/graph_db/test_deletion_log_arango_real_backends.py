"""The deletion log on a real ArangoDB: the paths the shared test cannot reach there.

An ArangoDB stream transaction must name every collection it writes when it begins, and a record delete sweeps every edge
collection, so a caller's transaction here declares them all (the shared test's declares a few). ``delete_record`` and
``delete_record_by_external_id`` delete only the connectors ArangoDB routes (Drive here), for a user who owns the record.
ArangoDB runs as a single server: cluster mode is not covered.

Environment: ARANGO_IT_URL/ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
    OriginTypes,
)
from app.models.entities import FileRecord, RecordType
from app.services.graph_db.arango.arango_http_provider import (
    EDGE_COLLECTIONS,
    NODE_COLLECTIONS,
)
from app.services.graph_db.deletion_log import DELETION_LOG
from tests.integration.graph_db.test_claim_writes_real_backends import (
    _ticket,
    store_with_claims,
)
from tests.integration.real_graph import org_document

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.RECORD_GROUPS.value
APPS = CollectionNames.APPS.value


@pytest.fixture
async def arango(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str]]:
    async with store_with_claims("arango", monkeypatch) as store, org_document(*store):
        yield store


def _now() -> int:
    return int(time.time() * 1000)


async def _rows(provider: Any, org: str, since: int) -> list[dict[str, Any]]:  # noqa: ANN401
    return await provider.read_deletion_log(org, since_ms=since, limit=10_000)


def _logged(rows: list[dict[str, Any]], coll: str = RECORDS) -> set[str]:
    return {r["nodeId"] for r in rows if r["scope"] == "node" and r["coll"] == coll}


async def _gone(provider: Any, keys: list[str], coll: str = RECORDS) -> bool:  # noqa: ANN401
    return all([await provider.get_document(k, coll) is None for k in keys])


async def _in_transaction(provider: Any, body: Callable[[str], Awaitable[Any]], *, commit: bool) -> Any:  # noqa: ANN401
    every = [name for name, _ in (*NODE_COLLECTIONS, *EDGE_COLLECTIONS)]
    txn = await provider.begin_transaction([], every)
    try:
        out = await body(txn)
    except BaseException:
        await provider.rollback_transaction(txn)
        raise
    await (provider.commit_transaction(txn) if commit else provider.rollback_transaction(txn))
    return out


async def _tickets(provider: Any, org: str, n: int = 2) -> list[str]:  # noqa: ANN401
    keys = [str(uuid.uuid4()) for _ in range(n)]
    await provider.batch_upsert_records([_ticket(org, k) for k in keys])
    return keys


async def _drive_file(provider: Any, org: str) -> tuple[str, str]:  # noqa: ANN401
    """A Drive file the user owns, and the user's id."""
    user_key, user_id, key = f"u{uuid.uuid4().hex[:10]}", f"uid-{uuid.uuid4().hex[:10]}", str(uuid.uuid4())
    await provider.batch_upsert_nodes([{"_key": user_key, "userId": user_id, "orgId": org, "email": f"{user_id}@example.com",
                                        "fullName": "Deleter", "isActive": True, "createdAtTimestamp": _now(),
                                        "updatedAtTimestamp": _now()}], CollectionNames.USERS.value)
    await provider.batch_upsert_records([FileRecord(
        id=key, org_id=org, record_name="f.txt", external_record_id=f"ext-{key}", version=1, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.GOOGLE_DRIVE, connector_id=f"conn-{org}", record_type=RecordType.FILE,
        indexing_status="COMPLETED", is_file=True, extension="txt", mime_type="text/plain")])
    await provider.batch_create_edges([{"from_id": user_key, "from_collection": CollectionNames.USERS.value, "to_id": key,
                                        "to_collection": RECORDS, "role": "OWNER", "type": "USER",
                                        "createdAtTimestamp": _now(), "updatedAtTimestamp": _now()}],
                                      collection=CollectionNames.PERMISSION.value)
    return key, user_id


PRIMITIVES: dict[str, Callable[..., Awaitable[Any]]] = {
    "delete_nodes_and_edges": lambda p, org, keys, txn: p.delete_nodes_and_edges(keys, RECORDS, transaction=txn),
    "remove_nodes_by_field": lambda p, org, keys, txn: p.remove_nodes_by_field(
        RECORDS, "connectorId", field_value=f"conn-{org}", transaction=txn),
    "delete_records_and_relations": lambda p, org, keys, txn: p.delete_records_and_relations(keys[0], hard_delete=True, transaction=txn),
    "delete_records_recursive": lambda p, org, keys, txn: p.delete_records_recursive(keys, f"conn-{org}", transaction=txn),
}


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
@pytest.mark.parametrize("primitive", sorted(PRIMITIVES))
async def test_a_record_delete_in_a_callers_transaction_logs_with_it(arango, primitive: str, commit: bool) -> None:
    provider, org = arango
    keys = await _tickets(provider, org, 1 if primitive == "delete_records_and_relations" else 2)
    since = _now() - 5_000
    await _in_transaction(provider, lambda txn: PRIMITIVES[primitive](provider, org, keys, txn), commit=commit)
    # Every node gone on a commit, every node still there on a rollback (``not _gone`` holds while any one is left).
    kept = [await provider.get_document(k, RECORDS) is not None for k in keys]
    assert kept == [not commit] * len(keys)
    logged = _logged(await _rows(provider, org, since))
    assert (logged >= set(keys)) if commit else not (logged & set(keys))


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
async def test_a_record_group_match_delete_in_a_callers_transaction_logs_with_it(arango, commit: bool) -> None:
    provider, org = arango
    key = str(uuid.uuid4())
    assert await provider.batch_upsert_nodes([{
        "_key": key, "orgId": org, "groupName": "Space", "externalGroupId": f"g-{key}", "connectorName": "JIRA",
        "connectorId": f"conn-{org}", "groupType": "PROJECT", "createdAtTimestamp": _now(), "updatedAtTimestamp": _now()}], GROUPS)
    since = _now() - 5_000
    await _in_transaction(provider, lambda txn: provider.delete_node_if_match(key, GROUPS, {"groupName": "Space"}, transaction=txn),
                          commit=commit)
    assert (key in _logged(await _rows(provider, org, since), GROUPS)) is commit


@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
async def test_a_purge_of_trashed_records_logs_each(arango, caller_txn: bool) -> None:
    provider, org = arango
    keys = await _tickets(provider, org)
    await provider.soft_delete_records(keys, f"conn-{org}", delete_source=DeleteSource.CONNECTOR.value,
                                       batch_id=str(uuid.uuid4()), deleted_by_user_id=None)
    since = _now() - 5_000

    def purge(txn: str | None) -> Awaitable[Any]:
        return provider.purge_trashed_records(keys, org, _now() + 60_000, transaction=txn)

    await (_in_transaction(provider, purge, commit=True) if caller_txn else purge(None))
    assert await _gone(provider, keys)
    assert _logged(await _rows(provider, org, since)) >= set(keys)


@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
@pytest.mark.parametrize("by_external_id", [False, True], ids=["by_id", "by_external_id"])
async def test_a_record_delete_by_a_user_logs_the_record(arango, caller_txn: bool, by_external_id: bool) -> None:
    provider, org = arango
    key, user_id = await _drive_file(provider, org)
    since = _now() - 5_000

    async def delete(txn: str | None) -> Any:  # noqa: ANN401
        if by_external_id:
            return await provider.delete_record_by_external_id(f"conn-{org}", f"ext-{key}", user_id, txn)
        return await provider.delete_record(key, user_id, org, txn)

    result = await (_in_transaction(provider, delete, commit=True) if caller_txn else delete(None))
    assert result is None or result.get("success", True), result
    assert await _gone(provider, [key])
    assert key in _logged(await _rows(provider, org, since))


async def test_a_connector_purge_in_a_callers_transaction_writes_its_connector_row(arango) -> None:
    provider, org = arango
    connector = f"conn-{org}"
    assert await provider.batch_upsert_nodes([{
        "_key": connector, "name": "Jira", "type": "JIRA", "orgId": org, "appGroup": "Atlassian", "scope": "team",
        "isActive": True, "createdAtTimestamp": _now()}], APPS)
    keys = await _tickets(provider, org, 3)
    since = _now() - 5_000
    result = await _in_transaction(provider, lambda txn: provider.delete_connector_instance(connector, org, txn), commit=True)
    assert result.get("success"), result
    assert await _gone(provider, keys)
    rows = await _rows(provider, org, since)
    assert [r["connectorId"] for r in rows if r["scope"] == "connector"] == [connector]
    # the connector row stands for its records, groups and app: none of them has a row of its own
    assert not _logged(rows) & set(keys) and connector not in _logged(rows, APPS)


async def test_the_deletion_log_is_one_collection_with_its_seek_index(arango) -> None:
    provider, _ = arango
    indexes = await provider.http_client.get_indexes(DELETION_LOG)
    assert any(tuple(i.get("fields") or ()) == ("orgId", "deletedAt") for i in indexes)


async def test_a_scope_row_names_its_connector(arango) -> None:
    provider, org = arango
    with pytest.raises(ValueError, match="connector"):
        await provider.log_scope_deletion(org, "connector")
    with pytest.raises(ValueError, match="connector"):
        await provider.log_scope_deletion(org, "node", "c1")


async def test_a_whole_record_replace_keeps_its_attr_rev_and_claims(arango) -> None:
    """The residual of the computed values (a REPLACE without attrRev restarts it at 1) is closed where a record is replaced."""
    provider, org = arango
    [key] = await _tickets(provider, org, 1)
    claims = '{"customfield_1":"Gold"}'
    assert await provider.compare_and_set_nodes(RECORDS, "valuesAsOf", [(key, {"sourceAttributes": claims, "valuesAsOf": '{"1":5}'}, None)])
    before = await provider.get_document(key, RECORDS)
    replacement = {k: v for k, v in before.items() if k not in ("_rev", "sourceAttributes", "valuesAsOf", "attrRev", "changedAt")}
    assert await provider.update_node_if_match(key, RECORDS, {**replacement, "recordName": "Renamed"}, "orgId", org)
    after = await provider.get_document(key, RECORDS)
    assert after["recordName"] == "Renamed"
    assert after["attrRev"] == before["attrRev"] + 1
    assert after["sourceAttributes"] == claims and after["valuesAsOf"] == '{"1":5}'


async def test_a_replacement_that_carries_claims_is_refused(arango) -> None:
    """The replace keeps the stored claim maps over the replacement's own: a replacement carrying claims would lose them
    without an error, so it is refused."""
    provider, org = arango
    [key] = await _tickets(provider, org, 1)
    node = await provider.get_document(key, RECORDS)
    for field in ("sourceAttributes", "extractedAttributes", "valuesAsOf", "sourceVersion"):
        with pytest.raises(ValueError, match="claim"):
            await provider.update_node_if_match(key, RECORDS, {**node, field: "x"}, "orgId", org)


# ---- a type row written by any generic node writer bumps its record ------------------------------------------------

TICKETS = CollectionNames.TICKETS.value


def _type_row_writers() -> dict[str, Callable[..., Awaitable[Any]]]:
    from app.services.graph_db.conditions import NOT_NULL, Cond

    exists = [Cond("priority", NOT_NULL)]

    async def node_if_unchanged(p: Any, key: str, txn: str | None) -> Any:  # noqa: ANN401
        snapshot = await p.get_document(key, TICKETS)
        return await p.update_node_if_unchanged(key, TICKETS, {"priority": "LOW"}, snapshot, {"priority": "HIGH"}, txn)

    async def node_if_match(p: Any, key: str, txn: str | None) -> Any:  # noqa: ANN401
        row = await p.get_document(key, TICKETS)
        node = {k: v for k, v in row.items() if k not in ("_id", "_rev")}
        return await p.update_node_if_match(key, TICKETS, {**node, "priority": "LOW"}, "priority", "HIGH", txn)

    async def recreate(p: Any, key: str, txn: str | None, create: Callable[..., Awaitable[Any]]) -> Any:  # noqa: ANN401
        row = await p.get_document(key, TICKETS)
        await p.http_client.execute_aql(f"REMOVE @k IN {TICKETS}", {"k": key}, txn_id=txn)
        return await create({k: v for k, v in row.items() if k not in ("_id", "_rev")})

    return {
        "update_node_fields_if": lambda p, key, txn: p.update_node_fields_if(key, TICKETS, {"priority": "LOW"}, exists, txn),
        "update_nodes_if": lambda p, key, txn: p.update_nodes_if(TICKETS, {key: {"priority": "LOW"}}, exists),
        "compare_and_set_nodes": lambda p, key, txn: p.compare_and_set_nodes(TICKETS, "priority", [(key, {"priority": "LOW"}, "HIGH")]),
        "update_node_fields_if_match": lambda p, key, txn: p.update_node_fields_if_match(
            key, TICKETS, {"priority": "LOW"}, {"priority": "HIGH"}, txn),
        "update_node_fields_if_match_clock": lambda p, key, txn: p.update_node_fields_if_match(
            key, TICKETS, {"priority": "LOW"}, {"priority": "HIGH"}, clock_at_most=time.time() + 600),
        "update_nodes_fields_if_match": lambda p, key, txn: p.update_nodes_fields_if_match(
            TICKETS, [(key, {"priority": "LOW"}, {"priority": "HIGH"})], txn),
        "update_node_if_unchanged": node_if_unchanged,
        "update_node_if_match": node_if_match,
        "increment_node_field": lambda p, key, txn: p.increment_node_field(key, TICKETS, "bumps", txn),
        "create_node_if_absent": lambda p, key, txn: recreate(
            p, key, txn, lambda row: p.create_node_if_absent(key, TICKETS, {**row, "priority": "LOW"}, txn)),
        "ensure_nodes": lambda p, key, txn: recreate(
            p, key, txn, lambda row: p.ensure_nodes([{**row, "priority": "LOW"}], TICKETS, txn)),
    }


TYPE_ROW_WRITERS = sorted(_type_row_writers())
#: These run in a statement or transaction of their own only.
_OWN_UNIT_ONLY = {"update_nodes_if", "compare_and_set_nodes", "update_node_fields_if_match_clock"}


@pytest.mark.parametrize(("writer", "caller_txn"), [
    pytest.param(writer, caller_txn, id=f"{writer}-{'caller' if caller_txn else 'own'}")
    for writer in TYPE_ROW_WRITERS for caller_txn in (False, True) if not (caller_txn and writer in _OWN_UNIT_ONLY)
])
async def test_a_type_row_write_by_any_generic_writer_bumps_its_record(arango, writer: str, caller_txn: bool) -> None:
    provider, org = arango
    [key] = await _tickets(provider, org, 1)
    before = await provider.get_document(key, RECORDS)
    write = _type_row_writers()[writer]
    if caller_txn:
        await _in_transaction(provider, lambda txn: write(provider, key, txn), commit=True)
    else:
        await write(provider, key, None)
    row = await provider.get_document(key, TICKETS)
    assert row["priority"] == "LOW" or row.get("bumps") == 1
    after = await provider.get_document(key, RECORDS)
    assert after["attrRev"] > before["attrRev"]
    assert after["changedAt"] >= before["changedAt"]


async def test_a_refused_type_row_write_leaves_its_record_alone(arango) -> None:
    provider, org = arango
    [key] = await _tickets(provider, org, 1)
    before = await provider.get_document(key, RECORDS)
    assert not await provider.compare_and_set_nodes(TICKETS, "priority", [(key, {"priority": "LOW"}, "MEDIUM")])
    assert not await provider.update_node_fields_if_match(key, TICKETS, {"priority": "LOW"}, {"priority": "MEDIUM"})
    assert (await provider.get_document(key, RECORDS))["attrRev"] == before["attrRev"]


async def test_with_the_switch_off_a_type_row_write_leaves_its_record_alone(arango, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db import attr_rev

    provider, org = arango
    [key] = await _tickets(provider, org, 1)
    before = await provider.get_document(key, RECORDS)
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    assert await provider.compare_and_set_nodes(TICKETS, "priority", [(key, {"priority": "LOW"}, "HIGH")])
    assert (await provider.get_document(key, RECORDS))["attrRev"] == before["attrRev"]


# ---- the release switch: off, the paths the shared test does not reach write no row ----------------------------------------

async def test_with_the_switch_off_the_arango_only_paths_write_no_row(arango, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db import attr_rev

    provider, org = arango
    keys = await _tickets(provider, org, 3)
    await provider.soft_delete_records(keys[2:], f"conn-{org}", delete_source=DeleteSource.CONNECTOR.value,
                                       batch_id=str(uuid.uuid4()), deleted_by_user_id=None)
    file_key, user_id = await _drive_file(provider, org)
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    await _in_transaction(provider, lambda txn: provider.delete_records_recursive(keys[:1], f"conn-{org}", transaction=txn), commit=True)
    assert await provider.delete_records_and_relations(keys[1], hard_delete=True)
    await provider.purge_trashed_records(keys[2:], org, _now() + 60_000)
    await provider.delete_record(file_key, user_id, org)
    assert await _gone(provider, [*keys, file_key])
    assert await _rows(provider, org, 0) == []


# ---- retention ------------------------------------------------------------------------------------------------------------

async def test_trim_and_purge_touch_only_the_bound_org(arango) -> None:
    provider, org = arango
    other = f"cw{uuid.uuid4().hex[:10]}"
    await provider.log_scope_deletion(org, "org")
    await provider.log_scope_deletion(other, "org")
    try:
        assert await provider.trim_deletion_log(org, before_ms=_now() + 60_000, limit=10) == 1
        assert await provider.purge_deletion_log(org) == 0
        assert len(await _rows(provider, other, 0)) == 1
        assert await provider.purge_deletion_log(other) == 1
    finally:
        await provider.purge_deletion_log(other)


@pytest.mark.parametrize("method", ["trim", "purge"])
async def test_trim_and_purge_seek_the_org_index(arango, method: str) -> None:
    provider, _ = arango
    seen: list[str] = []
    real = provider.http_client.execute_aql

    async def spy(query: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        seen.append(query)
        return await real(query, *args, **kwargs)

    provider.http_client.execute_aql = spy
    try:
        if method == "trim":
            await provider.trim_deletion_log("no-such-org", before_ms=1, limit=5)
        else:
            await provider.purge_deletion_log("no-such-org")
    finally:
        provider.http_client.execute_aql = real
    [statement] = [q for q in seen if DELETION_LOG in q and "REMOVE" in q]
    session = await provider.http_client._get_session()
    url = f"{provider.http_client.base_url}/_db/{provider.http_client.database}/_api/explain"
    binds = {"org": "x", "before": 1, "limit": 5} if method == "trim" else {"org": "x", "limit": 5}
    async with session.post(url, json={"query": statement, "bindVars": {k: v for k, v in binds.items() if "@" + k in statement}}) as resp:
        plan = await resp.json()
    assert "deletion_log_org_at" in str(plan), plan

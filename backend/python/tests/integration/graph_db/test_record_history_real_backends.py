"""Record history documents on a real Neo4j, ArangoDB and PostgreSQL.

- A merge is idempotent, and writers racing on one record lose no event (compare-and-set on ``hrev``).
- A document never outlives its record: every delete primitive takes it, and a delete racing the first merge leaves no
  document (on ArangoDB, none after one sweep).
- The cut keeps the ceilings and moves coverage; a person's erasure rewrites the stored events; an org purge removes its
  documents; a connector purge and the sweep remove only those whose record is gone.
- A record deleted while a merge runs is reported missing on every store: never an exception, never a failed batch.
- A read is bounded by bytes and always returns the first document.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import pop, push, system
from app.modules.attributes import history
from app.modules.attributes.claims import (
    DERIVE_EPOCH,
    DERIVED_CHUNK,
    DERIVED_FROM,
    SOURCE_ATTRIBUTES,
    VALUES_AS_OF,
    decode_map,
)
from app.modules.attributes.history import (
    ERASED,
    HistoryWriteConflict,
    apply_history_change,
    erase_people,
    merge,
    merge_histories,
    read_histories,
)
from app.services.graph_db import record_history
from app.services.graph_db.record_history import SCOPE_CONNECTOR, SCOPE_ORG
from tests.integration.graph_db.test_claim_writes_real_backends import store_with_claims
from tests.integration.graph_db.test_deletion_log_real_backends import (
    NO_TRANSACTION,
    PRIMITIVES,
    _app,
    _connector,
    _in_transaction,
    _records,
    _skip_unrouted,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("record-history-it")

RECORDS = CollectionNames.RECORDS.value
ORGS = CollectionNames.ORGS.value


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, str]]:
    monkeypatch.setattr(history, "HISTORY_CAPTURE", True)
    async with store_with_claims(request.param, monkeypatch) as (provider, org):
        try:
            yield provider, org
        finally:
            while await provider.purge_record_histories(org, SCOPE_ORG, limit=5_000):
                pass


def ev(src: str, at: int, k: str = "status", by: str | None = "u:alice") -> dict[str, Any]:
    return {"k": k, "f": "Open", "t": "Done", "at": at, "by": by, "src": src, "o": "source"}


async def _merge(provider: Any, org: str, key: str, events: list[dict], cov: dict | None = None,  # noqa: ANN401
                 through: int | None = None) -> history.HistoryWriteOutcome:
    return await merge_histories(provider, org, {key: (_connector(org), events, cov, through)}, writer="test")


async def _doc(provider: Any, org: str, key: str) -> dict | None:  # noqa: ANN401
    held = (await read_histories(provider, org, [key])).get(key)
    return held["doc"] if held else None


async def _held(provider: Any, org: str, keys: list[str]) -> set[str]:  # noqa: ANN401
    return set(await read_histories(provider, org, keys))


async def test_a_merge_is_idempotent_and_moves_hrev_only_on_change(graph) -> None:
    provider, org = graph
    (key,) = await _records(provider, org, 1)
    events = [ev("a", 1), ev("b", 2)]
    first = await _merge(provider, org, key, events, {"status": {"from": 0}}, 10)
    assert first.written == [key]
    held = (await read_histories(provider, org, [key]))[key]
    assert held["hrev"] == 1 and held["connectorId"] == _connector(org)
    assert held["doc"] == merge(None, events, {"status": {"from": 0}}, 10)
    again = await _merge(provider, org, key, list(reversed(events)), {"status": {"from": 0}}, 10)
    assert again.unchanged == [key] and (await read_histories(provider, org, [key]))[key]["hrev"] == 1
    await _merge(provider, org, key, [ev("c", 3)])
    assert (await read_histories(provider, org, [key]))[key]["hrev"] == 2


async def test_a_history_write_moves_no_attr_rev(graph) -> None:
    provider, org = graph
    (key,) = await _records(provider, org, 1)
    before = (await provider.get_document(key, RECORDS))["attrRev"]
    await _merge(provider, org, key, [ev("a", 1)])
    assert (await provider.get_document(key, RECORDS))["attrRev"] == before


async def test_a_stale_compare_and_set_is_refused(graph) -> None:
    provider, org = graph
    (key,) = await _records(provider, org, 1)
    conn = _connector(org)
    assert await provider.cas_record_histories(org, [(key, conn, merge(None, [ev("a", 1)]), None)]) == [key]
    assert await provider.cas_record_histories(org, [(key, conn, merge(None, [ev("x", 1)]), None)]) == []
    assert await provider.cas_record_histories(org, [(key, conn, merge(None, [ev("x", 1)]), 7)]) == []
    assert await provider.cas_record_histories(org, [(key, conn, merge(None, [ev("b", 1)]), 1)]) == [key]
    assert [e["src"] for e in (await _doc(provider, org, key))["events"]] == ["b"]


async def test_racing_merges_lose_no_event(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 3)
    writers = 6

    async def writer(w: int) -> None:
        for n in range(4):
            batch = {k: (_connector(org), [ev(f"w{w}-{n}", w * 10 + n)], None, None) for k in keys}
            # as a job does: a write that gave up after its retries runs again later
            for _ in range(20):
                try:
                    await merge_histories(provider, org, batch, writer=f"w{w}")
                    break
                except HistoryWriteConflict:
                    await asyncio.sleep(random.uniform(0.01, 0.05))
            else:
                raise AssertionError("never written")

    await asyncio.gather(*(writer(w) for w in range(writers)))
    for key in keys:
        doc = await _doc(provider, org, key)
        assert {e["src"] for e in doc["events"]} == {f"w{w}-{n}" for w in range(writers) for n in range(4)}


async def test_the_cut_keeps_the_ceilings_and_moves_coverage(graph) -> None:
    provider, org = graph
    (key,) = await _records(provider, org, 1)
    events = [ev(f"s{i:05d}", i, by=None) for i in range(2_100)]
    for start in range(0, 2_100, 700):
        await _merge(provider, org, key, events[start:start + 700], {"status": {"from": 0}})
    doc = await _doc(provider, org, key)
    assert len(doc["events"]) == history.MAX_HISTORY_EVENTS
    assert doc["events"][0]["at"] == 100 and doc["cov"]["status"]["from"] == 100
    assert doc == merge(None, events, {"status": {"from": 0}})
    # the cut events offered again do not come back
    await _merge(provider, org, key, events[:50], {"status": {"from": 0}})
    assert await _doc(provider, org, key) == doc


async def test_a_byte_bounded_read_returns_the_first_document_and_names_the_rest(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 3)
    for key in keys:
        await _merge(provider, org, key, [ev(f"{key}-{i}", i) for i in range(20)])
    docs, rest = await provider.read_record_histories(org, keys, max_bytes=1)
    assert len(docs) == 1 and set(docs) | set(rest) == set(keys) and not set(docs) & set(rest)
    assert set(await read_histories(provider, org, keys)) == set(keys)


@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
@pytest.mark.parametrize("primitive", sorted([*PRIMITIVES, *NO_TRANSACTION]))
async def test_every_record_delete_takes_its_history(graph, primitive: str, caller_txn: bool) -> None:
    provider, org = graph
    if caller_txn and primitive in NO_TRANSACTION:
        pytest.skip(f"{primitive} takes no caller transaction")
    if primitive in ("delete_nodes", "delete_node_if_match"):
        pytest.skip("removes record groups, which hold no history")
    _skip_unrouted(provider, primitive)
    setup, delete = {**PRIMITIVES, **NO_TRANSACTION}[primitive]
    keys = await setup(provider, org)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    assert await _held(provider, org, keys) == set(keys)
    if caller_txn:
        await _in_transaction(provider, lambda txn: delete(provider, org, keys, txn), commit=True)
    else:
        await delete(provider, org, keys, None)
    assert all([await provider.get_document(k, RECORDS) is None for k in keys])
    assert await _held(provider, org, keys) == set()


async def test_a_rolled_back_delete_keeps_the_history(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 2)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    await _in_transaction(provider, lambda txn: provider.delete_nodes_and_edges(keys, RECORDS, transaction=txn), commit=False)
    assert await _held(provider, org, keys) == set(keys)


async def test_a_delete_racing_the_first_merge_leaves_no_orphan(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 120)
    missing: list[str] = []

    async def merges() -> None:
        for start in range(0, len(keys), 10):
            out = await merge_histories(provider, org, {k: (_connector(org), [ev("a", 1)], None, None) for k in keys[start:start + 10]},
                                        writer="race")
            missing.extend(out.missing)

    async def deletes() -> None:
        for start in range(0, len(keys), 7):
            await provider.delete_nodes_and_edges(keys[start:start + 7], RECORDS)
            await asyncio.sleep(0)

    await asyncio.gather(merges(), deletes())
    left = await _held(provider, org, keys)
    assert left == set(), f"{len(left)} history documents outlived their record, with no sweep"


async def test_erasing_a_person_rewrites_their_events(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 2)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1, by="u:alice"), ev("b", 2, by="u:bob")])
    out = await apply_history_change(provider, org, {k: _connector(org) for k in keys},
                                     lambda _r, doc: erase_people(doc, ["alice"]) if doc else None, writer="erase")
    assert sorted(out.written) == sorted(keys)
    for key in keys:
        assert [e["by"] for e in (await _doc(provider, org, key))["events"]] == [ERASED, "u:bob"]
    # a late copy of the raw event does not bring the id back
    await _merge(provider, org, keys[0], [ev("a", 1, by="u:alice")])
    assert (await _doc(provider, org, keys[0]))["events"][0]["by"] == ERASED


async def _drop_record_keeping_history(provider: Any, key: str) -> None:  # noqa: ANN401
    """The record goes by a path that does not take its history, as a write racing a delete can leave it."""
    if type(provider).__name__ == "Neo4jProvider":
        await provider.client.execute_query("MATCH (r:Record {id: $id}) DETACH DELETE r", parameters={"id": key})
    else:
        await provider.http_client.execute_aql(f"REMOVE @k IN {RECORDS}", {"k": key})


async def test_a_connector_purge_removes_only_its_documents_whose_record_is_gone(graph) -> None:
    provider, org = graph
    with pytest.raises(ValueError):
        await provider.purge_record_histories(org, SCOPE_CONNECTOR, limit=10)
    if type(provider).__name__ == "PostgresGraphProvider":
        pytest.skip("the foreign key leaves no history without its record")
    keys = await _records(provider, org, 4)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    other = await _records(provider, org, 1)
    await merge_histories(provider, org, {other[0]: ("another-connector", [ev("a", 1)], None, None)}, writer="test")
    gone, live = keys[:3], keys[3:]
    for key in [*gone, other[0]]:
        await _drop_record_keeping_history(provider, key)
    assert await provider.purge_record_histories(org, SCOPE_CONNECTOR, _connector(org), limit=2) == 2
    assert await provider.purge_record_histories(org, SCOPE_CONNECTOR, _connector(org), limit=2) == 1
    assert await provider.purge_record_histories(org, SCOPE_CONNECTOR, _connector(org), limit=2) == 0
    assert await _held(provider, org, keys + other) == set(live) | set(other)


async def test_a_connector_purge_keeps_the_history_of_a_living_record(graph) -> None:
    """A record moved to another app keeps the history stamped with its old connector until its next write; that history
    is live, and the source may have expired the events in it."""
    provider, org = graph
    keys = await _records(provider, org, 2)
    await merge_histories(provider, org, {k: ("moved-from", [ev("a", 1)], None, None) for k in keys}, writer="test")
    assert await provider.purge_record_histories(org, SCOPE_CONNECTOR, "moved-from", limit=10) == 0
    assert await _held(provider, org, keys) == set(keys)


async def test_a_connector_delete_keeps_the_history_of_a_record_moved_to_another_app(graph) -> None:
    provider, org = graph
    old_app = f"old-{_connector(org)}"
    assert await provider.batch_upsert_nodes([{
        "_key": old_app, "name": "Jira", "type": "JIRA", "orgId": org, "appGroup": "Atlassian", "scope": "team",
        "isActive": True, "createdAtTimestamp": int(time.time() * 1000)}], CollectionNames.APPS.value)
    # the records now belong to another app; their histories were last written under the old one
    keys = await _records(provider, org, 2)
    await merge_histories(provider, org, {k: (old_app, [ev("a", 1)], None, None) for k in keys}, writer="test")
    result = await provider.delete_connector_instance(old_app, org)
    assert result.get("success"), result
    assert {k for k in keys if await provider.get_document(k, RECORDS)} == set(keys)
    assert await _held(provider, org, keys) == set(keys)


async def test_list_history_holders_walks_one_connector_in_id_order(graph) -> None:
    provider, org = graph
    keys = sorted(await _records(provider, org, 5))
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    first = await provider.list_history_holders(org, _connector(org), after_id="", limit=3)
    rest = await provider.list_history_holders(org, _connector(org), after_id=first[-1], limit=3)
    assert first + rest == keys


async def test_a_connector_delete_removes_its_histories(graph) -> None:
    provider, org = graph
    connector = await _app(provider, org)
    keys = await _records(provider, org, 3)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    result = await provider.delete_connector_instance(connector, org)
    assert result.get("success"), result
    assert await _held(provider, org, keys) == set()


async def test_the_org_sweep_ends_with_no_history_left(graph) -> None:
    from app.services.graph_db.common.org_delete import sweep_org_page

    provider, org = graph
    keys = await _records(provider, org, 3)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    while await sweep_org_page(provider, org, 1_000):
        pass
    assert await _held(provider, org, keys) == set()
    assert await provider.purge_record_histories(org, SCOPE_ORG, limit=10) == 0


async def test_the_sweep_keeps_a_history_whose_record_exists_with_no_org_or_app_document_and_lists_the_org(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 2)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    seen: list[str] = []
    after = ""
    # a system-scope read, as the sweep makes it: outside the org the fixture binds
    token = push(None)
    try:
        with system("test"):
            while page := await provider.list_history_orgs(after=after, limit=1_000):
                seen.extend(page)
                after = page[-1]
    finally:
        pop(token)
    assert org in seen and seen == sorted(seen)
    # neither the org nor the connector document exists here, and both records do: a history swept now could not be captured again
    assert await provider.sweep_record_histories(org, limit=10) == 0
    assert await _held(provider, org, keys) == set(keys)


async def test_the_sweep_keeps_a_history_whose_record_exists_with_the_org_document_missing(graph) -> None:
    provider, org = graph
    await _app(provider, org)
    keys = await _records(provider, org, 2)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    assert await provider.sweep_record_histories(org, limit=10) == 0
    assert await _held(provider, org, keys) == set(keys)


async def test_the_sweep_keeps_a_history_whose_record_exists_with_the_app_document_missing(graph) -> None:
    provider, org = graph
    try:
        await provider.batch_upsert_nodes([{"_key": org, "id": org, "name": "Org", "accountType": "enterprise",
                                            "isActive": True, "createdAtTimestamp": int(time.time() * 1000)}], ORGS)
    except Exception as exc:
        pytest.skip(f"this store makes an org node only through its org path: {type(exc).__name__}")
    keys = await _records(provider, org, 2)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    assert await provider.sweep_record_histories(org, limit=10) == 0
    assert await _held(provider, org, keys) == set(keys)


async def _orphan(provider: Any, org: str, key: str) -> None:  # noqa: ANN401
    """A history document for ``key`` with no record, written past every guard, as a crash after a delete's commit leaves it."""
    doc = merge(None, [ev("a", 1)])
    if type(provider).__name__ == "ArangoHTTPProvider":
        await provider.http_client.execute_aql(
            f"INSERT {{ _key: @k, orgId: @org, connectorId: @c, doc: @d, bytes: 2, hrev: 1 }} INTO {record_history.RECORD_HISTORY}",
            {"k": key, "org": org, "c": _connector(org), "d": doc})
    else:
        await provider.client.execute_query(
            f"CREATE (:{record_history.NEO4J_LABEL} {{recordId: $id, orgId: $org, connectorId: $c, hBin: $b, bytes: 2, hrev: 1}})",
            parameters={"id": key, "org": org, "c": _connector(org), "b": record_history.neo4j_bytes(history.encode(doc), 1)})


async def test_the_sweep_removes_a_history_whose_record_is_gone(graph) -> None:
    provider, org = graph
    if type(provider).__name__ == "PostgresGraphProvider":
        pytest.skip("the foreign key leaves no history without its record")
    await _app(provider, org)
    (kept,) = await _records(provider, org, 1)
    await _merge(provider, org, kept, [ev("a", 1)])
    gone = f"gone-{uuid.uuid4().hex[:8]}"
    await _orphan(provider, org, gone)
    assert await provider.sweep_record_histories(org, limit=10) == 1
    assert await _held(provider, org, [kept, gone]) == {kept}


@pytest.mark.parametrize("owner", ["provider", "caller"])
async def test_an_arango_delete_removes_a_first_write_committed_while_it_ran_with_no_sweep(graph, owner: str) -> None:
    provider, org = graph
    if type(provider).__name__ != "ArangoHTTPProvider":
        pytest.skip("the other stores lock the record against the write")
    from app.services.graph_db.arango.arango_http_provider import (
        EDGE_COLLECTIONS,
        NODE_COLLECTIONS,
    )

    (key,) = await _records(provider, org, 1)
    client = provider.http_client
    real = client.execute_aql

    written: list[str] = []

    async def first_write_inside_the_delete(query: str, bind_vars: dict | None = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if kwargs.get("txn_id") and not written:
            # a first write that commits after the delete's transaction began and before its history REMOVE: the REMOVE reads
            # the transaction's snapshot and does not see it, and the write's own re-check runs before the delete commits
            written.append(key)
            await real(f"INSERT {{ _key: @k, orgId: @org, connectorId: @c, doc: {{}}, bytes: 2, hrev: 1 }} INTO "
                       f"{record_history.RECORD_HISTORY}", {"k": key, "org": org, "c": _connector(org)})
        return await real(query, bind_vars, *args, **kwargs)

    client.execute_aql = first_write_inside_the_delete
    try:
        if owner == "provider":
            await provider.delete_nodes_and_edges([key], RECORDS)
        else:
            txn = await provider.begin_transaction([], [name for name, _ in (*NODE_COLLECTIONS, *EDGE_COLLECTIONS)])
            try:
                await provider.delete_nodes_and_edges([key], RECORDS, transaction=txn)
            except BaseException:
                await provider.rollback_transaction(txn)
                raise
            await provider.commit_transaction(txn)
    finally:
        client.execute_aql = real
    assert written == [key]
    assert await provider.get_document(key, RECORDS) is None
    assert await _held(provider, org, [key]) == set()


async def test_the_sweep_keeps_documents_whose_record_connector_and_org_exist(graph) -> None:
    provider, org = graph
    await _app(provider, org)
    try:
        await provider.batch_upsert_nodes([{"_key": org, "id": org, "name": "Org", "accountType": "enterprise",
                                            "isActive": True, "createdAtTimestamp": int(time.time() * 1000)}], ORGS)
    except Exception as exc:
        pytest.skip(f"this store makes an org node only through its org path: {type(exc).__name__}")
    keys = await _records(provider, org, 2)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    assert await provider.sweep_record_histories(org, limit=10) == 0
    assert await _held(provider, org, keys) == set(keys)


async def test_a_gone_record_gets_no_document(graph) -> None:
    provider, org = graph
    (key,) = await _records(provider, org, 1)
    await provider.delete_nodes_and_edges([key], RECORDS)
    out = await _merge(provider, org, key, [ev("a", 1)])
    assert out.missing == [key] and await _held(provider, org, [key]) == set()
    assert await provider.cas_record_histories(org, [(str(uuid.uuid4()), _connector(org), merge(None, [ev("a", 1)]), None)]) == []


def _changes(_key: str, doc: dict | None, _node: dict) -> dict:
    return {"status_changes": len(doc["events"]) if doc else 0}


async def _derive(provider: Any, org: str, keys: list[str], epoch: int) -> Any:  # noqa: ANN401
    async def read_epoch() -> int:
        return epoch

    return await history.write_derived(provider, org, RECORDS, keys, read_epoch=read_epoch, derive=_changes,
                                       derived_keys=["status_changes"], writer="derive")


def _derived(node: dict) -> tuple[dict, dict]:
    return decode_map(node, SOURCE_ATTRIBUTES), decode_map(node, VALUES_AS_OF)


async def test_a_derive_writes_once_per_epoch_and_history_revision(graph) -> None:
    provider, org = graph
    (key,) = await _records(provider, org, 1)
    await _merge(provider, org, key, [ev("a", 1)], through=50)
    assert (await _derive(provider, org, [key], 1)).written == [key]
    attrs, as_of = _derived(await provider.get_document(key, RECORDS))
    assert attrs["status_changes"] == 1 and as_of[DERIVE_EPOCH] == 1 and as_of[DERIVED_FROM] == 1
    assert as_of[str(DERIVED_CHUNK)] == 50
    assert (await _derive(provider, org, [key], 1)).unchanged == [key]
    await _merge(provider, org, key, [ev("b", 2)])
    assert (await _derive(provider, org, [key], 1)).written == [key]
    assert _derived(await provider.get_document(key, RECORDS))[0]["status_changes"] == 2
    # a new derive epoch rewrites at an unchanged history
    assert (await _derive(provider, org, [key], 2)).written == [key]
    assert (await _derive(provider, org, [key], 1)).unchanged == [key], "an older epoch never writes over a newer one"


async def test_a_merge_landing_during_a_derive_leaves_it_stale_until_the_next(graph) -> None:
    provider, org = graph
    (key,) = await _records(provider, org, 1)
    await _merge(provider, org, key, [ev("a", 1)])

    def derive_then_merge(k: str, doc: dict | None, node: dict) -> dict:
        out = _changes(k, doc, node)
        landed.append(asyncio.get_running_loop().create_task(_merge(provider, org, key, [ev("b", 2)])))
        return out

    landed: list[asyncio.Task] = []

    async def read_epoch() -> int:
        return 1

    await history.write_derived(provider, org, RECORDS, [key], read_epoch=read_epoch, derive=derive_then_merge,
                                derived_keys=["status_changes"], writer="derive")
    await asyncio.gather(*landed)
    held = (await read_histories(provider, org, [key]))[key]
    _, as_of = _derived(await provider.get_document(key, RECORDS))
    assert held["hrev"] == 2 and not history.derive_is_current(as_of, 1, held["hrev"])
    assert (await _derive(provider, org, [key], 1)).written == [key]
    assert _derived(await provider.get_document(key, RECORDS))[0]["status_changes"] == 2


async def test_derives_racing_on_one_record_end_on_the_newest_pair(graph) -> None:
    provider, org = graph
    keys = await _records(provider, org, 3)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    await asyncio.gather(*(_derive(provider, org, keys, e) for e in (1, 3, 2, 3, 1)))
    for key in keys:
        _, as_of = _derived(await provider.get_document(key, RECORDS))
        assert (as_of[DERIVE_EPOCH], as_of[DERIVED_FROM]) == (3, 1)


async def test_a_write_against_an_uncommitted_delete_leaves_no_document(graph) -> None:
    from app.services.graph_db.arango.arango_http_provider import (
        EDGE_COLLECTIONS,
        NODE_COLLECTIONS,
    )

    provider, org = graph
    (key,) = await _records(provider, org, 1)
    txn = await provider.begin_transaction([], [name for name, _ in (*NODE_COLLECTIONS, *EDGE_COLLECTIONS)])
    try:
        await provider.delete_nodes_and_edges([key], RECORDS, transaction=txn)
        write = asyncio.create_task(provider.cas_record_histories(org, [(key, _connector(org), merge(None, [ev("a", 1)]), None)]))
        # the write reaches the record while the delete holds it
        await asyncio.sleep(1.0)
    except BaseException:
        await provider.rollback_transaction(txn)
        raise
    await provider.commit_transaction(txn)
    written = await write
    if type(provider).__name__ != "ArangoHTTPProvider":
        # ArangoDB does not lock the record against the write: its write may land, and must not outlive the delete
        assert written == []
    assert await _held(provider, org, [key]) == set()


async def test_an_arango_write_removes_its_document_when_the_record_goes_before_its_check(graph) -> None:
    provider, org = graph
    if type(provider).__name__ != "ArangoHTTPProvider":
        pytest.skip("the other stores lock the record against the write")
    (key,) = await _records(provider, org, 1)
    client = provider.http_client
    real = client.execute_aql

    async def delete_after_the_write(query: str, bind_vars: dict | None = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        out = await real(query, bind_vars, *args, **kwargs)
        if "UPSERT" in query and record_history.RECORD_HISTORY in query:
            await real(f"REMOVE @k IN {RECORDS}", {"k": key})
        return out

    client.execute_aql = delete_after_the_write
    try:
        written = await provider.cas_record_histories(org, [(key, _connector(org), merge(None, [ev("a", 1)]), None)])
    finally:
        client.execute_aql = real
    assert written == [] and await _held(provider, org, [key]) == set()


@pytest.mark.parametrize("by", ["id", "connector"])
async def test_a_neo4j_delete_waits_for_an_uncommitted_history_write_and_takes_it(graph, by: str) -> None:
    provider, org = graph
    if type(provider).__name__ != "Neo4jProvider":
        pytest.skip("Neo4j's record lock; the other stores are covered by the tests above")
    (key,) = await _records(provider, org, 1)
    txn = await provider.begin_transaction([], [RECORDS])
    # a history write holding the record's lock, as cas_record_histories takes it, not yet committed
    await provider.client.execute_query(
        f"MATCH (r:Record {{id: $id}}) SET r.id = r.id "
        f"CREATE (:{record_history.NEO4J_LABEL} {{recordId: $id, orgId: $org, connectorId: $c, hBin: $b, bytes: 2, hrev: 1}})",
        parameters={"id": key, "org": org, "c": _connector(org),
                    "b": record_history.neo4j_bytes(history.encode(merge(None, [ev("a", 1)])), 1)}, txn_id=txn)
    # by connector, the delete matches the record without the id's locking index seek: only its own lock orders it
    delete = asyncio.create_task(provider.delete_nodes_and_edges([key], RECORDS) if by == "id"
                                 else provider.remove_nodes_by_field(RECORDS, "connectorId", field_value=_connector(org)))
    await asyncio.sleep(1.0)
    await provider.commit_transaction(txn)
    await delete
    assert await provider.get_document(key, RECORDS) is None
    assert await _held(provider, org, [key]) == set()


async def test_a_connector_delete_removes_a_history_its_record_left_behind(graph) -> None:
    provider, org = graph
    kind = type(provider).__name__
    if kind == "PostgresGraphProvider":
        pytest.skip("the foreign key leaves no history without its record")
    connector = await _app(provider, org)
    (key,) = await _records(provider, org, 1)
    await _merge(provider, org, key, [ev("a", 1)])
    await _drop_record_keeping_history(provider, key)
    assert await _held(provider, org, [key]) == {key}
    result = await provider.delete_connector_instance(connector, org)
    assert result.get("success"), result
    assert await _held(provider, org, [key]) == set()


async def test_a_neo4j_read_takes_the_revision_from_the_same_property_as_the_document(graph) -> None:
    """A read of two properties is not one snapshot: a commit landing between them pairs the new ``hrev`` with the old document,
    and a write computed from that pair passes the check and drops the events of the commit it did not see."""
    provider, org = graph
    if type(provider).__name__ != "Neo4jProvider":
        pytest.skip("the Neo4j stored form")
    (key,) = await _records(provider, org, 1)
    await _merge(provider, org, key, [ev("a", 1)])
    await _merge(provider, org, key, [ev("b", 2)])
    old = merge(None, [ev("a", 1)])
    # the state such a read sees: the document of revision 1 next to the hrev of revision 2
    await provider.client.execute_query(
        f"MATCH (h:{record_history.NEO4J_LABEL} {{recordId: $id}}) SET h.hBin = $b",
        parameters={"id": key, "b": record_history.neo4j_bytes(history.encode(old), 1)})
    held = (await provider.read_record_histories(org, [key], max_bytes=1 << 20))[0][key]
    assert (held["doc"], held["hrev"]) == (old, 1)
    # so the write computed from it is refused, not taken over revision 2
    assert await provider.cas_record_histories(org, [(key, _connector(org), merge(old, [ev("c", 3)]), 1)]) == []


async def test_neo4j_holds_a_history_as_one_compressed_byte_array(graph) -> None:
    provider, org = graph
    if type(provider).__name__ != "Neo4jProvider":
        pytest.skip("the Neo4j stored form")
    small, large = await _records(provider, org, 2)
    await _merge(provider, org, small, [])
    await _merge(provider, org, large, [ev(f"s{i}", i) for i in range(200)])
    rows = await provider.client.execute_query(
        f"MATCH (h:{record_history.NEO4J_LABEL}) WHERE h.recordId IN $ids RETURN h.recordId AS id, properties(h) AS p",
        parameters={"ids": [small, large]})
    props = {r["id"]: r["p"] for r in rows}
    for key in (small, large):
        assert set(props[key]) == {"recordId", "orgId", "connectorId", "hBin", "hrev", "bytes"}
        assert props[key]["bytes"] == len(history.encode((await _doc(provider, org, key))).encode())
    assert bytes(props[large]["hBin"])[0] == 1 and len(props[large]["hBin"]) < props[large]["bytes"]
    assert bytes(props[small]["hBin"])[0] == 0
    assert len((await _doc(provider, org, large))["events"]) == 200
    for key in (small, large):
        assert record_history.from_neo4j_bytes(props[key]["hBin"])[1] == props[key]["hrev"]


async def test_an_arango_delete_takes_the_history_in_its_own_statement_when_the_second_pass_fails(graph, monkeypatch) -> None:
    provider, org = graph
    if type(provider).__name__ != "ArangoHTTPProvider":
        pytest.skip("ArangoDB's second pass")
    keys = await _records(provider, org, 3)
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])

    async def no_pass(_keys: Any) -> None:  # noqa: ANN401
        return None

    monkeypatch.setattr(provider, "_remove_histories_left", no_pass)
    await provider.delete_nodes_and_edges(keys, RECORDS)
    assert await _held(provider, org, keys) == set()


# A record deleted while a merge runs is missing, on every store: never an exception, and never a failure of the batch.


async def _until_a_write_waits(provider: Any, merging: asyncio.Task, *, timeout_s: float = 120.0) -> None:  # noqa: ANN401
    """Returns once some statement waits on a lock (the merge, on a record a delete holds), or the merge has ended."""
    deadline = time.monotonic() + timeout_s
    pg = None
    if type(provider).__name__ == "PostgresGraphProvider":
        import asyncpg

        pg = await asyncpg.connect(os.environ["PG_CORE_URL"])
    try:
        while not merging.done():
            if pg is not None:
                waiting = await pg.fetchval("SELECT count(*) FROM pg_locks WHERE NOT granted")
            else:
                rows = await provider.client.execute_query(
                    "SHOW TRANSACTIONS YIELD status WHERE status STARTS WITH 'Blocked' RETURN count(*) AS n")
                waiting = rows[0]["n"]
            if waiting:
                return
            assert time.monotonic() < deadline, "the merge never waited on a delete"
            await asyncio.sleep(0.05)
    finally:
        if pg is not None:
            await pg.close()


@pytest.mark.parametrize("stored", [False, True], ids=["first-write", "rewrite"])
async def test_records_deleted_one_after_another_under_a_merge_are_missing_and_the_rest_is_written(graph, stored: bool) -> None:
    """Each delete holds its record while the merge reaches it, then commits, one after another: the batch delete pattern under
    which a store that reran the whole statement per deleted record ran out of rounds and failed every record of the batch."""
    provider, org = graph
    if type(provider).__name__ == "ArangoHTTPProvider":
        pytest.skip("ArangoDB locks no record against the write: test_a_record_deleted_between_the_read_and_the_write_is_missing")
    keys = sorted(await _records(provider, org, 6))
    doomed, live = keys[:5], keys[5:]
    if stored:
        for key in keys:
            await _merge(provider, org, key, [ev("a", 1)])
    deletes = []
    try:
        for key in doomed:
            txn = await provider.begin_transaction([], [RECORDS])
            deletes.append(txn)
            await provider.delete_nodes_and_edges([key], RECORDS, transaction=txn)
        merging = asyncio.create_task(merge_histories(
            provider, org, {k: (_connector(org), [ev("b", 2)], None, None) for k in keys}, writer="race"))
        # the merge takes the records in id order: release them in that order, each once the merge waits on it
        while deletes:
            await _until_a_write_waits(provider, merging)
            await provider.commit_transaction(deletes.pop(0))
    finally:
        for txn in deletes:
            await provider.rollback_transaction(txn)
    out = await merging
    assert sorted(out.missing) == doomed and out.written == live
    assert await _held(provider, org, keys) == set(live)
    assert [e["src"] for e in (await _doc(provider, org, live[0]))["events"]] == (["a", "b"] if stored else ["b"])


async def test_a_record_deleted_between_the_read_and_the_write_is_missing(graph) -> None:
    provider, org = graph
    keys = sorted(await _records(provider, org, 4))
    for key in keys[:2]:
        await _merge(provider, org, key, [ev("a", 1)])
    # one with a document and one without, deleted after the merge read them and before it writes
    doomed = [keys[0], keys[2]]
    real = provider.cas_record_histories
    calls = 0

    async def delete_first(org_id: str, rows: Any) -> list[str]:  # noqa: ANN401
        nonlocal calls
        calls += 1
        if calls == 1:
            await provider.delete_nodes_and_edges(doomed, RECORDS)
        return await real(org_id, rows)

    provider.cas_record_histories = delete_first
    try:
        out = await merge_histories(provider, org, {k: (_connector(org), [ev("b", 2)], None, None) for k in keys}, writer="race")
    finally:
        del provider.cas_record_histories
    assert sorted(out.missing) == doomed and sorted(out.written) == [keys[1], keys[3]]
    assert await _held(provider, org, keys) == {keys[1], keys[3]}


async def test_a_neo4j_read_leaves_out_a_document_its_delete_removed_mid_read(graph) -> None:
    """Read committed: a node matched and then deleted by a commit before its properties are read reads as nulls. The driver's
    rows for such a node are planted here around a real delete, one read for the sizes and one for the documents."""
    provider, org = graph
    if type(provider).__name__ != "Neo4jProvider":
        pytest.skip("Neo4j's read-committed property reads")
    keys = sorted(await _records(provider, org, 3))
    for key in keys:
        await _merge(provider, org, key, [ev("a", 1)])
    client = provider.client
    real = client.execute_query

    async def deleted_mid_read(query: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        rows = await real(query, *args, **kwargs)
        doomed = keys[0] if "h.bytes AS bytes" in query else keys[1] if "h.hBin AS bin" in query else None
        if doomed is None or not any(r.get("id") == doomed for r in rows or []):
            return rows
        await real("MATCH (r:Record {id: $id}) OPTIONAL MATCH (h:%s {recordId: $id}) DETACH DELETE r, h" % record_history.NEO4J_LABEL,
                   parameters={"id": doomed})
        return [dict.fromkeys(r) if r.get("id") == doomed else r for r in rows]

    client.execute_query = deleted_mid_read
    try:
        out = await merge_histories(provider, org, {k: (_connector(org), [ev("b", 2)], None, None) for k in keys}, writer="race")
    finally:
        client.execute_query = real
    assert sorted(out.missing) == keys[:2] and out.written == [keys[2]]
    assert await _held(provider, org, keys) == {keys[2]}


async def test_reads_racing_batch_deletes_never_fail(graph) -> None:
    """The unplanted form of the test above: on Neo4j it raised TypeError before reads left out a node deleted mid-read."""
    provider, org = graph
    keys = await _records(provider, org, 400)
    for start in range(0, len(keys), 100):
        await merge_histories(provider, org, {k: (_connector(org), [ev("a", 1)], None, None) for k in keys[start:start + 100]},
                              writer="seed")
    deleting = True

    async def reads() -> int:
        n = 0
        while deleting:
            await read_histories(provider, org, keys)
            n += 1
        return n

    async def deletes() -> None:
        nonlocal deleting
        try:
            for start in range(0, len(keys), 20):
                await provider.delete_nodes_and_edges(keys[start:start + 20], RECORDS)
        finally:
            deleting = False

    results = await asyncio.gather(*(reads() for _ in range(3)), deletes())
    assert all(n > 0 for n in results[:3])
    assert await _held(provider, org, keys) == set()


async def test_a_neo4j_history_in_the_retired_string_form_is_a_typed_logged_error(graph, caplog) -> None:
    provider, org = graph
    if type(provider).__name__ != "Neo4jProvider":
        pytest.skip("Neo4j's retired hDoc form")
    (key,) = await _records(provider, org, 1)
    await provider.client.execute_query(
        f"CREATE (:{record_history.NEO4J_LABEL} {{recordId: $id, orgId: $org, connectorId: $c, hDoc: $d, bytes: 2, hrev: 1}})",
        parameters={"id": key, "org": org, "c": _connector(org), "d": history.encode(merge(None, [ev("a", 1)]))})
    with caplog.at_level(logging.ERROR), pytest.raises(record_history.UnreadableHistoryError):
        await provider.read_record_histories(org, [key], max_bytes=1 << 20)
    lines = [r for r in caplog.records if r.getMessage() == "history.read.unreadable"]
    assert len(lines) == 1 and lines[0].record_id == key and lines[0].form == "hDoc"
    # never read as "no history": the merge fails instead of writing over the stored events
    with pytest.raises(record_history.UnreadableHistoryError):
        await _merge(provider, org, key, [ev("b", 2)])


async def test_a_sweep_tick_removes_an_orphan_of_an_org_with_no_org_document(graph) -> None:
    """End to end through the job: the org is listed from the history documents, and nothing reads its org document."""
    from app.connectors.services.history_sweep import HistorySweeper

    provider, org = graph
    if type(provider).__name__ == "PostgresGraphProvider":
        pytest.skip("the foreign key leaves no orphan")

    class Leader:
        async def try_acquire(self) -> bool:
            return True

        async def release(self) -> None:
            return None

    (kept,) = await _records(provider, org, 1)
    await _merge(provider, org, kept, [ev("a", 1)])
    gone = f"gone-{uuid.uuid4().hex[:8]}"
    await _orphan(provider, org, gone)
    assert await provider.get_document(org, ORGS) is None
    token = push(None)
    try:
        out = await HistorySweeper(logger=logger, graph_provider=provider, lock=Leader()).tick()
    finally:
        pop(token)
    assert out["failed"] == 0, out
    assert await _held(provider, org, [kept, gone]) == {kept}


@pytest.mark.parametrize("size", ["small", "large"])
async def test_every_read_returns_a_document_with_the_revision_it_was_written_with(graph, size: str) -> None:
    """The pair contract under racing writers and readers that never pause: every (revision, document) a read returns is one
    that a single write stored together, and every read decodes. The large document spans many store blocks (Neo4j: a
    compressed hBin of at least 32 KiB), where a value read half-written would show."""
    import hashlib

    provider, org = graph
    (key,) = await _records(provider, org, 1)
    conn = _connector(org)
    rnd = random.Random(7)

    def grow(doc: dict | None, n: int) -> dict:
        if size == "small":
            return merge(doc, [], None, n)
        return merge(doc, [ev(f"{rnd.getrandbits(192):048x}", rnd.randrange(1 << 40)) for _ in range(1 if doc else 1_500)])

    def digest(doc: dict) -> str:
        return hashlib.sha256(history.encode(doc).encode()).hexdigest()

    first = grow(None, 1)
    assert await provider.cas_record_histories(org, [(key, conn, first, None)]) == [key]
    written: dict[int, str] = {1: digest(first)}
    if type(provider).__name__ == "Neo4jProvider":
        rows = await provider.client.execute_query(
            f"MATCH (h:{record_history.NEO4J_LABEL} {{recordId: $id}}) RETURN h.hBin AS b", parameters={"id": key})
        stored = bytes(rows[0]["b"])
        assert stored[0] == (0 if size == "small" else 1)
        assert size == "small" or len(stored) >= 32 * 1024, len(stored)

    writing = True
    seen: list[tuple[int, str]] = []
    failures: list[BaseException] = []

    async def writer() -> None:
        # a torn read lands about once per few hundred racing writes: enough of them to see one where the pair is not kept whole
        for _ in range(300 if size == "small" else 40):
            held = (await provider.read_record_histories(org, [key], max_bytes=1 << 22))[0][key]
            after = grow(held["doc"], held["hrev"] + 1)
            if await provider.cas_record_histories(org, [(key, conn, after, held["hrev"])]) == [key]:
                written[held["hrev"] + 1] = digest(after)

    async def reader() -> None:
        while writing:
            try:
                held = (await provider.read_record_histories(org, [key], max_bytes=1 << 22))[0][key]
            except BaseException as e:
                failures.append(e)
                return
            seen.append((held["hrev"], digest(held["doc"])))

    async def writers() -> None:
        nonlocal writing
        try:
            await asyncio.gather(*(writer() for _ in range(3)))
        finally:
            writing = False

    await asyncio.gather(writers(), *(reader() for _ in range(4)))
    assert failures == []
    assert len(written) > 10 and len(seen) > 10, (len(written), len(seen))
    torn = [(rev, d[:12]) for rev, d in seen if written.get(rev) != d]
    assert torn == [], f"{len(torn)} of {len(seen)} reads paired a revision with another write's document"

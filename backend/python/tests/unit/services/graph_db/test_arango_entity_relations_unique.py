"""entityRelations: unique (_from, _to, edgeType) index, duplicate cleanup, 1210 tolerance."""

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import GraphWriteError
from app.services.graph_db.arango.arango_http_client import ArangoQueryError
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.record_filter_indexes import (
    ARANGO_RECORD_FILTER_INDEXES,
)

pytestmark = pytest.mark.asyncio

EDGE = {"_from": "records/r", "_to": "users/u", "edgeType": "CREATED_BY", "createdAtTimestamp": 1}


def _provider() -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.get_indexes = AsyncMock(return_value=[])
    return p


def _unique_violation() -> ArangoQueryError:
    return ArangoQueryError("Query failed", 409, json.dumps({"errorNum": 1210, "errorMessage": "unique constraint violated"}))


async def test_index_spec_and_cleanup_runs_before_it() -> None:
    p = _provider()
    p.http_client.execute_aql = AsyncMock(return_value=[])
    await p._ensure_indexes()
    calls = [c for c in p.http_client.ensure_persistent_index.await_args_list if c.args[0] == "entityRelations"]
    assert [(c.args[1], c.kwargs) for c in calls if c.kwargs.get("unique")] == [(["_from", "_to", "edgeType"], {"unique": True})]
    # The record filters' person-edge indexes are the only others, built without blocking writes.
    assert [(c.args[1], c.kwargs) for c in calls if not c.kwargs.get("unique")] == [
        (list(fields), {"in_background": True}) for _, fields in ARANGO_RECORD_FILTER_INDEXES]
    assert "COLLECT" in p.http_client.execute_aql.await_args_list[0].args[0]


async def test_cleanup_skipped_once_the_index_exists() -> None:
    p = _provider()
    p.http_client.get_indexes = AsyncMock(return_value=[{"unique": True, "fields": ["_from", "_to", "edgeType"]}])
    p.http_client.execute_aql = AsyncMock(return_value=[])
    await p._ensure_indexes()
    p.http_client.execute_aql.assert_not_awaited()


async def test_cleanup_keeps_the_oldest_and_loops_until_clean() -> None:
    p = _provider()
    p.http_client.execute_aql = AsyncMock(side_effect=[[1, 1], [1], []])
    assert await p._dedupe_entity_relations(batch=5) == 3
    query = p.http_client.execute_aql.await_args_list[0].args[0]
    assert "SORT x.ts, x.key" in query and "SLICE(" in query and "LIMIT @batch" in query
    assert p.http_client.execute_aql.await_args_list[0].args[1]["batch"] == 5


NOTHING_NEW = [{"missing": [], "notes": []}]
ADDED = [{"app": "a1", "added": ["TICKET:CREATED_BY"]}]


async def test_unique_violation_on_insert_is_success() -> None:
    p = _provider()
    p.http_client.execute_aql = AsyncMock(side_effect=[NOTHING_NEW, _unique_violation(), [EDGE]])
    assert await p.batch_create_entity_relations([EDGE]) is True
    # On its own: the read of the roles the record's type carries, then the insert and its retry.
    assert p.http_client.execute_aql.await_count == 3
    assert p.http_client.execute_aql.await_args_list[0].args[0] == p._NEW_ROLE_CARRIERS


async def test_on_its_own_the_role_is_noted_before_the_edge_is_written() -> None:
    # A stop between the two statements must leave an extra pair, never an edge whose pair is missing.
    p = _provider()
    p.http_client.execute_aql = AsyncMock(side_effect=[[{"missing": [], "notes": ADDED}], [], [EDGE]])
    await p.batch_create_entity_relations([EDGE])
    read, note, upsert = p.http_client.execute_aql.await_args_list
    assert read.args[0] == p._NEW_ROLE_CARRIERS and read.kwargs.get("txn_id") is None
    assert note.args == (p._ADD_ROLE_CARRIERS, {"notes": ADDED}) and note.kwargs.get("txn_id") is None
    assert "UPSERT" in upsert.args[0]


async def test_in_a_transaction_the_role_is_noted_before_the_edge_is_written_too() -> None:
    p = _provider()
    p.http_client.transaction_writes = MagicMock(return_value=frozenset({"entityRelations", "apps"}))
    p.http_client.execute_aql = AsyncMock(side_effect=[[{"missing": [], "notes": ADDED}], [], [EDGE]])
    await p.batch_create_entity_relations([EDGE], transaction="txn1")
    read, note, upsert = p.http_client.execute_aql.await_args_list
    assert read.args[0] == p._NEW_ROLE_CARRIERS and read.kwargs["txn_id"] == "txn1"
    assert note.args[0] == p._ADD_ROLE_CARRIERS and note.kwargs["txn_id"] == "txn1"
    assert "UPSERT" in upsert.args[0]


async def test_a_transaction_that_writes_only_the_edges_reads_the_pairs_in_it_and_notes_them_on_their_own() -> None:
    # ArangoDB refuses a write to a collection the stream transaction did not register (errorNum 1652).
    p = _provider()
    p.http_client.transaction_writes = MagicMock(return_value=frozenset({"entityRelations"}))
    p.http_client.execute_aql = AsyncMock(side_effect=[[{"missing": [], "notes": ADDED}], [], [EDGE]])
    await p.batch_create_entity_relations([EDGE], transaction="txn1")
    listing, note, _ = p.http_client.execute_aql.await_args_list
    assert listing.args[0] == p._NEW_ROLE_CARRIERS and listing.kwargs["txn_id"] == "txn1"
    assert "UPDATE" not in listing.args[0]
    assert note.args == (p._ADD_ROLE_CARRIERS, {"notes": ADDED}) and note.kwargs.get("txn_id") is None


async def test_a_transaction_the_client_does_not_know_is_taken_as_unable_to_write_apps() -> None:
    # transaction_writes is None for a transaction this client did not begin, or no longer tracks: a write to apps in
    # it would be refused (errorNum 1652) and fail the batch, so the note is written on its own.
    p = _provider()
    p.http_client.transaction_writes = MagicMock(return_value=None)
    p.http_client.execute_aql = AsyncMock(side_effect=[[{"missing": [], "notes": ADDED}], [], [EDGE]])
    await p.batch_create_entity_relations([EDGE], transaction="evicted")
    _, note, _ = p.http_client.execute_aql.await_args_list
    assert note.args[0] == p._ADD_ROLE_CARRIERS and note.kwargs.get("txn_id") is None


async def test_nothing_new_to_note_writes_nothing_outside_the_transaction() -> None:
    p = _provider()
    p.http_client.transaction_writes = MagicMock(return_value=frozenset({"entityRelations"}))
    p.http_client.execute_aql = AsyncMock(side_effect=[NOTHING_NEW, [EDGE]])
    await p.batch_create_entity_relations([EDGE], transaction="txn1")
    assert p.http_client.execute_aql.await_count == 2


async def test_an_edge_for_a_record_the_read_cannot_see_fails_the_batch_and_writes_no_edge() -> None:
    # Its pair cannot be noted from the record, and an edge written without it would hide the record from the
    # recall check for good once the connector's set is exact.
    p = _provider()
    p.http_client.execute_aql = AsyncMock(side_effect=[[{"missing": ["r"], "notes": []}], [EDGE]])
    with pytest.raises(GraphWriteError):
        await p.batch_create_entity_relations([EDGE])
    assert p.http_client.execute_aql.await_count == 1


async def test_a_conflict_on_the_note_outside_a_transaction_is_run_again_by_the_client() -> None:
    # The stand-alone note reads the set and writes it back; a writer that committed in between makes the write
    # fail with errorNum 1200, which execute_aql runs again outside a transaction, reading the set again. In a
    # transaction the conflict aborted it and is raised at once.
    from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient

    conflict = ArangoQueryError("Query failed", 409, json.dumps({"errorNum": 1200, "errorMessage": "conflict"}))
    client = ArangoHTTPClient("http://x", "u", "p", "db", MagicMock(spec=logging.Logger))
    client._execute_aql = AsyncMock(side_effect=[conflict, conflict, []])  # type: ignore[method-assign]
    assert await client.execute_aql(ArangoHTTPProvider._ADD_ROLE_CARRIERS, {"notes": ADDED}) == []
    assert client._execute_aql.await_count == 3
    client._execute_aql = AsyncMock(side_effect=[conflict, []])  # type: ignore[method-assign]
    with pytest.raises(ArangoQueryError):
        await client.execute_aql(ArangoHTTPProvider._ADD_ROLE_CARRIERS, {"notes": ADDED}, txn_id="txn1")
    assert client._execute_aql.await_count == 1


async def test_other_errors_still_raise() -> None:
    p = _provider()
    p.http_client.execute_aql = AsyncMock(side_effect=ArangoQueryError("Query failed", 400, json.dumps({"errorNum": 1620})))
    with pytest.raises(ArangoQueryError):
        await p.batch_create_entity_relations([EDGE])


async def test_failed_cleanup_or_index_build_does_not_stop_setup() -> None:
    p = _provider()
    p._dedupe_entity_relations = AsyncMock(side_effect=RuntimeError("boom"))
    p.http_client.ensure_persistent_index = AsyncMock(return_value=False)  # duplicates left: build refused
    await p._ensure_indexes()
    assert p.http_client.ensure_persistent_index.await_count > 1


async def test_unique_violation_inside_a_transaction_is_not_retried() -> None:
    p = _provider()
    p.http_client.execute_aql = AsyncMock(side_effect=_unique_violation())
    with pytest.raises(ArangoQueryError):
        await p.batch_create_entity_relations([EDGE], transaction="txn1")
    assert p.http_client.execute_aql.await_count == 1


async def test_cleanup_ends_when_a_pass_removes_nothing_whatever_the_client_answers() -> None:
    p = _provider()
    p.http_client.execute_aql = AsyncMock(return_value=MagicMock())  # truthy, with no rows: this once looped for ever
    assert await p._dedupe_entity_relations() == 0
    assert p.http_client.execute_aql.await_count == 1


async def test_cleanup_stops_at_its_pass_limit() -> None:
    p = _provider()
    p.http_client.execute_aql = AsyncMock(return_value=[1])
    assert await p._dedupe_entity_relations() == p.http_client.execute_aql.await_count


async def test_a_write_conflict_outside_a_transaction_is_retried() -> None:
    p = _provider()
    conflict = Exception('write-write conflict "errorNum": 1200')
    p.http_client.execute_aql = AsyncMock(side_effect=[conflict, [{"_key": "e"}]])
    assert await p._upsert_entity_relations([], "UPDATE edge", None) == [{"_key": "e"}]


async def test_a_write_conflict_on_the_retry_after_a_unique_violation_is_retried_too() -> None:
    p = _provider()
    conflict = Exception('write-write conflict "errorNum": 1200')
    p.http_client.execute_aql = AsyncMock(side_effect=[_unique_violation(), conflict, [{"_key": "e"}]])
    assert await p._upsert_entity_relations([], "UPDATE edge", None) == [{"_key": "e"}]


async def test_an_unreadable_index_list_does_not_stop_setup() -> None:
    p = _provider()
    p.http_client.get_indexes = AsyncMock(side_effect=RuntimeError("index list unavailable"))
    p.http_client.execute_aql = AsyncMock(return_value=[])
    await p._ensure_indexes()
    p.http_client.execute_aql.assert_awaited()  # the cleanup still runs, so duplicates can't block the build
    fields = [c.args[1] for c in p.http_client.ensure_persistent_index.await_args_list]
    assert ["_from", "_to", "edgeType"] in fields and ["tableFqn", "orgId"] in fields

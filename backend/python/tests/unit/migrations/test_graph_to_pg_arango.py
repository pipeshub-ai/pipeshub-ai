"""The ArangoDB reader's mapping, without a store: every collection the provider creates is copied, and any other stops the copy."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.edition import extra_node_collections
from app.migrations.graph_to_pg.model import EDGE, NODE
from app.migrations.graph_to_pg.ports import Stream, UnknownShape
from app.migrations.graph_to_pg.readers import arango
from app.modules.record_index import projector
from app.services.graph_db.arango.arango_http_provider import ADDED_EDGE_COLLECTIONS
from app.services.graph_db.arango.connector_delete import DELETE_NOTES
from app.services.graph_db.memory_collections import (
    MEMORY_ITEMS,
    MEMORY_NODE_COLLECTIONS,
)


def _created() -> set[str]:
    """What ``ArangoHTTPProvider.ensure_schema`` creates."""
    return {*(c.value for c in CollectionNames), *extra_node_collections(), *MEMORY_NODE_COLLECTIONS, *ADDED_EDGE_COLLECTIONS}


def test_every_collection_the_provider_creates_has_a_mapping() -> None:
    assert sorted(_created() - arango._NODES - arango._EDGES - arango.NOT_GRAPH) == []
    assert not arango._NODES & arango._EDGES
    assert MEMORY_ITEMS in arango._NODES        # memory's chat-record nodes are copied, not refused as unknown


async def test_the_streams_are_every_known_collection_and_an_unknown_one_stops_the_copy() -> None:
    client = AsyncMock()
    client.execute_aql.return_value = ["records", "permission"]
    streams = await arango.ArangoReader(client).streams()
    assert [(s.kind, s.coll) for s in streams] == [(EDGE, "permission"), (NODE, "records")]
    client.execute_aql.return_value = ["records", "notAGraphCollection"]
    with pytest.raises(UnknownShape, match="notAGraphCollection"):
        await arango.ArangoReader(client).streams()


@pytest.mark.parametrize("coll", ["deletionLog", "recordValues"])
async def test_a_collection_not_copied_is_left_out_while_empty_and_stops_the_copy_with_rows(
    coll: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(projector, "RECORD_INDEX_V2_WRITE", True)
    client = AsyncMock()
    client.execute_aql.side_effect = [["records", coll], [0]]
    assert await arango.ArangoReader(client).streams() == [Stream(NODE, "records")]
    client.execute_aql.side_effect = [["records", coll], [1]]
    with pytest.raises(UnknownShape, match=coll):
        await arango.ArangoReader(client).streams()


async def test_deletion_log_rows_are_left_out_while_the_record_index_projector_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store-clock switch writes a row on every delete; the projector, the log's only reader, has read none of them."""
    monkeypatch.setattr(projector, "RECORD_INDEX_V2_WRITE", False)
    client = AsyncMock()
    client.execute_aql.side_effect = [["records", "deletionLog", "recordValues"], [4], [0]]
    assert await arango.ArangoReader(client).streams() == [Stream(NODE, "records")]
    client.execute_aql.side_effect = [["records", "deletionLog", "recordValues"], [4], [1]]
    with pytest.raises(UnknownShape, match="recordValues"):
        await arango.ArangoReader(client).streams()


async def test_resolved_values_are_counted_without_the_tombstones_a_delete_leaves() -> None:
    """A delete's tombstone holds no values and expires by itself: only rows without ``goneAt`` stop the copy."""
    client = AsyncMock()
    client.execute_aql.side_effect = [["records", "recordValues"], [0]]
    assert await arango.ArangoReader(client).streams() == [Stream(NODE, "records")]
    query, bind = client.execute_aql.await_args_list[1].args[:2]
    assert "FILTER v.@gone == null" in query and bind == {"@c": "recordValues", "gone": "goneAt"}


async def test_the_notes_of_a_connector_delete_are_not_copied_and_refuse_a_copy_while_there_are_any() -> None:
    client = AsyncMock()
    client.execute_aql.return_value = ["records", DELETE_NOTES]
    assert await arango.ArangoReader(client).streams() == [Stream(NODE, "records")]

    client.collection_exists.side_effect = lambda name, **_: name == DELETE_NOTES
    for notes, problems in ((0, []), (2, ["connector_delete_running"])):
        client.execute_aql.side_effect = [["records", DELETE_NOTES], [0], [notes]]      # the collections, rows of another org, the notes
        assert [p.code for p in await arango.ArangoReader(client).preflight("org")] == problems


async def test_a_link_reference_of_an_unknown_kind_is_a_preflight_problem_by_name() -> None:
    client = AsyncMock()
    client.collection_exists.return_value = False
    client.execute_aql.side_effect = [["linkRefs"], [0], [[None, 2, "17"]]]      # the collections, rows of another org, the kinds
    [problem] = await arango.ArangoReader(client).preflight("org")
    assert problem.code == "link_reference" and "2 edges of kind None" in problem.detail and "17" in problem.detail
    assert problem.keys == ()      # no accept list can let it through


async def test_count_is_the_collections_own_count() -> None:
    client = AsyncMock()
    client.execute_aql.return_value = [42]
    assert await arango.ArangoReader(client).count(Stream(NODE, "records")) == 42
    query, bind = client.execute_aql.call_args.args
    assert "LENGTH(@@c)" in query and bind == {"@c": "records"}

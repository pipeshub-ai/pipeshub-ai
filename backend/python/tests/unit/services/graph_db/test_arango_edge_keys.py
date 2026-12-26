"""Every writer of ArangoDB membership and hierarchy edges gives a new edge the key derived from its ends and kind, so two writers that
create the same edge at once (a sync and the repository backfill, two replicas) collide on the primary key instead of both inserting."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

pytestmark = pytest.mark.asyncio

M = {"from_id": "r1", "from_collection": "records", "to_id": "g1", "to_collection": "recordGroups"}
H = {"from_id": "g1", "from_collection": "recordGroups", "to_id": "r1", "to_collection": "records", "relationshipType": "PARENT_CHILD"}


def _provider() -> ArangoHTTPProvider:
    p = object.__new__(ArangoHTTPProvider)
    p.logger = MagicMock()
    p.http_client = MagicMock()
    p.http_client.execute_aql = AsyncMock(return_value=[])
    return p


def _sent(p: ArangoHTTPProvider, call: int = 0) -> tuple[str, list[dict]]:
    args = p.http_client.execute_aql.await_args_list[call].args
    return args[0], args[1]["edges"]


async def test_the_sync_writer_keys_a_new_membership_edge_as_the_backfill_does() -> None:
    p = _provider()
    await p.batch_create_edges([dict(M)], "belongsTo")
    query, edges = _sent(p)
    assert edges[0]["_key"] == p.deterministic_edge_key("records/r1", "recordGroups/g1", "belongsTo")
    assert 'UPDATE UNSET(edge, "_key")' in query  # a match by the ends never rewrites the key of an edge that exists


async def test_the_sync_writer_keys_a_new_hierarchy_edge_by_its_relationship_type() -> None:
    p = _provider()
    await p.batch_create_edges([dict(H)], "nodeRelations")
    query, edges = _sent(p)
    assert edges[0]["_key"] == p.deterministic_edge_key("recordGroups/g1", "records/r1", "PARENT_CHILD")
    assert 'UPDATE UNSET(edge, "_key")' in query


async def test_the_if_absent_writer_keys_the_same_edges_the_same_way() -> None:
    p = _provider()
    await p.create_edges_if_absent([dict(M)], "belongsTo")
    await p.create_edges_if_absent([dict(H)], "nodeRelations")
    assert _sent(p, 0)[1][0]["_key"] == p.deterministic_edge_key("records/r1", "recordGroups/g1", "belongsTo")
    assert _sent(p, 1)[1][0]["_key"] == p.deterministic_edge_key("recordGroups/g1", "records/r1", "PARENT_CHILD")


async def test_an_edge_that_names_its_key_links_and_other_collections_are_left_alone() -> None:
    p = _provider()
    await p.batch_create_edges([{**M, "_key": "mine"}], "belongsTo")
    assert _sent(p)[1][0]["_key"] == "mine"
    p.http_client.execute_aql.reset_mock()
    await p.batch_create_edges([{**H, "relationshipType": "BLOCKS"}], "nodeRelations")  # a link goes to recordLinks, keyed on its type
    assert "_key" not in _sent(p)[1][0]
    p.http_client.execute_aql.reset_mock()
    await p.batch_create_edges([dict(M)], "inheritPermissions")
    assert "_key" not in _sent(p)[1][0]


def _clash(number: int) -> Exception:
    import json

    from app.services.graph_db.arango.arango_http_client import ArangoQueryError

    return ArangoQueryError("Query failed", 409 if number == 1200 else 400, json.dumps({"errorNum": number}))


@pytest.mark.parametrize("number", [1200, 1210])
async def test_outside_a_transaction_the_loser_of_a_keyed_insert_runs_again_and_matches_the_winners_edge(number: int) -> None:
    """Two writers create the same edge at once: the second insert of the key fails (1210), or conflicts (1200). Its caller (the Kafka user
    handler, any call that passes no transaction) has nobody to retry it, so the provider runs it once more and the UPSERT finds the edge."""
    p = _provider()
    p.http_client.execute_aql = AsyncMock(side_effect=[_clash(number), [{"_key": "k"}]])
    assert await p.batch_create_edges([dict(M)], "belongsTo") is True
    assert p.http_client.execute_aql.await_count == 2
    p2 = _provider()
    p2.http_client.execute_aql = AsyncMock(side_effect=[_clash(number), []])
    await p2.create_edges_if_absent([dict(H)], "nodeRelations")
    assert p2.http_client.execute_aql.await_count == 2


@pytest.mark.parametrize("number", [1200, 1210])
async def test_inside_a_transaction_the_clash_is_raised_for_the_callers_own_retry(number: int) -> None:
    p = _provider()
    p.http_client.execute_aql = AsyncMock(side_effect=_clash(number))
    with pytest.raises(type(_clash(number))):
        await p.batch_create_edges([dict(M)], "belongsTo", transaction="txn1")
    assert p.http_client.execute_aql.await_count == 1


async def test_any_other_error_is_not_retried() -> None:
    p = _provider()
    p.http_client.execute_aql = AsyncMock(side_effect=_clash(1620))
    with pytest.raises(type(_clash(1620))):
        await p.batch_create_edges([dict(M)], "belongsTo")
    assert p.http_client.execute_aql.await_count == 1


async def test_the_stub_user_merge_gives_the_membership_edges_it_copies_the_same_key_as_every_other_writer() -> None:
    """The merge moves a stub user's edges to the real user's with one INSERT per collection: a membership edge it writes carries the
    key a sync would give it, so a sync and a merge that write the same edge collide on the key instead of both inserting."""
    p = _provider()
    p.delete_nodes = AsyncMock()
    await p._absorb_graph_user_stub("keep", "stub", None)
    inserts = {c.args[0] for c in p.http_client.execute_aql.await_args_list if "INSERT MERGE" in c.args[0]}
    keyed = [q for q in inserts if "INTO belongsTo" in q]
    assert keyed and all('"belongsTo"' in q and "SHA256" in q and "_key:" in q.split("INSERT MERGE")[1] for q in keyed)
    assert not [q for q in inserts if "INTO belongsTo" not in q and "SHA256" in q]  # no other collection is keyed

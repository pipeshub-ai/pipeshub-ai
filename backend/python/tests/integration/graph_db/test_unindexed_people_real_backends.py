"""Against real servers (Neo4j 5.26, ArangoDB 3.12): the turn's people gate admits a record not indexed yet whose own person
edges match, and a record indexed mid-turn. Cases in ``unindexed_people_support``; PostgreSQL in
``postgres/test_unindexed_people.py``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import unindexed_people_support as cases
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# Fixed node keys in one shared Neo4j and ArangoDB: one xdist group keeps them on one worker.
pytestmark = [pytest.mark.integration, pytest.mark.timeout(600), pytest.mark.xdist_group("graph_fixed_keys")]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


async def test_unindexed_records_by_the_people_pass_the_gate(store: GraphStore) -> None:
    await cases.check_unindexed_records_by_the_people_pass_the_gate(store)


async def test_a_record_indexed_mid_turn_is_admitted(store: GraphStore) -> None:
    await cases.check_a_record_indexed_mid_turn_is_admitted(store)


async def test_ids_the_org_has_no_node_for_are_refused(store: GraphStore) -> None:
    await cases.check_ids_the_org_has_no_node_for_are_refused(store)


async def test_a_legacy_app_is_its_orgs_alone(store: GraphStore) -> None:
    await cases.check_a_legacy_app_is_its_orgs_alone(store, graph=True)


async def test_a_node_with_no_org_id_is_its_connectors_orgs(store: GraphStore) -> None:
    await cases.check_a_node_with_no_org_id_is_its_connectors_orgs(store, graph=True)


async def test_an_id_with_a_nul_byte_names_nothing(store: GraphStore) -> None:
    await cases.check_an_id_with_a_nul_byte_names_nothing(store)


async def test_a_record_flagged_deleted_with_a_non_boolean_is_live(store: GraphStore) -> None:
    if store.kind == "arango":
        # ArangoDB's collection schema refuses such a value on every write, so no record can hold one there.
        world = cases.unindexed_world()
        await store.load(world)
        try:
            with pytest.raises(Exception, match="schema"):
                await store.provider.update_node(cases.QP, "records", {"isDeleted": "false"})
        finally:
            await store.clear(world)
        return

    async def flag(record_id: str) -> None:
        await store.provider.client.execute_query(
            "MATCH (r:Record {id: $id}) SET r.isDeleted = 'false'", parameters={"id": record_id},
        )

    await cases.check_a_record_flagged_deleted_with_a_non_boolean_is_live(store, flag)


async def test_the_gate_and_org_node_kinds_hold_under_attack(store: GraphStore) -> None:
    await cases.check_the_gate_and_org_node_kinds_hold_under_attack(store)


async def test_forged_app_links_give_no_app_away(store: GraphStore) -> None:
    await cases.check_forged_app_links_give_no_app_away(store)


async def test_org_binding(store: GraphStore) -> None:
    await cases.check_org_binding(store)


async def test_journeys(store: GraphStore) -> None:
    await cases.check_journeys(store)


async def test_filters_text_never_names_another_orgs_record(store: GraphStore) -> None:
    await cases.check_filters_text_never_names_another_orgs_record(store)


async def test_batching_at_large_id_counts(store: GraphStore) -> None:
    await cases.check_batching_at_large_id_counts(store)

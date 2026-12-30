"""PostgreSQL: the turn's people gate admits a record not indexed yet whose own person edges match, and a record indexed
mid-turn. The same cases as ``tests/integration/graph_db/test_unindexed_people_real_backends.py``. Needs a migrated
database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import unindexed_people_support as cases
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


async def test_unindexed_records_by_the_people_pass_the_gate(store: PgStore) -> None:
    await cases.check_unindexed_records_by_the_people_pass_the_gate(store)


async def test_a_record_indexed_mid_turn_is_admitted(store: PgStore) -> None:
    await cases.check_a_record_indexed_mid_turn_is_admitted(store)


async def test_ids_the_org_has_no_node_for_are_refused(store: PgStore) -> None:
    await cases.check_ids_the_org_has_no_node_for_are_refused(store)


async def test_a_legacy_app_is_its_orgs_alone(store: PgStore) -> None:
    await cases.check_a_legacy_app_is_its_orgs_alone(store, graph=False)


async def test_a_node_with_no_org_id_is_its_connectors_orgs(store: PgStore) -> None:
    await cases.check_a_node_with_no_org_id_is_its_connectors_orgs(store, graph=False)


async def test_an_id_with_a_nul_byte_names_nothing(store: PgStore) -> None:
    await cases.check_an_id_with_a_nul_byte_names_nothing(store)


async def test_a_record_flagged_deleted_with_a_non_boolean_is_live(store: PgStore) -> None:
    async def flag(record_id: str) -> None:
        await store.provider.update_node(record_id, "records", {"isDeleted": "maybe"})

    await cases.check_a_record_flagged_deleted_with_a_non_boolean_is_live(store, flag)


async def test_the_gate_and_org_node_kinds_hold_under_attack(store: PgStore) -> None:
    await cases.check_the_gate_and_org_node_kinds_hold_under_attack(store)


async def test_org_node_kinds_reads_only_the_bound_org(store: PgStore) -> None:
    """Without an org bound, or asked for another org than the bound one, the read raises; it never answers empty."""
    from app.core.org_context import MissingOrgContext, OrgMismatch

    world = cases.unindexed_world()
    await store.load(world)
    a, b = store.org(cases.ORG_A), store.org(cases.ORG_B)
    with pytest.raises(MissingOrgContext):
        await store.provider.org_node_kinds(a, [cases.QP])
    with store.scope(cases.ORG_A), pytest.raises(OrgMismatch):
        await store.provider.org_node_kinds(b, [cases.QB])


async def test_a_node_whose_document_names_another_org_is_not_this_orgs(store: PgStore) -> None:
    await cases.check_a_node_whose_document_names_another_org_is_not_this_orgs(store)


async def test_org_binding(store: PgStore) -> None:
    await cases.check_org_binding(store)


async def test_journeys(store: PgStore) -> None:
    await cases.check_journeys(store)


async def test_filters_text_never_names_another_orgs_record(store: PgStore) -> None:
    await cases.check_filters_text_never_names_another_orgs_record(store)


async def test_batching_at_large_id_counts(store: PgStore) -> None:
    await cases.check_batching_at_large_id_counts(store)

"""A service-account agent uses only the sources shared with its org, on the PostgreSQL graph store.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_db.test_service_account_knowledge_real_backends import (
    check_a_durable_turn_of_a_service_agent_without_sources_reads_nothing,
    check_a_record_outside_the_agents_sources_is_not_named_as_being_indexed,
    check_a_service_agent_names_no_record_beside_a_hit_outside_its_sources,
    check_a_service_agent_names_no_record_outside_its_sources_by_address_or_key,
    check_a_service_agents_attachments_come_from_its_sources,
    check_an_unbound_agent_searches_no_custom_source,
    check_service_account_knowledge,
)

pytestmark = pytest.mark.integration


async def test_a_service_account_agent_keeps_only_what_is_shared_with_the_org(pg_provider) -> None:
    await check_service_account_knowledge(pg_provider)


async def test_an_unbound_agent_searches_no_custom_source(pg_service_provider) -> None:
    await check_an_unbound_agent_searches_no_custom_source(pg_service_provider)


async def test_a_record_outside_the_agents_sources_is_not_named_as_being_indexed(pg_service_provider) -> None:
    await check_a_record_outside_the_agents_sources_is_not_named_as_being_indexed(pg_service_provider)


async def test_a_service_agent_names_no_record_beside_a_hit_outside_its_sources(pg_service_provider) -> None:
    await check_a_service_agent_names_no_record_beside_a_hit_outside_its_sources(pg_service_provider)


async def test_a_service_agent_names_no_record_outside_its_sources_by_address_or_key(pg_service_provider) -> None:
    await check_a_service_agent_names_no_record_outside_its_sources_by_address_or_key(pg_service_provider)


async def test_a_service_agents_attachments_come_from_its_sources(pg_service_provider) -> None:
    await check_a_service_agents_attachments_come_from_its_sources(pg_service_provider)


async def test_a_durable_turn_of_a_service_agent_without_sources_reads_nothing(pg_service_provider) -> None:
    await check_a_durable_turn_of_a_service_agent_without_sources_reads_nothing(pg_service_provider)

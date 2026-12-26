"""An address that passes from one source account to another (``address_hand_over``), on PostgreSQL."""
from __future__ import annotations

import functools
import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from tests.integration.graph_permissions import address_hand_over as scenario
from tests.support.in_memory_config import InMemoryConfigService

from .test_access import World

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def spaces(pg_provider, pg_db, org_ctx) -> AsyncIterator[list[scenario.Space]]:
    """The connector under test, a second one of the same organization, and one of another organization: the same addresses."""
    emails = {person: f"{person}@else.example" for person in ("owner", "holder", "moved")}
    orgs, out = [uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]], []
    for n, org in enumerate(orgs):
        with org_ctx(org):
            w = World(pg_provider, org)
            users = {person: f"u-{n}-{person}" for person in emails}
            await w.nodes("organizations", {"_key": org, "isActive": True, "accountType": "enterprise"})
            for person, key in users.items():
                await w.nodes("users", {"_key": key, "userId": f"uid-{key}", "email": emails[person], "isActive": True})
                await w.edge("belongsTo", ("users", key), ("organizations", org), entityType="ORGANIZATION")
            for app in (("zoom-1", "zoom-2") if n == 0 else ("zoom-3",)):
                await w.nodes("apps", {"_key": app, "type": Connectors.ZOOM.value, "isActive": True, "createdBy": "uid-nobody"})
                processor = DataSourceEntitiesProcessor(
                    logging.getLogger("t"), GraphDataStore(logging.getLogger("t"), pg_provider), InMemoryConfigService())
                processor.org_id = org
                processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))

                async def allowed(user_key: str, node_id: str, w: World = w) -> bool:
                    return bool(await w.allowed(user_key, node_id))
                out.append(scenario.Space(processor, app, users, emails, allowed, functools.partial(org_ctx, org)))
    yield out
    for org in orgs:
        with org_ctx(org):
            await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


@pytest.mark.parametrize("on", [True, False], ids=["accounts_on", "accounts_off"])
async def test_the_new_holder_of_an_address_reads_only_their_own(spaces: list[scenario.Space], on: bool) -> None:
    await scenario.the_new_holder_reads_only_their_own(spaces[0], spaces[1:], on=on)


@pytest.mark.parametrize("listed_first", [True, False], ids=["listed_first", "listed_later"])
@pytest.mark.parametrize("on", [True, False], ids=["accounts_on", "accounts_off"])
async def test_the_earlier_account_keeps_its_own_under_its_new_address(spaces: list[scenario.Space], on: bool, listed_first: bool) -> None:
    await scenario.the_earlier_account_keeps_its_own_under_its_new_address(spaces[0], on=on, listed_first=listed_first)


@pytest.mark.parametrize("on", [True, False], ids=["accounts_on", "accounts_off"])
async def test_a_pair_without_a_time_passes_the_address_on_too(spaces: list[scenario.Space], on: bool) -> None:
    await scenario.a_pair_without_a_time_passes_the_address_on_too(spaces[0], spaces[1:], on=on)


@pytest.mark.parametrize("then", ["joined_later", "joined_before", "untimed", "listed_elsewhere"])
@pytest.mark.parametrize("on", [True, False], ids=["accounts_on", "accounts_off"])
async def test_an_account_that_left_long_ago_is_not_linked_again(spaces: list[scenario.Space], on: bool, then: str) -> None:
    await scenario.an_account_that_left_long_ago_is_not_linked_again(spaces[0], on=on, then=then)


async def test_an_account_that_moves_while_its_address_passes_on_keeps_its_own(spaces: list[scenario.Space]) -> None:
    await scenario.an_account_that_moves_while_its_address_passes_on_keeps_its_own(spaces[0])


async def test_a_state_is_written_only_while_the_account_has_the_address(spaces: list[scenario.Space]) -> None:
    await scenario.a_state_is_written_only_while_the_account_has_the_address(spaces[0])


async def test_the_signer_of_an_account_reads_it_under_its_new_address(spaces: list[scenario.Space]) -> None:
    await scenario.the_signer_of_an_account_reads_it_under_its_new_address(spaces[0])


@pytest.mark.parametrize("on", [True, False], ids=["accounts_on", "accounts_off"])
async def test_an_account_withdrawn_before_its_listing_was_judged_stays_withdrawn(spaces: list[scenario.Space], on: bool) -> None:
    await scenario.an_account_withdrawn_before_its_listing_was_judged_stays_withdrawn(spaces[0], on=on)

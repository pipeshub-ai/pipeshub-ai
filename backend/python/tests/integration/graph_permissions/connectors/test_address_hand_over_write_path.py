"""An address that passes from one source account to another (``address_hand_over``), on Neo4j and ArangoDB."""

import uuid

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors

from .. import address_hand_over as scenario
from ..processor_harness import build_processor
from ..write_path_support import ORG, TS, _seed_org, _suffix

pytestmark = pytest.mark.integration


async def _space(backend, org: str, users: dict[str, str], emails: dict[str, str]) -> scenario.Space:
    connector_id = f"conn-{_suffix()}"
    await backend.provider.batch_upsert_nodes(
        [{"_key": connector_id, "orgId": org, "name": "Zoom", "type": Connectors.ZOOM.value, "appGroup": "Zoom", "scope": "team",
          "isActive": True, "createdAtTimestamp": TS}], collection=CollectionNames.APPS.value)

    async def allowed(user_key: str, node_id: str) -> bool:
        return node_id in set((await backend.provider.check_access(user_key, org, node_ids=[node_id])).node_ids)
    return scenario.Space(build_processor(backend.provider, org)[0], connector_id, users, emails, allowed)


async def _people(backend, org: str, emails: dict[str, str]) -> dict[str, str]:
    users = {person: f"user-{_suffix()}" for person in emails}
    await backend.provider.batch_upsert_nodes(
        [{"_key": key, "userId": f"uid-{key}", "email": emails[person], "orgId": org, "isActive": True, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}
         for person, key in users.items()], collection=CollectionNames.USERS.value)
    return users


@pytest.fixture
async def spaces(backend) -> list[scenario.Space]:
    """The connector under test, a second one of the same organization, and one of another organization: the same addresses."""
    await _seed_org(backend)
    other_org = f"org-other-{uuid.uuid4().hex[:8]}"
    await backend.provider.batch_upsert_nodes(
        [{"_key": other_org, "accountType": "enterprise", "isActive": True, "name": "Other Org", "createdAtTimestamp": TS}],
        collection=CollectionNames.ORGS.value)
    emails = {person: f"{person}-{_suffix()}@else.org" for person in ("owner", "holder", "moved")}
    users = await _people(backend, ORG, emails)
    return [await _space(backend, ORG, users, emails), await _space(backend, ORG, users, emails),
            await _space(backend, other_org, await _people(backend, other_org, emails), emails)]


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

"""A brand-new organisation's first knowledge-base create succeeds on PostgreSQL before its sign-up events are consumed.

The case itself, and why, is in tests/integration/graph_db/test_fresh_org_first_call_real_backends.py (Neo4j and
ArangoDB). Here it runs on a migrated database with the graph schema enforced, as the application writes it.
"""

from __future__ import annotations

import pytest

from tests.integration.graph_db.fresh_org_support import (
    GIVEN_BACK,
    a_collection_given_back_leaves_the_heir_what_they_had,
    a_collection_that_does_not_come_back_is_closed_to_the_restored_person,
    a_failed_default_write_is_made_by_the_redelivery,
    a_first_request_after_add_and_delete_writes_nothing,
    a_new_account_takes_nothing_of_a_removed_one,
    a_new_users_writers_race,
    a_readded_user_keeps_one_node,
    a_removed_default_is_not_made_again_under_its_key,
    a_removed_owners_team_gets_the_heir_until_a_restore,
    a_service_account_of_a_used_name_gets_nothing,
    an_address_changed_after_the_read_is_not_overwritten,
    an_heir_who_cannot_act_gets_nothing,
    an_owner_removed_first_passes_the_files_on,
    first_calls_after_signup,
)
from tests.integration.graph_db.postgres.pg_support import new_org

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.mark.parametrize("events_after_creates", [False, True], ids=["events-during-creates", "events-after-creates"])
async def test_the_first_creates_after_signup_succeed(
    pg_provider, monkeypatch: pytest.MonkeyPatch, events_after_creates: bool,
) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")  # after the folder's conftest, which turns it off
    await first_calls_after_signup(pg_provider, new_org(), events_after_creates=events_after_creates)


async def test_any_number_of_writers_of_a_new_user_write_one_user_and_one_default(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_new_users_writers_race(pg_provider, new_org())


@pytest.mark.parametrize("older_random_key", [True, False], ids=["older-random-key", "derived-key"])
async def test_a_user_readded_under_a_new_address_keeps_their_one_node(
    pg_provider, monkeypatch: pytest.MonkeyPatch, older_random_key: bool,
) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_readded_user_keeps_one_node(pg_provider, new_org(), older_random_key=older_random_key)


async def test_a_first_request_after_add_and_delete_writes_nothing(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_first_request_after_add_and_delete_writes_nothing(pg_provider, new_org())


async def test_a_removed_default_is_not_made_again_under_its_key(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_removed_default_is_not_made_again_under_its_key(pg_provider, new_org())


async def test_a_failed_default_write_is_made_by_the_redelivery(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_failed_default_write_is_made_by_the_redelivery(pg_provider, new_org())


async def test_a_new_account_takes_nothing_of_a_removed_one_with_its_address(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_new_account_takes_nothing_of_a_removed_one(pg_provider, new_org())


async def test_an_address_changed_after_the_read_is_not_overwritten(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await an_address_changed_after_the_read_is_not_overwritten(pg_provider, new_org())


async def test_a_removed_owners_team_gets_the_heir_until_a_restore(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_removed_owners_team_gets_the_heir_until_a_restore(pg_provider, new_org())


@pytest.mark.parametrize("only_shared", [False, True], ids=["keep-data", "delete-data"])
async def test_an_owner_removed_first_passes_the_files_on(pg_provider, monkeypatch: pytest.MonkeyPatch, only_shared: bool) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await an_owner_removed_first_passes_the_files_on(pg_provider, new_org(), only_shared)


@pytest.mark.parametrize("state", [{"isActive": False}, {"isDisabled": True}], ids=["removed", "switched-off"])
async def test_an_heir_who_cannot_act_gets_nothing(pg_provider, monkeypatch: pytest.MonkeyPatch, state: dict[str, bool]) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await an_heir_who_cannot_act_gets_nothing(pg_provider, new_org(), state)


@pytest.mark.parametrize("role_before", [None, "READER", "WRITER"])
@pytest.mark.parametrize("kind", GIVEN_BACK)
async def test_a_collection_given_back_leaves_the_heir_what_they_had(
    pg_provider, monkeypatch: pytest.MonkeyPatch, kind: str, role_before: str | None,
) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_collection_given_back_leaves_the_heir_what_they_had(pg_provider, new_org(), kind, role_before)


async def test_a_collection_that_does_not_come_back_is_closed_to_the_restored_person(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_collection_that_does_not_come_back_is_closed_to_the_restored_person(pg_provider, new_org())


async def test_a_service_account_of_a_used_name_gets_nothing_of_the_earlier_one(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    await a_service_account_of_a_used_name_gets_nothing(pg_provider, new_org(), new_org())

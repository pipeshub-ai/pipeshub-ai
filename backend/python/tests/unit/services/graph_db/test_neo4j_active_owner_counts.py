"""Only active users count as owners of a team or a collection in the Neo4j provider."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

ACTIVE = "(coalesce(u.isActive, true) <> false AND coalesce(u.isDisabled, false) <> true)"


@pytest.fixture
def provider() -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    return provider


async def test_a_collections_owners_are_the_active_ones_less_those_about_to_change(provider: Neo4jProvider) -> None:
    provider.client.execute_query.return_value = [{"owner_count": 2}]

    assert await provider.count_kb_owners("kb1", "txn-1", besides=["u1"]) == 2

    call = provider.client.execute_query.await_args
    assert f"WHERE {ACTIVE} AND NOT u.id IN $besides" in call.args[0]
    assert '{role: "OWNER"}' in call.args[0] and '{id: $kb_id, type: "KB"}' in call.args[0]
    assert call.kwargs == {"parameters": {"kb_id": "kb1", "besides": ["u1"]}, "txn_id": "txn-1"}


async def test_a_removal_names_the_owners_who_are_not_active(provider: Neo4jProvider) -> None:
    provider.client.execute_query.return_value = [
        {"userId": "u1", "inactive": False}, {"userId": "off", "inactive": True}, {"userId": "other", "inactive": False},
        {"userId": "gone", "inactive": True},
    ]

    info = await provider.get_team_owner_removal_info("t1", ["u1", "off", "reader"])

    assert info == {"owners_being_removed": ["u1", "off"], "total_owner_count": 2, "inactive_owners": ["off"]}
    provider.client.execute_query.assert_awaited_once()      # one statement: the count and the names agree
    assert f"NOT {ACTIVE} as inactive" in provider.client.execute_query.await_args.args[0]


async def test_a_role_change_names_the_owners_who_are_not_active(provider: Neo4jProvider) -> None:
    provider.client.execute_query.side_effect = [
        [{"team": {"id": "t1", "orgId": "org-1"}}],
        [{"userId": "off", "role": "OWNER", "inactive": True}, {"userId": "gone", "role": "READER", "inactive": True},
         {"userId": "other", "role": "OWNER", "inactive": False}],
    ]

    found = await provider.get_team_permissions_and_owner_count("t1", ["off", "gone"])

    assert (found["owner_count"], found["inactive_owners"]) == (1, ["off"])
    assert found["permissions"] == {"off": "OWNER", "gone": "READER"}
    assert provider.client.execute_query.await_count == 2      # the team, then its people in one statement
    assert f"NOT {ACTIVE} as inactive" in provider.client.execute_query.await_args.args[0]

"""Whom a Dropbox team connector limited to its creator reads a file as, when the graph names nobody.

While unlicensed it stores no grants and no app users, so the members the graph names are none. In a member's own
folder it reads as that member; elsewhere as the creator's own active team member, found by the creator's email.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.sources.dropbox.connector import DropboxConnector


def _connector(*, limited: bool, creator_email: str | None = "ann@example.com") -> DropboxConnector:
    connector = object.__new__(DropboxConnector)
    connector.logger = MagicMock()
    connector.connector_id = "app-1"
    connector.created_by = "user-ann"
    processor = MagicMock(org_id="org-1")
    processor.get_users_with_permission_to_node = AsyncMock(return_value=[])
    processor.get_groups_with_access_to_record = AsyncMock(return_value=[])
    connector.data_entities_processor = processor
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"_key": "app-1", "accessLimit": "CREATOR" if limited else None})
    connector.data_store_provider = MagicMock(graph_provider=graph)
    connector.data_source = MagicMock()
    connector._test_creator = {"userId": "user-ann", "email": creator_email} if creator_email else None
    return connector


def _member(member_id: str, *, active: bool = True) -> MagicMock:
    item = MagicMock()
    item.is_member_info.return_value = True
    profile = item.get_member_info.return_value.profile
    profile.team_member_id = member_id
    profile.status.is_active.return_value = active
    return item


def _lookup(connector: DropboxConnector) -> AsyncMock:
    return AsyncMock(return_value=connector._test_creator)


@pytest.mark.asyncio
async def test_a_file_in_a_members_own_folder_is_read_as_that_member() -> None:
    connector = _connector(limited=True)
    record = MagicMock(id="r1", external_record_group_id="dbmid:AAmember")
    assert await connector._members_with_access(record, 25) == ["dbmid:AAmember"]
    connector.data_source.team_members_get_info.assert_not_called()


@pytest.mark.asyncio
async def test_a_team_folder_file_is_read_as_the_creators_own_member() -> None:
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock(return_value=MagicMock(success=True, data=[_member("dbmid:ann")]))
    record = MagicMock(id="r1", external_record_group_id="ns:team")
    with patch("app.utils.user_lookup.get_caller_user", new=_lookup(connector)) as lookup:
        assert await connector._members_with_access(record, 25) == ["dbmid:ann"]
        assert await connector._members_with_access(record, 25) == ["dbmid:ann"]
    assert lookup.await_args.kwargs.get("org_id") == "org-1", "the creator's user in this connector's org"
    connector.data_source.team_members_get_info.assert_awaited_once()   # found once per connector object


@pytest.mark.asyncio
async def test_a_creator_who_is_not_an_active_member_reads_nothing() -> None:
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock(
        return_value=MagicMock(success=True, data=[_member("dbmid:ann", active=False)]))
    with patch("app.utils.user_lookup.get_caller_user", new=_lookup(connector)):
        assert await connector._members_with_access(MagicMock(id="r1", external_record_group_id="ns:team"), 25) == []


@pytest.mark.asyncio
async def test_a_connector_that_is_not_limited_is_read_as_before() -> None:
    connector = _connector(limited=False)
    connector.data_source.team_members_get_info = AsyncMock()
    assert await connector._members_with_access(MagicMock(id="r1", external_record_group_id="dbmid:AAmember"), 25) == []
    connector.data_source.team_members_get_info.assert_not_called()


@pytest.mark.asyncio
async def test_members_the_graph_names_come_before_the_fallback() -> None:
    connector = _connector(limited=True)
    connector.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
        return_value=[MagicMock(email="bob@example.com")])
    connector.data_entities_processor.get_app_user_by_email = AsyncMock(
        return_value=MagicMock(is_active=True, source_user_id="dbmid:bob"))
    assert await connector._members_with_access(MagicMock(id="r1", external_record_group_id="ns:team"), 25) == ["dbmid:bob"]
    connector.data_store_provider.graph_provider.get_document.assert_not_called()


@pytest.mark.asyncio
async def test_a_delete_check_does_not_ask_the_creator() -> None:
    # A not_found from a creator who cannot open the team folder would delete a file others still hold.
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock()
    with patch("app.utils.user_lookup.get_caller_user", new=_lookup(connector)) as lookup:
        assert await connector._team_item_still_exists(MagicMock(id="r1", external_record_group_id="ns:team"), None) is None
    lookup.assert_not_called()
    connector.data_source.files_get_metadata.assert_not_called()


@pytest.mark.asyncio
async def test_a_creator_who_joins_later_is_found_on_the_next_read() -> None:
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock(side_effect=[
        MagicMock(success=True, data=[]), MagicMock(success=True, data=[_member("dbmid:ann")]),
    ])
    record = MagicMock(id="r1", external_record_group_id="ns:team")
    with patch("app.utils.user_lookup.get_caller_user", new=_lookup(connector)):
        assert await connector._members_with_access(record, 25) == []
        assert await connector._members_with_access(record, 25) == ["dbmid:ann"]

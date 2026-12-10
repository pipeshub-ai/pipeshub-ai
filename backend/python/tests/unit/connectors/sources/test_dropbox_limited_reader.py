"""Whom a Dropbox team connector limited to its creator reads a file as, when the graph names nobody.

While unlicensed it stores no grants and no app users, so the members the graph names are none. In a member's own
folder it reads as that member; elsewhere as the creator's own active team member, found by the creator's email.
Stored readers, when there are any, come first.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.sources.dropbox import connector as dropbox_connector
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.utils.user_lookup import user_lookup_scope


def _connector(*, limited: bool, creator_email: str | None = "ann@example.com") -> DropboxConnector:
    connector = object.__new__(DropboxConnector)
    connector.logger = MagicMock()
    connector.connector_id = "app-1"
    connector.created_by = "user-ann"
    processor = MagicMock(org_id="org-1")
    processor.get_users_with_permission_to_node = AsyncMock(return_value=[])
    processor.get_groups_with_access_to_record = AsyncMock(return_value=[])
    processor.get_access_limit = AsyncMock(return_value="CREATOR" if limited else None)
    processor.get_connector_creator = AsyncMock(return_value={"email": creator_email} if creator_email else None)
    connector.data_entities_processor = processor
    connector.data_store_provider = MagicMock()   # connector code reads through the processor, never the graph
    connector.data_source = MagicMock()
    return connector


def _member(member_id: str, *, active: bool = True) -> MagicMock:
    item = MagicMock()
    item.is_member_info.return_value = True
    profile = item.get_member_info.return_value.profile
    profile.team_member_id = member_id
    profile.status.is_active.return_value = active
    return item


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
    assert await connector._members_with_access(record, 25) == ["dbmid:ann"]
    assert await connector._members_with_access(record, 25) == ["dbmid:ann"]
    connector.data_entities_processor.get_connector_creator.assert_awaited_with("app-1")
    connector.data_source.team_members_get_info.assert_awaited_once()   # found once per connector object
    connector.data_store_provider.graph_provider.get_document.assert_not_called()


@pytest.mark.asyncio
async def test_a_creator_who_is_not_an_active_member_reads_nothing() -> None:
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock(
        return_value=MagicMock(success=True, data=[_member("dbmid:ann", active=False)]))
    assert await connector._members_with_access(MagicMock(id="r1", external_record_group_id="ns:team"), 25) == []


@pytest.mark.asyncio
async def test_a_connector_that_is_not_limited_is_read_as_before() -> None:
    connector = _connector(limited=False)
    connector.data_source.team_members_get_info = AsyncMock()
    assert await connector._members_with_access(MagicMock(id="r1", external_record_group_id="dbmid:AAmember"), 25) == []
    connector.data_source.team_members_get_info.assert_not_called()


@pytest.mark.asyncio
async def test_members_the_graph_names_come_before_the_creator() -> None:
    # A stored reader may no longer reach the file, so the creator is tried after them.
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock(return_value=MagicMock(success=True, data=[_member("dbmid:ann")]))
    connector.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
        return_value=[MagicMock(email="bob@example.com")])
    connector.data_entities_processor.get_app_user_by_email = AsyncMock(
        return_value=MagicMock(is_active=True, source_user_id="dbmid:bob"))
    record = MagicMock(id="r1", external_record_group_id="ns:team")
    assert await connector._members_with_access(record, 25) == ["dbmid:bob", "dbmid:ann"]
    assert await connector._members_to_ask(record, None) == ["dbmid:bob"], "never the creator when deciding a delete"


@pytest.mark.asyncio
async def test_a_delete_check_does_not_ask_the_creator() -> None:
    # A not_found from a creator who cannot open the team folder would delete a file others still hold.
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock()
    assert await connector._team_item_still_exists(MagicMock(id="r1", external_record_group_id="ns:team"), None) is None
    connector.data_entities_processor.get_connector_creator.assert_not_called()
    connector.data_source.files_get_metadata.assert_not_called()


@pytest.mark.asyncio
async def test_a_creator_who_joins_later_is_found_once_the_miss_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(dropbox_connector.time, "monotonic", lambda: clock[0])
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock(side_effect=[
        MagicMock(success=True, data=[]), MagicMock(success=True, data=[_member("dbmid:ann")]),
    ])
    record = MagicMock(id="r1", external_record_group_id="ns:team")
    assert await connector._members_with_access(record, 25) == []
    assert await connector._members_with_access(MagicMock(id="r2", external_record_group_id="ns:team"), 25) == []
    connector.data_source.team_members_get_info.assert_awaited_once()   # a miss is remembered, not asked per file
    clock[0] += dropbox_connector._LOOKUP_TTL_S
    assert await connector._members_with_access(record, 25) == ["dbmid:ann"]


@pytest.mark.asyncio
async def test_a_limit_is_read_once_per_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(dropbox_connector.time, "monotonic", lambda: clock[0])
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock(return_value=MagicMock(success=True, data=[_member("dbmid:ann")]))
    for _ in range(3):
        await connector._members_with_access(MagicMock(id="r1", external_record_group_id="ns:team"), 25)
    connector.data_entities_processor.get_access_limit.assert_awaited_once()
    clock[0] += dropbox_connector._LOOKUP_TTL_S
    await connector._members_with_access(MagicMock(id="r1", external_record_group_id="ns:team"), 25)
    assert connector.data_entities_processor.get_access_limit.await_count == 2


@pytest.mark.asyncio
async def test_a_limit_written_after_a_read_is_seen_at_once() -> None:
    connector = _connector(limited=False)
    connector.data_source.team_members_get_info = AsyncMock(return_value=MagicMock(success=True, data=[_member("dbmid:ann")]))
    record = MagicMock(id="r1", external_record_group_id="ns:team")
    assert await connector._members_with_access(record, 25) == []
    connector.data_entities_processor.get_access_limit = AsyncMock(return_value="CREATOR")   # the gate limits it now
    assert await connector._members_with_access(record, 25) == ["dbmid:ann"]


@pytest.mark.asyncio
async def test_a_failed_dropbox_lookup_is_not_repeated_within_the_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(dropbox_connector.time, "monotonic", lambda: clock[0])
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock(return_value=MagicMock(success=False, error="rate limited"))
    for record_id in ("r1", "r2"):
        # Raised again, never "nobody": a 422 would end the file's indexing for good.
        with pytest.raises(RuntimeError, match="team member: dropbox_error") as raised:
            await connector._members_with_access(MagicMock(id=record_id, external_record_group_id="ns:team"), 25)
        # The error's kind, never Dropbox's text, which can quote an email.
        assert "rate limited" not in str(raised.value)
    connector.data_source.team_members_get_info.assert_awaited_once()
    clock[0] += dropbox_connector._LOOKUP_TTL_S
    connector.data_source.team_members_get_info = AsyncMock(return_value=MagicMock(success=True, data=[_member("dbmid:ann")]))
    assert await connector._members_with_access(MagicMock(id="r3", external_record_group_id="ns:team"), 25) == ["dbmid:ann"]


@pytest.mark.asyncio
async def test_a_failed_creator_read_raises() -> None:
    connector = _connector(limited=True)
    connector.data_entities_processor.get_connector_creator = AsyncMock(side_effect=ConnectionError("graph down"))
    with pytest.raises(ConnectionError):
        await connector._members_with_access(MagicMock(id="r1", external_record_group_id="ns:team"), 25)


@pytest.mark.asyncio
async def test_stored_readers_are_still_tried_when_the_creator_lookup_fails() -> None:
    connector = _connector(limited=True)
    connector.data_source.team_members_get_info = AsyncMock(return_value=MagicMock(success=False, error="rate limited"))
    connector.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
        return_value=[MagicMock(email="bob@example.com")])
    connector.data_entities_processor.get_app_user_by_email = AsyncMock(
        return_value=MagicMock(is_active=True, source_user_id="dbmid:bob"))
    assert await connector._members_with_access(MagicMock(id="r1", external_record_group_id="ns:team"), 25) == ["dbmid:bob"]


@pytest.mark.asyncio
async def test_the_creator_is_looked_up_in_the_connectors_org(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.edition_config.user_lookup_scope", user_lookup_scope)
    processor = object.__new__(DataSourceEntitiesProcessor)
    processor.org_id = "org-1"
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"createdBy": "user-ann"})
    graph.get_user_by_user_id = AsyncMock(return_value={"email": "ann@example.com"})
    processor.data_store_provider = MagicMock(graph_provider=graph)
    assert await processor.get_connector_creator("app-1") == {"email": "ann@example.com"}
    graph.get_document.assert_awaited_once_with("app-1", "apps", raise_on_error=True)
    graph.get_user_by_user_id.assert_awaited_once_with("user-ann", raise_on_error=True, org_id="org-1")

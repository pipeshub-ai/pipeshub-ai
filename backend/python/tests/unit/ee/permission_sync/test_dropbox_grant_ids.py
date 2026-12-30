# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Dropbox (team) grants name the account they are for, so the account holding a re-used address gets its own grants
and an earlier account's grants reach nobody."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.source_accounts import SourceAccounts
from app.ee.permission_sync.dropbox_team import DropboxPermissionsMixin, folder_grants
from app.models.permission import PermissionType
from tests.support.address_handoff import handed_over
from tests.support.in_memory_config import InMemoryConfigService

CONNECTOR = "dbx-1"


def _membership(email: str, account_id: str, team_member_id: str | None, tag: str = "viewer") -> SimpleNamespace:
    return SimpleNamespace(
        user=SimpleNamespace(email=email, account_id=account_id, team_member_id=team_member_id),
        access_type=SimpleNamespace(_tag=tag), is_inherited=False,
    )


@pytest.mark.asyncio
async def test_a_team_members_folder_grant_names_the_team_member_id_users_are_listed_with() -> None:
    accounts = await handed_over(CONNECTOR, "ana@x.com", "dbmid:old", "dbmid:ana")
    grants = folder_grants([
        _membership("ana@x.com", "dbid:ana", "dbmid:ana", "editor"),
        _membership("guest@y.com", "dbid:guest", None),
    ], [], [])

    assert {(g.email, g.external_id) for g in grants} == {("ana@x.com", "dbmid:ana"), ("guest@y.com", "dbid:guest")}
    [ana] = [g for g in grants if g.email == "ana@x.com"]
    assert accounts.holds(ana.email, ana.external_id)


class _Mixin(DropboxPermissionsMixin):
    def __init__(self, accounts: SourceAccounts, processor: MagicMock) -> None:
        self.connector_id = CONNECTOR
        self.logger = logging.getLogger("t")
        self.source_accounts = accounts
        self.data_entities_processor = processor
        self.data_source = MagicMock()


def _processor() -> MagicMock:
    return MagicMock(
        get_app_user_links=AsyncMock(return_value=[]),
        get_user_by_email=AsyncMock(return_value=MagicMock(id="pipeshub-guest")),
        remove_user_access_to_connector=AsyncMock(return_value=1),
        skips_permission_writes=AsyncMock(return_value=False),
    )


@pytest.mark.asyncio
async def test_an_outside_members_address_handed_to_another_account_loses_the_earlier_accounts_grants() -> None:
    processor = _processor()
    accounts = SourceAccounts(processor, CONNECTOR, InMemoryConfigService(), logging.getLogger("t"))
    mixin = _Mixin(accounts, processor)

    await mixin._check_outside_members([_membership("guest@y.com", "dbid:first", None)], "f1")
    processor.remove_user_access_to_connector.assert_not_awaited()
    await mixin._check_outside_members([_membership("guest@y.com", "dbid:second", None)], "f2")

    processor.remove_user_access_to_connector.assert_awaited_once()
    await accounts.ensure_loaded()
    assert accounts.holds("guest@y.com", "dbid:second") and not accounts.holds("guest@y.com", "dbid:first")


@pytest.mark.asyncio
async def test_a_role_change_naming_an_earlier_account_of_a_reused_address_writes_nothing() -> None:
    processor = _processor()
    processor.get_user_group_by_external_id = AsyncMock(return_value=MagicMock(id="g1"))
    accounts = await handed_over(CONNECTOR, "ana@x.com", "dbmid:old", "dbmid:ana")
    mixin = _Mixin(accounts, processor)

    assert not await mixin._update_user_group_permission("g1", "ana@x.com", PermissionType.OWNER, "dbmid:old")
    assert not await mixin._update_user_group_permission("g1", "ana@x.com", PermissionType.OWNER)
    processor.get_user_group_by_external_id.assert_not_awaited()
    await mixin._update_user_group_permission("g1", "ana@x.com", PermissionType.OWNER, "dbmid:ana")
    processor.get_user_group_by_external_id.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_role_change_whose_account_check_cannot_be_read_queues_its_group() -> None:
    """Dropbox lists an event once. An unread check is not a refusal: the event's group is queued so its members are
    read again, instead of the cursor moving past a change nobody saved."""
    from datetime import datetime, timezone

    from dropbox import team_log

    from app.ee.permission_sync.dropbox_team import GroupAccessRemovalError

    processor = _processor()
    accounts = MagicMock(ensure_loaded=AsyncMock(side_effect=RuntimeError("store down")))
    mixin = _Mixin(accounts, processor)
    event = team_log.TeamEvent(
        timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc), event_category=team_log.EventCategory.groups,
        event_type=team_log.EventType.group_change_member_role(team_log.GroupChangeMemberRoleType(description="")),
        details=team_log.EventDetails.group_change_member_role_details(
            team_log.GroupChangeMemberRoleDetails(is_group_owner=True)),
        participants=[
            team_log.ParticipantLogInfo.group(team_log.GroupLogInfo(display_name="eng", group_id="g1")),
            team_log.ParticipantLogInfo.user(
                team_log.TeamMemberLogInfo(email="ana@x.com", display_name="ana", team_member_id="dbmid:ana")),
        ],
    )

    with pytest.raises(GroupAccessRemovalError) as queued:
        await mixin._process_group_event(event)

    assert (queued.value.group_id, queued.value.group_deleted) == ("g1", False)

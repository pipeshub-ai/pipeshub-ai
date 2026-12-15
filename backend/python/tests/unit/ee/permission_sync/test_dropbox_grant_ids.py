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

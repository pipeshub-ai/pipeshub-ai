"""What a Microsoft Graph driveItem permission grants, as Graph documents it.

- Roles: read, write, owner (https://learn.microsoft.com/graph/api/resources/permission, v1.0 and beta, "Roles property
  values"). Nothing else is documented, so any other value grants nothing.
- Link type → role: view → read, edit → write, embed → read (https://learn.microsoft.com/graph/api/resources/sharinglink).
- An ``existingAccess`` link "doesn't grant any extra privileges" (permission, "Existing access link").
- ``expirationDateTime`` "indicates the expiration time of the permission. DateTime.MinValue indicates there's no
  expiration set".
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.microsoft.common.msgraph_client import (
    UnmappedGraphRoles,
    graph_permission_role,
    map_msgraph_role_to_permission_type,
    map_msgraph_roles_to_permission_type,
)
from app.models.permission import EntityType, PermissionType
from tests.support.log_capture import logged_line
from tests.unit.connectors.sources.test_onedrive_connector import _make_connector as onedrive_connector
from tests.unit.connectors.sources.test_sharepoint_connector_full_coverage import _make_connector as sharepoint_connector

NOW = datetime(2027, 1, 2, tzinfo=timezone.utc)
MIN_VALUE = datetime(1, 1, 1, tzinfo=timezone.utc)
UNDOCUMENTED = ["fullcontrol", "edit", "editor", "contributor", "writeaccess", "reader", "readaccess", "sp.full control"]


def identity(user_id: str, email: str) -> SimpleNamespace:
    return SimpleNamespace(user=SimpleNamespace(id=user_id, additional_data={"email": email}), group=None, site_user=None)


def permission(roles: list[str] | None, *, link: SimpleNamespace | None = None, expires: datetime | None = None,
               granted_to: SimpleNamespace | None = None, identities: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(roles=roles, link=link, expiration_date_time=expires, granted_to_v2=granted_to,
                           granted_to_identities_v2=identities)


def link(scope: str | None = "users", kind: str | None = "view") -> SimpleNamespace:
    return SimpleNamespace(scope=scope, type=kind)


class TestRoleValues:
    @pytest.mark.parametrize("role", ["read", "READ", "Read"])
    def test_read_in_any_case(self, role: str) -> None:
        assert map_msgraph_role_to_permission_type(role) == PermissionType.READ

    def test_write_and_owner(self) -> None:
        assert map_msgraph_role_to_permission_type("write") == PermissionType.WRITE
        assert map_msgraph_role_to_permission_type("owner") == PermissionType.OWNER

    @pytest.mark.parametrize("role", [*UNDOCUMENTED, "some_custom_role", ""])
    def test_an_undocumented_role_grants_nothing(self, role: str) -> None:
        assert map_msgraph_role_to_permission_type(role) is None

    def test_the_strongest_documented_role_wins(self) -> None:
        assert map_msgraph_roles_to_permission_type(["read", "write"]) == PermissionType.WRITE
        assert map_msgraph_roles_to_permission_type(["write", "owner", "read"]) == PermissionType.OWNER
        assert map_msgraph_roles_to_permission_type(["fullcontrol", "read"]) == PermissionType.READ

    @pytest.mark.parametrize("roles", [None, [], ["fullcontrol"]])
    def test_no_documented_role_grants_nothing(self, roles: list[str] | None) -> None:
        assert map_msgraph_roles_to_permission_type(roles) is None


class TestPermissionRole:
    def test_an_existing_access_link_grants_nothing(self) -> None:
        assert graph_permission_role(permission(["write"], link=link("existingAccess", "edit")), now=NOW) is None
        assert graph_permission_role(permission([], link=link("existingAccess", "view")), now=NOW) is None

    @pytest.mark.parametrize(("kind", "role"), [("view", PermissionType.READ), ("embed", PermissionType.READ), ("edit", PermissionType.WRITE)])
    def test_a_link_without_roles_takes_its_type_role(self, kind: str, role: PermissionType) -> None:
        assert graph_permission_role(permission([], link=link("users", kind)), now=NOW) == role
        assert graph_permission_role(permission(None, link=link("organization", kind)), now=NOW) == role

    def test_a_link_with_an_undocumented_role_does_not_fall_back_to_its_type(self) -> None:
        assert graph_permission_role(permission(["fullcontrol"], link=link("users", "edit")), now=NOW) is None

    def test_no_roles_and_no_link_grants_nothing(self) -> None:
        assert graph_permission_role(permission([]), now=NOW) is None

    def test_an_unknown_link_type_without_roles_grants_nothing(self) -> None:
        assert graph_permission_role(permission([], link=link("users", "review")), now=NOW) is None

    @pytest.mark.parametrize(("expires", "role"), [
        (NOW - timedelta(seconds=1), None),
        (NOW + timedelta(days=1), PermissionType.WRITE),
        (MIN_VALUE, PermissionType.WRITE),
        (None, PermissionType.WRITE),
        ((NOW - timedelta(days=1)).replace(tzinfo=None), None),
    ], ids=["past", "future", "MinValue", "absent", "past without zone"])
    def test_an_expired_permission_grants_nothing(self, expires: datetime | None, role: PermissionType | None) -> None:
        assert graph_permission_role(permission(["write"], expires=expires), now=NOW) == role

    def test_undocumented_roles_are_logged_once_per_value_and_counted(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG, logger="test.graph.roles")
        unmapped = UnmappedGraphRoles(logging.getLogger("test.graph.roles"))

        for _ in range(3):
            graph_permission_role(permission(["fullcontrol"]), unmapped=unmapped, now=NOW)
        graph_permission_role(permission([]), unmapped=unmapped, now=NOW)

        assert logged_line(caplog.records, logging.WARNING, "msgraph.permission_role_unmapped", "fullcontrol")
        assert unmapped.counts == {"fullcontrol": 3, "": 1}


@pytest.fixture
def onedrive():
    connector = onedrive_connector()
    connector._is_m365_owners_grant = AsyncMock(return_value=False)
    return connector


@pytest.fixture
def sharepoint():
    connector = sharepoint_connector()
    connector._is_m365_owners_grant = AsyncMock(return_value=False)
    connector._site_groups_read = {"site-1"}
    connector._unreadable_site_groups = {}
    connector._org_wide_site_groups = {}
    connector._inactive_emails = set()
    connector._disabled_set_unknown = False
    return connector


GROUP = SimpleNamespace(id="g-1", additional_data={"email": "eng@contoso.com"})


@pytest.mark.asyncio
class TestOneDriveGrants:
    @pytest.mark.parametrize("perm", [
        permission(["fullcontrol"], granted_to=identity("u-1", "ana@contoso.com")),
        permission(["contributor"], granted_to=SimpleNamespace(user=None, group=GROUP, site_user=None)),
        permission(["write"], link=link("existingAccess", "edit"), identities=[identity("u-1", "ana@contoso.com")]),
        permission(["write"], expires=datetime(2020, 1, 1, tzinfo=timezone.utc), granted_to=identity("u-1", "ana@contoso.com")),
        permission([], identities=[identity("u-1", "ana@contoso.com")]),
    ], ids=["undocumented role", "undocumented role on a group", "existing access link", "expired", "no roles, no link"])
    async def test_a_permission_that_grants_nothing_writes_no_grant(self, onedrive, perm: SimpleNamespace) -> None:
        assert await onedrive._convert_to_permissions([perm]) == []
        onedrive._is_m365_owners_grant.assert_not_awaited()

    async def test_a_specific_people_link_grants_its_role(self, onedrive) -> None:
        grants = await onedrive._convert_to_permissions(
            [permission(["write"], link=link("users", "edit"), identities=[identity("u-1", "ana@contoso.com")])])

        assert [(g.email, g.type, g.entity_type) for g in grants] == [("ana@contoso.com", PermissionType.WRITE, EntityType.USER)]


@pytest.mark.asyncio
class TestSharePointGrants:
    @pytest.mark.parametrize("perm", [
        permission(["fullcontrol"], granted_to=identity("u-1", "ana@contoso.com")),
        permission(["edit"], granted_to=SimpleNamespace(user=None, group=GROUP, site_user=None, site_group=None)),
        permission(["reader"], granted_to=SimpleNamespace(user=None, group=None, site_user=None, site_group=SimpleNamespace(id="7"))),
        permission(["read"], link=link("existingAccess", "view"), identities=[identity("u-1", "ana@contoso.com")]),
        permission(["read"], expires=datetime(2020, 1, 1, tzinfo=timezone.utc), granted_to=identity("u-1", "ana@contoso.com")),
    ], ids=["undocumented role", "undocumented role on a group", "undocumented role on a site group", "existing access link", "expired"])
    async def test_a_permission_that_grants_nothing_writes_no_grant(self, sharepoint, perm: SimpleNamespace) -> None:
        assert await sharepoint._convert_to_permissions([perm], site_id="site-1") == []
        sharepoint._is_m365_owners_grant.assert_not_awaited()

    async def test_a_site_group_with_a_documented_role_is_granted(self, sharepoint) -> None:
        perm = permission(["write"], granted_to=SimpleNamespace(user=None, group=None, site_user=None, site_group=SimpleNamespace(id="7")))

        grants = await sharepoint._convert_to_permissions([perm], site_id="site-1")

        assert [(g.external_id, g.type) for g in grants] == [("site-1-7", PermissionType.WRITE)]

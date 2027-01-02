# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""SharePoint Online: reading who may see what from SharePoint and Entra ID.

Site, library, list, page and file grants; SharePoint site groups and Entra groups with their
members. The free connector keeps listing and syncing content and calls these methods; without a
licence key a company-wide connector reads none of this (the processor's licence gate).
"""

import asyncio
import contextlib
import json
import logging
import re
import urllib.parse
import uuid
from collections.abc import AsyncGenerator, Callable
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any, Optional

from kiota_abstractions.base_request_configuration import RequestConfiguration
from msgraph.generated.drives.item.drive_item_request_builder import (
    DriveItemRequestBuilder,
)
from msgraph.generated.models.drive_item import DriveItem
from msgraph.generated.models.group import Group
from msgraph.generated.models.site import Site

from app.config.constants.arangodb import (
    CollectionNames,
)
from app.connectors.core.base.data_store.graph_data_store import wait_out_conflict
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    generate_record_sync_point_key,
)
from app.connectors.sources.microsoft.common.expired_group_delta import (
    GROUPS_READ_AGAIN,
    remove_groups_gone_from_directory,
)
from app.connectors.sources.microsoft.common.msgraph_client import (
    EmptyGraphAnswer,
    RecordUpdate,
    UnmappedGraphRoles,
    graph_permission_role,
)
from app.connectors.sources.microsoft.common.outlook_constants import (
    is_expired_delta_link_error,
)
from app.connectors.sources.microsoft.common.sharepoint_permission_scope import (
    GUID_PATTERN,
    SHAREPOINT_ITEMS_PAGE_SIZE,
    Gone,
    ListPermissionScope,
    drive_item_unique_id,
)
from app.connectors.sources.microsoft.sharepoint_online.container_tracker import (
    ContainerTracker,
)
from app.connectors.sources.microsoft.sharepoint_online.everyone_groups import (
    everyone_group_for_claim,
)
from app.connectors.sources.microsoft.sharepoint_online.utils import (
    sanitize_azure_error,
    site_display_name,
)
from app.ee.permission_sync.m365_owners import (
    M365OwnersGrantMixin,
    is_m365_owners_claim,
)
from app.models.entities import (
    AppUser,
    AppUserGroup,
    Record,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.errors import is_write_conflict
from app.services.notification.types import NotificationSeverity, NotificationType
from app.utils import error_class
from app.utils.error_class import classify_error, error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from harness_core.contracts.canonical_json import canonical_sha256

SP_PRINCIPAL_USER = 1
SP_PRINCIPAL_SECURITY_GROUP = 4
SP_PRINCIPAL_SHAREPOINT_GROUP = 8
# View Items in a permission level's BasePermissions.Low. Limited Access, which SharePoint grants so a principal can
# reach a uniquely shared child, lacks it: it opens nothing at the level it is assigned on.
SP_VIEW_ITEMS = 1
SP_LIMITED_ACCESS_ROLE_ID = 1073741825  # the same on every site

TENANT_CLAIM_PATTERN = re.compile(r'\|tenant\|([0-9a-fA-F-]{36})')
DIRECTORY_ROLE_ODATA_TYPE = "#microsoft.graph.directoryRole"

_PERMISSION_RANK = {PermissionType.READ: 0, PermissionType.WRITE: 1, PermissionType.OWNER: 2}

# Per library: what is owed another read of its rights (a folder or item with all below it that has rights of its own,
# one item by its unique id, or the library's id for all of it), who held rights on the site and the library when that
# was last noted, the people whose rights on its items were not written because their account was closed, and a mark of
# the role assignments of each item with rights of its own.
OWED_RIGHTS_SYNC_POINT_KEY = "sharepoint-owed-rights"
OWED_ITEMS_MAX = 1000  # more are kept as the whole library
OWED_RIGHTS_TRIES = 20
STORED_RECORDS_PAGE_SIZE = 1000
ASSIGNMENTS_PER_REQUEST = 100


def is_org_wide_claim(login_name: str) -> bool:
    """Everyone except external users, or Everyone."""
    return 'spo-grid-all-users' in login_name or 'c:0(.s|true' in login_name


def role_bindings_to_permission_type(bindings: list[dict]) -> PermissionType | None:
    """The role a SharePoint role assignment grants, or None when it grants only Limited Access."""
    granting = [
        b for b in bindings if _shows_items(b)
    ]
    if not granting:
        return None
    names = [b.get('Name', '') for b in granting]
    if any(name in ('Full Control', 'Design') for name in names):
        return PermissionType.OWNER
    if any(name in ('Edit', 'Contribute') for name in names):
        return PermissionType.WRITE
    return PermissionType.READ


def _shows_items(binding: dict) -> bool:
    """Whether a permission level shows files and pages, told by what it allows: its name is in the site's language, and
    an admin can add levels. Raises when the level does not say, so the caller keeps what is stored."""
    try:
        return bool(int(binding['BasePermissions']['Low']) & SP_VIEW_ITEMS)
    except (KeyError, TypeError, ValueError) as e:
        raise GrantsUnknown("a SharePoint permission level came without what it allows") from e


def unique_file_grants(role_grants: list[Permission], graph_permissions: list[Permission]) -> list[Permission]:
    """Role assignments from SharePoint, plus link grants that only Graph reports."""
    merged: dict[tuple[str, str], Permission] = {}
    for permission in role_grants:
        merge_permission(merged, permission)
    for permission in graph_permissions:
        if permission.entity_type == EntityType.ORG or permission.link_grant:
            merge_permission(merged, permission)
    return list(merged.values())


def merge_permission(permissions: dict[tuple[str, str], Permission], permission: Permission) -> None:
    """Keep one grant per principal, at the strongest role it is given."""
    principal = permission.email or permission.external_id or ''
    key = (permission.entity_type.value, principal.lower())
    current = permissions.get(key)
    if current is None or _PERMISSION_RANK[permission.type] > _PERMISSION_RANK[current.type]:
        permissions[key] = permission


class GrantsUnknown(RuntimeError):
    """What a part grants is unknown because a read it depends on failed earlier in the run (a site's groups, a
    group's members, the user listing), where that failure was recorded with its own class. Declared ``unavailable``
    so this consequence never turns a SharePoint refusal into our own failure."""

    log_error_class = "unavailable"


class SharePointPermissionsMixin(M365OwnersGrantMixin):
    """The permission-reading half of ``SharePointConnector``."""

    async def _copies_no_source_access(self) -> bool:
        """Without a licence key a company-wide connector reads no access from SharePoint. The processor then keeps
        every stored grant and source group, and a record's inherit edge, whatever is handed to it
        (``skips_permission_writes``), so the empty answers below only keep the run whole: None would count each
        site, library and page as unreadable, fail the run and drop new files, though nothing was wrong with them."""
        return await self.data_entities_processor.skips_permission_writes(self.connector_id)

    async def _get_site_permissions(self, site_id: str) -> list[Permission] | None:
        """The site's (web's) role assignments as grants, or None when they can't be read.

        Every principal type counts: SharePoint groups, Entra groups, people granted on the site directly,
        and the tenant-wide claims. None keeps what is stored: an empty list would remove everyone's access.
        """
        if await self._copies_no_source_access():
            return []
        site_metadata = self.site_cache.get(site_id)
        if not site_metadata or not site_metadata.site_url:
            self.logger.error(f"Site metadata/URL not found for {site_id}")
            return None
        return await self._get_role_assignment_grants(
            f"{site_metadata.site_url.rstrip('/')}/_api/web/roleassignments?$expand=Member,RoleDefinitionBindings",
            site_id, holders_of=site_id,
        )

    @staticmethod
    def _graph_member_user(item: object) -> dict | None:
        """A Graph directory object as ``{'id', 'email', 'name'}`` when it is a user with an address."""
        odata_type = getattr(item, 'odata_type', '').lower()
        if 'user' in odata_type or hasattr(item, 'user_principal_name'):
            email = getattr(item, 'mail', None) or getattr(item, 'user_principal_name', None)
            user_id = getattr(item, 'id', None)
            if email and user_id:
                return {'id': user_id, 'email': email, 'name': getattr(item, 'display_name', 'Unknown')}
        return None

    def _require_known_disabled_set(self) -> None:
        """Raises while no disabled set is known: a member list filtered by an incomplete set could include an
        account the tenant has disabled, so what it grants is unknown and the caller keeps what is stored."""
        if self._disabled_set_unknown:
            raise GrantsUnknown("the disabled accounts are not known yet; no group member list is read")

    async def _fetch_graph_group_members(self, group_id: str, *, is_owner: bool = False) -> list[dict]:
        """The enabled user accounts of an Entra group (through nested groups), or of its owners.

        Raises when any page can't be read: a partial list saved as the group's members would take
        access away from everyone on the pages that failed. A group Graph answers 404 for has been deleted
        and has nobody in it; SharePoint keeps the claims of deleted Microsoft 365 groups in its site groups
        and role assignments.
        """
        self._require_known_disabled_set()
        await self.source_accounts.ensure_loaded()     # a member written by address must be the account holding it now
        group = self.client.groups.by_group_id(group_id)
        builder = group.owners if is_owner else group.transitive_members
        users: list[dict] = []
        try:
            async with self.rate_limiter:
                response = await builder.get()
        except Exception as e:
            if getattr(e, 'response_status_code', None) != HTTPStatus.NOT_FOUND:
                raise
            self.logger.warning(f"Entra group {group_id} no longer exists; it grants nobody")
            return []
        while True:
            if response is None:
                # Not the end of the list: a page with no body would save the members read so far as the whole group.
                raise EmptyGraphAnswer(f"Graph answered a members page of group {group_id} with no body")
            for item in response.value or []:
                user = self._graph_member_user(item)
                if user and user['email'].lower() not in self._inactive_emails and self._names_current_holder(user):
                    users.append(user)
            next_link = getattr(response, 'odata_next_link', None)
            if not next_link:
                return users
            async with self.rate_limiter:
                response = await builder.with_url(next_link).get()

    async def _get_drive_permissions(self, site_id: str, drive_id: str) -> list[Permission]:
        """Get permissions for a document library."""
        try:
            permissions = []
            encoded_site_id = self._construct_site_url(site_id)

            async with self.rate_limiter:
                # Use the correct Graph API structure for drive permissions
                # For SharePoint, we need to get the root item first, then its permissions
                root_item = await self._safe_api_call(
                    lambda: self.client.sites.by_site_id(encoded_site_id).drives.by_drive_id(drive_id).root.get()
                )
                if root_item:
                    perms_response = await self._safe_api_call(
                        lambda: self.client.sites.by_site_id(encoded_site_id).drives.by_drive_id(drive_id).items.by_drive_item_id(root_item.id).permissions.get()
                    )
                else:
                    perms_response = None

            if perms_response and perms_response.value:
                permissions = await self._convert_to_permissions(perms_response.value, site_id=site_id)

            return permissions

        except Exception as e:
            self.logger.debug(f"Could not get drive permissions: {error_text(e)}")
            return []

    async def _get_item_permissions(self, site_id: str, drive_id: str, item_id: str) -> list[Permission] | None:
        """A drive item's Graph permissions, every page of them, or None when they can't be read."""
        try:
            graph_permissions = await self.msgraph_client.get_file_permission(drive_id, item_id, raise_on_error=True)
            return await self._convert_to_permissions(graph_permissions, site_id=site_id)
        except Exception as e:
            self.logger.warning(f"Could not read the permissions of item {item_id}: {error_text(e)}")
            self._note_unreadable(e)
            return None

    async def _get_list_permissions(self, site_id: str, list_id: str) -> list[Permission]:
        """Get permissions for a SharePoint list."""
        if await self._copies_no_source_access():
            return []
        try:
            # SharePoint lists don't have direct permissions endpoint
            # Instead, we'll return site-level permissions or empty list
            # This is a limitation of the Microsoft Graph API for SharePoint lists
            self.logger.debug(f"List permissions not directly accessible via Graph API for list {list_id}")
            return []

        except Exception as e:
            self.logger.debug(f"Could not get list permissions: {error_text(e)}")
            return []

    async def _get_list_item_permissions(self, site_id: str, list_id: str, item_id: str) -> list[Permission]:
        """Get permissions for a list item."""
        if await self._copies_no_source_access():
            return []
        try:
            # SharePoint list items don't have direct permissions endpoint
            # Instead, we'll return site-level permissions or empty list
            # This is a limitation of the Microsoft Graph API for SharePoint list items
            self.logger.debug(f"List item permissions not directly accessible via Graph API for item {item_id}")
            return []

        except Exception as e:
            self.logger.debug(f"Could not get list item permissions: {error_text(e)}")
            return []

    async def _get_page_permissions(self, site_id: str, page_id: str) -> list[Permission]:
        """Get permissions for a SharePoint page."""
        if await self._copies_no_source_access():
            return []
        try:
            # SharePoint pages don't have direct permissions endpoint
            # Instead, we'll return site-level permissions or empty list
            # This is a limitation of the Microsoft Graph API for SharePoint pages
            self.logger.debug(f"Page permissions not directly accessible via Graph API for page {page_id}")
            return []

        except Exception as e:
            self.logger.debug(f"Could not get page permissions: {error_text(e)}")
            return []

    async def _convert_to_permissions(self, msgraph_permissions: list, site_id: str | None = None) -> list[Permission]:
        """
        Convert Microsoft Graph permissions to our Permission model.
        Handles user, group and SharePoint site group permissions; site groups
        need the ``site_id`` they were synced under.
        """
        await self.source_accounts.ensure_loaded()     # a reindex reaches here before any user sync
        permissions = []


        for perm in msgraph_permissions:
            try:
                role = graph_permission_role(perm, unmapped=self.unmapped_graph_roles())
                if role is None:
                    continue
                # Handle user permissions
                if hasattr(perm, 'granted_to_v2') and perm.granted_to_v2:
                    granted_to = perm.granted_to_v2
                    if hasattr(granted_to, 'user') and granted_to.user and not self._is_inactive_identity(granted_to.user):
                        user = granted_to.user
                        permissions.append(Permission(
                            external_id=user.id,
                            email=user.additional_data.get("email", None) if hasattr(user, 'additional_data') else None,
                            type=role,
                            entity_type=EntityType.USER
                        ))
                    if hasattr(granted_to, 'group') and granted_to.group:
                        permissions.extend(
                            await self._graph_group_grant(granted_to.group, getattr(granted_to, 'site_user', None), role)
                        )
                    site_group = getattr(granted_to, 'site_group', None)
                    site_group_id = getattr(site_group, 'id', None) if site_group else None
                    if site_id and isinstance(site_group_id, str):
                        permissions.extend(self._site_group_permissions(site_id, site_group_id, role))


                # Handle group permissions
                if hasattr(perm, 'granted_to_identities_v2') and perm.granted_to_identities_v2:
                    for identity in perm.granted_to_identities_v2:
                        if hasattr(identity, 'group') and identity.group:
                            link_groups = await self._graph_group_grant(
                                identity.group,
                                getattr(identity, 'site_user', None),
                                role,
                            )
                            for grant in link_groups:
                                grant.link_grant = True
                            permissions.extend(link_groups)
                        elif hasattr(identity, 'user') and identity.user and not self._is_inactive_identity(identity.user):
                            user = identity.user
                            permissions.append(Permission(
                                external_id=user.id,
                                email=user.additional_data.get("email", None) if hasattr(user, 'additional_data') else None,
                                type=role,
                                entity_type=EntityType.USER,
                                link_grant=True,
                            ))

                # A link grants only the identities Graph lists on it. An organization or
                # anonymous link opens the item only to the people who redeem it. Graph does
                # not list them; on a uniquely permissioned item they arrive through the
                # link's SharePoint group in its role assignments.

            except (AttributeError, TypeError, ValueError) as e:
                # A permission in a shape this code does not know grants nobody here.
                self.logger.error(f"Error converting permission: {error_text(e)}", exc_info=True)
                continue

        return permissions

    def unmapped_graph_roles(self) -> UnmappedGraphRoles:
        """This run's count of permission roles Graph does not document (reset with the run's permission caches)."""
        if getattr(self, "_unmapped_graph_roles", None) is None:
            self._unmapped_graph_roles = UnmappedGraphRoles(self.logger)
        return self._unmapped_graph_roles

    def _user_may_be_granted(self, email: str, object_id: str | None = None) -> bool:
        """Whether a grant naming this user is written. Never for an account the tenant has disabled or deleted,
        nor for an earlier account that held the same address (``object_id``: the Entra id the grant names, None
        for a SharePoint principal). While no disabled set is known, only for a user the listing showed as active:
        the others are withheld without failing the item, and the next run writes them once the set is known."""
        email = email.lower()
        if not self._account_is_open(email, object_id):
            # With the id, as it is asked again (_note_rights_above): without one, an earlier account's address looks open every hour.
            self._left_out.add(f"{email} {object_id}" if object_id else email)
            return False
        if self._disabled_set_unknown and email not in self._confirmed_active_emails:
            self._withheld_unknown_user = True
            return False
        return True

    def _account_is_open(self, email: str, object_id: str | None = None) -> bool:
        return email not in self._inactive_emails and self.source_accounts.may_grant(email, object_id)

    def _is_inactive_identity(self, user: object) -> bool:
        """A Graph identity whose grant is not written (see _user_may_be_granted)."""
        email = (getattr(user, 'additional_data', None) or {}).get("email")
        if isinstance(email, str):
            return not self._user_may_be_granted(email, getattr(user, 'id', None))
        if self._disabled_set_unknown:
            # No email, so the listing cannot have shown this account active: withheld like an unlisted one.
            self._withheld_unknown_user = True
            return True
        return False

    async def _graph_group_grant(self, group: object, site_user: object, role: PermissionType) -> list[Permission]:
        """A Graph group grant. An M365 group's owners claim names the whole group, so it is narrowed to the owners."""
        if await self._is_m365_owners_grant(group, site_user):
            return await self._m365_owner_permissions(group.id, role)
        return [Permission(
            external_id=group.id,
            email=group.additional_data.get("email", None) if hasattr(group, 'additional_data') else None,
            type=role,
            entity_type=EntityType.GROUP
        )]

    @staticmethod
    def _everyone_permission(group_id: str, role: PermissionType) -> Permission:
        """A grant to a tenant-wide claim, held by its group (everyone_groups.py), not by the organization."""
        return Permission(external_id=group_id, email=None, type=role, entity_type=EntityType.GROUP)

    def _site_group_permissions(self, site_id: str, group_id: object, role: PermissionType) -> list[Permission]:
        """A SharePoint site group grant, keyed as _sync_user_groups saves the group.

        Raises for a group whose members this run did not read (its site's groups could not be listed, or a
        reindex ran without listing them): whether it holds a tenant-wide claim is then unknown, so what it
        grants is unknown too, and the caller keeps what is stored.
        """
        if group_id is None or not site_id:
            return []
        if site_id not in self._site_groups_read:
            raise GrantsUnknown(f"the SharePoint groups of site {site_id} were not read in this run")
        if str(group_id) in self._unreadable_site_groups.get(site_id, set()):
            raise GrantsUnknown(f"the members of SharePoint group {group_id} on site {site_id} could not be read")
        permissions = [Permission(
            external_id=f"{site_id}-{group_id}",
            email=None,
            type=role,
            entity_type=EntityType.GROUP
        )]
        # A site group can't hold another group as a member in PipesHub, so a claim inside
        # it is granted alongside it.
        permissions.extend(
            self._everyone_permission(claim_group, role)
            for claim_group in self._org_wide_site_groups.get(site_id, {}).get(str(group_id), ())
        )
        return permissions

    async def _store_new_group(self, group_id: str, site_id: str | None = None, title: str | None = None) -> None:
        """Store a group made since this run read the groups, as SharePoint makes one for each sharing link; with ``site_id``
        a SharePoint group, else an Entra one. Otherwise the store drops the grant that names it, and delta does not name
        the file again. One whose people cannot be read is stored with nobody in it, and the next run, which reads it
        with the others, fills it."""
        group, people = AppUserGroup(
            source_user_group_id=f"{site_id}-{group_id}" if site_id else group_id,
            app_name=self.connector_name, connector_id=self.connector_id, name=title or group_id,
        ), []
        try:
            if site_id:
                users_url = f"{self.site_cache[site_id].site_url.rstrip('/')}/_api/web/sitegroups/GetById({group_id})/users"
                principals = [p async for body in self._sharepoint_rest_pages(users_url, follow_next=True) for p in body.get('results', [])]
                people = await self._site_group_member_users(site_id, group_id, principals)
            else:
                async with self.rate_limiter:
                    found = await self.client.groups.by_group_id(group_id).get()
                group, people = await self._group_with_members(found)
        except Exception as e:
            if classify_error(e) != "not_found":
                self._health.skipped(f"members of new group {group.name}", sanitize_azure_error(e), cause=e, part="")
            elif not site_id:
                return  # no such Entra group: SharePoint keeps the claims of deleted ones, which grant nobody
        await self.data_entities_processor.on_new_user_groups([(group, people)])

    async def _m365_owner_permissions(self, group_id: str, role: PermissionType) -> list[Permission]:
        await self.source_accounts.ensure_loaded()
        if group_id not in self._m365_group_owners:
            self._m365_group_owners[group_id] = await self._claim_group_members(group_id, is_owner=True)
        return [
            Permission(external_id=owner['id'], email=owner['email'], type=role, entity_type=EntityType.USER)
            for owner in self._m365_group_owners[group_id] if self._names_current_holder(owner)
        ]

    def _names_current_holder(self, member: dict) -> bool:
        """An expanded Graph member (``id``, ``email``) whose address its account still holds (see SourceAccounts)."""
        email = member.get('email')
        return isinstance(email, str) and self.source_accounts.may_grant(email, member.get('id'))

    async def _sharepoint_principal_permissions(self, principal: dict, role: PermissionType, site_id: str) -> list[Permission]:
        """Grants for one SharePoint principal: a role assignment's Member, or a user of an associated site group."""
        await self.source_accounts.ensure_loaded()     # a reindex reaches here before any user sync
        login_name = principal.get('LoginName') or ''
        principal_type = principal.get('PrincipalType')

        if 'federateddirectoryclaimprovider' in login_name:
            match = GUID_PATTERN.search(login_name)
            if not match:
                self.logger.warning(f"Could not extract a group id from the M365 claim of principal {principal.get('Id')}")
                return []
            group_id = match.group(1)
            if is_m365_owners_claim(login_name):
                return await self._m365_owner_permissions(group_id, role)
            self.logger.debug(f"      Found M365 Group: {principal.get('Title', 'M365 Group')} (ID: {group_id})")
            return [Permission(external_id=group_id, email=None, type=role, entity_type=EntityType.GROUP)]

        claim_group = everyone_group_for_claim(login_name)
        if claim_group:
            return [self._everyone_permission(claim_group, role)]

        if principal_type == SP_PRINCIPAL_SECURITY_GROUP:
            self.logger.debug(f"Found Security Group: {principal.get('Title', 'Security Group')} (principal {principal.get('Id')})")
            return await self._tenant_claim_permissions(login_name, role)

        if principal_type == SP_PRINCIPAL_SHAREPOINT_GROUP:
            listed, group_id = self._listed_site_groups.get(site_id), str(principal.get('Id'))
            if listed is not None and group_id not in listed:
                # Remembered with the listed ones: a run that no longer finds it empties it.
                await ContainerTracker(self.drive_delta_sync_point, f"sharepoint-known-site-groups/{site_id}").remember({*listed, group_id})
                await self._store_new_group(group_id, site_id, principal.get('Title'))
                listed[group_id] = False
            return self._site_group_permissions(site_id, principal.get('Id'), role)

        if principal_type == SP_PRINCIPAL_USER:
            email = principal.get('Email') or principal.get('UserPrincipalName')
            if email and self._user_may_be_granted(email):
                return [Permission(external_id=str(principal.get('Id')), email=email, type=role, entity_type=EntityType.USER)]
        return []

    async def _tenant_claim_permissions(self, login_name: str, role: PermissionType) -> list[Permission]:
        """A ``c:0t.c|tenant|<guid>`` claim: a security group, or a directory role expanded to its members."""
        match = TENANT_CLAIM_PATTERN.search(login_name)
        if not match:
            self.logger.warning(f"   -> Could not extract GUID from Security Group LoginName: {login_name}")  # log-pii: ok a group claim, not a person
            return []
        object_id = match.group(1)
        if await self._get_directory_object_type(object_id) == DIRECTORY_ROLE_ODATA_TYPE:
            await self.source_accounts.ensure_loaded()
            return [
                Permission(external_id=member['id'], email=member['email'], type=role, entity_type=EntityType.USER)
                for member in await self._get_directory_role_member_users(object_id) if self._names_current_holder(member)
            ]
        return [Permission(external_id=object_id, email=None, type=role, entity_type=EntityType.GROUP)]

    async def _get_directory_object_type(self, object_id: str) -> str | None:
        """The ``@odata.type`` of a directory object, or None when Graph has no such object or refuses the app
        this lookup; the caller then treats it as a group.

        Raises on any other failure, which is not kept for the rest of the run: a directory role taken for a
        group is answered 404 as one, and would lose its members as a deleted group does. A refusal (403) does
        not raise: it lasts until an admin grants the permission, and an app without it can still read groups.
        """
        if object_id in self._directory_object_types:
            return self._directory_object_types[object_id]
        object_type = None
        try:
            async with self.rate_limiter:
                directory_object = await self.client.directory_objects.by_directory_object_id(object_id).get()
            odata_type = getattr(directory_object, 'odata_type', None)
            object_type = odata_type if isinstance(odata_type, str) else None
        except Exception as e:
            if getattr(e, 'response_status_code', None) not in (HTTPStatus.NOT_FOUND, HTTPStatus.FORBIDDEN):
                raise
            self.logger.warning(f"Could not resolve directory object {object_id}; treating it as a group: {error_text(e)}")
        self._directory_object_types[object_id] = object_type
        return object_type

    async def _get_directory_role_member_users(self, role_id: str) -> list[dict]:
        """Users holding a directory role, directly or through a role-assignable group. Raises when the
        members can't all be read; a partial answer is not kept for the rest of the run."""
        if role_id in self._directory_role_members:
            return self._directory_role_members[role_id]
        self._require_known_disabled_set()
        await self.source_accounts.ensure_loaded()
        users: list[dict] = []
        members = self.client.directory_roles.by_directory_role_id(role_id).members
        async with self.rate_limiter:
            response = await members.get()
        while response:
            for member in response.value or []:
                user = self._graph_member_user(member)
                if user:
                    if user['email'].lower() not in self._inactive_emails and self._names_current_holder(user):
                        users.append(user)
                elif 'group' in (getattr(member, 'odata_type', None) or '').lower() and getattr(member, 'id', None):
                    users.extend(await self._claim_group_members(member.id))
            next_link = getattr(response, 'odata_next_link', None)
            if not next_link:
                break
            async with self.rate_limiter:
                response = await members.with_url(next_link).get()
        self._directory_role_members[role_id] = users
        return users

    async def _read_list_permission_scope(self, web_url: str, list_url: str, *, pages: bool = False, items: bool = True) -> ListPermissionScope | None:
        """A list's unique-permission flag and its uniquely permissioned ``items``, or None when they can't be read. In a
        page library (``pages``) an item below a uniquely permissioned folder counts as one, with the folder's Id."""
        try:
            unique = self._unique_lists.get(list_url)
            if unique is None:
                async for body in self._sharepoint_rest_pages(f"{list_url}?$select=Id,HasUniqueRoleAssignments"):
                    unique = self._unique_lists[list_url] = body.get('HasUniqueRoleAssignments') is True
            if not items:
                return ListPermissionScope(web_url, list_url, unique, None)

            unique_items: dict[str, int] = {}
            inheriting: set[str] = set()
            places: dict[str, str] = {}
            fields = "Id,UniqueId,HasUniqueRoleAssignments" + (",FileRef" if pages else "")
            items_url = f"{list_url}/items?$select={fields}&$top={SHAREPOINT_ITEMS_PAGE_SIZE}"
            async for body in self._sharepoint_rest_pages(items_url, follow_next=True):
                for item in body.get('results', []):
                    unique_id = item.get('UniqueId')
                    if item.get('HasUniqueRoleAssignments') is True and isinstance(unique_id, str):
                        unique_items[unique_id.lower()] = item.get('Id')
                    elif item.get('HasUniqueRoleAssignments') is False and isinstance(unique_id, str):
                        inheriting.add(unique_id.lower())
                    if pages:
                        places[item['UniqueId'].lower()] = item['FileRef'].lower()

            holders = {places[unique_id]: item_id for unique_id, item_id in unique_items.items()} if pages else {}
            for unique_id, address in places.items():
                place = address
                while place and place not in holders:
                    place = place.rpartition('/')[0]
                if place:
                    unique_items[unique_id] = holders[place]

            return ListPermissionScope(
                web_url=web_url,
                list_url=list_url,
                has_unique_role_assignments=unique,
                unique_items=unique_items,
                inheriting_items=inheriting - unique_items.keys() if pages else inheriting,
            )
        except Exception as e:
            self.logger.warning(
                f"Could not read unique permissions of {list_url}; new content is saved without inheritance "
                f"and stored content keeps its access for this run: {error_text(e)}"
            )
            self._note_unreadable(e)
            return None

    async def _get_drive_sharepoint_ids(self, drive_id: str) -> object:
        try:
            query = DriveItemRequestBuilder.DriveItemRequestBuilderGetQueryParameters(select=["id", "sharePointIds"])
            async with self.rate_limiter:
                drive = await self.client.drives.by_drive_id(drive_id).get(
                    request_configuration=RequestConfiguration(query_parameters=query)
                )
            return getattr(drive, 'share_point_ids', None)
        except Exception as e:
            self.logger.warning(f"Could not read the SharePoint ids of drive {drive_id}: {error_text(e)}")
            self._note_unreadable(e)
            return None

    async def _get_library_scope(self, drive_id: str, drive: object = None) -> ListPermissionScope | None:
        """The unique permissions of a document library, read once per sync run; its items when one is asked for."""
        if drive_id in self._library_scopes:
            return self._library_scopes[drive_id]

        sharepoint_ids = getattr(drive, 'share_point_ids', None) if drive is not None else None
        if not isinstance(getattr(sharepoint_ids, 'list_id', None), str):
            sharepoint_ids = await self._get_drive_sharepoint_ids(drive_id)
        list_id = getattr(sharepoint_ids, 'list_id', None)
        web_url = getattr(sharepoint_ids, 'site_url', None)

        scope = None
        if isinstance(list_id, str) and list_id and isinstance(web_url, str) and web_url:
            web_url = web_url.rstrip('/')
            scope = await self._read_list_permission_scope(web_url, f"{web_url}/_api/web/lists(guid'{list_id}')", items=False)
        else:
            self.logger.warning(
                f"No SharePoint list id for drive {drive_id}; new items are saved without inheritance "
                f"and stored items keep their access for this run"
            )
        # What was stored meanwhile, its items with it, stays.
        return self._library_scopes.setdefault(drive_id, scope)

    @staticmethod
    def _page_library_url(web_url: str) -> str:
        """By its address: its title is in the site's language. OData wants an apostrophe in the address doubled."""
        path = urllib.parse.unquote(urllib.parse.urlsplit(web_url).path).replace("'", "''")
        address = urllib.parse.quote(f"{path}/SitePages", safe="/'")
        return f"{web_url}/_api/web/GetList('{address}')"

    async def _get_site_pages_scope(self, site_id: str, web_url: str | None = None) -> ListPermissionScope | None:
        """The unique permissions of a site's Site Pages library, read once per sync run."""
        if await self._copies_no_source_access():
            return None
        if site_id in self._site_pages_scopes:
            return self._site_pages_scopes[site_id]

        if not isinstance(web_url, str) or not web_url:
            site_metadata = self.site_cache.get(site_id)
            web_url = site_metadata.site_url if site_metadata else None

        scope = None
        if isinstance(web_url, str) and web_url:
            web_url = web_url.rstrip('/')
            scope = await self._read_list_permission_scope(web_url, self._page_library_url(web_url), pages=True)
        else:
            self.logger.warning(
                f"No web URL for site {site_id}; new pages are saved without inheritance "
                f"and stored pages keep their access for this run"
            )
        self._site_pages_scopes[site_id] = scope
        return scope

    def _note_unreadable(self, error: BaseException) -> None:
        """The callers skip the part as "unreadable": the run's class comes from what actually failed (the stored
        users behind ``source_accounts`` are ours, a SharePoint refusal is the source's)."""
        self._health.note(error)

    async def _get_role_assignment_grants(
        self, role_assignments_url: str, site_id: str, *, holders_of: str | None = None
    ) -> list[Permission] | None:
        """Grants from a SharePoint role assignments collection, or None when it, or the members of a
        group it names, can't be read. ``holders_of``: the site or library whose holders these are (_note_rights_above)."""
        try:
            assignments: list[dict] = []
            async for body in self._sharepoint_rest_pages(role_assignments_url, follow_next=True):
                assignments.extend(body.get('results', []))
            if holders_of is not None:
                # Not the group of a sharing link: it goes with the link, and delta names the item that was shared.
                self._holders[holders_of] = {
                    str(member.get('Id')) for member in (a.get('Member') or {} for a in assignments)
                    if not str(member.get('Title') or '').startswith('SharingLinks.')
                }
            return await self._role_assignments_to_permissions(assignments, site_id)
        except Exception as e:
            self.logger.warning(f"Could not read role assignments {role_assignments_url}: {error_text(e)}")
            self._note_unreadable(e)
            return None

    async def _role_assignments_to_permissions(self, assignments: list[dict], site_id: str) -> list[Permission]:
        permissions: dict[tuple[str, str], Permission] = {}
        for assignment in assignments:
            bindings = (assignment.get('RoleDefinitionBindings') or {}).get('results', [])
            role = role_bindings_to_permission_type(bindings)
            if role is None:
                continue
            for permission in await self._sharepoint_principal_permissions(assignment.get('Member') or {}, role, site_id):
                merge_permission(permissions, permission)
        return list(permissions.values())

    async def _get_library_access(self, site_id: str, drive: object) -> tuple[bool, list[Permission] | None]:
        """``(inherit_permissions, grants)`` for a library; the grants are None when they can't be read."""
        drive_id = getattr(drive, 'id', None)
        gated = await self._copies_no_source_access()
        scope = None if gated else await self._get_library_scope(drive_id, drive)
        if scope is None:
            # A library's inherit edge is written from this answer even while grants are skipped, so it is the stored one.
            stored = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, drive_id)
            inherits = await self._inheritance_when_unreadable(
                CollectionNames.RECORD_GROUPS.value, stored.id if stored else None
            )
            return inherits, [] if gated else None
        if not scope.has_unique_role_assignments:
            return True, []
        return False, await self._get_role_assignment_grants(
            f"{scope.list_url}/roleassignments?$expand=Member,RoleDefinitionBindings", site_id, holders_of=drive_id
        )

    async def _scope_tells(self, scope: ListPermissionScope, unique_id: str | None, read: Callable[[], Any]) -> bool:
        """Whether ``scope`` tells of this item. One that the list did not show does not inherit for that: it is gone since it was
        named, which Graph's ``read`` tells, or was made since the list was read. So it is asked for on its own, as in OneDrive."""
        if unique_id is None or unique_id in scope.unique_items or unique_id in scope.inheriting_items:
            return True
        gone, there = await self._graph_probe(read)
        if gone:
            raise Gone(unique_id)
        try:
            own = item_id = None
            async for body in self._sharepoint_rest_pages(
                f"{scope.list_url}/GetItemByUniqueId(guid'{unique_id}')?$select=Id,HasUniqueRoleAssignments"
            ):
                own, item_id = body.get('HasUniqueRoleAssignments'), body.get('Id')
            if own is True:
                scope.unique_items[unique_id] = item_id
            return isinstance(own, bool)  # an answer without the flag tells nothing
        except Exception as e:
            if classify_error(e) in ("bad_request", "not_found"):
                return there is not None  # SharePoint never lists it: taken as inheriting
            self._note_unreadable(e)
            return False

    async def _get_library_items_scope(self, drive_id: str) -> ListPermissionScope | None:
        """``_get_library_scope`` with its items read."""
        scope = await self._get_library_scope(drive_id)
        if scope is not None and scope.unique_items is None:
            unread, scope = scope, await self._read_list_permission_scope(scope.web_url, scope.list_url)
            if self._library_scopes.get(drive_id) is unread:  # else a newer read is asked for (_process_drive_delta), or stored
                self._library_scopes[drive_id] = scope
        return scope

    async def _drive_item_has_unique_permissions(self, item: DriveItem, drive_id: str) -> bool | None:
        """None when it can't be told."""
        scope = await self._get_library_items_scope(drive_id)
        if scope is None:
            return None
        unique_id = drive_item_unique_id(item)
        if not await self._scope_tells(scope, unique_id, lambda: self.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item.id).get()):
            return None
        return unique_id is not None and unique_id in scope.unique_items

    async def _unique_drive_item_role_grants(self, item: DriveItem, drive_id: str, site_id: str) -> list[Permission] | None:
        """Role assignments of a drive item that broke inheritance, or None when they can't be read."""
        scope = await self._get_library_scope(drive_id)
        unique_id = drive_item_unique_id(item)
        list_item_id = scope.unique_items.get(unique_id) if scope is not None and scope.unique_items and unique_id else None
        if scope is None or list_item_id is None:
            return None
        return await self._get_role_assignment_grants(
            f"{scope.list_url}/items({list_item_id})/roleassignments?$expand=Member,RoleDefinitionBindings",
            site_id,
        )

    async def _get_page_access(
        self, site_id: str, page_id: str, pages_scope: ListPermissionScope | None
    ) -> tuple[bool, list[Permission]] | None:
        """``(inherit_permissions, grants)`` for a page; None when its permissions can't be told. It has its own, else
        those of the nearest folder with its own, else the page library's, else the site's, which it inherits."""
        if await self._copies_no_source_access():
            return True, []
        if pages_scope is None or not isinstance(page_id, str):
            return None
        pages = self.client.sites.by_site_id(self._construct_site_url(site_id)).pages
        if not await self._scope_tells(pages_scope, page_id.lower(), lambda: pages.by_base_site_page_id(page_id).get()):
            return None
        item_id = pages_scope.unique_items.get(page_id.lower())
        if item_id is None and not pages_scope.has_unique_role_assignments:
            return True, []
        holder = pages_scope.list_url if item_id is None else f"{pages_scope.list_url}/items({item_id})"
        if holder not in self._page_library_grants:
            self._page_library_grants[holder] = await self._get_role_assignment_grants(
                f"{holder}/roleassignments?$expand=Member,RoleDefinitionBindings", site_id
            )
        grants = self._page_library_grants[holder]
        return None if grants is None else (False, grants)

    async def _note_folder_rights(self, folder: Record, drive_id: str, grants: list[Permission]) -> None:
        """Whether a stored folder, as just read again, gives somebody less than what is stored for it.

        SharePoint takes a person or group that is removed from a folder off everything below it as well, also off what
        has rights of its own, and delta names the folder alone. So those items are owed another read
        (``_read_owed_rights``). Noted before the folder is written: once it is, no later run sees the change. For
        somebody whose account is closed that waits until it is open again (``_note_left_out``): read now, the items
        would lose the rights they still hold. Not needed in a library whose items this run compared one by one
        (``_note_changed_rights``).
        """
        if drive_id in self._rights_compared or await self._copies_no_source_access():
            return
        people, groups = await self.data_entities_processor.get_roles_on_record(folder.id)
        stored = people.keys() | groups.keys()
        granted = {grant.email.lower() if grant.entity_type == EntityType.USER and grant.email else grant.external_id
                   for grant in grants}
        closed = {email for email in people.keys() - granted if not self._account_is_open(email)}
        self._left_out |= closed
        # With nothing stored for it the folder followed the part above it, and it stops that when it has rights of its own.
        if stored - granted - closed or (not stored and not folder.inherit_permissions):
            await self._change_owed_rights(
                drive_id, lambda noted: {"owed": {folder.external_record_id, *noted.get("owed", [])}}
            )

    async def _note_rights_above(self, site_id: str, drive_id: str, *, inherits: bool) -> None:
        """Before a library's items are read: everything in it is owed another read when somebody was taken off the site
        or the library, which delta never names, or when an account is open again whose rights were left out. A library
        synced before this was first noted may have missed either, so it is owed as well.

        The holders are those of SharePoint's role assignments, not of the grants made from them: a closed account
        still holds its rights there, and one with Limited Access, because something below is shared with it, can be
        taken off, too."""
        self._left_out = set()
        site, library = self._holders.get(site_id), {"inherits"} if inherits else self._holders.get(drive_id)
        if site is None or library is None or await self._copies_no_source_access():
            return
        held = sorted([*(f"site:{holder}" for holder in site), *(f"library:{holder}" for holder in library)])
        before = await self._owed_rights(drive_id)
        compared = drive_id in self._rights_compared  # each item whose holders changed is owed on its own
        synced_before = "held" not in before and not compared and bool(
            await self.data_entities_processor.get_records_in_record_group(self.connector_id, drive_id, 1)
        )

        def change(noted: dict) -> dict | None:
            left_out = noted.get("leftOut", [])
            still_closed = [entry for entry in left_out if not self._account_is_open(*entry.split(" ", 1))]
            if noted.get("held") == held and still_closed == left_out:
                return None
            taken_off = not compared and (bool(set(noted["held"]) - set(held)) if "held" in noted else synced_before)
            owed = {drive_id} if still_closed != left_out or taken_off else set(noted.get("owed", []))
            return {"owed": owed, "held": held, "leftOut": still_closed}

        await self._change_owed_rights(drive_id, change, before)

    async def _note_left_out(self, drive_id: str) -> None:
        """Before the items read since are done with: the people whose rights on them were not written, so that they are
        read again once the account is open (``_note_rights_above``)."""
        if not self._left_out:
            return
        await self._change_owed_rights(
            drive_id, lambda noted: None if self._left_out <= {*noted.get("leftOut", [])}
            else {"leftOut": sorted(self._left_out.union(noted.get("leftOut", [])))}
        )
        self._left_out = set()

    async def _note_changed_rights(self, drive_id: str) -> None:
        """Owes a read to every item whose role assignments are not those of the last run. That sees what no change list
        names and no comparison of the parts above shows: somebody taken off above and put back, or deleted from the
        site. When SharePoint does not answer for all of them nothing is concluded, and ``_note_folder_rights`` and
        ``_note_rights_above`` do their part in this run."""
        self._rights_read = set()
        scope = None if await self._copies_no_source_access() else await self._get_library_items_scope(drive_id)
        marks = await self._read_assignment_marks(drive_id, scope) if scope is not None else None
        if marks is None:
            return
        if marks.keys() >= set(scope.unique_items.values()):  # one the answer left out is compared by the parts above it
            self._rights_compared.add(drive_id)
        noted = await self._owed_rights(drive_id)
        before = json.loads(noted.get("assignments") or "{}")
        # One missing from the answer (deleted meanwhile, say) keeps its mark: that is no answer that nobody holds it.
        now = {
            unique_id: mark for unique_id, item_id in scope.unique_items.items()
            if (mark := marks.get(item_id) or before.get(unique_id))
        }
        if now == before:
            return
        # Not one that is no longer listed: whether it inherits again or is gone, the change list tells.
        changed = {unique_id for unique_id, mark in now.items() if before.get(unique_id) != mark}
        if not before and not await self.data_entities_processor.get_records_in_record_group(self.connector_id, drive_id, 1):
            changed = set()  # a first sync reads them all
        await self._change_owed_rights(
            drive_id, lambda noted: {"owed": changed.union(noted.get("owed", [])), "assignments": json.dumps(now)}, noted
        )

    async def _read_assignment_marks(self, drive_id: str, scope: ListPermissionScope) -> dict[int, str] | None:
        """For a library's items with rights of their own, by list item id, a mark that changes with who holds which
        roles; None when SharePoint refuses a request, also at half its size, or is busy."""
        ids = sorted(scope.unique_items.values())
        size, done = ASSIGNMENTS_PER_REQUEST, 0
        marks: dict[int, str] = {}
        while block := ids[done:done + size]:
            url = (
                f"{scope.list_url}/items?$select=Id,RoleAssignments/PrincipalId,RoleAssignments/RoleDefinitionBindings/Id"
                f"&$expand=RoleAssignments,RoleAssignments/RoleDefinitionBindings&$top={ASSIGNMENTS_PER_REQUEST}"
                f"&$filter={'%20or%20'.join(f'Id%20eq%20{item_id}' for item_id in block)}"
            )
            try:
                async for body in self._sharepoint_rest_pages(url, follow_next=True):
                    for item in body.get('results', []):
                        holders = {
                            assignment['PrincipalId']: sorted(role['Id'] for role in assignment['RoleDefinitionBindings']['results'])
                            for assignment in item['RoleAssignments']['results']
                        }
                        # Limited Access comes and goes with what is shared below the item, and opens nothing.
                        held = sorted(entry for entry in holders.items() if entry[1] != [SP_LIMITED_ACCESS_ROLE_ID])
                        marks[item['Id']] = canonical_sha256(held)[:16]
            except Exception as e:
                busy = error_class.classify_error(e) in ("rate_limited", "unavailable", "timeout")
                if busy or len(block) <= ASSIGNMENTS_PER_REQUEST // 2:
                    error_class.log_failure(self.logger, "sharepoint.role_assignments_uncompared", e, level=logging.WARNING,
                                            include_error_text=False, drive_id=drive_id, items=len(ids))
                    return None
                # A long filter can be too much for a library above SharePoint's list view threshold.
                size //= 2
                continue
            done += size
        return marks

    async def _owed_rights(self, drive_id: str) -> dict:
        return await self.drive_delta_sync_point.read_sync_point(f"{OWED_RIGHTS_SYNC_POINT_KEY}/{drive_id}")

    async def _change_owed_rights(
        self, drive_id: str, change: Callable[[dict], dict | None], noted: dict | None = None
    ) -> None:
        """Notes what ``change`` makes of what is noted (``noted``: as just read), or nothing when that is None. A sync
        and a reindex may be at it at once, and a note that is lost leaves an item open: neither writes over what the
        other has noted since. Kept by a full sync's preparation: one that is cut off would leave nothing that says what
        is owed."""
        point, key = self.drive_delta_sync_point, f"{OWED_RIGHTS_SYNC_POINT_KEY}/{drive_id}"
        for _ in range(OWED_RIGHTS_TRIES):
            noted = await point.read_sync_point(key) if noted is None else noted
            if (now := change(noted)) is None:
                return
            if not noted:
                try:
                    await point.update_sync_point(key, {"keepOnFullSync": True})  # leaves alone what another has put there since
                except Exception as e:
                    if not is_write_conflict(e):
                        raise
                    # Another is at the library's first note: ArangoDB refuses this one, where the other stores wait.
                    await wait_out_conflict()
                    noted = None
                    continue
            if "owed" in now:
                now["owed"] = [drive_id] if drive_id in now["owed"] or len(now["owed"]) > OWED_ITEMS_MAX else sorted(now["owed"])
            writes = noted.get("writes")
            if await point.update_sync_point_if(key, {"writes": writes}, {**now, "writes": (writes or 0) + 1}):
                return
            noted = None
        raise RuntimeError(f"what is owed in library {drive_id} kept changing")

    async def _read_owed_rights(
        self, site_id: str, drive_id: str
    ) -> AsyncGenerator[tuple[Record, list[Permission], RecordUpdate], None]:
        """The rights, as they are now, of the library's stored items that are owed another read. One that cannot be
        read keeps what is stored and stays owed for the next run."""
        begun = await self._owed_rights(drive_id)
        owed = set(begun.get("owed", []))
        if not owed or await self._copies_no_source_access():
            return
        scope = await self._get_library_items_scope(drive_id)
        if scope is None:
            self._health.skipped(f"permissions in library {drive_id}", "unreadable", source=True, part=drive_id, access=True)
            return
        # Read in this run after their assignments were compared: a later change shows in the next comparison.
        read = self._rights_read if drive_id in self._rights_compared else set()
        unread: set[str] = set()
        parts = {entry for entry in owed if not GUID_PATTERN.fullmatch(entry)}  # all below one is owed as well
        known = dict.fromkeys(parts, True)
        after_key, more = None, bool(scope.unique_items)
        while more:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, drive_id, STORED_RECORDS_PAGE_SIZE, after_key
            )
            more = len(page) == STORED_RECORDS_PAGE_SIZE
            after_key = page[-1].id if page else None
            for record in page:
                item = SimpleNamespace(id=record.external_record_id, e_tag=record.external_revision_id)
                unique_id = drive_item_unique_id(item)
                if unique_id not in scope.unique_items or record.external_record_id in read:
                    continue
                if unique_id not in owed and not (parts and (
                    drive_id in parts or record.external_record_id in parts
                    or await self._is_below_owed(record.parent_external_record_id, drive_id, known)
                )):
                    continue
                access = await self._drive_item_access(item, drive_id, site_id)
                if access is None:
                    unread.add(record.external_record_id)
                    continue
                record.inherit_permissions, grants = access
                yield (record, grants, RecordUpdate(
                    record=record, is_new=False, is_updated=False, is_deleted=False, metadata_changed=False,
                    content_changed=False, permissions_changed=True, new_permissions=grants,
                    stored_indexing_status=record.indexing_status,
                ))
        if unread:
            self._health.skipped(f"permissions in library {drive_id}", "unreadable", source=True, part=drive_id, access=True)

        def done(noted: dict) -> dict:
            # A reindex has noted a folder meanwhile, perhaps one of these again: the next run reads all of it once more.
            still = [] if noted.get("writes") == begun.get("writes") else noted.get("owed", [])
            return {"owed": unread.union(still), "leftOut": sorted(self._left_out.union(noted.get("leftOut", [])))}

        await self._change_owed_rights(drive_id, done)
        self._left_out = set()

    async def _is_below_owed(self, folder_id: str | None, drive_id: str, known: dict[str, bool]) -> bool:
        """Whether a stored folder, or one above it, is owed a read. ``known`` holds the answers so far and takes the
        new ones. One that cannot be followed up to the library's root counts as owed."""
        passed: list[str] = []
        while folder_id is not None and folder_id not in known and not folder_id.startswith(f"{drive_id}:root:"):
            passed.append(folder_id)
            known[folder_id] = True
            folder = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, folder_id, raise_on_error=True
            )
            folder_id = folder.parent_external_record_id if folder is not None else None
        below = folder_id is None or known.get(folder_id, False)
        known.update(dict.fromkeys(passed, below))
        return below

    async def _drive_item_access(self, item: DriveItem, drive_id: str, site_id: str) -> tuple[bool, list[Permission]] | None:
        """``(inherit_permissions, grants)`` for a drive item, or None when they can't be read."""
        if await self._copies_no_source_access():
            return True, []
        has_unique_permissions = await self._drive_item_has_unique_permissions(item, drive_id)
        if has_unique_permissions is None:
            return None
        if not has_unique_permissions:
            return True, []
        role_grants = await self._unique_drive_item_role_grants(item, drive_id, site_id)
        graph_permissions = await self._get_item_permissions(site_id, drive_id, item.id)
        if role_grants is None or graph_permissions is None:
            return None
        grants = unique_file_grants(role_grants, graph_permissions)
        for group_id in {g.external_id or '' for g in grants if g.entity_type == EntityType.GROUP}:
            # Not in a reindex, which lists no groups: it does not know the blocked accounts.
            if self._listed_site_groups and group_id not in self._entra_groups_stored and GUID_PATTERN.fullmatch(group_id):
                if not await self.data_entities_processor.get_user_group_by_external_id(self.connector_id, group_id, raise_on_error=True):
                    await self._store_new_group(group_id)
                self._entra_groups_stored.add(group_id)
        return False, grants

    # User and group sync methods
    # TODO: rn sharepoint group doesnt direcctly support incremental sync need to add the logic to remove members from group if removed
    async def _sync_user_groups(self, sites: list[Site] | None = None) -> None:
        """Sync Entra groups and every site's SharePoint groups, with their members.

        A group whose members can't all be read keeps the members stored for it: writing what was read
        would take access away from everyone who was not. Such a group is reported to the run's health.
        """
        if await self._copies_no_source_access():
            return
        # The grace counts every member read of the run, the role-assignment reads after this included; run_sync
        # finishes it at the end.
        await self._group_grace.load()
        try:
            await self._sync_azure_ad_groups()
        except Exception as groups_error:
            self.logger.error(f"Error syncing Azure AD Groups with delta: {error_text(groups_error)}")
            self._health.skipped("Entra groups", groups_error)
        try:
            await self._reread_closed_groups()
        except Exception as reread_error:
            # Nothing was cleared (the count is cleared after the write), so the next sync reads them again.
            self.logger.error(f"Error writing re-read closed Entra groups: {error_text(reread_error)}")
            self._health.skipped("re-read closed Entra groups", reread_error)
        await self._sync_site_groups(sites)

    async def _reread_closed_groups(self) -> None:
        """Entra groups closed past the grace are no longer held on a group-change page, so each sync reads their
        members again here: the first read that succeeds writes them back."""
        refreshed = []
        # "<id>/members" and "<id>/owners" count claim reads, which run every sync anyway.
        for group_id in (g for g in self._group_grace.closed_ids() if "/" not in g):
            try:
                async with self.rate_limiter:
                    group = await self.client.groups.by_group_id(group_id).get()
                if group is None:
                    raise EmptyGraphAnswer(f"Graph answered group {group_id} with no body")
                refreshed.append(await self._group_with_members(group))
            except Exception as e:
                if getattr(e, 'response_status_code', None) == HTTPStatus.NOT_FOUND:
                    self._group_grace.read(group_id)  # deleted: the group-change delta removes it
                    continue
                self._health.skipped(f"members of Entra group {group_id}", e, part="")
                await self._group_grace.refused(group_id, e)
        await self._write_groups_then_mark_read(refreshed, [g.source_user_group_id for g, _ in refreshed])

    async def _write_groups_then_mark_read(self, groups: list[tuple[AppUserGroup, list[AppUser]]], read: list[str]) -> None:
        """Write groups, then clear the count of those whose members were read. Cleared first, a write that fails
        would leave a closed group uncounted: nothing would read it again once its change page has moved on."""
        if groups:
            await self.data_entities_processor.on_new_user_groups(groups)
        for group_id in read:
            self._group_grace.read(group_id)

    async def _sync_site_groups(self, sites: list[Site] | None) -> None:
        self.logger.info("Starting SharePoint Site Groups fetch...")
        self._org_wide_site_groups = {}
        self._unreadable_site_groups = {}
        self._site_groups_read = set()
        self._listed_site_groups = {}
        if sites is None:
            sites = await self._get_all_sites()
        sharepoint_groups_with_members: list[tuple[AppUserGroup, list[AppUser]]] = []
        for site in sites:
            try:
                sharepoint_groups_with_members.extend(await self._site_groups_with_members(site))
            except Exception as site_error:
                self._health.skipped(f"SharePoint groups of site {site_display_name(site)}",
                                     sanitize_azure_error(site_error), cause=site_error, part=site.id, access=True)
        if sharepoint_groups_with_members:
            await self.data_entities_processor.on_new_user_groups(sharepoint_groups_with_members)
        self.logger.info(f"Completed SharePoint group synchronization - processed {len(sharepoint_groups_with_members)} groups")

    async def _site_groups_with_members(self, site: Site) -> list[tuple[AppUserGroup, list[AppUser]]]:
        """A site's SharePoint groups with their members. A group whose members can't be read is left out
        (its stored members stay); a group the site no longer has is written with no members."""
        site_id = site.id
        site_web_url = (site.web_url or '').rstrip('/')
        if not site_web_url:
            return []

        async def listing() -> list[dict]:
            return [group async for body in self._sharepoint_rest_pages(f"{site_web_url}/_api/web/sitegroups", follow_next=True)
                    for group in body.get('results', [])]

        groups = await listing()
        tracker = ContainerTracker(self.drive_delta_sync_point, f"sharepoint-known-site-groups/{site_id}")
        known = await tracker.known()
        listed = {str(group.get('Id')) for group in groups}
        out: list[tuple[AppUserGroup, list[AppUser]]] = []
        unread: dict[str, tuple[str, Exception]] = {}
        for group in groups:
            group_id = group.get('Id')
            title = group.get('Title', 'N/A')
            description = group.get('Description')
            user_group = AppUserGroup(
                id=str(uuid.uuid4()),
                # Site id and group id: SharePoint group ids are only unique within a site collection.
                source_user_group_id=f"{site_id}-{group_id}",
                app_name=self.connector_name,
                connector_id=self.connector_id,
                name=title,
                description=description if description not in (None, 'N/A') else None,
            )
            try:
                principals: list[dict] = []
                async for body in self._sharepoint_rest_pages(
                    f"{site_web_url}/_api/web/sitegroups/GetById({group_id})/users", follow_next=True
                ):
                    principals.extend(body.get('results', []))
                members = await self._site_group_member_users(site_id, str(group_id), principals)
            except Exception as member_error:
                unread[str(group_id)] = title, member_error
                continue
            out.append((user_group, members))
        if unread:
            # One that is not listed any more is gone, as with the sharing link it was made for. The answer for its people
            # is no proof: a site whose address changed gives it for every group, and then for this list, too.
            with contextlib.suppress(Exception):
                for gone in unread.keys() - {str(group.get('Id')) for group in await listing()}:
                    del unread[gone]
                    listed.remove(gone)
        for group_id, (title, member_error) in unread.items():
            self._health.skipped(f"members of SharePoint group {title} on site {site_id}",
                                 sanitize_azure_error(member_error), cause=member_error, part=site_id, access=True)
            self._unreadable_site_groups.setdefault(site_id, set()).add(group_id)
        # The site no longer has these groups: nobody is in them any more.
        out.extend(
            (AppUserGroup(source_user_group_id=f"{site_id}-{gone}", app_name=self.connector_name,
                          connector_id=self.connector_id, name=f"Deleted group {gone}"), [])
            for gone in known - listed
        )
        await tracker.remember(listed)
        self._site_groups_read.add(site_id)
        self._listed_site_groups[site_id] = {group_id: group_id in known for group_id in listed}
        return out

    async def _claim_group_members(self, group_id: str, *, is_owner: bool = False) -> list[dict]:
        """An Entra group's people (or its owners) where they stand for something else: a SharePoint group that holds
        its claim, a directory role it is nested in, an owners claim in a role assignment. Raises when they can't be
        read, so what they stand for keeps what is stored, until Microsoft has refused them past the grace: then they
        count as none. Every such read goes through here, so none keeps stored access with no bound."""
        # Its own key: a good read here must not clear the count of the Entra group's own node, which only an Entra
        # group write brings up to date. A claim is read again every sync, so clearing it at once strands nothing.
        key = f"{group_id}/owners" if is_owner else f"{group_id}/members"
        try:
            users = await self._fetch_graph_group_members(group_id, is_owner=is_owner)
        except Exception as e:
            if await self._group_grace.refused(key, e):
                self._health.skipped(f"members of Entra group {key}", e, part="")
                return []
            raise
        self._group_grace.read(key)
        return users

    async def _site_group_member_users(self, site_id: str, group_id: str, principals: list[dict]) -> list[AppUser]:
        """The enabled people a SharePoint group's members stand for. Raises when a member group can't be read.
        A tenant-wide claim is noted for the group (see _site_group_permissions), not expanded."""
        await self.source_accounts.ensure_loaded()     # a reindex reaches here before any user sync
        users: list[dict] = []
        for principal in principals:
            login_name = principal.get('LoginName', '') or ''
            claim_group = everyone_group_for_claim(login_name)
            if claim_group:
                self._org_wide_site_groups.setdefault(site_id, {}).setdefault(group_id, set()).add(claim_group)
            elif 'federateddirectoryclaimprovider' in login_name.lower():
                match = GUID_PATTERN.search(login_name)
                if match:
                    # The claim says which half of an M365 group it is; the SharePoint group's
                    # title is free text, and in another language never says "Owner".
                    users.extend(await self._claim_group_members(match.group(1), is_owner=is_m365_owners_claim(login_name)))
            elif principal.get('PrincipalType') == SP_PRINCIPAL_SECURITY_GROUP:
                match = TENANT_CLAIM_PATTERN.search(login_name)
                if match:
                    claim_id = match.group(1)
                    if await self._get_directory_object_type(claim_id) == DIRECTORY_ROLE_ODATA_TYPE:
                        users.extend(await self._get_directory_role_member_users(claim_id))
                    else:
                        users.extend(await self._claim_group_members(claim_id))
            else:
                email = principal.get('Email') or principal.get('UserPrincipalName')
                if email and email.lower() not in self._inactive_emails and self.source_accounts.may_grant(email, None):
                    users.append({'id': str(principal.get('Id')), 'email': email, 'name': principal.get('Title')})
        return [
            AppUser(source_user_id=user['id'], email=user['email'], full_name=user.get('name'),
                    app_name=self.connector_name, connector_id=self.connector_id)
            for user in users
        ]

    async def _sync_azure_ad_groups(self) -> None:
        """Entra groups: all of them on the first run (or when every membership must be read again), then
        the groups Graph's delta reports, with the groups that contain them."""
        sync_point_key = generate_record_sync_point_key(
            SyncDataPointType.GROUPS.value,
            "organization",
            self.data_entities_processor.org_id
        )
        sync_point = await self.user_group_sync_point.read_sync_point(sync_point_key)
        # A run stopped mid-delta leaves only nextLink. Resuming there reads the page
        # it stopped on again; a full sync would start a new delta link past it, and
        # past the group deletions on the remaining pages.
        delta_link = (sync_point.get('deltaLink') or sync_point.get('nextLink')) if sync_point else None

        read_every_group = delta_link is None or self._refresh_all_groups
        caught_up, expired = True, False
        new_delta_link, link_taken = None, False
        if read_every_group:
            # Taken before the saved link is drained: a group deleted between the drain and a later link would be
            # reported by neither, and the full read does not list it.
            new_delta_link, link_taken = await self._get_initial_delta_link(), True
        if delta_link is not None:
            # Only the stored link reports the groups deleted since it was taken: the full read below lists
            # the groups that exist, and the new link starts after the deletions.
            try:
                caught_up = await self._perform_delta_sync(delta_link, sync_point_key)
            except Exception as e:
                if is_expired_delta_link_error(e):
                    # Kept, the link would fail every later run: no run can catch up on it any more.
                    self.logger.error("The saved Entra group delta link has expired; reading every group again")
                    read_every_group = expired = True
                elif read_every_group:
                    caught_up = False
                    self._health.skipped("Entra group changes", e)
                else:
                    raise
        if read_every_group:
            self.logger.info("Reading every Entra group's members...")
            if not link_taken:
                # The saved link expired: groups deleted before this one are found by the lookup below.
                new_delta_link = await self._get_initial_delta_link()
            complete = await self._perform_initial_full_sync()
            if expired:
                try:
                    await remove_groups_gone_from_directory(
                        self.data_entities_processor, self.connector_id, self.msgraph_client,
                        self._handle_delete_group, self.logger,
                    )
                except Exception as e:
                    # The expired link stays, so the next run looks for them again.
                    caught_up = False
                    self._health.skipped("Entra groups deleted at the source", e)
            if new_delta_link and complete and caught_up:
                await self.user_group_sync_point.update_sync_point(
                    sync_point_key,
                    {"nextLink": None, "deltaLink": new_delta_link}
                )
                if expired:
                    await self.notify(
                        type=NotificationType.CONNECTOR_WARNING,
                        severity=NotificationSeverity.WARNING,
                        title="Every Microsoft group was read again",
                        message=GROUPS_READ_AGAIN,
                        recipient_user_ids=[self.created_by],
                    )
                if self._listing_trusted:
                    # Imported here: the connector module imports this one.
                    from app.connectors.sources.microsoft.sharepoint_online.connector import (
                        INACTIVE_USERS_SYNC_POINT_KEY,
                    )
                    await self.user_sync_point.update_sync_point(
                        INACTIVE_USERS_SYNC_POINT_KEY, sync_point_data={"emails": sorted(self._inactive_emails)}
                    )

    async def _get_initial_delta_link(self) -> Optional[str]:
        """
        Consumes the delta API to obtain a deltaLink checkpoint.
        Called BEFORE initial full sync to ensure no changes are missed.

        Returns:
            The deltaLink string, or None if unable to obtain one.
        """
        url = "https://graph.microsoft.com/v1.0/groups/delta"
        try:
            while True:
                result = await self.msgraph_client.get_groups_delta_response(url)
                if result.get('next_link'):
                    url = result.get('next_link')
                elif result.get('delta_link'):
                    return result.get('delta_link')
                else:
                    self.logger.warning("Delta initialization: no next_link or delta_link received")
                    return None
        except Exception as e:
            self.logger.error(f"Error obtaining initial delta link: {error_text(e)}", exc_info=True)
            self._health.skipped("Entra group changes", e)
            return None

    def _app_user_group(self, group: object) -> AppUserGroup:
        created = getattr(group, 'created_date_time', None)
        return AppUserGroup(
            source_user_group_id=group.id,
            app_name=self.connector_name,
            connector_id=self.connector_id,
            name=getattr(group, 'display_name', None) or group.id,
            description=getattr(group, 'description', None),
            source_created_at=created.timestamp() if created else get_epoch_timestamp_in_ms(),
        )

    def _member_app_users(self, users: list[dict]) -> list[AppUser]:
        return [
            AppUser(source_user_id=user['id'], email=user['email'], full_name=user.get('name'),
                    app_name=self.connector_name, connector_id=self.connector_id)
            for user in users
        ]

    async def _group_with_members(self, group: object) -> tuple[AppUserGroup, list[AppUser]]:
        """An Entra group and every enabled person in it, through nested groups. Raises when they can't be read."""
        return self._app_user_group(group), self._member_app_users(await self._fetch_graph_group_members(group.id))

    async def _perform_initial_full_sync(self) -> bool:
        """Every Entra group with its members. True when every group's members were read."""
        groups = await self.msgraph_client.get_all_user_groups()
        results = await asyncio.gather(*[self._group_with_members(group) for group in groups], return_exceptions=True)
        group_with_members, read = [], []
        complete = True
        for group, result in zip(groups, results):
            if isinstance(result, Exception):
                closed = await self._group_grace.refused(group.id, result)
                self._health.skipped(f"members of Entra group {getattr(group, 'display_name', group.id)}", result, part="" if closed else None)
                if closed:
                    group_with_members.append((self._app_user_group(group), []))  # read again by _reread_closed_groups
                else:
                    complete = False
            else:
                read.append(group.id)
                group_with_members.append(result)
        await self._write_groups_then_mark_read(group_with_members, read)
        self.logger.info(f"Initial full sync completed: processed {len(groups)} Azure AD groups")
        return complete

    async def _process_single_group(self, group: Group) -> Optional[tuple[AppUserGroup, list[AppUser]]]:
        """An Entra group with its members, or None when they can't be read (its stored members stay)."""
        try:
            return await self._group_with_members(group)
        except Exception as e:
            self.logger.error(f"Error processing group {getattr(group, 'display_name', group.id)}: {error_text(e)}")
            return None

    async def _containing_groups(self, group_id: str) -> list[object]:
        """The groups a group is in, at any depth: their flattened members change when its members do."""
        builder = self.client.groups.by_group_id(group_id).transitive_member_of
        groups = []
        async with self.rate_limiter:
            response = await builder.get()
        while response:
            groups.extend(item for item in response.value or []
                          if 'group' in (getattr(item, 'odata_type', None) or '').lower())
            next_link = getattr(response, 'odata_next_link', None)
            if not next_link:
                break
            async with self.rate_limiter:
                response = await builder.with_url(next_link).get()
        return groups

    async def _perform_delta_sync(self, url: str, sync_point_key: str) -> bool:
        """Apply the Entra group changes since the stored delta link. True when every change was applied.

        A changed group has its members read again, and so does every group that contains it: Graph reports
        a member change only on the group the member was added to or removed from, while PipesHub holds
        each group's members flattened. The link moves on only when every change on the page was applied.
        """
        while True:
            result = await self.msgraph_client.get_groups_delta_response(url)
            groups = result.get('groups', [])
            changed: dict[str, object] = {}
            applied = True
            for group in groups:
                if getattr(group, 'additional_data', None) and '@removed' in group.additional_data:
                    if not await self._handle_delete_group(group.id):
                        applied = False
                    continue
                changed[group.id] = group
            for group_id in list(changed):
                try:
                    for parent in await self._containing_groups(group_id):
                        changed.setdefault(parent.id, parent)
                except Exception as e:
                    applied = False
                    self._health.skipped(f"groups containing Entra group {group_id}", e)
            refreshed, read = [], []
            for group in changed.values():
                try:
                    refreshed.append(await self._group_with_members(group))
                    read.append(group.id)
                except Exception as e:
                    closed = await self._group_grace.refused(group.id, e)
                    self._health.skipped(f"members of Entra group {getattr(group, 'display_name', group.id)}", e, part="" if closed else None)
                    if closed:
                        # Past the grace the page moves on: a group refused for good (hidden membership) would
                        # otherwise hold every later change. _reread_closed_groups reads it again each sync.
                        refreshed.append((self._app_user_group(group), []))
                    else:
                        applied = False
            await self._write_groups_then_mark_read(refreshed, read)
            if not applied:
                return False
            if result.get('next_link'):
                url = result.get('next_link')
                await self.user_group_sync_point.update_sync_point(sync_point_key, {"nextLink": url, "deltaLink": None})
            elif result.get('delta_link'):
                await self.user_group_sync_point.update_sync_point(
                    sync_point_key, {"nextLink": None, "deltaLink": result.get('delta_link')}
                )
                return True
            else:
                self.logger.warning("Received response with neither next_link nor delta_link")
                return False

    async def _handle_group_create(self, group: Group) -> bool:
        """Write an Entra group with its members. False when they could not be read (stored members stay)."""
        try:
            await self.data_entities_processor.on_new_user_groups([await self._group_with_members(group)])
            return True
        except Exception as e:
            self.logger.error(f"Error handling group create for {getattr(group, 'id', 'unknown')}: {error_text(e)}", exc_info=True)
            return False

    def _create_app_user_from_member(self, member: object) -> Optional[AppUser]:
        """
        Helper method to create an AppUser from a Graph API user member.

        Args:
            member: A user object from Microsoft Graph API

        Returns:
            AppUser if successful, None if user has no valid email
        """
        email = getattr(member, 'mail', None) or getattr(member, 'user_principal_name', None)

        if not email:
            self.logger.warning(f"User {member.id} has no email or user_principal_name, skipping")
            return None

        return AppUser(
            app_name=self.connector_name,
            source_user_id=member.id,
            email=email,
            full_name=getattr(member, 'display_name', None),
            source_created_at=member.created_date_time.timestamp() if hasattr(member, 'created_date_time') and member.created_date_time else get_epoch_timestamp_in_ms(),
            connector_id=self.connector_id,
        )

    async def _handle_delete_group(self, group_id: str) -> bool:
        """
        Handles the deletion of a single user group.
        Calls the data processor to remove it from the database.

        Args:
            group_id: The external ID of the group to be deleted.

        Returns:
            True if group deletion was successful, False otherwise.
        """
        try:
            self.logger.debug(f"Handling group deletion for: {group_id}")

            # Call the data entities processor to handle the deletion logic
            success = await self.data_entities_processor.on_user_group_deleted(
                external_group_id=group_id,
                connector_id=self.connector_id
            )

            if not success:
                self.logger.error(f"Error handling group delete for {group_id}")
                return False

            return True

        except Exception as e:
            self.logger.error(f"Error handling group delete for {group_id}: {error_text(e)}", exc_info=True)
            return False

    def _map_group_to_permission_type(self, group_name: str) -> PermissionType:
        """Map SharePoint group names to permission types."""
        if not group_name:
            return PermissionType.READ

        group_name_lower = group_name.lower()

        if any(term in group_name_lower for term in ['owner', 'admin', 'full control']):
            return PermissionType.WRITE
        elif any(term in group_name_lower for term in ['member', 'contributor', 'editor']):
            return PermissionType.WRITE
        else:
            return PermissionType.READ

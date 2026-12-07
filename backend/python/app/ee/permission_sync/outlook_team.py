# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Outlook (Microsoft 365, company-wide): reading who may see what from Microsoft Entra ID.

The members of each Microsoft 365 group, and the group's grant on its group mailbox. The free connector keeps
syncing every user's mailbox, granted to its owner (structural: the mailbox is theirs, nothing is read from a
sharing setting), and the group mailboxes with their conversations; without a licence key a company-wide
connector reads no group members and grants no group mailbox (the processor's licence gate).
"""

from kiota_abstractions.base_request_configuration import RequestConfiguration
from msgraph.generated.groups.item.transitive_members.transitive_members_request_builder import (
    TransitiveMembersRequestBuilder,
)
from msgraph.generated.models.group import Group  # type: ignore
from msgraph.generated.models.user import User  # type: ignore

from app.connectors.sources.microsoft.common.msgraph_client import EmptyGraphAnswer
from app.connectors.sources.microsoft.common.outlook_constants import OutlookAPIFields
from app.models.permission import EntityType, Permission, PermissionType


class OutlookPermissionsMixin:
    """The permission-reading half of ``OutlookConnector``."""

    async def _copies_no_source_access(self) -> bool:
        """Without a licence key a company-wide connector reads no access from Microsoft 365. The processor then
        keeps every stored grant and group with its members (``skips_permission_writes``), so the empty answers
        below only keep the run whole: a group mailbox is still written, and its conversations still sync."""
        return await self.data_entities_processor.skips_permission_writes(self.connector_id)

    async def _group_mailbox_grants(self, group_id: str) -> list[Permission]:
        """The group mailbox's audience: the members of its Microsoft 365 group."""
        if await self._copies_no_source_access():
            return []
        # Create group-level permission for the Microsoft 365 group
        group_permission = Permission(
            external_id=group_id,
            type=PermissionType.READ,
            entity_type=EntityType.GROUP
        )
        return [group_permission]

    async def _get_group_members(self, group_id: str) -> list[User]:
        """Every transitive member of a group, all pages. Any failed page raises: the list replaces every
        membership edge, so a partial one would revoke the missing members' access. Read with the Graph
        client itself, so a refusal raises Microsoft's ``ODataError`` (``GroupMemberGrace`` counts only those)."""
        if await self._copies_no_source_access():
            return []
        if not self.external_users_client:
            raise Exception("External Users Groups client not initialized")
        builder = self.external_users_client.client.groups.by_group_id(group_id).transitive_members
        query = TransitiveMembersRequestBuilder.TransitiveMembersRequestBuilderGetQueryParameters(
            select=OutlookAPIFields.GROUP_MEMBER_SELECT_FIELDS
        )
        members: list[User] = []
        page = await builder.get(RequestConfiguration(query_parameters=query))
        while True:
            if page is None:
                # Not the end of the list: a page with no body would save the members read so far as the whole group.
                raise EmptyGraphAnswer(f"Graph answered a members page of group {group_id} with no body")
            members.extend(page.value or [])
            if not page.odata_next_link:
                return members
            page = await builder.with_url(page.odata_next_link).get()

    async def _get_user_groups(self, user_id: str) -> list[Group]:
        """Get groups that a user is a member of (cached for performance).

        Returns:
            List of Pydantic Group objects
        """
        if await self._copies_no_source_access():
            return []
        try:
            if not self.external_users_client:
                return []

            # Use the existing groups_list_member_of method
            response = await self.external_users_client.groups_list_member_of(
                group_id=user_id,  # Note: This method name is misleading, it actually takes user_id
                select=OutlookAPIFields.USER_GROUP_SELECT_FIELDS
            )

            if not response.success:
                return []

            # response.data is DirectoryObjectCollectionResponse with .value containing list[Group]
            return response.data.value if response.data.value else []

        except Exception as e:
            self.logger.error(f"Error getting user groups for {user_id}: {e}")
            return []

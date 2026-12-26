# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Which grants Microsoft Graph reports with a Microsoft 365 group's id stand for the group's owners only.

Sharing with the owners of such a group names the whole group in Graph's answer, so the grant has to be told apart by the
site user's claim or by the group's name. Shared by the SharePoint and OneDrive connectors.
"""

from kiota_abstractions.base_request_configuration import RequestConfiguration
from msgraph.generated.groups.item.group_item_request_builder import (
    GroupItemRequestBuilder,
)

from app.utils.error_class import error_text

M365_OWNERS_DISPLAY_SUFFIX = " Owners"


def is_m365_owners_claim(login_name: str) -> bool:
    return 'federateddirectoryclaimprovider' in login_name.lower() and login_name.lower().endswith('_o')


class M365OwnersGrantMixin:
    """Needs the connector's Graph ``client``, ``rate_limiter``, ``logger`` and ``_unified_groups``."""

    async def _is_m365_owners_grant(self, group: object, site_user: object) -> bool:
        # The site user's claim says owners or members outright. Without one, an " Owners"
        # name means the owners grant only on an M365 group: a security group can be named that.
        login_name = getattr(site_user, 'login_name', None) if site_user else None
        if isinstance(login_name, str) and 'federateddirectoryclaimprovider' in login_name.lower():
            return is_m365_owners_claim(login_name)
        display_name = getattr(group, 'display_name', None)
        if not (isinstance(display_name, str) and display_name.endswith(M365_OWNERS_DISPLAY_SUFFIX)):
            return False
        return await self._is_unified_group(group.id) is not False

    async def _is_unified_group(self, group_id: str) -> bool | None:
        """Whether a Graph group is an M365 (Unified) group, or None when it can't be read."""
        if group_id in self._unified_groups:
            return self._unified_groups[group_id]
        is_unified = None
        try:
            query = GroupItemRequestBuilder.GroupItemRequestBuilderGetQueryParameters(select=["groupTypes"])
            async with self.rate_limiter:
                graph_group = await self.client.groups.by_group_id(group_id).get(
                    request_configuration=RequestConfiguration(query_parameters=query)
                )
            is_unified = "Unified" in (getattr(graph_group, 'group_types', None) or [])
        except Exception as e:
            self.logger.warning(
                f"Could not read the type of group {group_id}; its Owners grant is narrowed to the group owners: {error_text(e)}"
            )
        self._unified_groups[group_id] = is_unified
        return is_unified

# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Box: reading who may see what from Box.

Item collaborators, and Box groups with their members. The free
connector keeps listing and syncing content and calls these methods; without a licence key a company-wide connector
reads none of this (the processor's licence gate).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.models.entities import AppUserGroup
from app.sources.client.box.box import BoxResponse
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from app.models.permission import Permission
    from app.sources.external.box.box import BoxDataSource


class BoxPermissionsMixin:
    """The permission-reading half of ``BoxConnector``."""

    async def _copies_no_source_access(self) -> bool:
        """Without a licence key a company-wide connector reads no access from Box. The processor then keeps every
        stored grant and group whatever it is handed (``skips_permission_writes``), so the empty answers below only
        keep the run whole: None is Box's "could not read", which would mark every item as read in part and hold the
        event stream back on every run."""
        return await self.data_entities_processor.skips_permission_writes(self.connector_id)

    def _explain_missing_group_scope(self, error: object) -> None:
        if isinstance(error, BoxResponse) and error.status == 403:
            self.logger.error(
                "Box refused to list groups (403), so group access in PipesHub is not being updated. "
                "In the Box Developer Console, turn on the app's 'Manage groups' scope, then have a Box "
                "admin re-authorize the app in the Box Admin Console."
            )

    async def _get_permissions(self, item_id: str, item_type: str, *, ds: BoxDataSource) -> list[Permission] | None:
        """
        Fetch permissions for a Box item (file or folder), read as ``ds``'s identity.
        Returns None when a page could not be read, so a short list is never taken as the whole one.
        """
        if await self._copies_no_source_access():
            return []
        read = await self._read_entry_acl({'id': item_id, 'type': item_type}, ds=ds)
        return list(read.permissions) if read.complete else None

    async def _sync_user_groups(self) -> None:
        """
        Sync Box groups and their memberships.
        Includes Reconciliation: Deletes groups from DB that no longer exist in Box.
        """
        self._group_members = {}
        if await self._copies_no_source_access():
            return
        try:
            self.logger.info("Syncing Box groups...")

            all_users = await self.data_entities_processor.get_all_app_users(
                connector_id=self.connector_id
            )
            user_map = {u.email.lower(): u for u in all_users if u.email}

            self.logger.info(f"Pre-fetched {len(user_map)} users for group sync lookup.")

            # Track all IDs found in Box
            found_box_group_ids = set()

            # Add Virtual Group IDs to this set so we don't accidentally delete them
            found_box_group_ids.add("PUBLIC")
            found_box_group_ids.add(f"ORG_{self.data_entities_processor.org_id}")

            offset = 0
            limit = 1000

            while True:
                response = await self.data_source.groups_get_groups(limit=limit, offset=offset)

                if not response.success:
                    self.logger.error(f"Failed to fetch groups: {response.error}")
                    self._explain_missing_group_scope(response)
                    self.logger.warning("Skipping removal of deleted groups because the group list from Box is incomplete.")
                    self._mark_read_incomplete(response)
                    return

                data = self._to_dict(response.data)
                groups_data = data.get('entries', [])

                if not groups_data:
                    break

                for group in groups_data:
                    group_id = group.get('id')

                    if group_id:
                        found_box_group_ids.add(group_id)

                    group_name = group.get('name', '')

                    app_user_group = AppUserGroup(
                        app_name=self.connector_name,
                        connector_id=self.connector_id,
                        source_user_group_id=group_id,
                        name=group_name,
                        org_id=self.data_entities_processor.org_id,
                        description=group.get('description')
                    )

                    memberships = await self._get_group_memberships(group_id)
                    if memberships is None:
                        if self._sign_in_refused:
                            return
                        # Saving the group replaces its stored members, so an unread list would remove them all.
                        continue

                    group_member_users = []
                    self._group_members[str(group_id)] = [
                        str(m['user']['id']) for m in memberships if (m.get('user') or {}).get('id')
                    ]

                    for membership in memberships:
                        user_info = membership.get('user', {})
                        email = user_info.get('login')

                        if email:
                            # Lookup user in our pre-fetched map
                            found_user = user_map.get(email.lower())
                            if found_user:
                                group_member_users.append(found_user)

                    # Sync group and memberships using the in-memory list
                    await self.data_entities_processor.on_new_user_groups([(app_user_group, group_member_users)])

                offset += limit

                if len(groups_data) < limit:
                    break

            # Delete Stale Groups
            await self._reconcile_deleted_groups(found_box_group_ids)

            self.logger.info("Box groups sync completed")

        except Exception as e:
            self.logger.error(f"Error syncing Box groups: {error_text(e)}", exc_info=True)
            self._mark_read_incomplete(e)

    async def _get_group_memberships(self, group_id: str) -> list[dict] | None:
        """Every membership of a group, or None when a page of them could not be read."""
        memberships: list[dict] = []
        offset = 0
        limit = 1000
        while True:
            response = await self.data_source.groups_get_group_memberships(
                group_id=group_id, limit=limit, offset=offset
            )
            if not response.success:
                self.logger.warning(f"Failed to fetch members of group {group_id}: {response.error}")
                self._explain_missing_group_scope(response)
                self._mark_read_incomplete(response)
                return None
            data = self._to_dict(response.data)
            entries = data.get('entries', [])
            memberships.extend(entries)
            offset += len(entries)
            if not entries or offset >= data.get('total_count', 0):
                return memberships

    async def _reconcile_deleted_groups(self, active_box_ids: set) -> None:
        """
        Compares Box IDs against DB IDs and deletes stale groups.
        """
        try:
            # 1. Get all groups currently in the DB for this connector
            db_groups = await self.data_entities_processor.get_all_user_groups(
                connector_id=self.connector_id
            )

            # 2. Identify groups in DB that are NOT in the active_box_ids set
            stale_groups = [
                g for g in db_groups
                if g.source_user_group_id not in active_box_ids
            ]

            if not stale_groups:
                self.logger.debug("No stale groups found.")
                return

            self.logger.info(f"Found {len(stale_groups)} stale groups to delete.")

            # 3. Delete
            for group in stale_groups:
                external_id = group.source_user_group_id
                self.logger.debug(f"Deleting stale group: {group.name} ({external_id})")

                # Use existing delete handler
                try:
                    await self.data_entities_processor.on_user_group_deleted(
                        external_group_id=external_id,
                        connector_id=self.connector_id
                    )
                except Exception as e:
                    # The other stale groups are still deleted; this one is found
                    # stale again on the next sync.
                    self.logger.error(f"Failed to delete stale group {group.name} ({external_id}): {error_text(e)}", exc_info=True)

        except Exception as e:
            self.logger.error(f"Error during group reconciliation: {error_text(e)}", exc_info=True)

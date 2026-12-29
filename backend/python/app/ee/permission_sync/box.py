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
from app.utils import error_class
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from app.models.entities import AppUser
    from app.models.permission import Permission
    from app.sources.external.box.box import BoxDataSource

# A group list that leaves out more than this many stored groups at once (a share of them, at least the floor) may be a
# truncated answer, which drops most of them. Box is then asked for each one, and one it no longer has (404) is deleted
# only once two lists in a row leave it out: one run of access kept too long costs less than every member losing it.
GROUPS_GONE_SHARE = 0.25
GROUPS_GONE_FLOOR = 2


class BoxPermissionsMixin:
    """The permission-reading half of ``BoxConnector``."""

    # Set by ``_sync_user_groups``: this is the full sync after which the licence's access limit may go. No access was read
    # under the limit, so a group Box does not show now may still name people who left it since. It is stored without
    # members then: nobody comes in through it until a sync reads it.
    _lifts_limit = False

    async def _copies_no_source_access(self) -> bool:
        """Without a licence key a company-wide connector reads no access from Box. The processor then keeps every
        stored grant and group whatever it is handed (``skips_permission_writes``), so the empty answers below only
        keep the run whole: None is Box's "could not read", which would mark every item as read in part and hold the
        event stream back on every run."""
        return await self.data_entities_processor.skips_permission_writes(self.connector_id)

    def _group_members_unmapped(self, error: Exception) -> None:
        """The stored PipesHub users could not be read, so no group's members are written: the run ends partial."""
        error_class.log_skipped_failure(self.logger, "box.groups.users_read_failed", error, include_error_text=False)
        self._read_complete = False
        self._run_failures.setdefault("group_members", (
            "The stored PipesHub users could not be read, so Box group members were not updated and the stored groups "
            "are kept. The next sync tries again."))

    def _explain_missing_group_scope(self, error: object) -> None:
        if isinstance(error, BoxResponse) and error.status == 403:
            self.logger.error(
                "Box refused to list groups (403), so group access in PipesHub is not being updated. "
                "In the Box Developer Console, turn on the app's 'Manage groups' scope, then have a Box "
                "admin re-authorize the app in the Box Admin Console."
            )
            # The run does not fail: the rest of it synced, and the stored groups are kept with their members.
            self._refused_scope(
                "groups", error, "Manage groups", "to list groups, so " + (
                    "nobody gets access in PipesHub through a Box group until it does" if self._lifts_limit
                    else "group access in PipesHub is not being updated"
                ),
                fails=False,
            )
        elif not self._is_final_answer(error):
            # A failure that may pass ends the run partial: the stored groups are kept, and the changes that need them
            # wait for a run that reads the list.
            self._failed_read("groups", error, "Box's group list could not be read, so group access in PipesHub was "
                              "not updated")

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
            self._lifts_limit = (
                self.data_entities_processor.full_sync_running(self.connector_id) is True
                and await self.data_entities_processor.get_access_limit(self.connector_id) is not None
            )

            try:
                all_users = await self.data_entities_processor.get_all_app_users(
                    connector_id=self.connector_id, raise_on_error=True,
                )
            except Exception as e:
                # Every member would map to no one: saving the groups would take all their members. The read is
                # incomplete, so a full sync's unlink keeps every stored group as it is.
                self._group_members_unmapped(e)
                return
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
                    stored = await self.data_entities_processor.get_all_user_groups(self.connector_id, raise_on_error=True)
                    if self._lifts_limit:
                        await self.data_entities_processor.on_new_user_groups(
                            [(g, []) for g in stored if g.source_user_group_id not in found_box_group_ids]
                        )
                        return
                    # A refusal is Box's settled answer, so the run's coverage stays complete: unless kept, a full sync's
                    # unlink would take every stored group, with the access its members have through it.
                    self.data_entities_processor.note_kept_user_groups(self.connector_id, stored)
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
                    if not isinstance(memberships, list):
                        if self._sign_in_refused:
                            return
                        if self._lifts_limit:
                            await self.data_entities_processor.on_new_user_groups([(app_user_group, [])])
                            continue
                        # Saving the group replaces its stored members, so an unread list would remove them all; kept
                        # as stored, so a full sync's unlink does not take it either.
                        await self.data_entities_processor.note_kept_user_group(self.connector_id, group_id)
                        continue

                    await self._store_group(app_user_group, memberships, user_map)

                offset += limit

                if len(groups_data) < limit:
                    break

            # Delete Stale Groups
            await self._reconcile_deleted_groups(found_box_group_ids, user_map)

            self.logger.info("Box groups sync completed")

        except Exception as e:
            self.logger.error(f"Error syncing Box groups: {error_text(e)}", exc_info=True)
            self._mark_read_incomplete(e)

    async def _store_group(self, group: AppUserGroup, memberships: list[dict], user_map: dict[str, AppUser]) -> None:
        """Store a group with exactly the members Box answered that are linked (``user_map``: by lowercased login)."""
        self._group_members[str(group.source_user_group_id)] = [
            str(m['user']['id']) for m in memberships if (m.get('user') or {}).get('id')
        ]
        group_member_users = []
        for membership in memberships:
            user_info = membership.get('user', {})
            email = user_info.get('login')

            if email:
                # Lookup user in our pre-fetched map
                found_user = user_map.get(email.lower())
                if found_user:
                    group_member_users.append(found_user)

        # Sync group and memberships using the in-memory list
        await self.data_entities_processor.on_new_user_groups([(group, group_member_users)])

    async def _get_group_memberships(self, group_id: str) -> list[dict] | BoxResponse:
        """Every membership of a group, or Box's answer to the page of them that could not be read."""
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
                return response
            data = self._to_dict(response.data)
            entries = data.get('entries', [])
            memberships.extend(entries)
            offset += len(entries)
            if not entries or offset >= data.get('total_count', 0):
                return memberships

    async def _reconcile_deleted_groups(self, active_box_ids: set, user_map: dict[str, AppUser]) -> None:
        """
        Compares Box IDs against DB IDs and deletes stale groups.
        """
        try:
            # 1. Get all groups currently in the DB for this connector
            db_groups = await self.data_entities_processor.get_all_user_groups(
                connector_id=self.connector_id, raise_on_error=True
            )

            # 2. Identify groups in DB that are NOT in the active_box_ids set
            stale_groups = [
                g for g in db_groups
                if g.source_user_group_id not in active_box_ids
            ]

            stale_groups = await self._groups_gone(stale_groups, len(db_groups), user_map)
            if not stale_groups:
                self.logger.debug("No stale groups to delete.")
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
            self._groups_not_compared()

    def _groups_not_compared(self) -> None:
        """The stored groups could not be held against Box's list: none is deleted, and the run ends partial."""
        self._read_complete = False
        self._run_failures.setdefault("groups_not_compared", (
            "The Box groups stored in PipesHub could not be compared with Box's group list, so none was removed and "
            "they keep their members and access. The next sync tries again."))

    def _groups_gone_path(self) -> str:
        return f"/services/connectors/{self.connector_id}/box_groups_gone"

    async def _groups_gone(
        self, missing: list[AppUserGroup], stored: int, user_map: dict[str, AppUser],
    ) -> list[AppUserGroup]:
        """The stored groups Box's list leaves out (``missing``) that may be deleted now: all of a few, but of many at
        once (``GROUPS_GONE_SHARE``) only those Box answers 404 for when asked for each one, and that the list before
        this one left out too. The rest are kept, with the members Box answers now or else those stored (a 403 says the
        app may not see the group, not that it is gone), and the run ends partial and says so. The missing ones are kept
        in KV, so a restart does not delete them on one answer. A store fault deletes none."""
        path = self._groups_gone_path()
        gone: list[AppUserGroup] = []
        kept: list[AppUserGroup] = []
        try:
            before = await self.config_service.get_config(
                path, use_cache=False, keep_in_cache=False, raise_on_error=True,
            )
            if len(missing) <= max(GROUPS_GONE_FLOOR, int(stored * GROUPS_GONE_SHARE)):
                if before is not None:
                    await self.config_service.delete_config(path)
                return missing
            ids = sorted(str(g.source_user_group_id) for g in missing)
            await self.config_service.update_config(path, lambda _current: {"groups": ids}, keep_in_cache=False)
            left_out_before = set((before.get("groups") if isinstance(before, dict) else None) or [])
            for group in missing:
                memberships = await self._get_group_memberships(group.source_user_group_id)
                if self._sign_in_refused:
                    return []
                if isinstance(memberships, list):
                    await self._store_group(group, memberships, user_map)
                left_out_again = str(group.source_user_group_id) in left_out_before
                not_in_box = getattr(memberships, "status", None) == 404
                (gone if left_out_again and not_in_box else kept).append(group)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.groups.gone_check_failed", e, include_error_text=False)
            self._groups_not_compared()
            return []
        if kept:
            self.logger.warning("box.groups.gone_held", extra={"groups": len(kept), "stored_groups": stored})
            self.data_entities_processor.note_kept_user_groups(self.connector_id, kept)
            self._run_failures.setdefault("groups_gone", (
                f"Box's group list no longer shows {len(kept)} of the {stored} stored groups, so they keep their "
                "access for now. The next sync removes each one that is still missing if Box says it no longer exists. "
                "If these groups still exist in Box, check that the Box app can read every group."))
        return gone

# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Drupal Wiki: reading who may see what from Drupal Wiki.

Groups with their members, and the grants a space's access status and member list give. The free
connector keeps listing spaces and syncing pages and calls these methods; without a licence key a
company-wide connector reads none of this (the processor's licence gate), and reads no private
space's member list either (``DrupalWikiConnector._sync_spaces``).
"""

from app.config.constants.arangodb import Connectors
from app.connectors.sources.drupal_wiki.vocabulary import (
    MEMBERS_REFUSED,
    PAGE_SIZE,
    DrupalWikiAuthError,
    DrupalWikiRefusedItemError,
    DrupalWikiSyncError,
    _as_int,
    _listing_over,
)
from app.models.entities import AppUser, AppUserGroup
from app.models.permission import EntityType, Permission, PermissionType
from app.sources.client.drupal_wiki.drupal_wiki import describe_exception
from app.sources.external.drupal_wiki.graphql import (
    DrupalWikiGraphQLError,
    DrupalWikiGraphQLRefusedError,
)


class DrupalWikiPermissionsMixin:
    """The permission-reading half of ``DrupalWikiConnector``."""

    async def _copies_no_source_access(self) -> bool:
        """Without a licence key a company-wide connector reads no access from Drupal Wiki. The processor then
        keeps every stored grant, group and membership whatever is handed to it (``skips_permission_writes``), so
        a space is written with no grants: as a container, not as "nobody may read it", and without the warning
        a space with no members gets."""
        return await self.data_entities_processor.skips_permission_writes(self.connector_id)

    async def _sync_groups(self, users_by_id: dict[str, AppUser]) -> None:
        """Sync every group with its members.

        Membership is replaced wholesale, so a member removed in the wiki loses access
        on the next run. A group the wiki refuses to read while the token still reads the
        wiki is written with no members; any other failed read keeps them. Groups deleted in the wiki are left in place, as Jira's
        connector does: their grants disappear anyway when space permissions are
        rewritten, so a leftover group node grants nothing.
        """
        if await self._copies_no_source_access():
            return
        synced = unmatched = 0
        page, before = 0, None
        while True:
            payload = await self._require_ok(
                await self.data_source.list_groups(page=page, size=PAGE_SIZE), "reading the list of groups"
            )
            content = payload.get("content") or []
            groups_with_members: list[tuple[AppUserGroup, list[AppUser]]] = []
            for group in content:
                group_id = _as_int(group.get("id"))
                if group_id is None:
                    self.logger.warning(
                        "Ignoring a Drupal Wiki group that arrived without an id"
                    )
                    continue
                self._watch.begin(f"group {group_id}")
                try:
                    detail = await self._require_ok(
                        await self.data_source.get_group(group_id), f"reading the members of group {group_id}"
                    )
                except DrupalWikiAuthError:
                    raise
                except DrupalWikiRefusedItemError as e:
                    # Refused while the token still reads the wiki: its members are not known,
                    # so the stored ones go rather than keep reading the spaces it is granted
                    # (fail closed, as for pages and people).
                    self.logger.info("Drupal Wiki: %s; group %s keeps no members", e, group_id)
                    detail = {}
                except Exception as e:
                    # Passing an empty member list here would wipe the group's edges,
                    # so a failed fetch (a 5xx, a timeout) leaves the previous membership in place.
                    self._fail(
                        str(e) if isinstance(e, DrupalWikiSyncError)
                        else f"Could not read the members of group {group_id}: {describe_exception(e)}"
                    )
                    continue

                members = [
                    users_by_id[str(member.get("id"))]
                    for member in (detail.get("members") or [])
                    if str(member.get("id")) in users_by_id
                    and users_by_id[str(member.get("id"))].is_active
                ]
                unmatched += len(detail.get("members") or []) - len(members)
                source = group.get("groupSource")
                groups_with_members.append((
                    AppUserGroup(
                        app_name=Connectors.DRUPAL_WIKI,
                        connector_id=self.connector_id,
                        org_id=self.data_entities_processor.org_id,
                        source_user_group_id=str(group_id),
                        name=group.get("name") or f"Group {group_id}",
                        description=f"source={source}" if source else None,
                    ),
                    members,
                ))

            if groups_with_members:
                await self.data_entities_processor.on_new_user_groups(groups_with_members)
                synced += len(groups_with_members)
            if _listing_over(payload, "the list of groups", before):
                break
            page, before = page + 1, payload

        self.logger.info(
            "Synced %d Drupal Wiki group(s). %d of their members are blocked in the wiki or have no email address, so they "
            "were left out", synced, unmatched,
        )

    async def _protected_space_permissions(self, space_id: int, space_name: str) -> list[Permission] | None:
        """A protected space's members, as the GraphQL member query names them: each enabled
        person (by email) and each group. None when they cannot be read this run (the people
        directory or the query failed): the space is left as it is. A wiki that refuses the
        query gets no grants (fail closed), and the admin is told.

        shortcut: the vendor's pages disagree on who reads a protected space. Node 226 says
        members ("Geschlossen: Der Space ist explizit nur für Mitglieder des Space sichtbar";
        "Fügt man einen Benutzer zu einem Space hinzu, hat er zunächst nur Leserechte"), node
        363 says the Reader role ("Steht der Space-Status auf 'Geschützt', haben nur Nutzer und
        Gruppen mit der Rolle 'Leser' Zugriff auf den Space"), and the member query names every
        role holder without their roles. So a member whose roles leave out Reader is granted
        read here. Narrow it to Reader holders once a documented API names them.
        """
        if self._enabled_emails is None:
            self._fail(
                f"Could not read the list of people from Drupal Wiki, so the protected space "
                f"'{space_name}' was left as it is this time"
            )
            return None
        try:
            members = await self._graphql_read(self.graphql.get_space_members(space_id))
        except DrupalWikiGraphQLRefusedError as e:
            self._report_space_problem(MEMBERS_REFUSED, f"'{space_name}'", str(e))
            return []
        except DrupalWikiGraphQLError as e:
            self._fail(
                f"Could not read who has access to the Drupal Wiki space '{space_name}', so it was "
                f"left as it is this time: {e}"
            )
            return None
        users, groups = (members or {}).get("users"), (members or {}).get("groups")
        if not isinstance(users, list) or not isinstance(groups, list):
            self._fail(f"Drupal Wiki answered the members of the space '{space_name}' without their lists, "
                       "so it was left as it is this time")
            return None
        grants: dict[tuple[str, str], Permission] = {}
        unmatched = 0
        for user in users:
            email = ((user or {}).get("email") or "").strip().lower()
            if email in self._enabled_emails:
                # shortcut: the member's GraphQL id is not documented to be the REST user id users are listed with, so
                # after an address passes to a new account this grant fails closed for the new holder; upgrade once the
                # vendor documents the two ids as one.
                grants.setdefault(("user", email), Permission(
                    external_id=None, email=email, type=PermissionType.READ, entity_type=EntityType.USER,
                ))
            else:
                unmatched += 1
        for group in groups:
            group_id = _as_int((group or {}).get("id"))
            if group_id is not None:
                grants.setdefault(("group", str(group_id)), Permission(
                    external_id=str(group_id), email=None, type=PermissionType.READ, entity_type=EntityType.GROUP,
                ))
        self.logger.info(
            "The protected Drupal Wiki space %s can be read by %d member(s) and %d group(s). %d more members are blocked in "
            "the wiki or have no email address there, so they cannot read it here", self._space_label(space_id),
            sum(1 for kind, _ in grants if kind == "user"), sum(1 for kind, _ in grants if kind == "group"), unmatched,
        )
        return list(grants.values())

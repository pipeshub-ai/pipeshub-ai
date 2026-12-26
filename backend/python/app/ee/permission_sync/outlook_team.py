# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Outlook (Microsoft 365, company-wide): reading who may see what from Microsoft Entra ID.

The members of each Microsoft 365 group, the group's grant on its group mailbox, the Full Access holders of each
user and shared mailbox, and who may read each mail folder through its folder permissions (read from Exchange
Online, since Graph has no mailbox or folder permissions). The free connector keeps
syncing every user's mailbox, granted to its owner (structural: the mailbox is theirs, nothing is read from a
sharing setting), the group mailboxes with their conversations, and the shared mailboxes with their mail; without a
licence key a company-wide connector reads no group members and grants no group or shared mailbox (the processor's
licence gate).
"""

import base64

from kiota_abstractions.base_request_configuration import RequestConfiguration
from msgraph.generated.groups.item.transitive_members.transitive_members_request_builder import (
    TransitiveMembersRequestBuilder,
)
from msgraph.generated.models.group import Group  # type: ignore
from msgraph.generated.models.user import User  # type: ignore

from app.connectors.sources.microsoft.common.exchange_admin import (
    FOLDER_VISIBLE,
    READ_ITEMS,
    ExchangeAdminClient,
    ExchangeFolder,
    Trustee,
)
from app.connectors.sources.microsoft.common.msgraph_client import EmptyGraphAnswer
from app.connectors.sources.microsoft.common.outlook_constants import OutlookAPIFields
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.error_class import error_text

_TRANSLATE_BATCH = 1000
# Outlook opens another person's Inbox on its own ("Open Other User's Folder"); every other folder is reached by
# walking down from the mailbox root, so each folder above it must be visible.
_OPENED_ON_ITS_OWN = frozenset({"Inbox"})
_ROOT = "Root"  # the mailbox's top folder ("Top of Information Store"); a folder with no listed parent is not one
_NAMES_NOBODY = ("NT:S-1-", "S-1-")  # a deleted account's SID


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

    async def _mailbox_access(self, exchange: ExchangeAdminClient, mailbox_id: str) -> tuple[set[str], set[str]]:
        """(Full Access holders, people with a Full Access Deny) of a mailbox, as Entra ids, groups expanded to
        their nested members. A Deny wins over an allow. A failed read raises."""
        access = await exchange.full_access(mailbox_id)
        denied = await self._account_ids(access.denied)
        by_email = {}
        if access.unresolved_denied:
            by_email = {email.lower(): user_id for user_id, email in self._user_email_by_id.items() if email}
        for name in access.unresolved_denied:
            # Someone with no mailbox (Exchange can't look them up); a Deny that names no listed user can't be
            # placed, and leaving it out could let them in through a group or Default.
            if name.lower() not in by_email:
                raise Exception("a Full Access Deny names someone who is neither a recipient nor a listed user")
            denied.add(by_email[name.lower()])
        return await self._account_ids(access.allowed) - denied, denied

    async def _account_ids(self, trustees: tuple[Trustee, ...]) -> set[str]:
        ids: set[str] = set()
        for trustee in trustees:
            if trustee.is_group:
                cache = self.__dict__.setdefault("_member_ids", {})  # read once per sync (reset by run_sync)
                if trustee.object_id not in cache:
                    members = await self._get_group_members(trustee.object_id)
                    cache[trustee.object_id] = {m.id for m in members if getattr(m, "id", None)}
                ids |= cache[trustee.object_id]
            else:
                ids.add(trustee.object_id)
        return ids

    def _delegates(self) -> set[str]:
        """Who may be granted another person's mail: listed users (enabled, not guests) with a mailbox of their
        own, since Outlook opens shared mail only from one. Nobody when the mailbox list couldn't be read."""
        if getattr(self, "_delegate_ids", None) is None:  # worked out once per sync (reset by run_sync)
            with_mailbox = getattr(self, "_user_mailbox_ids", None) or set()
            self._delegate_ids = {user_id for user_id in self._user_email_by_id if user_id in with_mailbox}
        return self._delegate_ids

    def _read_grants(self, ids: set[str]) -> list[Permission]:
        """READ for the delegates among ``ids``; anyone else is not granted."""
        delegates = self._delegates()
        # The Entra id goes with the address: a re-used address takes only a grant naming its current holder.
        return [Permission(email=self._user_email_by_id[i], external_id=i, type=PermissionType.READ, entity_type=EntityType.USER)
                for i in sorted(ids & delegates, key=lambda i: self._user_email_by_id[i])]

    async def _shared_mailbox_grants(self, exchange: ExchangeAdminClient, mailbox_id: str) -> tuple[list[Permission], set[str]]:
        """A shared mailbox's audience: the people Exchange gives Full Access, directly or through a group
        (nested groups included), less anyone with a Full Access Deny, and the denied ids. Send As and Send on
        Behalf read nothing, so they grant nothing. A failed read raises: the caller keeps the stored access."""
        if await self._copies_no_source_access():
            return [], set()
        readers, denied = await self._mailbox_access(exchange, mailbox_id)
        return self._read_grants(readers), denied

    async def _user_mailbox_grants(self, exchange: ExchangeAdminClient | None, user_id: str, email: str) -> tuple[list[Permission], set[str]]:
        """A user's mailbox audience: its owner, and the people with Full Access to it (less any Deny), with the
        denied ids. Without Exchange (or a licence) only the owner. A failed Exchange read raises."""
        owner = [Permission(email=email, external_id=user_id, type=PermissionType.OWNER, entity_type=EntityType.USER)]
        if exchange is None or await self._copies_no_source_access():
            return owner, set()
        readers, denied = await self._mailbox_access(exchange, user_id)
        readers.discard(user_id)
        return owner + [p for p in self._read_grants(readers) if (p.email or "").lower() != email.lower()], denied

    async def _folder_readers(
        self, exchange: ExchangeAdminClient, mailbox_id: str, folder_ids: list[str], denied: set[str],
    ) -> dict[str, dict[str, str] | None]:
        """Who can read each folder's mail in Outlook through the folder's own permissions, by Graph folder id, as
        listed users' emails mapped to their Entra ids, or None for a folder not matched to an Exchange folder
        (Graph could not translate its id, or Exchange did not list it). A failed read raises.

        A person's own entry on a folder wins over their groups' entries, and those over Default. They read a
        folder's mail when they have ReadItems on it and can open it: it is visible to them, and so is each folder
        above it up to the mailbox root, or up to an Inbox, which Outlook opens on its own. Anonymous grants
        nothing. A Full Access Deny wins here too. When an entry names someone who can't be told (a name shared by
        two recipients, a person outside the tenant), the folder grants only its resolved people's own entries:
        that person may be one of the users its groups or Default would otherwise let in.
        """
        if await self._copies_no_source_access() or not folder_ids:
            return {}
        tree = await exchange.folders(mailbox_id)
        entry_of = await self._folder_entry_ids(mailbox_id, folder_ids)

        needed: set[bytes] = set()
        for start in entry_of.values():
            entry = start
            while entry in tree and entry not in needed:
                needed.add(entry)
                entry = tree[entry].parent_entry_id
        rights = {entry: await self._folder_rights(exchange, mailbox_id, tree[entry]) for entry in needed}

        def visible(user_id: str, entry: bytes | None) -> bool:
            seen: set[bytes] = set()
            while entry and entry not in seen:  # a parent loop in odd data reaches no root: not visible
                seen.add(entry)
                folder = tree.get(entry)
                if folder is None or FOLDER_VISIBLE not in rights[entry](user_id):
                    return False
                if folder.folder_type in _OPENED_ON_ITS_OWN or folder.folder_type == _ROOT:
                    return True
                entry = folder.parent_entry_id
            return False

        delegates = self._delegates()
        readers: dict[str, dict[str, str] | None] = {}
        for folder_id in folder_ids:
            entry = entry_of.get(folder_id)
            if entry not in rights:  # not matched to an Exchange folder: unknown, so its stored access is kept
                readers[folder_id] = None
                continue
            candidates = rights[entry].candidates
            candidates = delegates if candidates is None else candidates & delegates
            ids = {u for u in candidates if READ_ITEMS in rights[entry](u) and visible(u, entry)} - denied
            readers[folder_id] = {self._user_email_by_id[u]: u for u in ids}
        return readers

    async def _folder_entry_ids(self, mailbox_id: str, folder_ids: list[str]) -> dict[str, bytes]:
        """Graph folder id -> MAPI entry id. A folder Graph can't translate is left out."""
        entries: dict[str, bytes] = {}
        for i in range(0, len(folder_ids), _TRANSLATE_BATCH):
            response = await self.external_outlook_client.users_translate_exchange_ids(
                mailbox_id, folder_ids[i:i + _TRANSLATE_BATCH],
            )
            if not response.success:
                raise Exception(f"Failed to translate folder ids: {response.error}")
            for result in getattr(response.data, "value", None) or []:
                if result.source_id and result.target_id:
                    entries[result.source_id] = _decode_graph_id(result.target_id)
        return entries

    async def _folder_rights(self, exchange: ExchangeAdminClient, mailbox_id: str, folder: ExchangeFolder) -> "_FolderRights":
        explicit: dict[str, frozenset[str]] = {}
        groups: list[tuple[set[str], frozenset[str]]] = []
        default: frozenset[str] = frozenset()
        unknown = False
        for name, granted in await exchange.folder_permissions(mailbox_id, folder):
            if name == "Default":
                default = granted
            elif name == "Anonymous" or name.startswith(_NAMES_NOBODY):
                continue
            elif (trustee := await exchange.folder_principal(name)) is None:
                unknown = True
            elif trustee.is_group:
                groups.append((await self._account_ids((trustee,)), granted))
            else:
                explicit[trustee.object_id] = granted
        return _FolderRights(explicit, groups, default, unknown=unknown)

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
            self.logger.error(f"Error getting user groups for {user_id}: {error_text(e)}")
            return []


def _decode_graph_id(value: str) -> bytes:
    """Graph writes binary ids as URL-safe base64 whose last character is the count of padding characters."""
    return base64.urlsafe_b64decode(value[:-1] + "=" * int(value[-1]))


class _FolderRights:
    """The ReadItems and FolderVisible rights each person has on one folder."""

    def __init__(
        self, explicit: dict[str, frozenset[str]], groups: list[tuple[set[str], frozenset[str]]],
        default: frozenset[str], *, unknown: bool,
    ) -> None:
        self.explicit, self.groups, self.default, self.unknown = explicit, groups, default, unknown

    @property
    def candidates(self) -> set[str] | None:
        """The people who may have a right here, or None for everyone (Default gives one)."""
        if self.default and not self.unknown:
            return None
        people = set(self.explicit)
        if not self.unknown:
            for members, _ in self.groups:
                people |= members
        return people

    def __call__(self, user_id: str) -> frozenset[str]:
        if user_id in self.explicit:
            return self.explicit[user_id]
        if self.unknown:
            return frozenset()
        in_groups = [granted for members, granted in self.groups if user_id in members]
        return frozenset().union(*in_groups) if in_groups else self.default

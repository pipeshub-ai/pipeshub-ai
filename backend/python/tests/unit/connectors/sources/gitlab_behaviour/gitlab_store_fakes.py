"""In-memory stand-ins for our own databases, as the GitLab connector sees them.

``FakeRecordsDb`` replaces ``DataSourceEntitiesProcessor`` and keeps the
semantics the connector relies on: records and record groups are upserted by
external id, and writing a record group *replaces* its stored permissions
(``on_new_record_groups`` deletes the old permission edges first). A second
sync therefore sees exactly what the first one left behind.
"""

from __future__ import annotations

import copy
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.connectors.core.base.data_processor.source_accounts import account_node_id
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
)
from app.services.graph_db.conditions import holds

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from gitlab_server_fake import FakeGitLab

    from app.models.entities import AppUser, AppUserGroup, Record, RecordGroup
    from app.services.graph_db.conditions import Cond, EdgeSpec

# The collection of each kind's type documents.
DETAILS = {"TICKET": "tickets", "PULL_REQUEST": "prs"}


def principal(permission: Permission) -> str:
    if permission.entity_type == EntityType.USER:
        return str(permission.email)
    return f"group:{permission.external_id}"


def user_key(email: str) -> str:
    """The graph key of the PipesHub user with this address: never their user id."""
    return f"key-{email.lower()}"


class FakeRecordsDb:
    def __init__(self, org_id: str = "org-1") -> None:
        self.org_id = org_id
        self.creators: dict[str, str] = {"creator-1": "owner@example.com"}
        self.org_user_emails: set[str] | None = None
        self.records: dict[str, Record] = {}
        # The type documents of each record by its id. A write adds its kind's and removes none, as on every store.
        self.details: dict[str, set[str]] = {}
        self.record_permissions: dict[str, list[Permission]] = {}
        self.record_groups: dict[str, RecordGroup] = {}
        self.record_group_permissions: dict[str, list[Permission]] = {}
        self.app_users: dict[str, AppUser] = {}
        self.user_groups: dict[str, AppUserGroup] = {}
        self.record_writes: list[list[str]] = []
        self.group_writes: list[list[str]] = []
        self.deleted: list[str] = []
        self.moves: list[tuple[str, str]] = []
        self.retired: list[str] = []
        self.pr_links: dict[str, list[str]] = {}
        self.reindexed: list[Record] = []
        self.fail_lookup_for: set[str] = set()
        self.fail_writes_for: set[str] = set()
        # (creator, source email, source user id) of the creator's link to the token's account, if any.
        self.authenticated_as: tuple[str | None, str, str] | None = None
        # External ids per collection that the full sync in progress wrote or noted as kept.
        self.full_sync_seen: dict[str, set[str]] | None = None
        self.content_updates: list[str] = []
        self.kept: list[str] = []
        self.relinks: list[str] = []
        self.memo: dict = {}
        self.full_sync = False
        # Record types whose graph read fails, and whether the full sync in progress noted a gap.
        self.fail_type_reads: set[str] = set()
        self.full_sync_gap = False
        # One USER_APP_RELATION per PipesHub user (by address), its source id overwritten by a later link.
        self.links: dict[str, str] = {}
        # (user key, source id) of each withdrawn user per call, and whether the call dropped their grants.
        self.withdrawals: list[tuple[list[tuple[str, str]], bool]] = []
        self.fail_link_reads = False
        self.fail_withdrawals = 0
        # Re-judged tickets written through on_updated_record_permissions, and the principal reads the diff made.
        self.permission_rewrites: list[str] = []
        self.permission_adds: list[str] = []
        self.permission_removals: list[str] = []
        self.resolve_calls: list[dict[str, Any]] = []
        # Addresses a lookup that creates nothing does not reach: a user node that names no org.
        self.unreachable_addresses: set[str] = set()
        # An address another GitLab account had before -> the id that holds it now: the processor takes a grant to it only
        # when the grant names that id (``SourceAccounts.holds``).
        self.reused_addresses: dict[str, str] = {}
        # The connector keeps its accounts in the graph: a grant that names an account sits on the account's node.
        self.accounts_in_graph = False
        self.unlicensed = False
        self.fail_identity_reads = False
        # PARENT_CHILD edges (parent record id, child record id), drawn as the processor draws them.
        self.edges: set[tuple[str, str]] = set()

    # ------------------------------------------------------------------ reads

    async def get_user_by_user_id(self, user_id: str, **_: object) -> SimpleNamespace | None:
        if self.fail_identity_reads:
            raise ConnectionError("graph unavailable")
        email = self.creators.get(user_id)
        return SimpleNamespace(id=user_key(email), user_id=user_id, email=email) if email else None

    async def get_app_authenticator_user(self, connector_id: str, created_by: str | None) -> dict[str, Any]:
        """No instance here records authenticatedBy, so the creator authenticated it."""
        if self.fail_identity_reads:
            raise ConnectionError("graph unavailable")
        email = self.creators.get(created_by or "")
        return {"_key": user_key(email), "userId": created_by, "email": email} if email else {}

    async def get_app_user_links(self, connector_id: str) -> list[SimpleNamespace]:
        if self.fail_link_reads:
            raise ConnectionError("graph unavailable")
        return [SimpleNamespace(id=user_key(email), source_user_id=sid, email=email) for email, sid in self.links.items()]

    async def withdraw_app_user_access(self, connector_id: str, users: list[Any], *, drop_grants: bool = False) -> None:
        if await self.skips_permission_writes(connector_id):
            return
        if self.fail_withdrawals:
            self.fail_withdrawals -= 1
            raise ConnectionError("graph unavailable")
        self.withdrawals.append(([(u.id, u.source_user_id) for u in users], drop_grants))
        for u in users:
            email = next((e for e in self.links if user_key(e) == u.id), None)
            if email is None:
                continue
            del self.links[email]
            for sid in [sid for sid, a in self.app_users.items() if a.email.lower() == email]:
                del self.app_users[sid]
            if drop_grants:
                for store in (self.record_permissions, self.record_group_permissions):
                    for key, permissions in store.items():
                        store[key] = [p for p in permissions if not (
                            p.entity_type == EntityType.USER and str(p.email).lower() == email)]

    def withdrawn_ids(self, *, drop_grants: bool | None = None) -> list[str]:
        """The source ids every withdrawal so far named, in order."""
        return [sid for users, dropped in self.withdrawals for _, sid in users
                if drop_grants is None or dropped == drop_grants]

    def can_read(self, email: str, external_record_id: str) -> bool:
        """A grant reaches a PipesHub user only through their link to the connector."""
        return email in self.links and email in self.access(external_record_id)

    async def _resolve_principal(
        self, email: str, tx_store: object, create_if_missing: bool = True,
        *, account: tuple[str | None, str | None] | None = None,
    ) -> tuple[str, str] | None:
        self.resolve_calls.append({"email": email, "create_if_missing": create_if_missing, "account": account})
        if not create_if_missing and email.lower() in self.unreachable_addresses:
            return None
        if account and not self._holds(email, account[1]):
            return None
        return user_key(email), "users"

    def _holds(self, email: str, gitlab_id: str | None) -> bool:
        return self.reused_addresses.get(email.lower(), gitlab_id) == gitlab_id

    def _written(self, permissions: list[Permission]) -> list[Permission]:
        return [p for p in permissions if p.entity_type != EntityType.USER or self._holds(str(p.email), p.external_id)]

    async def add_record_permissions(self, record: Record, permissions: list[Permission]) -> None:
        if await self.skips_permission_writes(record.connector_id):
            return
        self.permission_adds.append(record.external_record_id)
        stored = self.record_permissions.setdefault(record.external_record_id, [])
        held = {principal(p) for p in stored}
        stored.extend(p for p in self._written(permissions) if principal(p) not in held)

    async def remove_record_permissions(self, record: Record, principals: list[str]) -> None:
        if await self.skips_permission_writes(record.connector_id):
            return
        self.permission_removals.append(record.external_record_id)

        def node(p: Permission) -> str:
            if p.entity_type == EntityType.USER:
                return self.user_node(p, record.connector_id)
            group = self.user_groups.get(str(p.external_id))
            return f"groups/{group.id}" if group else f"groups/missing-{p.external_id}"

        key = record.external_record_id
        self.record_permissions[key] = [p for p in self.record_permissions.get(key, []) if node(p) not in principals]

    def user_node(self, permission: Permission, connector_id: str) -> str:
        if self.accounts_in_graph and permission.external_id:
            return f"sourceAccounts/{account_node_id(self.org_id, connector_id, permission.external_id)}"
        return f"users/{user_key(str(permission.email))}"

    async def on_updated_record_permissions(self, record: Record, permissions: list[Permission]) -> None:
        if await self.skips_permission_writes(record.connector_id):
            return
        self.permission_rewrites.append(record.external_record_id)
        self.record_permissions[record.external_record_id] = self._written(permissions)

    async def link_authenticator_to_source_user(
        self, connector_id: str, created_by: str | None, email: str | None, source_user_id: str | None,
        app_name: object, *, presence: object, listing: object = None,
    ) -> object:
        """The processor's link decision, reduced to what these tests read: a creator the listing shows has no
        link; any other is linked to the account the token signs in as, when its email and id are known."""
        from app.connectors.core.base.connector.source_user_listing import Presence
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            AuthenticatorLink,
            AuthenticatorLinkResult,
        )

        if listing is not None:
            # As the processor: what the listing shows about the authenticator it resolves decides.
            presence = listing.presence(self.creators.get(created_by or ""))
        before = self.authenticated_as
        if presence is Presence.PRESENT:
            self.authenticated_as = None
        elif email and source_user_id and email != self.creators.get(created_by or ""):
            self.authenticated_as = (created_by, email, source_user_id)
        if self.authenticated_as == before:
            return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED)
        if self.authenticated_as is None:
            return AuthenticatorLinkResult(AuthenticatorLink.UNLINKED)
        return AuthenticatorLinkResult(AuthenticatorLink.LINKED, created_by, email)

    async def get_record_by_external_id(
        self, connector_id: str, external_record_id: str, *, raise_on_error: bool = False,
    ) -> Record | None:
        """A base Record, as both graph stores rebuild it: no subclass fields."""
        from app.models.entities import Record

        if external_record_id in self.fail_lookup_for:
            raise RuntimeError(f"database unavailable for {external_record_id}")

        stored = self.records.get(external_record_id)
        return None if stored is None else Record.model_validate(stored.model_dump(include=set(Record.model_fields)))

    async def get_records_by_external_ids(self, connector_id: str, external_record_ids: list[str]) -> dict[str, Record]:
        found = {ext: await self.get_record_by_external_id(connector_id, ext) for ext in dict.fromkeys(external_record_ids)}
        return {ext: record for ext, record in found.items() if record is not None}

    async def get_records_by_parent(self, connector_id: str, parent_external_record_id: str, **_: object) -> list[Record]:
        # Live children only, as the graph stores return them by default.
        return [r for r in self.records.values()
                if r.parent_external_record_id == parent_external_record_id and is_live_record(r)]

    async def get_record_path(self, record_id: str) -> str | None:
        record = self.record_by_id(record_id)
        return getattr(record, "file_path", None) if record else None

    async def get_user_by_source_id(
        self, source_user_id: str, connector_id: str, **_: object,
    ) -> SimpleNamespace | None:
        user = self.app_users.get(source_user_id)
        if user is None or (self.org_user_emails is not None and user.email not in self.org_user_emails):
            return None
        return SimpleNamespace(id=user.id, email=user.email)

    async def get_user_group_by_external_id(
        self, connector_id: str, external_id: str, **_: object,
    ) -> AppUserGroup | None:
        return self.user_groups.get(external_id)

    async def get_record_group_by_external_id(self, connector_id: str, external_id: str) -> RecordGroup | None:
        return self.record_groups.get(external_id)

    async def has_stored_permissions(
        self, entity: str, connector_id: str, external_id: str, *, keep: bool = False, **_: object,
    ) -> bool:
        stored = self.record_group_permissions.get(external_id)
        if stored and keep:
            self._saw("recordGroups", external_id)
            for permission in stored:
                if permission.entity_type == EntityType.GROUP:
                    self._saw("groups", permission.external_id)
        return bool(stored)

    async def skips_permission_writes(self, connector_id: str | None) -> bool:
        return self.unlicensed

    # ------------------------------------------------------------------ writes

    async def on_new_records(self, records_with_permissions: list[tuple[Record, list[Permission]]]) -> None:
        doomed = self.fail_writes_for & {r.external_record_id for r, _ in records_with_permissions}
        if doomed:
            self.fail_writes_for -= doomed
            raise RuntimeError(f"records write failed for {sorted(doomed)}")
        self.record_writes.append([r.external_record_id for r, _ in records_with_permissions])
        for record, permissions in records_with_permissions:
            existing = self.records.get(record.external_record_id)
            if existing is not None:
                record.id = existing.id
                if record.source_created_at is None:
                    record.source_created_at = existing.source_created_at
                if record.source_updated_at is None:
                    record.source_updated_at = existing.source_updated_at
            self.records[record.external_record_id] = record
            self.details.setdefault(record.id, set()).add(DETAILS.get(str(getattr(record.record_type, "value", record.record_type)), "files"))
            self._draw_parent_edge(record, existing)
            self._write_permissions(record, permissions or [], existing is not None)
            self._saw("records", record.external_record_id)
            self._saw("recordGroups", record.external_record_group_id)
            if record.parent_external_record_id in self.records:
                self._saw("records", record.parent_external_record_id)

    async def on_new_record_groups(self, groups: list[tuple[RecordGroup, list[Permission]]]) -> None:
        self.group_writes.append([g.external_group_id for g, _ in groups])
        for group, permissions in groups:
            existing = self.record_groups.get(group.external_group_id)
            group.id = existing.id if existing else str(uuid.uuid4())
            self.record_groups[group.external_group_id] = group
            # As the processor: None means the grants could not be read, so the stored ones stay.
            if permissions is not None or group.external_group_id not in self.record_group_permissions:
                self.record_group_permissions[group.external_group_id] = list(permissions or [])
            self._saw("recordGroups", group.external_group_id)
            if group.parent_external_group_id in self.record_groups:
                self._saw("recordGroups", group.parent_external_group_id)

    async def on_new_app_users(self, users: list[AppUser]) -> None:
        for user in users:
            self.app_users[user.source_user_id] = user
            self.links[user.email.lower()] = user.source_user_id

    async def on_new_user_groups(self, groups: list[tuple[AppUserGroup, list[Any]]]) -> None:
        for group, _members in groups:
            self.user_groups[group.source_user_group_id] = group
            self._saw("groups", group.source_user_group_id)

    async def migrate_group_to_user_by_external_id(self, group_external_id: str, user_email: str, connector_id: str) -> None:
        if self.user_groups.pop(group_external_id, None) is None:
            return
        replacement = Permission(email=user_email, type=PermissionType.OWNER, entity_type=EntityType.USER)
        for store in (self.record_group_permissions, self.record_permissions):
            for key, permissions in store.items():
                store[key] = [
                    replacement if p.entity_type == EntityType.GROUP and p.external_id == group_external_id else p
                    for p in permissions
                ]

    async def on_record_content_update(
        self, record: Record, permissions: list[Permission] | None = None, *, content_changed: bool = True,
    ) -> None:
        if not content_changed:
            self.relinks.append(record.external_record_id)
        else:
            self.content_updates.append(record.external_record_id)
        self._saw("records", record.external_record_id)
        self.records[record.external_record_id] = record
        if permissions is not None:
            self._write_permissions(record, permissions, True)

    def _write_permissions(self, record: Record, permissions: list[Permission], existing: bool) -> None:
        """A record that only adds keeps its stored grants (the processor's ``adds_permissions``); any other write
        replaces them."""
        key = record.external_record_id
        permissions = self._written(permissions)
        if existing and getattr(record, "adds_permissions", False) and not getattr(record, "rewrite_permissions", False):
            stored = list(self.record_permissions.get(key, []))
            self.record_permissions[key] = stored + [p for p in permissions if p not in stored]
        else:
            self.record_permissions[key] = permissions

    def full_sync_running(self, connector_id: str) -> bool:
        return self.full_sync or self.full_sync_seen is not None

    def full_sync_memo(self, connector_id: str) -> dict | None:
        return self.memo if self.full_sync_running(connector_id) else None

    async def get_records_by_record_type(self, connector_id: str, record_type: object) -> list[Record]:
        if str(getattr(record_type, "value", record_type)) in self.fail_type_reads:
            raise ConnectionError("graph unavailable")
        return [r for r in self.records.values() if r.record_type == record_type]

    async def get_typed_records_by_ids(self, record_ids: list[str], *, raise_on_error: bool = False) -> dict[str, Record]:
        found = {r.id: r for r in self.records.values() if r.id in set(record_ids)}
        if self.fail_lookup_for & {r.external_record_id for r in found.values()}:
            raise RuntimeError("database unavailable")
        return found

    def _draw_parent_edge(self, record: Record, existing: Record | None) -> None:
        """As the processor: a parent edge goes when the parent id changed (a move always redraws it), and
        one is drawn from whatever record holds the parent id now."""
        if existing is not None and existing.parent_external_record_id != record.parent_external_record_id:
            self.edges = {e for e in self.edges if e[1] != record.id}
        parent = self.records.get(record.parent_external_record_id or "")
        if parent is not None:
            self.edges.add((parent.id, record.id))

    def parent_keys(self, external_record_id: str) -> set[str]:
        record = self.records[external_record_id]
        return {p for p, child in self.edges if child == record.id}

    async def get_typed_record_by_external_id(
        self, connector_id: str, external_record_id: str, *, raise_on_error: bool = False,
    ) -> Record | None:
        if external_record_id in self.fail_lookup_for:
            raise RuntimeError(f"database unavailable for {external_record_id}")
        return self.records.get(external_record_id)

    async def on_record_deleted(self, record_id: str, **_: object) -> None:
        for ext_id, record in list(self.records.items()):
            if record.id == record_id:
                del self.records[ext_id]
                self.record_permissions.pop(ext_id, None)
        self.edges = {e for e in self.edges if record_id not in e}
        self.deleted.append(record_id)

    async def on_records_deleted_cascade(
        self, record_ids: list[str], connector_id: str, cascade_children: bool = True, **_: object,
    ) -> dict[str, Any]:
        """The batch delete: each record as ``on_record_deleted`` removes it, and its children unless ``cascade_children=False``."""
        for record_id in record_ids:
            children = [child for parent, child in sorted(self.edges) if parent == record_id] if cascade_children else []
            await self.on_record_deleted(record_id)
            for child in children:
                await self.on_record_deleted(child)
        return {"success": True, "deleted_records": [{"record_id": r} for r in record_ids], "failed_records": []}

    async def on_record_group_deleted(self, external_group_id: str, connector_id: str, **_: object) -> bool:
        """The group, the groups below it, and every record in any of them."""
        doomed = {external_group_id}
        doomed |= {g for g, group in self.record_groups.items() if group.parent_external_group_id == external_group_id}
        for record in list(self.records.values()):
            if record.external_record_group_id in doomed:
                await self.on_record_deleted(record.id)
        for group_id in doomed:
            self.record_groups.pop(group_id, None)
            self.record_group_permissions.pop(group_id, None)
        return True

    async def on_records_moved(self, moves: list[tuple[str, Record, list[Permission]]]) -> None:
        for old_external_id, new_record, permissions in moves:
            existing = self.records.get(old_external_id)
            if existing is not None and not is_live_record(existing):
                continue  # as the processor: a record in the trash is not moved
            self.records.pop(old_external_id, None)
            self.record_permissions.pop(old_external_id, None)
            holder = self.records.get(new_record.external_record_id)
            if holder is not None and existing is not None and holder.id != existing.id and is_live_record(holder):
                self.retired.append(holder.id)  # the processor retires a live duplicate on the new id
                # and hands its children to the moved record
                self.edges = {(existing.id if p == holder.id else p, c) for p, c in self.edges if c != holder.id}
            if existing is not None:
                self.edges = {e for e in self.edges if e[1] != existing.id}
                new_record.id = existing.id
                new_record.source_created_at = new_record.source_created_at or existing.source_created_at
                new_record.source_updated_at = new_record.source_updated_at or existing.source_updated_at
            self.records[new_record.external_record_id] = new_record
            self._draw_parent_edge(new_record, None)
            self.record_permissions[new_record.external_record_id] = list(permissions or [])
            self.moves.append((old_external_id, new_record.external_record_id))
            self._saw("records", new_record.external_record_id)

    async def on_pr_file_changes(self, pr: Record, changes: list[Any], code_external_id: Any) -> Any:  # noqa: ANN401
        """The MODIFIES links of a merge request: the changed files that have a live code record under the id."""
        from app.connectors.core.base.data_processor.pr_links import Linked

        ids = [code_external_id(change.path) for change in changes]
        found = [i for i in ids if i in self.records and is_live_record(self.records[i])]
        self.pr_links[pr.external_record_id] = found
        return Linked(written=len(found), unmatched=len(ids) - len(found))

    async def reindex_existing_records(self, records: list[Record], **_: object) -> None:
        self.reindexed.extend(records)

    # ------------------------------------------------------------------ full sync tracking

    def begin_full_sync(self) -> None:
        self.full_sync_seen = {"records": set(), "recordGroups": set(), "groups": set()}
        self.memo = {}
        self.full_sync_gap = False

    def note_full_sync_gap(self, connector_id: str) -> None:
        if self.full_sync_running(connector_id):
            self.full_sync_gap = True

    def _saw(self, collection: str, external_id: str | None) -> None:
        if self.full_sync_seen is not None and external_id:
            self.full_sync_seen[collection].add(str(external_id))

    def note_kept_records(self, connector_id: str, record_ids: list[str], *, access_read: bool = False) -> None:
        self.kept.extend(record_ids)
        for record_id in record_ids:
            record = self.record_by_id(record_id)
            if record is not None:
                self._saw("records", record.external_record_id)

    def note_kept_user_groups(self, connector_id: str, groups: list[AppUserGroup], *, access_read: bool = False) -> None:
        for group in groups:
            self._saw("groups", group.source_user_group_id)

    async def note_kept_user_group(self, connector_id: str, external_group_id: str, *, access_read: bool = False) -> None:
        if external_group_id in self.user_groups:
            self._saw("groups", external_group_id)

    async def note_kept_record_group(self, connector_id: str, external_group_id: str) -> None:
        if external_group_id in self.record_groups:
            self._saw("recordGroups", external_group_id)

    def missed_by_full_sync(self) -> dict[str, set[str]]:
        """The stored nodes the full sync begun with ``begin_full_sync`` neither wrote nor kept:
        what ``run_sync_task`` unlinks after it, by external id."""
        seen = self.full_sync_seen or {}
        stored = {"records": set(self.records), "recordGroups": set(self.record_groups), "groups": set(self.user_groups)}
        if not any(seen.values()) or self.full_sync_gap:
            # As the runner: a sync that wrote nothing, or noted a gap (``note_full_sync_gap``), unlinks nothing.
            return {collection: set() for collection in stored}
        return {collection: ids - seen.get(collection, set()) for collection, ids in stored.items()}

    # ------------------------------------------------------------------ queries for assertions

    def record_by_id(self, record_id: str) -> Record | None:
        return next((r for r in self.records.values() if r.id == record_id), None)

    def by_type(self, record_type: str) -> dict[str, Record]:
        return {k: r for k, r in self.records.items() if str(getattr(r.record_type, "value", r.record_type)) == record_type}

    def group_access(self, external_group_id: str) -> set[str]:
        return {principal(p) for p in self.record_group_permissions.get(external_group_id, [])}

    def access(self, external_record_id: str) -> set[str]:
        """Principals who can open a record: its own grants plus its group's, when it inherits."""
        record = self.records[external_record_id]
        who = {principal(p) for p in self.record_permissions.get(external_record_id, [])}
        if record.inherit_permissions and record.external_record_group_id:
            who |= self.group_access(record.external_record_group_id)
        return who


class FakeCheckpointStore:
    """The connector's ``record_sync_point``: checkpoint dicts by key."""

    def __init__(self) -> None:
        self.points: dict[str, dict[str, Any]] = {}
        self.writes: list[tuple[str, dict[str, Any]]] = []

    async def read_sync_point(self, key: str) -> dict[str, Any] | None:
        point = self.points.get(key)
        return dict(point) if point else None

    async def update_sync_point(self, key: str, data: dict[str, Any], **_: object) -> None:
        # As Neo4j: a property is a primitive or a list of them, never a map.
        assert not [k for k, v in data.items() if isinstance(v, dict)], f"Neo4j stores no map in a sync point: {data}"
        self.writes.append((key, dict(data)))
        # Fields merge into the stored point and None removes one, as on every store.
        self.points[key] = {k: v for k, v in {**self.points.get(key, {}), **data}.items() if v is not None}

    async def create_sync_point_if_absent(self, key: str, data: dict[str, Any]) -> bool:
        if await self.read_sync_point(key):
            return False
        await self.update_sync_point(key, data)
        return True

    async def update_sync_point_if(self, key: str, expected: dict[str, Any], data: dict[str, Any]) -> bool:
        """Compare-and-set as the stores do it: nothing is written for a missing point or a field that differs
        (``None`` matches a missing field); a ``None`` in ``data`` removes that field."""
        point = self.points.get(key)
        if point is None or any(point.get(k) != v for k, v in expected.items()):
            return False
        self.writes.append((key, dict(data)))
        merged = {**point, **{k: v for k, v in data.items() if v is not None}}
        for k, v in data.items():
            if v is None:
                merged.pop(k, None)
        self.points[key] = merged
        return True

    async def delete_sync_point(self, key: str) -> None:
        self.points.pop(key, None)

    def issues_checkpoint(self, project_id: int) -> int | None:
        return (self.points.get(f"GITLAB/{project_id}-work-items/") or {}).get("last_sync_time")

    def mrs_checkpoint(self, project_id: int) -> int | None:
        return (self.points.get(f"GITLAB/{project_id}-merge-requests/") or {}).get("last_sync_time")

    def code_checkpoint(self, project_id: int) -> str | None:
        return (self.points.get(f"GITLAB/{project_id}-code-repository/") or {}).get("last_commit_sha")


class FakeDataStore:
    """The graph queries the post-sync timestamp backfill makes, answered from ``FakeRecordsDb``."""

    def __init__(self, db: FakeRecordsDb) -> None:
        self.db = db
        db.data_store_provider = self
        self.graph_provider = self
        self.fail_reads = False
        self.edge_reads = 0

    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> AsyncIterator[FakeDataStore]:
        yield self

    async def execute_in_transaction(self, func, *args, **kwargs) -> object:
        async with self.transaction() as tx_store:
            return await func(tx_store, *args, **kwargs)

    async def get_nodes_by_filters(
        self, collection: str, filters: dict[str, Any], return_fields: list[str] | None = None,
        *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        """Every stored node matching all the filters, as the graph stores answer them."""
        if self.fail_reads:
            raise ConnectionError("graph unavailable")
        if collection == "recordGroups":
            nodes = [{"id": g.id, "connectorId": g.connector_id, "externalGroupId": g.external_group_id,
                      "groupName": g.name, "isDeletedAtSource": bool(g.is_deleted_at_source),
                      } for g in self.db.record_groups.values()]
        elif collection == "codeFiles":
            # A code file's own document: its stored path, under the group its record belongs to.
            groups = {ext: g.id for ext, g in self.db.record_groups.items()}
            nodes = [{"id": r.id, "connectorId": r.connector_id, "recordGroupId": groups.get(r.external_record_group_id),
                      "filePath": r.file_path} for r in self.db.records.values() if getattr(r, "file_path", None) is not None]
        else:
            nodes = [{"id": r.id, "connectorId": r.connector_id, "externalRecordId": r.external_record_id,
                      "externalGroupId": r.external_record_group_id, "webUrl": r.weburl,
                      "recordName": r.record_name, "externalParentId": r.parent_external_record_id,
                      "isDeleted": bool(getattr(r, "is_deleted", False)),
                      "recordType": str(getattr(r.record_type, "value", r.record_type)),
                      "sourceCreatedAtTimestamp": r.source_created_at,
                      "sourceLastModifiedTimestamp": r.source_updated_at,
                      "deleteSource": None} for r in self.db.records.values()]   # removal drops the row
        found = [n for n in nodes if all(n.get(k) == v for k, v in filters.items())]
        if return_fields:
            # `_key` is the node's id, as both graph stores answer it.
            found = [{f: n.get("id" if f == "_key" else f) for f in return_fields} for n in found]
        return found

    async def get_record_group_by_external_id(self, connector_id: str, external_id: str) -> RecordGroup | None:
        return await self.db.get_record_group_by_external_id(connector_id, external_id)

    async def get_records_by_external_ids(
        self, connector_id: str, external_ids: list[str], visibility: RecordVisibility = RecordVisibility.ALL,
    ) -> dict[str, Record]:
        if self.fail_reads:
            raise ConnectionError("graph unavailable")
        found = await self.db.get_records_by_external_ids(connector_id, external_ids)
        return {ext: r for ext, r in found.items() if visibility is not RecordVisibility.LIVE or is_live_record(r)}

    async def get_nodes_by_field_in(
        self, collection: str, field: str, values: list[Any], return_fields: list[str] | None = None,
        *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        wanted = set(values)
        if collection in DETAILS.values():
            # Type documents by key. A ticket's hold the author and assignee ids the issue write stored.
            assert field == "_key"
            return [{"_key": r.id, "reporter_source_id": getattr(r, "reporter_source_id", None),
                     "assignee_source_id": list(getattr(r, "assignee_source_id", None) or [])}
                    for r in self.db.records.values() if r.id in wanted and collection in self.db.details.get(r.id, ())]
        found = [n for n in await self.get_nodes_by_filters(collection, {}, None) if n.get(field) in wanted]
        if return_fields:
            found = [{f: n.get("id" if f == "_key" else f) for f in return_fields} for n in found]
        return found

    async def get_documents_paginated(
        self, collection: str, skip: int = 0, limit: int = 50, filters: dict[str, Any] | None = None, sort_field: str | None = None,
        *, after_key: str | None = None, return_fields: list[str] | None = None, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        assert sort_field == "_key" and not skip
        nodes = sorted(await self.get_nodes_by_filters(collection, filters or {}), key=lambda n: n["id"])
        page = [n for n in nodes if after_key is None or n["id"] > after_key][:limit]
        return [{f: n.get("id" if f == "_key" else f) for f in return_fields or n} for n in page]

    async def update_nodes_if(
        self, collection: str, updates_by_key: dict[str, dict[str, Any]], conditions: list[Cond],
    ) -> list[str]:
        nodes = {n["id"]: n for n in await self.get_nodes_by_filters(collection, {})}
        written = [key for key in updates_by_key if key in nodes and all(holds(c, nodes[key]) for c in conditions)]
        for key in written:
            record = self.db.record_by_id(key)
            for name, value in updates_by_key[key].items():
                if name == "externalParentId":
                    record.parent_external_record_id = value
                    continue
                assert name == "externalRecordId"
                for by_key in (self.db.records, self.db.record_permissions):
                    if record.external_record_id in by_key:
                        by_key[value] = by_key.pop(record.external_record_id)
                record.external_record_id = value
        return written

    async def keys_with_edges(self, collection: str, keys: list[str], *, match: tuple[EdgeSpec, ...]) -> set[str]:
        """Those of the records with a permission of their own."""
        assert collection == "records" and [(m.collection, m.direction) for m in match] == [("permission", "in")]
        return {r.id for ext, r in self.db.records.items() if r.id in keys and self.db.record_permissions.get(ext)}

    async def get_edges_to_node(self, node_id: str, edge_collection: str, *, raise_on_error: bool = False) -> list[dict]:
        """A record's own permission edges, their ends named as Neo4j names them (no ``_from``)."""
        assert edge_collection == "permission"
        if self.fail_reads:
            raise ConnectionError("graph unavailable")
        self.edge_reads += 1
        record = self.db.record_by_id(node_id.split("/", 1)[1])
        edges = []
        for p in self.db.record_permissions.get(record.external_record_id, []) if record else []:
            if p.entity_type == EntityType.USER:
                source = self.db.user_node(p, record.connector_id)
            elif p.entity_type == EntityType.GROUP:
                group = self.db.user_groups.get(str(p.external_id))
                source = f"groups/{group.id}" if group else f"groups/missing-{p.external_id}"
            else:
                source = f"organizations/{self.db.org_id}"
            collection, key = source.split("/", 1)
            edges.append({"from_collection": collection, "from_id": key, "to_collection": "records",
                          "to_id": node_id.split("/", 1)[1], "role": p.type.value, "type": p.entity_type.value})
        return edges

    async def get_user_group_by_external_id(
        self, connector_id: str, external_id: str, **_: object,
    ) -> AppUserGroup | None:
        return self.db.user_groups.get(external_id)

    async def get_record_by_key(self, key: str, *, raise_on_error: bool = False) -> dict[str, Any] | None:
        r = self.db.record_by_id(key)
        if r is None:
            return None
        return {"id": r.id, "_key": r.id, "externalRecordId": r.external_record_id, "webUrl": r.weburl,
                "isDeleted": bool(getattr(r, "is_deleted", False)), "deleteSource": None}

    async def batch_update_nodes(self, patches: list[dict[str, Any]], collection: str) -> None:
        for patch in patches:
            record = self.db.record_by_id(patch["id"])
            if record is None:
                continue
            if "sourceCreatedAtTimestamp" in patch:
                record.source_created_at = patch["sourceCreatedAtTimestamp"]
            if "sourceLastModifiedTimestamp" in patch:
                record.source_updated_at = patch["sourceLastModifiedTimestamp"]
            if "externalParentId" in patch:
                record.parent_external_record_id = patch["externalParentId"]


class FakeConfigService:
    """etcd, reduced to the one key per connector the GitLab connector reads."""

    def __init__(self, configs: dict[str, dict[str, Any]]) -> None:
        self.configs = configs
        self.fail_lists = False
        self.fail_paths: set[str] = set()
        # How many compare-and-sets lose to another writer, who writes ``rival`` (by key) first.
        self.lose_cas = 0
        self.rival: dict[str, Any] = {}

    async def get_config(self, path: str, *_: object, **__: object) -> dict[str, Any] | None:
        if path in self.fail_paths:
            raise ConnectionError("config store unavailable")
        config = self.configs.get(path)
        return copy.deepcopy(config)

    async def create_config_if_absent(self, path: str, value: Any, **_: object) -> bool:  # noqa: ANN401
        if path in self.configs:
            return False
        self.configs[path] = copy.deepcopy(value)
        return True

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        if self.fail_lists:
            raise ConnectionError("config store unavailable")
        return [k for k in self.configs if k.startswith(directory)]

    async def set_config(self, path: str, value: Any, **_: object) -> bool:  # noqa: ANN401
        self.configs[path] = copy.deepcopy(value)
        return True

    async def compare_and_set_config(self, path: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
        if path in self.fail_paths:
            raise ConnectionError("config store unavailable")
        if self.lose_cas:
            self.lose_cas -= 1
            self.configs[path] = copy.deepcopy(self.rival.get(path, self.configs.get(path)))
            return False
        if self.configs.get(path) != expected:
            return False
        self.configs[path] = copy.deepcopy(new)
        return True


class FakeTokenRefresher:
    """Stands in for ``TokenRefreshService``: rotates the stored OAuth token and tells GitLab about it."""

    def __init__(self, config_service: FakeConfigService, config_path: str, server: FakeGitLab, new_token: str) -> None:
        self.config_service = config_service
        self.config_path = config_path
        self.server = server
        self.new_token = new_token
        self.calls: list[tuple[str, str, str]] = []

    async def refresh_now(self, connector_id: str, connector_type: str, refresh_token: str, **_: object) -> None:
        self.calls.append((connector_id, connector_type, refresh_token))
        self.server.valid_tokens.add(self.new_token)
        creds = self.config_service.configs[self.config_path].setdefault("credentials", {})
        creds["access_token"] = self.new_token
        creds["refresh_token"] = f"refresh-after-{len(self.calls)}"


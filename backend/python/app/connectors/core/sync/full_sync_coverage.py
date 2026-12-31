"""What one full sync re-read, so the links it did not re-read can be removed after it.

A full sync used to delete every sync edge of the connector before it started and
re-link each node as it re-read it. A sync cut off partway left everything it had
not reached yet unlinked. Now nothing is deleted up front: the processor notes
each node the sync writes, and only once the sync has run to the end are the
nodes it never wrote unlinked (``IGraphDBProvider.unlink_nodes_missed_by_full_sync``).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.services.graph_db.common.full_sync_unlink import TRACKED_COLLECTIONS


@dataclass(frozen=True)
class FullSyncCoverage:
    """How much of the source a full sync that returned normally actually read.

    ``complete``: False when the connector skipped part of the source after an
    error it chose not to raise (a channel whose history failed, say). Nothing is
    unlinked then, as for a sync that was cut off.

    ``window_start_ms``: the sync reads only items created at or after this time
    (a "sync messages from" filter). A record created before it that the sync did
    not see is outside the window, not gone, so it keeps its links. ``None``
    means the sync reads everything, so whatever it did not see is gone.

    ``windowed_group_types``: record group types that the window applies to as
    well (a Slack thread, which is read only when its first message is inside
    the window). A group of another type is always read, so an unseen one is gone.

    ``lists_everything``: False for a source that only ever shows part of what it
    holds (an RSS feed lists only its latest entries). A node the sync did not see
    may still be there, so nothing is unlinked; a retry would see no more, so none
    is owed. Overrides ``complete``, except that a complete run still gives each
    group whose members it read exactly those members.

    ``read_failed``: whether an error left part of the source unread. ``None``
    means ``not complete``. Set it when a quick sync is not ``complete`` by design
    (it reads a list of changes): such a run must not be shown as incomplete.
    True in a ``complete`` full sync: what is stored of the unread part was noted as
    kept, so the rest is unlinked, and the run is still not shown as a success.
    """

    complete: bool = True
    window_start_ms: int | None = None
    windowed_group_types: frozenset[str] = frozenset()
    lists_everything: bool = True
    read_failed: bool | None = None


#: Not a collection: the records whose permission edges this full sync has
#: already rewritten from a list the connector fetched. Kept apart from the seen
#: records, since a metadata or content update sees a record without saying
#: anything about who may read it.
PERMISSIONS_REWRITTEN = "permissionsRewritten"

#: Not a collection: one member a user group gained through a single membership
#: write (ServiceNow's organisational groups). The node id is the tuple
#: ``(group_external_id, user_id, user_source_id, email)``.
GROUP_MEMBERSHIP = "groupMembership"

#: Not a collection: the external id of a user group one of whose membership
#: writes did not land, so its member list from this sync is not complete.
GROUP_MEMBERS_UNSURE = "groupMembersUnsure"

#: Not a collection: the external id of a user group written without members
#: (batch_upsert_user_groups), whose members come one at a time afterwards.
GROUP_WRITTEN_WITHOUT_MEMBERS = "groupWrittenWithoutMembers"

#: Not a collection: ``(collection, node id)`` of a node whose whole list of members or grants this full sync read
#: and wrote, or confirmed with the source.
ACCESS_READ = "accessRead"

#: Not a collection: a record or record group whose place this full sync wrote, or that is read through what it is filed under: what it
#: inherits from there is confirmed, a grant of its own or a share into another record group is not.
ACCESS_PLACED = "accessPlaced"

#: Not a collection: a record whose own grants this sync settled another way than by writing the whole list.
GRANTS_READ = "grantsRead"

#: Not a collection: a record or record group kept, or written again, with the inheritance it has stored, which was not read.
INHERITANCE_KEPT = "inheritanceKept"

#: In ``FullSyncSeen.memo``: collection -> how many of its nodes kept a licence access limit on, for the connector's card.
ACCESS_LIMIT_HELD = "accessLimitHeld"


@dataclass
class FullSyncSeen:
    """Ids of the nodes, per collection, that one full sync has written so far."""

    by_collection: dict[str, set[str]] = field(
        default_factory=lambda: {collection: set() for collection in TRACKED_COLLECTIONS}
    )
    permissions_rewritten: set[str] = field(default_factory=set)
    #: group external id -> {user id: (user source id, email)} from membership writes.
    group_memberships: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)
    groups_members_unsure: set[str] = field(default_factory=set)
    groups_written_without_members: set[str] = field(default_factory=set)
    #: Reads a step of this sync may reuse in a later one, keyed by the step: gone with the run.
    memo: dict[str, object] = field(default_factory=dict)
    #: What ``access_kept_unread`` judges before a licence access limit lifts.
    access_read: set[tuple[str, str]] = field(default_factory=set)
    access_placed: set[str] = field(default_factory=set)
    grants_read: set[str] = field(default_factory=set)
    inheritance_kept: set[str] = field(default_factory=set)
    #: Set when the sync could not keep stored nodes it did not write (``note_full_sync_gap``): the unlink would
    #: take their links, so the run counts as incomplete whatever the connector's coverage says.
    has_gap: bool = False

    def add(self, collection: str, node_id: object) -> None:
        if not node_id:
            return
        if collection == PERMISSIONS_REWRITTEN:
            self.permissions_rewritten.add(node_id)
        elif collection == GROUP_MEMBERSHIP:
            group_external_id, user_id, source_id, email = node_id
            self.group_memberships.setdefault(group_external_id, {})[user_id] = (source_id, email)
        elif collection == GROUP_MEMBERS_UNSURE:
            self.groups_members_unsure.add(node_id)
        elif collection == GROUP_WRITTEN_WITHOUT_MEMBERS:
            self.groups_written_without_members.add(node_id)
        elif collection == ACCESS_READ:
            self.access_read.add(node_id)
        elif collection == ACCESS_PLACED:
            self.access_placed.add(node_id)
        elif collection == GRANTS_READ:
            self.grants_read.add(node_id)
        elif collection == INHERITANCE_KEPT:
            self.inheritance_kept.add(node_id)
        elif collection in self.by_collection:
            self.by_collection[collection].add(node_id)

    def has(self, collection: str, node_id: str) -> bool:
        if collection == PERMISSIONS_REWRITTEN:
            return node_id in self.permissions_rewritten
        return node_id in self.by_collection.get(collection, ())

    def placed(self, node_id: str) -> bool:
        """Whether what this record or record group inherits where it is filed was confirmed by this sync, and not kept as stored."""
        return node_id in self.access_placed and node_id not in self.inheritance_kept

    def count(self) -> int:
        return (
            sum(len(ids) for ids in self.by_collection.values())
            + len(self.group_memberships)
            + len(self.groups_written_without_members)
        )

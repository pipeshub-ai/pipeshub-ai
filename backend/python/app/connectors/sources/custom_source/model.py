"""Types of the custom source write path. Frozen data; no behaviour, no I/O.

Every decision about these values is in ``rules.py``.

In a :class:`Change`, a part that the caller did not name is :data:`UNSET` (the
stored value stays) and ``None`` means cleared. The same holds for the fields of
:class:`Content`.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Final, Literal


class Unset(Enum):
    UNSET = "UNSET"


UNSET: Final = Unset.UNSET

_EMPTY: Mapping = MappingProxyType({})

Entity = Literal["item", "container", "group"]
InheritFrom = Literal["parent", "container", "none"]
Combine = Literal["any", "all"]
Mode = Literal["apply", "remove_only"]
# Ledger states. "undefined" is a row with no real entity: just claimed, a
# stand-in for something referred to, or a refused new id.
State = Literal["undefined", "live", "deleting", "deleted", "swept"]
Result = Literal["applied", "unchanged", "applying", "stale", "conflict"]

_LOWER_ASCII = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def lower_address(address: str) -> str:
    """Only A to Z. Full Unicode lowering can turn one address into another."""
    return address.translate(_LOWER_ASCII)


MAX_VERSION_AHEAD_MS = 300_000


def version_allowed(version: int, now_ms: int) -> bool:
    return type(version) is int and 0 <= version <= now_ms + MAX_VERSION_AHEAD_MS


#: The stored ``type`` of a custom source's app document.
SOURCE_TYPE = "Custom Source"
PUSH_MODE = "push"


def is_custom_source(app: Mapping | None) -> bool:
    return str((app or {}).get("type") or "").upper() == SOURCE_TYPE.upper()


@dataclass(frozen=True)
class CustomSourceEdition:
    """What an edition adds to a custom source (``app.edition_services.custom_source_edition``)."""

    #: The capability names an org has, as ``IngestContext.capabilities``.
    capabilities: Callable[[str], Awaitable[frozenset[str]]]
    #: Run once while a source is created, with the graph provider, the org and the new source.
    on_create: Callable[[object, str, str], Awaitable[None]]
    #: How many credentials of one source work at once; a new one beyond that ends the oldest.
    credential_slots: int = 1
    #: Writes groups and their members; ``None`` where groups are not supported.
    groups: object | None = None
    extra_routes: tuple = ()
    #: Whether groups and org-wide grants can be kept up to date right now; ``None``: whenever ``groups`` is set.
    shared_access_current: Callable[[], Awaitable[bool]] | None = None
    #: What a command, which runs in a process of its own, needs before it uses this; called once, with its container.
    on_command: Callable[[object], None] | None = None
    #: Removes what this edition itself read out of items' texts and keeps beside them. Called with the store of the
    #: transaction that replaces or takes away the texts, the org and the records' ids; ``None``: it keeps nothing.
    on_text_replaced: Callable[[object, str, Collection[str]], Awaitable[None]] | None = None
    #: An edition may show a record's state from more than its own row. Called with rows ``{id, indexingStatus, reason}``
    #: of one source and the graph provider; it changes ``indexingStatus`` and ``reason`` in place and raises when it
    #: cannot tell. ``None``: records are shown as stored.
    shown_records: Callable[[list, object], Awaitable[object]] | None = None
    #: With it, the records ``/problems`` lists although their stored status does not say so: ``{id: {indexingStatus,
    #: reason}}``, the first ``limit`` after ``after`` in id order, for (graph provider, org, source, after, limit).
    more_unsearchable: Callable[[object, str, str, str, int], Awaitable[dict[str, dict]]] | None = None

    async def can_update_shared_access(self) -> bool:
        """``False`` also where that cannot be read."""
        if self.shared_access_current is None:
            return self.groups is not None
        try:
            return await self.shared_access_current()
        except Exception:
            return False


@dataclass(frozen=True)
class IngestContext:
    """Who is writing. Built on the server only, never from a request body."""

    org_id: str
    connector_id: str
    actor: str
    client_id: str
    request_id: str
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Grant:
    """``email`` names a user, ``id`` a group of this source, "org" neither."""

    type: Literal["user", "group", "org"]
    email: str | None = None
    id: str | None = None


@dataclass(frozen=True)
class ListRef:
    """A checked list file. ``digest`` is ``rules.list_digest`` of its lines;
    ``has_groups`` and ``has_org`` say what kinds of line it holds."""

    ref: str
    digest: str
    count: int
    has_groups: bool
    has_org: bool


@dataclass(frozen=True)
class Access:
    """A complete list of readers, or of a group's members (as user grants).

    ``version`` is required in a request; it is None only in a stored state
    passed to ``rules.diff_access``. ``list_ref`` replaces ``grants``.
    ``combine`` may be left out only with ``inherit_from`` "none".
    """

    version: int | None
    inherit_from: InheritFrom = "none"
    combine: Combine | None = None
    grants: tuple[Grant, ...] = ()
    list_ref: ListRef | None = None


@dataclass(frozen=True)
class Body:
    """The file, text or blocks of an item.

    ``kind`` "text" or "blocks" carries ``data``; "ref" carries ``ref`` and
    ``sha256``; "none" carries ``reason``.
    """

    kind: Literal["text", "blocks", "ref", "none"]
    mime_type: str | None = None
    data: object = None
    ref: str | None = None
    sha256: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Content:
    """Everything but placement and access. A container's or group's name is
    ``title``. ``people``, ``links``, ``fields`` and ``attributes`` are each
    replaced as a whole."""

    title: str | None | Unset = UNSET
    url: str | None | Unset = UNSET
    created_at: str | None | Unset = UNSET
    updated_at: str | None | Unset = UNSET
    body: Body | None | Unset = UNSET
    attributes: Mapping | None | Unset = UNSET
    type: str | None | Unset = UNSET
    people: tuple | None | Unset = UNSET
    links: tuple | None | Unset = UNSET
    fields: Mapping | None | Unset = UNSET


@dataclass(frozen=True)
class Change:
    """One pushed or pulled entry. ``version`` orders content and placement;
    ``access.version`` orders access. ``container`` and ``parent`` are the
    caller's ids."""

    entity: Entity
    external_id: str
    kind: str | None = None
    version: int | None = None
    content: Content | None | Unset = UNSET
    container: str | None | Unset = UNSET
    parent: str | None | Unset = UNSET
    access: Access | None | Unset = UNSET
    restore_of: int | None = None
    session: str | None = None
    mode: Mode = "apply"


@dataclass(frozen=True)
class AccessChange:
    entity: Entity
    external_id: str
    version: int
    base_version: int
    add: tuple[Grant, ...] = ()
    remove: tuple[Grant, ...] = ()


@dataclass(frozen=True)
class DeleteTarget:
    """``sweep_round`` marks a delete by a full sync (``version`` is then None):
    it takes only a live row last pushed in an earlier round."""

    entity: Entity
    external_id: str
    version: int | None = None
    cascade: bool = False
    sweep_round: int | None = None


@dataclass(frozen=True)
class LedgerRow:
    """The stored state of one item, container or group (one ledger row)."""

    org_id: str
    connector_id: str
    id: str
    entity: Entity
    external_id: str
    kind: str | None = None
    state: State = "undefined"
    version: int | None = None
    access_version: int | None = None
    delete_version: int | None = None
    content_digest: str = ""
    body_digest: str = ""
    access_digest: str = ""
    list_digest: str = ""
    last_change_digest: str = ""
    grant_count: int = 0
    inherit_from: InheritFrom = "none"
    pending_inherit_from: InheritFrom | None = None
    combine: Combine = "any"
    pending_combine: Combine | None = None
    pending_container: str | None = None
    pending_parent: str | None = None
    # Where the entry is now, as external ids; written with its links. A large
    # move waits in the pending pair until its job sets these.
    container: str | None = None
    parent: str | None = None
    access_state: Literal["ok", "unresolved"] = "ok"
    list_job: Literal["removing", "adding", "checking"] | None = None
    job_target: Literal["list", "empty", "check"] | None = None
    schema_version: int | None = None
    last_error: str | None = None
    round: int = 0
    session: str | None = None
    swept_round: int | None = None
    restore_id: str | None = None
    access_clients: tuple[tuple[str, int], ...] = ()
    content_clients: tuple[tuple[str, int], ...] = ()
    delete_client_id: str | None = None
    last_request_id: str | None = None
    expires_at: int | None = None
    updated_at: int | None = None
    content_tag: str | None = None
    problem: str | None = None
    problem_since: int | None = None
    retry_at: int | None = None
    adds_due: bool = False
    # The item's text was replaced and the copy of the earlier one may still be readable (``old_text.py``).
    old_text: bool = False


@dataclass(frozen=True, kw_only=True)
class Facts:
    """What the writer read, in the same transaction, for one decision.

    A field whose omission would open or lose something has no default.
    Capabilities default to "not supported".

    ``parent_container`` is where the parent is, or is moving to. ``stored_grants`` and
    ``stored_inherit_from`` are the links that exist now, not the ledger's wish.
    ``container_state`` and ``parent_state`` are the ledger states of the
    container and parent the entry will have (named, else stored); None means
    no row.
    """

    # Lists of the source whose removals are not done.
    removing_lists: int
    # Live things directly under this one, and live items in this container.
    has_children: bool
    has_items: bool
    # Things below this one.
    below: int
    parent_cycle: bool
    # Some entry of the source has, or waits for, ``combine`` "all".
    source_uses_all: bool
    # Paused by an administrator: only what takes access away is written.
    paused: bool
    # An open cascade delete has its root below this entry (parents and
    # containers, pending places too); for a group, any cascade delete is open.
    # True when that cannot be told.
    deleting_below: bool
    # The place this entry will have lies, at any depth, under an entry that is being deleted. True when that
    # cannot be told.
    deleting_above: bool
    container_state: State | None = None
    parent_state: State | None = None
    parent_container: str | None = None
    # Parents above the deepest thing this entry would have under it, itself included.
    depth: int = 0
    stored_grants: frozenset[Grant] = frozenset()
    stored_inherit_from: InheritFrom = "none"
    removals_left: int = 0
    groups_supported: bool = False
    org_grants_supported: bool = False
    org_grants_allowed: bool = False
    combine_all_supported: bool = True
    undefined_groups: frozenset[str] = frozenset()
    item_limit_reached: bool = False
    # The source's round number, and the round of the session the entry names.
    round: int | None = None
    session_round: int | None = None
    restore_id: str | None = None


@dataclass(frozen=True)
class Problem:
    code: str
    retryable: bool = False
    details: Mapping = field(default_factory=lambda: _EMPTY)


@dataclass(frozen=True)
class Warn:
    code: str
    ref: str


@dataclass(frozen=True)
class AccessWrite:
    """Links to set. ``inherit_from`` is what to link now ("none" when what the
    row asks for is missing or has to wait); None leaves the inherit link alone.
    ``combine`` "all" with ``inherit_from`` "none" means nobody can read, not
    "the list alone". ``grants`` is the complete list to store; None keeps the
    stored one, changed by ``add`` and ``remove``."""

    inherit_from: InheritFrom | None
    combine: Combine
    grants: tuple[Grant, ...] | None = None
    add: tuple[Grant, ...] = ()
    remove: tuple[Grant, ...] = ()


@dataclass(frozen=True)
class Writes:
    """What to save. ``row`` is the whole new ledger row. A new row built from
    ``None`` has empty ids: the writer always passes the row it claimed."""

    row: LedgerRow
    # Write title, placement and the other content of the node.
    content: bool = False
    # Store the body and index it again.
    body: bool = False
    access: AccessWrite | None = None
    remove: Literal["delete", "sweep", "cascade", "close"] | None = None
    # Too large for one transaction: a background job has to finish it.
    needs_job: bool = False
    # Children of this item that sit in another container lose the inherit link
    # and become "unresolved", in this same transaction.
    cut_children: bool = False


@dataclass(frozen=True)
class Decision:
    """``error`` is set if, and only if, the entry was not saved exactly as
    asked. ``writes`` None means nothing changes. A delete answers in
    ``content``."""

    content: Result | None = None
    access: Result | None = None
    writes: Writes | None = None
    error: Problem | None = None
    warnings: tuple[Warn, ...] = ()

    @property
    def result(self) -> Result | None:
        """The single answer for groups, deletes and access changes."""
        parts = (self.content, self.access)
        for value in ("conflict", "stale", "applying", "applied", "unchanged"):
            if value in parts:
                return value
        return None


@dataclass(frozen=True)
class Digests:
    """An empty string means the change does not name that part."""

    content: str
    body: str
    access: str
    list: str


@dataclass(frozen=True)
class AccessDiff:
    removals: frozenset[Grant]
    additions: frozenset[Grant]
    # Somebody may get in who could not before.
    widens: bool
    # Somebody may lose access.
    narrows: bool


@dataclass(frozen=True)
class Hold:
    reason: Literal["source_empty", "counts_mismatch", "too_many_deletes", "rejected_ids_overflow"]
    entities: tuple[Entity, ...] = ()


@dataclass(frozen=True)
class SourceState:
    """The source's own row, read after its counter was raised."""

    status: str
    mode: str
    paused: bool
    org_grants: bool = False
    credentials: tuple[str, ...] = ()
    removing_lists: int = 0
    removals_left: int = 0
    resync_required: bool = False
    restore_id: str | None = None
    totals: Mapping = field(default_factory=lambda: _EMPTY)
    item_limit: int | None = None
    round: int = 0


@dataclass(frozen=True)
class Outcome:
    """One entry's answer. Items and containers answer in ``content`` and
    ``access``, everything else in ``result``."""

    index: int
    entity: Entity
    external_id: str
    content: Result | None = None
    access: Result | None = None
    result: Result | None = None
    error: Problem | None = None
    warnings: tuple[Warn, ...] = ()

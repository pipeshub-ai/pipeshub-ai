"""Box's enterprise event stream, applied by reading Box's current state again.

An event names what changed, never the whole truth: payloads are partial, may repeat, and may arrive out of order. So
an event only raises a **mark** on what it names (an item, a group, a user), and the mark is applied by reading that
thing again from Box and writing what Box shows. Two kinds are also applied as soon as their event is read, because
they narrow access and must not wait for a read that may fail:

- **Provisional revocation** (``Revocation``). A live ``COLLABORATION_REMOVE``, or a ``COLLABORATION_ROLE_CHANGE`` to
  exactly ``uploader`` (who sees names only), removes the named user's or group's own grant on the named item at once.
  The mark's read then writes the truth, restoring the grant if Box still has it. Nothing is ever granted from a
  payload, and replayed history is never applied this way. A removal the graph refuses (its write or the grantee's
  lookup fails), or whose grantee the graph does not find, is kept on its mark and retried first, every run, until
  it is applied or the mark's read writes Box's state.
- **Deletes.** ``DELETE`` removes the record when its page is read; an ``UNDELETE`` after it reads the item again.

Box logs an end date set on a collaboration (``COLLABORATION_EXPIRATION``) or moved (``UPDATE_COLLABORATION_EXPIRATION``),
and nothing when it passes. Such an event is a mark like a removal's, kept until read: the read learns the date, which
``expiry.py`` keeps, and the first run after it reads the item again (``connector._owe_due_expiries``), at most
``EXPIRY_READS_PER_RUN`` items a run. A read whose dates the schedule could not take is kept here instead, with a mark on
its item (``EXPIRY_UNWRITTEN``), so the stream position still moves and any process acts on the dates.

Marks are kept in KV (``box/marks``) until they are applied, so the stream position can move past a page as soon as its
marks are stored: an item that keeps failing never holds the stream, a platform full sync's prep (which deletes every
sync point) loses none, and the run applies the narrowing ones before it walks. Marks are applied once a run, after
the stream is read, so a mark's attempts count runs, not pages. While a mark that narrows access is pending, the
stream position lives under ``v2-marks`` (``state.py``) so a build rolled back to walks.

A known folder is read again on its own: a rename or a move within its owner rewrites what is stored under it from the
graph, with no Box call per descendant. When it moved to another owner (or its ownership was transferred), what is under
it is listed as the new owner and only what that listing returns is regrouped into the new owner's drive
(``_regroup_from_listing``). An unknown folder (copied, restored or moved in) is walked as its owner.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from app.config.constants.arangodb import EntityRelations, MimeTypes
from app.connectors.core.base.connector.connector_service import (
    ActionItem,
    replace_action_item,
)
from app.connectors.sources.box.expiry import EXPIRY_UNWRITTEN
from app.connectors.sources.box.governor import counting_calls
from app.connectors.sources.box.trash import in_trash, is_gone
from app.models.entities import AppUserGroup, RecordType
from app.services.notification.types import NotificationSeverity, NotificationType
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector
    from app.models.entities import FileRecord, Record

COLLABORATION_TYPES = frozenset({
    'COLLABORATION_INVITE', 'COLLABORATION_ACCEPT', 'COLLABORATION_ROLE_CHANGE', 'COLLABORATION_REMOVE',
    'COLLABORATION_EXPIRATION', 'UPDATE_COLLABORATION_EXPIRATION',
})
GROUP_TYPES = frozenset({'GROUP_ADD_USER', 'GROUP_REMOVE_USER', 'GROUP_CREATION', 'GROUP_EDITED', 'GROUP_DELETION'})
USER_TYPES = frozenset({'NEW_USER', 'EDIT_USER', 'DELETE_USER'})
# A collaboration that only adds access.
_WIDENING_ACL = frozenset({'COLLABORATION_INVITE', 'COLLABORATION_ACCEPT'})
# An end date set or moved: access ends then, so its read is kept until made, and its grantee still has access now.
_EXPIRY_SET = frozenset({'COLLABORATION_EXPIRATION', 'UPDATE_COLLABORATION_EXPIRATION'})
# Item changes that can take access away: a move out of a shared folder, a link removed or narrowed.
_NARROWING_ITEM = frozenset({'MOVE', 'UNSHARE', 'ITEM_SHARED_UPDATE'})
# Box's role names are capitalised in events ("Uploader"); only this exact role sees names and nothing else.
NAMES_ONLY_ROLE = "uploader"

MARKS_KEY = "box/marks"
# Every mark is retried every run until it is applied. Once one has failed this many runs, the admin is told: for one
# that narrows access on the card; for one that adds content or access, also once by a notice, as nothing else would
# bring that content in before the next walk.
MAX_MARK_ATTEMPTS = 5
# After that, one that adds content or access is tried less often, so marks that never settle cannot spend the call
# allowance: 2, 4, ... up to 2 ** STUCK_SPACING_STEPS runs apart, at most STUCK_READS_PER_RUN of them a run (those that
# waited longest first). At STUCK_ATTEMPTS_BEFORE_WALK failed runs its owner's content is walked instead, one walk an owner.
STUCK_SPACING_STEPS = 5
STUCK_READS_PER_RUN = 200
STUCK_ATTEMPTS_BEFORE_WALK = 20
# An owner walk reads everything the owner sees, so it counts as one of those reads, at most this many a run, each owner
# walked at most once a run, and spaced from its first try (1, 2, 4, ... runs apart while it fails).
OWNER_WALKS_PER_RUN = 2
# The Box calls this run's owner walks share. One that reaches the limit stops there and is held for a manual Full sync:
# walked again within the same limit, it would make the same first calls and never reach what it is owed for.
OWNER_WALK_CALLS_PER_RUN = 2000
# The mark of an owner whose content is owed a walk (its id is the owner's Box id).
OWNER_WALK = "owner"
# Why one is owed: Box would not let the app act as the account while a full walk ran, or for MAX_MARK_ATTEMPTS runs in
# which changes needed it. It is read in full once Box allows it, as an account linked anew is, with no limit of its own.
ACCOUNT_REFUSED = "ACCOUNT_REFUSED"
# The event type of the mark of a folder Box would not list right after it showed it.
LISTING_REFUSED = "LISTING_REFUSED"
# That of a record stored in the drive of an account linked anew and no longer among its files: where it is, is not known.
LEFT_BEHIND = "LEFT_BEHIND"
# The most asks a run makes, a call each, about items whose new place is not known: whoever read one may see where it is.
# Past it they lose their old place all the same, and the next runs ask on.
MOVED_ASKS_PER_RUN = 2000
# Replayed history re-reads at most this many items a run; the rest stay marked for later runs.
REPLAY_READS_PER_RUN = 2000
# Descendants written per call when a moved folder's subtree is rewritten.
REWRITE_BATCH = 500
# Folder levels a subtree rewrite follows (Box allows far fewer in practice).
MAX_DEPTH = 64
UNAPPLIED_ITEM = "box_changes_unapplied"
UNREAD_ITEM = "box_changes_unread"
# A removal's outcome when its page is read or it is retried.
APPLIED, UNSURE, FAILED = "applied", "unsure", "failed"
UNPARSABLE_ITEM = "box_events_unparsable"
# The seer mark of a user a group or a share was taken from: their "Shared with Me" is checked against their root.
LEFT_TRIGGER = "left"
# A user owed both a seer walk (a join, a new share) and that check.
WALK_AND_LEFT_TRIGGER = "walk_and_left"


def _get(obj: object, key: str) -> Any:  # noqa: ANN401
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _id(value: object) -> Optional[str]:
    return str(value) if value not in (None, "") else None


# The drive of no account: with no group type, the processor stores none for it.
NO_DRIVE = "0"
# Where a moved item nobody read is now (``EventReconciler._moved_reach``).
UNREACHABLE_OWNER, MOVED_ON = "unreachable_owner", "moved_on"


@dataclass
class Mark:
    """One thing the stream named, to be read again: an ``item`` (``acl`` when its collaborators changed), a
    ``delete`` not applied yet, a ``group`` or a ``user``."""

    kind: str
    id: str
    item_type: Optional[str] = None
    owner: Optional[str] = None
    actor: Optional[str] = None
    acl: bool = False
    narrowing: bool = False
    replay: bool = False
    event_type: str = ""
    # Users whose "Shared with Me" lists a granted item: (Box id, owner login or "").
    shared_with: list[str] = field(default_factory=list)
    # Groups an ACL event names: stored first, so the item's read does not drop their grant.
    groups: list[str] = field(default_factory=list)
    name: Optional[str] = None
    attempts: int = 0
    # A move named it: what is stored under a folder is checked for a regroup left unfinished.
    moved: bool = False
    # A regroup of what is under this folder began writing; a retry finishes it whatever the graph shows.
    regroup: bool = False
    # A folder came with all that is in it (``classify``), or back from the trash; a retry walks it again whatever the graph shows.
    restore: bool = False
    # The folder a move put it in, as the event names it ("0": the owner's root), and when that event was read (ms).
    moved_to: Optional[str] = None
    moved_at: int = 0
    # Grantees a later event took the item from: not linked by an earlier grant on the same page (not stored).
    unshared: list[str] = field(default_factory=list, compare=False)
    # Removals read from the stream and not applied yet (a graph fault): [principal type, principal Box id], retried
    # before anything else is done for this mark, every run, until they are applied.
    revocations: list[list[str]] = field(default_factory=list)
    # Runs passed over since it was last tried (``STUCK_SPACING_STEPS``).
    waited: int = 0
    # An owner walk: the items it is owed for, whether it reached ``OWNER_WALK_CALLS_PER_RUN`` (held for a manual Full
    # sync, not walked by scheduled runs). Of any mark: when its last item or event was added (ms).
    items: list[str] = field(default_factory=list)
    held: bool = False
    owed_at: int = 0
    # At its last try: the accounts that would read it and Box would not let the app act as.
    refused: set[str] = field(default_factory=set, compare=False)
    # The same, when that try read and wrote all that anyone else can tell of it: only they are missing.
    waits_for: set[str] = field(default_factory=set, compare=False)
    # This run only: a group it names could not be stored, so its item was written without that grant.
    ungranted: bool = field(default=False, compare=False)
    # This run only: the place it left gives nobody it any more, and where it is now is not known (``_settle_moved``).
    placeless: bool = field(default=False, compare=False)

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.id}"

    def merge(self, later: "Mark") -> None:
        """A later mark on the same thing: its hints win, and what either one needs is kept."""
        self.item_type = later.item_type or self.item_type
        self.owner = later.owner or self.owner
        self.actor = later.actor or self.actor
        self.acl = self.acl or later.acl
        self.narrowing = self.narrowing or later.narrowing
        self.replay = self.replay and later.replay
        # One that stands in for a read its key refused gives way: it would put off, or drop, what this one is for.
        self.event_type = later.event_type or ("" if self.event_type == EXPIRY_UNWRITTEN else self.event_type)
        self.shared_with = sorted((set(self.shared_with) - set(later.unshared)) | set(later.shared_with))
        self.groups = sorted(set(self.groups) | set(later.groups))
        self.name = later.name or self.name
        self.moved = self.moved or later.moved
        self.regroup = self.regroup or later.regroup
        self.restore = self.restore or later.restore
        self.moved_to = later.moved_to if later.moved else self.moved_to
        # A later live accept by a user ends the removal still owed for them: retried, it would take access Box now
        # gives. An invite is not access until accepted, a replayed accept is not ordered against a live removal, and a
        # mark does not say whether a later group event granted or named only, so those keep it (fails closed).
        regranted = later.shared_with if later.event_type == 'COLLABORATION_ACCEPT' and not later.replay else []
        kept = [r for r in self.revocations if not (r[0] == 'USER' and r[1] in regranted)]
        self.revocations = kept + [r for r in later.revocations if r not in kept]
        # A newer event is read again however often the older one failed.
        self.attempts = 0
        self.waited = 0

    def as_value(self) -> dict[str, Any]:
        return {
            "moved_to": self.moved_to or "", "moved_at": self.moved_at,
            "kind": self.kind, "id": self.id, "item_type": self.item_type or "", "owner": self.owner or "",
            "actor": self.actor or "", "acl": self.acl, "narrowing": self.narrowing, "replay": self.replay,
            "event_type": self.event_type, "shared_with": self.shared_with, "groups": self.groups,
            "name": self.name or "", "attempts": self.attempts, "moved": self.moved,
            "regroup": self.regroup, "restore": self.restore, "revocations": self.revocations, "waited": self.waited,
            "items": self.items, "held": self.held, "owed_at": self.owed_at, "waits_for": sorted(self.waits_for),
        }

    @classmethod
    def from_value(cls, value: object) -> Optional["Mark"]:
        if not isinstance(value, Mapping) or not value.get("kind") or not value.get("id"):
            return None
        return cls(
            str(value["kind"]), str(value["id"]), value.get("item_type") or None, value.get("owner") or None,
            value.get("actor") or None, value.get("acl") is True, value.get("narrowing") is True,
            value.get("replay") is True, str(value.get("event_type") or ""),
            [str(s) for s in value.get("shared_with") or []], [str(g) for g in value.get("groups") or []],
            value.get("name") or None, int(value.get("attempts") or 0), value.get("moved") is True,
            value.get("regroup") is True,
            restore=value.get("restore") is True,
            revocations=[[str(a), str(b)] for a, b in (value.get("revocations") or [])],
            waited=int(value.get("waited") or 0),
            items=[str(i) for i in value.get("items") or []],
            held=value.get("held") is True,
            # Not in a mark an earlier version stored: taken as owed now, so a walk that starts later covers it.
            owed_at=int(value["owed_at"] or 0) if "owed_at" in value else get_epoch_timestamp_in_ms(),
            waits_for={str(i) for i in value.get("waits_for") or []},
            moved_at=int(value.get("moved_at") or 0),
        )


@dataclass(frozen=True)
class Revocation:
    """A grant the stream says was taken away: removed provisionally when its page is read."""

    item_id: str
    principal_type: str
    principal_id: str


@dataclass
class Classified:
    marks: list[Mark] = field(default_factory=list)
    revocation: Optional[Revocation] = None
    delete: Optional[str] = None
    # A user an event added to a group: their root is owed a read (the walk's discovery of a user's root).
    joined: Optional[str] = None
    # A user an event took a share from, or removed from a group: what their "Shared with Me" holds is owed a check.
    left: Optional[str] = None
    unparsable: bool = False


def _item_of(source: object, event: object) -> tuple[Optional[str], Optional[str]]:
    """The item an event names, and its type, in each shape Box sends: a collaboration's flat source (``file_id`` or
    ``folder_id``), an item event's source (``item_id`` and ``item_type``), a collaboration object (``item``), or an
    older payload's ``id`` and ``type``."""
    item = _get(source, 'item')
    if item is not None and _id(_get(item, 'id')):
        return _id(_get(item, 'id')), str(_get(item, 'type') or 'file')
    if _id(_get(source, 'folder_id')):
        return _id(_get(source, 'folder_id')), 'folder'
    if _id(_get(source, 'file_id')):
        return _id(_get(source, 'file_id')), 'file'
    if _id(_get(source, 'item_id')):
        return _id(_get(source, 'item_id')), str(_get(source, 'item_type') or 'file')
    source_type = _get(source, 'type')
    if _id(_get(source, 'id')) and source_type in ('file', 'folder', 'web_link'):
        return _id(_get(source, 'id')), str(source_type)
    if _id(_get(event, 'item_id')):
        return _id(_get(event, 'item_id')), str(_get(event, 'item_type') or 'file')
    return None, None


def _grantee_of(source: object, event: object) -> tuple[Optional[str], Optional[str]]:
    """The collaboration's grantee: ("GROUP", group id) or ("USER", user id). A group's comes from ``group_id``."""
    if _id(_get(source, 'group_id')):
        return 'GROUP', _id(_get(source, 'group_id'))
    if _id(_get(source, 'user_id')):
        return 'USER', _id(_get(source, 'user_id'))
    for holder in (_get(source, 'accessible_by'), _get(event, 'accessible_by')):
        if holder is not None and _id(_get(holder, 'id')):
            return ('GROUP' if _get(holder, 'type') == 'group' else 'USER'), _id(_get(holder, 'id'))
    return None, None


def _role_of(source: object, event: object) -> str:
    role = _get(_get(event, 'additional_details'), 'role') or _get(source, 'role') or ''
    return str(role).strip().lower()


def classify(event: Mapping[str, Any] | object, *, live: bool) -> Classified:
    """What one event of the types the connector acts on asks for. ``live``: read from the stream now, not replayed
    from history (only a live event revokes provisionally)."""
    event_type = str(_get(event, 'event_type') or '')
    source = _get(event, 'source')
    owner = _id(_get(_get(source, 'owned_by'), 'id'))
    actor = _id(_get(_get(event, 'created_by'), 'id'))
    out = Classified()

    if event_type in COLLABORATION_TYPES:
        item_id, item_type = _item_of(source, event)
        if not item_id:
            out.unparsable = True
            return out
        principal_type, principal_id = _grantee_of(source, event)
        role = _role_of(source, event)
        mark = Mark(
            'item', item_id, item_type, owner, actor, acl=True, narrowing=event_type not in _WIDENING_ACL,
            replay=not live, event_type=event_type,
        )
        if principal_type == 'GROUP':
            mark.groups = [principal_id]
        elif principal_id and event_type in ('COLLABORATION_INVITE', 'COLLABORATION_ACCEPT') and role != NAMES_ONLY_ROLE:
            mark.shared_with = [principal_id]
        elif principal_id and event_type not in _EXPIRY_SET:
            mark.unshared = [principal_id]
        out.marks.append(mark)
        if live and principal_id and (
            event_type == 'COLLABORATION_REMOVE'
            or (event_type == 'COLLABORATION_ROLE_CHANGE' and role == NAMES_ONLY_ROLE)
        ):
            out.revocation = Revocation(item_id, principal_type, principal_id)
        if principal_type == 'USER' and principal_id and (
            event_type == 'COLLABORATION_REMOVE'
            or (event_type == 'COLLABORATION_ROLE_CHANGE' and role == NAMES_ONLY_ROLE)
        ):
            out.left = principal_id
        return out

    if event_type in GROUP_TYPES:
        details = _get(event, 'additional_details')
        group_id = _id(_get(details, 'group_id')) or _id(_get(source, 'group_id'))
        if not group_id and _get(source, 'type') == 'group':
            group_id = _id(_get(source, 'id'))
        if not group_id:
            item_id, item_type = _item_of(source, event)
            if item_id:
                out.marks.append(Mark('item', item_id, item_type, owner, actor, acl=True, narrowing=True,
                                      replay=not live, event_type=event_type))
            else:
                out.unparsable = True
            return out
        name = _get(details, 'group_name') or _get(source, 'group_name') or _get(source, 'name')
        # A member removed, or a group deleted, takes access away until it is read again.
        out.marks.append(Mark('group', group_id, narrowing=event_type in ('GROUP_REMOVE_USER', 'GROUP_DELETION'),
                              event_type=event_type, name=str(name) if name else None))
        if event_type == 'GROUP_ADD_USER' and _get(source, 'type') in (None, 'user'):
            out.joined = _id(_get(source, 'id'))
        if event_type == 'GROUP_REMOVE_USER' and _get(source, 'type') in (None, 'user'):
            out.left = _id(_get(source, 'id'))
        return out

    if event_type in USER_TYPES:
        user_id = _id(_get(source, 'id')) if _get(source, 'type') in (None, 'user') else None
        user_id = user_id or _id(_get(source, 'user_id'))
        if user_id:
            out.marks.append(Mark('user', user_id, narrowing=event_type == 'EDIT_USER', event_type=event_type))
        return out

    item_id, item_type = _item_of(source, event)
    if not item_id:
        return out
    if event_type == 'DELETE':
        out.delete = item_id
        return out
    parent = _id(_get(_get(source, 'parent'), 'id'))
    # One event for a folder and all that is in it: a copy, or somebody's whole content handed over (a new folder at the top of who gets it).
    # Something in it read first, a file moved there, stores the folder alone, which then counts as known.
    whole = item_type == 'folder' and (event_type == 'COPY' or (event_type == 'UPLOAD' and parent == '0'))
    out.marks.append(Mark(
        'item', item_id, item_type, owner, actor, narrowing=event_type in _NARROWING_ITEM, replay=not live,
        event_type=event_type, moved=event_type == 'MOVE', restore=whole,
        moved_to=parent if event_type == 'MOVE' else None,
    ))
    return out


def _stuck(mark: Mark) -> bool:
    """A change that adds content or access that failed ``MAX_MARK_ATTEMPTS`` runs, or an owed owner walk: tried less
    often from then on."""
    return mark.kind == OWNER_WALK or (not mark.narrowing and mark.attempts >= MAX_MARK_ATTEMPTS)


def _runs_apart(mark: Mark) -> int:
    tries_spaced = mark.attempts if mark.kind == OWNER_WALK else mark.attempts - MAX_MARK_ATTEMPTS
    return 2 ** min(max(tries_spaced, 0), STUCK_SPACING_STEPS)


def _sort_key(event: object) -> tuple[int, str]:
    created = _get(event, 'created_at')
    return (0, created) if isinstance(created, str) else (1, '')


class EventReconciler:
    """The marks one connector owes, read from the stream and applied by reading Box again."""

    def __init__(self, connector: "BoxConnector") -> None:
        self.c = connector
        self.path = f"/services/connectors/{connector.connector_id}/{MARKS_KEY}"
        self.marks: dict[str, Mark] = {}
        # Event ids read this run: a page Box sends again costs no second read. Across runs a repeat costs one read
        # (applying a mark is idempotent), so nothing about it is kept.
        self.seen: set[str] = set()
        # Set for the mark whose work is a read for an end date, so that ``_settles`` counts its calls.
        self._end_date_read = False
        self._stored = False
        self._seer_marks_unsaved = False
        self.unparsable: Counter[str] = Counter()
        self.replay_reads = 0
        self.revoked = 0
        self._loaded = False
        # Marks that failed in this run: attempts count runs, not applications.
        self._failed_this_run: set[str] = set()
        # Stuck marks passed over in this run: waits count runs too.
        self._passed_this_run: set[str] = set()

    # ---- durable marks ---------------------------------------------------------------------------------------

    async def load(self) -> bool:
        """False when KV cannot be read: nothing is applied or stored on a guess, and the stream stays where it is."""
        try:
            value = await self.c.config_service.get_config(
                self.path, use_cache=False, keep_in_cache=False, raise_on_error=True,
            )
        except Exception as e:
            error_class.log_skipped_failure(self.c.logger, "box.events.marks_read_failed", e, include_error_text=False)
            return False
        value = value if isinstance(value, Mapping) else {}
        marks = value.get("marks")
        if isinstance(marks, str):
            try:
                marks = json.loads(marks)
            except ValueError:
                marks = []
        self.marks = {}
        self.c._expiries.adopt(marks)
        for raw in marks or []:
            mark = Mark.from_value(raw)
            if mark is not None:
                mark.moved_to = str(raw.get("moved_to") or "") or None
                self.marks[mark.key] = mark
        self._stored = bool(self.marks)
        self._loaded = True
        self.c._known_refused = frozenset(
            m.id for m in self.marks.values() if m.kind == OWNER_WALK and m.event_type == ACCOUNT_REFUSED
        ).union(*(m.waits_for for m in self.marks.values()))
        return True

    def owe_account(self, box_id: str) -> None:
        """A read of all this account sees, owed since Box would not let the app act as it. For one outside PipesHub it is
        a full walk (``_walk_owner``)."""
        mark = self.marks.setdefault(f"{OWNER_WALK}:{box_id}", Mark(OWNER_WALK, box_id))
        mark.event_type, mark.held, mark.owed_at = ACCOUNT_REFUSED, False, get_epoch_timestamp_in_ms()

    def owe_listing(self, folder_id: str, owner: str, seers: list[str]) -> None:
        """A read of what a stored folder holds, as its owner or else as ``seers``, owed since Box would not list it. One
        owed already goes on as it is: its tries say how long Box has refused it."""
        held = self.marks.get(f"item:{folder_id}")
        if held is None or held.event_type != LISTING_REFUSED:
            self._add(Mark('item', folder_id, 'folder', owner or None, event_type=LISTING_REFUSED, restore=True, shared_with=seers))

    def owe_left_behind(self, item_id: str, item_type: str) -> None:
        """A read of a record whose place gives it to nobody (``LEFT_BEHIND``). A mark of a move that it has already reads it
        too. Any other would read it where it was, or, for an end date still to come, not yet."""
        held = self.marks.get(f"item:{item_id}")
        if held is None or not held.moved:
            self._add(Mark('item', item_id, item_type, narrowing=True, event_type=LEFT_BEHIND, moved=True))

    def held_items(self) -> int:
        """The items held owner walks wait on a manual Full sync for (a walk owed for no item counts one)."""
        return sum(len(m.items) or 1 for m in self.marks.values() if m.held)

    def out_of_reach_items(self) -> int:
        """The items that wait on a manual Full sync because their owner can no longer sign in (``_out_of_reach``)."""
        return sum(len(m.items) or 1 for m in self.marks.values() if not m.held and self._out_of_reach(m))

    async def save(self) -> bool:
        """False when the marks could not be stored, or a root read an event owed could not: the stream position must
        not move past them then."""
        if not self._loaded:
            return False
        # False too when the end dates this run's reads found are kept neither by the schedule nor as marks here. The
        # passed dates handed to these marks (``ExpirySchedule.hand_over``) leave the schedule once they are stored.
        expiries = self.c._expiries
        await expiries.hand_over(self)
        if not await expiries.flush(self):
            return False
        if self._seer_marks_unsaved:
            self.c.logger.warning("box.events.seer_marks_not_saved")
            return False
        try:
            if not self.marks:
                # Nothing pending: the key goes (or is never written), so a settled connector keeps nothing in KV.
                if self._stored:
                    await self.c.config_service.delete_config(self.path)
                    self._stored = False
                await expiries.drop(self, [])
                return True
            stored = {"marks": [expiries.stored(m) for m in self.marks.values()]}
            saved = await self.c.config_service.update_config(self.path, lambda _current: stored, keep_in_cache=False)
        except Exception as e:
            error_class.log_failure(self.c.logger, "box.events.marks_write_failed", e, include_error_text=False)
            return False
        if saved is False:
            self.c.logger.warning("box.events.marks_not_saved", extra={"marks": len(self.marks)})
            return False
        self._stored = True
        # One not dropped is handed over again by a later run, which removes nothing more.
        await expiries.drop(self, stored["marks"])
        return True

    def new_grantees(self) -> list[str]:
        """The linked accounts a pending grant names (a user's, or a group's members by this run's lists): their roots
        are read before the grant's item is written, so the seer walk, finding no grant of theirs on it in the graph
        yet, lists what the share now opens that no PipesHub user saw before."""
        out: set[str] = set()
        for mark in self.marks.values():
            # A share given and dated in one sync is one mark, whose last event is the date's.
            if mark.kind != 'item' or mark.attempts or mark.event_type not in _WIDENING_ACL | _EXPIRY_SET:
                # One tried before raised them then, and their own marks say whether that walk is still to be made.
                continue
            out.update(mark.shared_with)
            for group_id in mark.groups:
                out.update(self.c._group_members.get(group_id, ()))
        return sorted(b for b in out if b in self.c._linked_users and self.c._may_act_as(b))

    @property
    def narrowing_pending(self) -> bool:
        return any(m.narrowing for m in self.marks.values())

    def _add(self, mark: Mark) -> None:
        held = self.marks.setdefault(mark.key, mark)
        if held is not mark:
            held.merge(mark)
        held.owed_at = get_epoch_timestamp_in_ms()
        if mark.moved:
            held.moved_at = held.owed_at

    def settle_older(self, started_at: int, kept: set[str]) -> None:
        """A full sync that started then (ms) ran to the end, and what it did not see is unlinked: a change read before it is
        settled, and applied later, once a refused account is let in, say, would bring back what is gone. So is an older move whose
        item has a change read since, which stays. What only owes content stays too (an account's walk, a closed folder's listing),
        and so does a removal the graph has not applied: a full sync leaves the grants of an item whose collaborators it could not
        read. ``kept``: the items it could not ask about, and left as they are stored."""
        for key, mark in list(self.marks.items()):
            if mark.id in kept:
                continue
            if mark.moved_at <= started_at:
                mark.moved, mark.moved_to = False, None
            owes = mark.kind == OWNER_WALK or mark.event_type == LISTING_REFUSED or (mark.kind == 'item' and mark.revocations)
            if mark.owed_at <= started_at and not owes:
                self.marks.pop(key)

    # ---- reading a page ----------------------------------------------------------------------------------------

    async def read(self, events: list[Any], *, live: bool, reached: Optional[set[str]] = None, repeats: bool = False) -> None:
        """Turn a page into marks, in Box's time order. Live revocations and deletes are applied here, before any mark
        is stored. ``reached``: items a walk of this run just wrote from a complete read; replayed marks on them are
        dropped. ``repeats``: each run reads these events until the owed walk is through, and the stream then goes on from
        before them. A folder that came with its content is walked for that last reading, not in each run."""
        deletes: list[str] = []
        joined: list[str] = []
        left: list[str] = []
        carried: dict[str, list[list[str]]] = {}
        for event in sorted(events, key=_sort_key):
            if self.c._sign_in_refused:
                return
            event_id = _id(_get(event, 'event_id'))
            if event_id:
                if event_id in self.seen:
                    continue
                self.seen.add(event_id)
            out = classify(event, live=live)
            if out.unparsable:
                self._unparsable(event)
                continue
            if live:
                # Box changed these after any read a walk of this run made of them: the apply reads them afresh.
                self.c._forget_reads([out.delete or ''] + [m.id for m in out.marks if m.kind == 'item'])
            if out.delete:
                held = self.marks.pop(f"item:{out.delete}", None)
                if held is not None and held.revocations:
                    # A removal not applied yet goes with the delete, in case the delete fails too.
                    carried.setdefault(out.delete, []).extend(held.revocations)
                deletes.append(out.delete)
                continue
            if out.revocation is not None and await self._revoke(out.revocation) != APPLIED and out.marks:
                # Not applied (a graph fault, or no grantee found): kept on the mark and retried first, every run,
                # until it is.
                out.marks[0].revocations.append([out.revocation.principal_type, out.revocation.principal_id])
                out.marks[0].narrowing = True
            if out.joined:
                joined.append(out.joined)
            if out.left:
                left.append(out.left)
            for mark in out.marks:
                if mark.kind == 'item':
                    mark.restore = mark.restore and not repeats
                    if mark.id in deletes:
                        # Restored after its delete on this page: read it again instead.
                        deletes = [d for d in deletes if d != mark.id]
                        if carried.get(mark.id):
                            # The removals the delete carried stay owed until applied or the read writes Box's state.
                            mark.revocations.extend(carried.pop(mark.id))
                            mark.narrowing = True
                    if mark.replay and reached is not None and mark.id in reached:
                        continue
                    if live and mark.owner and mark.id in self.c._scope.folders.folder_ids:
                        # The folder filter names it: it may have changed hands, and perhaps nobody who sees it now can
                        # be asked.
                        await self.c._remember_folder_owner(mark.id, {'id': mark.owner})
                self._add(mark)
        if deletes:
            await self._delete(deletes, carried)
        if joined:
            await self._seer_marks(joined)
        if left:
            await self._seer_marks(left, trigger=LEFT_TRIGGER)

    def _unparsable(self, event: object) -> None:
        event_type = str(_get(event, 'event_type') or '')
        source = _get(event, 'source')
        keys = sorted(source.keys()) if isinstance(source, Mapping) else []
        self.unparsable[event_type] += 1
        self.c.logger.warning("box.events.unparsable", extra={"event_type": event_type, "source_keys": ",".join(keys)})

    async def _revoke(self, revocation: Revocation) -> str:
        """Remove the grantee's own grant on the item now. ``APPLIED`` once the graph's answer is known: the edge went,
        or the stored record holds none. ``UNSURE`` when the lookup finds no grantee (not a linked account, no stored
        group): an empty answer is never taken as done on its own, so the removal stays on its mark until a later
        lookup finds the grantee or the mark's read writes Box's state. ``FAILED`` on a graph fault; the lookups raise
        on an outage instead of answering "not held". The caller keeps anything not applied and retries it first,
        every run."""
        c = self.c
        processor = c.data_entities_processor
        kind = revocation.principal_type
        if await c._copies_no_source_access():
            # Unlicensed: no grant is removed now. The removal stays on its mark for a licensed run, since a full sync
            # that Box refuses a collaborator read on keeps the stored grant.
            return UNSURE
        try:
            if kind == 'GROUP':
                group = await processor.get_user_group_by_external_id(
                    c.connector_id, revocation.principal_id, raise_on_error=True,
                )
                node_id = getattr(group, 'id', None) if group is not None else None
            else:
                user = await processor.get_user_by_source_id(revocation.principal_id, c.connector_id, raise_on_error=True)
                node_id = getattr(user, 'id', None) if user is not None else None
            if not node_id:
                c.logger.info("box.events.revocation_unsure", extra={"item_id": revocation.item_id, "principal_type": kind})
                return UNSURE
            removed = await processor.remove_principal_grant(c.connector_id, revocation.item_id, kind, node_id)
            self.revoked += removed or 0
            c.logger.info("box.events.revoked_on_read",
                          extra={"item_id": revocation.item_id, "principal_type": kind, "edges": removed or 0})
            return APPLIED
        except Exception as e:
            error_class.log_failure(
                c.logger, "box.events.revocation_failed", e, include_error_text=False, item_id=revocation.item_id,
                principal_type=kind,
            )
            return FAILED

    async def _retry_revocations(self, mark: Mark) -> set[str]:
        """The mark's removals not applied yet, tried again. What is still left (``UNSURE``, ``FAILED``) stays on it."""
        left, outcomes = [], set()
        for kind, principal_id in mark.revocations:
            outcome = await self._revoke(Revocation(mark.id, kind, principal_id))
            if outcome != APPLIED:
                left.append([kind, principal_id])
                outcomes.add(outcome)
        mark.revocations = left
        return outcomes

    async def retry_revocations(self) -> None:
        """Every removal kept on a mark, tried again. Graph calls only, no Box call, so a run that cannot read Box (or
        cannot walk) still takes them; the marks themselves stay for their reads."""
        for mark in list(self.marks.values()):
            if self.c._sign_in_refused:
                return
            if mark.revocations:
                await self._retry_revocations(mark)

    async def _delete(self, item_ids: list[str], carried: Optional[dict[str, list[list[str]]]] = None) -> None:
        """Deletes, applied when read. One that fails is kept as a mark (with any removal its item still owed) and tried
        again."""
        for item_id in item_ids:
            if await self._settles(self.c._execute_deletions([item_id])):
                self.marks.pop(f"delete:{item_id}", None)
            else:
                self._add(Mark('delete', item_id, narrowing=True, event_type='DELETE',
                               revocations=list((carried or {}).get(item_id, []))))
    async def _seer_marks(self, box_ids: list[str], *, now: bool = False, trigger: Optional[str] = None) -> None:
        """A linked account added to a group, or granted an item the graph does not hold, may now see shares at its root
        that the graph does not hold: its root is owed a read (the walk's discovery of a user's root), made in this run after the events,
        and kept until it completes. One a group or a share was taken from (``LEFT_TRIGGER``) may no longer see some of
        what its "Shared with Me" holds: the same read says what stays."""
        wanted = sorted({b for b in box_ids if b in self.c._linked_users and b not in self.c._cannot_sign_in_ids})
        if not wanted:
            return
        try:
            stored = await self.c.raise_seer_marks(wanted, trigger or ("shared_with" if now else "group_joined"))
        except Exception as e:
            error_class.log_skipped_failure(self.c.logger, "box.events.seer_marks_failed", e, include_error_text=False)
            stored = False
        if stored is False:
            # Not stored: the page stays unsaved, so the stream does not move past the event that owed the read.
            self._seer_marks_unsaved = True
            return
        self.c._seers_raised = True

    async def _settles(self, work: Any) -> bool:  # noqa: ANN401
        """Run one mark's work with its own read flag: whether it read everything it needed. The run's flag is left as
        it was, so a mark kept for later does not make a walk's coverage incomplete. The calls of a read for an end
        date (``_end_date_read``) count in the schedule's ``read_calls``."""
        run_complete = self.c._read_complete
        self.c._read_complete = True
        counted, self._end_date_read = self._end_date_read, False
        calls = self.c._box_calls() if counted else 0
        try:
            await work
            # Its own flag alone: a delete, say, reads no content, and is done although Box refuses the app.
            return self.c._read_so_far and not self.c._sign_in_refused
        except Exception as e:
            error_class.log_failure(self.c.logger, "box.events.mark_failed", e, include_error_text=False)
            return False
        finally:
            self.c._read_complete = run_complete
            if counted:
                self.c._expiries.read_calls += max(0, self.c._box_calls() - calls)

    # ---- applying marks ----------------------------------------------------------------------------------------

    async def apply(self, *, narrowing_only: bool = False) -> None:
        """Apply the pending marks, narrowing ones first (each holding a removal not applied yet retries it before
        anything is read for it): deletes, then groups (an ACL naming a group needs it stored), then users, then items,
        folders first: Box logs one COPY for a folder with all that is in it, and a file read before it would store the
        folder alone, which then counts as known.
        ``narrowing_only``: while a walk is owed, the walk reads what widens. A mark whose work fails stays for the next
        run, and its attempts count once a run. One that would read content waits, and no try is counted, while Box
        refuses the app. One whose reader Box refuses gives way, after ``MAX_MARK_ATTEMPTS`` runs, to one read of all
        that account sees (``owe_account``), so a long refusal does not pile up marks; one that takes access away, or
        whose reader is not in PipesHub, never does, and waits for them (``_waits_for_its_readers``)."""
        order = {'delete': 0, 'group': 1, 'user': 2, 'item': 3, OWNER_WALK: 4}
        stuck_now = False
        if self.c.data_entities_processor.full_sync_running(self.c.connector_id) is True:
            # A manual Full sync walks all of Box: what a held owner walk is owed for is read by it.
            for mark in self.marks.values():
                mark.held = False
        due = self._stuck_due()
        for mark in sorted(self.marks.values(),
                           key=lambda m: (not m.revocations, not m.narrowing, order.get(m.kind, 9),
                                          m.kind == 'item' and m.item_type != 'folder', m.id)):
            if self.c._sign_in_refused:
                return
            if narrowing_only and not mark.narrowing:
                continue
            if self.c._app_refused and mark.kind in ('item', OWNER_WALK):
                continue
            spent = mark.kind == OWNER_WALK and self.c._owner_walk_calls >= OWNER_WALK_CALLS_PER_RUN
            if (_stuck(mark) and mark.key not in due) or spent:
                if mark.key not in self._passed_this_run:
                    self._passed_this_run.add(mark.key)
                    mark.waited += 1
                continue
            if mark.kind == 'item' and mark.replay:
                if self.replay_reads >= REPLAY_READS_PER_RUN:
                    continue
                if self.c._replay_reads >= REPLAY_READS_PER_RUN:
                    # The run's budget too, however many reconcilers it applies marks with.
                    continue
                self.c._replay_reads += 1
                self.replay_reads += 1
            waits = self._waits_for_its_readers(mark)
            end_date_read = None if waits else self.c._expiries.reads_now(mark)
            left = await self._retry_revocations(mark) if mark.revocations else set()
            if end_date_read is False or (waits and FAILED not in left):
                # Its removals are tried (graph only), and its read waits: for its readers, for the date this process
                # holds, or for a run with a read for an end date to spare.
                continue
            self._end_date_read = end_date_read is True
            mark.refused, mark.waits_for, mark.ungranted, mark.placeless = set(), set(), False, False
            if FAILED in left:
                # The graph refused the removal: nothing is read for this mark until the removal is applied.
                settled = False
            elif mark.kind == 'delete':
                settled = await self._settles(self.c._execute_deletions([mark.id]))
            elif mark.kind == 'group':
                settled = await self._settles(self._apply_group(mark))
            elif mark.kind == 'user':
                settled = await self._settles(self._apply_user(mark))
            elif mark.kind == OWNER_WALK:
                settled = await self._settles(self._walk_owner(mark))
            else:
                settled = await self._settles(self._apply_item(mark)) and not mark.ungranted
            if settled:
                if mark.revocations and await self.c._copies_no_source_access():
                    # Unlicensed: the read wrote no grants, so the removal is still owed.
                    continue
                self.marks.pop(mark.key, None)
                continue
            if mark.key in self._failed_this_run or self.c._app_refused or (
                mark.moved and self.c._moved_asks > MOVED_ASKS_PER_RUN
            ):
                # Counted once a run, and not when it was put off.
                continue
            self._failed_this_run.add(mark.key)
            mark.attempts += 1
            mark.waited = 0
            if mark.placeless:
                # The access it stands for is taken: a few runs look for where the item is, then a walk or its next event does.
                if mark.attempts >= MAX_MARK_ATTEMPTS:
                    self.marks.pop(mark.key, None)
                continue
            self.c.logger.warning(
                "box.events.mark_kept",
                extra={"mark_kind": mark.kind, "item_id": mark.id, "attempts": mark.attempts, "narrowing": mark.narrowing},
            )
            if mark.refused:
                # Its readers' trouble, which the admin is told of by account (``BoxConnector._set_aside``).
                if (
                    mark.attempts >= MAX_MARK_ATTEMPTS and not mark.revocations and not mark.narrowing
                    and mark.refused <= await self.c.in_pipeshub()
                ):
                    self.marks.pop(mark.key, None)
                    for box_id in sorted(mark.refused):
                        self.owe_account(box_id)
                continue
            if mark.kind != OWNER_WALK and not mark.narrowing and mark.attempts == MAX_MARK_ATTEMPTS:
                stuck_now = True
            if mark.attempts >= STUCK_ATTEMPTS_BEFORE_WALK and mark.owner in await self.c.in_pipeshub():
                self._owe_owner_walk(mark)
        self.report()
        if stuck_now:
            await self._tell_unread()

    def _waits_for_its_readers(self, mark: Mark) -> bool:
        """A change that takes access away, or one of who is not in PipesHub, tried ``MAX_MARK_ATTEMPTS`` runs, and all it
        waits for Box refused in this run too: passed by with no call. The first run in which one of them may be acted as
        tries it."""
        return (
            mark.attempts >= MAX_MARK_ATTEMPTS
            and bool(mark.waits_for) and mark.waits_for <= self.c._refused_ids
        )

    async def _taken_away(self, mark: Mark) -> None:
        """The item itself is read and written, so what a change took away from it is gone. What may still be missing (what
        a folder holds that Box does not list, the grant of a group it does not show) only adds: the mark is tried less and
        less often from here on, not in every run for good."""
        c = self.c
        if not c._read_complete or (mark.moved and mark.refused) or (mark.revocations and await c._copies_no_source_access()):
            return
        mark.narrowing, mark.moved, mark.regroup, mark.revocations = False, False, False, []

    def _stuck_due(self) -> set[str]:
        """The stuck marks this run tries: each whose wait is over, at most ``STUCK_READS_PER_RUN``, longest waiting
        first, owner walks among them (``OWNER_WALKS_PER_RUN``, counted across this run's reconcilers). One left out
        waits a run more, so it comes first next time."""
        # An owner walk that costs no call settles whatever its wait, held or not.
        ready = [
            m for m in self.marks.values() if _stuck(m)
            and (self._costs_nothing(m) or (self._can_try(m) and not m.held and m.waited + 1 >= _runs_apart(m)))
        ]
        ready.sort(key=lambda m: (-m.waited, m.key))
        walks_left = OWNER_WALKS_PER_RUN - self.c._owner_walks_made
        due: set[str] = set()
        for m in ready:
            if len(due) >= STUCK_READS_PER_RUN:
                break
            if m.kind == OWNER_WALK and not self._costs_nothing(m):
                if walks_left <= 0:
                    continue
                walks_left -= 1
            due.add(m.key)
        return due

    def _costs_nothing(self, mark: Mark) -> bool:
        """An owner walk this run settles, or tries again later, without a Box call: a full walk covered it, a walk of
        the owner was made already, or nothing the owner has is left to read."""
        return mark.kind == OWNER_WALK and (
            self._covered(mark) or mark.id in self.c._owner_walks or self._nothing_left(mark)
        )

    def _covered(self, mark: Mark) -> bool:
        """A full walk of this run read everything every PipesHub user sees: what it did not reach, no one in PipesHub
        sees. A walk resumed past roots an earlier run finished did not read those again, so of their owners it covers
        only what was owed before it started."""
        c = self.c
        if not c._full_walk_covered or mark.id in c._refused_ids:
            return False
        skipped = mark.id in c._owners_skipped or None in c._owners_skipped
        return not skipped or mark.owed_at <= c._full_walk_started_at

    def _nothing_left(self, mark: Mark) -> bool:
        """Box shows no one what the owner has: the complete user list no longer has the account (many missing at once
        wait for the next lists), or shows it unable to sign in and its content hidden from its collaborators."""
        c = self.c
        if not c._user_list_complete:
            return False
        if mark.id in c._cannot_sign_in_ids:
            return mark.id in c._hidden_owners
        return mark.id not in c._linked_users and not c._accounts_held

    def _out_of_reach(self, mark: Mark) -> bool:
        """An owner walk no run can make: the owner can no longer sign in, but Box still shows the content to its
        collaborators. Only a full walk reads it, as them."""
        c = self.c
        return mark.kind == OWNER_WALK and mark.id in c._cannot_sign_in_ids and mark.id not in c._hidden_owners

    def _can_try(self, mark: Mark) -> bool:
        """Every mark but an owner walk of an account this run cannot act as: that one waits, and no try is counted."""
        return mark.kind != OWNER_WALK or (mark.id in self.c._linked_users and self.c._may_act_as(mark.id))

    def _owe_owner_walk(self, mark: Mark) -> None:
        """An item that still cannot be read is left to a walk of its owner's content, which reads it the way a full
        sync does. Only for an owner the run can act as; any other keeps its mark, tried at the longest spacing."""
        c = self.c
        owner = mark.owner
        if mark.kind != 'item' or mark.narrowing or mark.revocations or not owner or mark.event_type == LISTING_REFUSED:
            # A walk would only meet a folder Box does not list once more.
            return
        if owner not in c._linked_users or not c._may_act_as(owner):
            return
        self.marks.pop(mark.key, None)
        walk = self.marks.setdefault(f"{OWNER_WALK}:{owner}", Mark(OWNER_WALK, owner, event_type="STUCK"))
        if mark.id not in walk.items:
            walk.items.append(mark.id)
        walk.owed_at = get_epoch_timestamp_in_ms()
        c.logger.warning("box.events.owner_walk_owed", extra={"item_id": mark.id, "source_user_id": owner})

    async def _walk_owner(self, mark: Mark) -> None:
        """Walk the owner's root as the owner, as an account linked anew is walked. An owner walked already in this run
        (by an owner walk, a restore or the full walk) is not walked again: the mark settles only with that walk."""
        c = self.c
        if self._covered(mark):
            return
        walked = c._owner_walks.get(mark.id)
        if walked is not None:
            c._read_complete = c._read_complete and walked
            return
        if self._nothing_left(mark):
            return
        if not self._can_try(mark):
            # Not listed by a list read in part, refused in this run only, or unable to sign in with content still shown.
            c._read_complete = False
            return
        if mark.id not in await c.in_pipeshub():
            # Not in PipesHub: their account is never read for it. Under In one full walk pays it once they may be asked, as
            # it places what PipesHub's users see of theirs, and settles this (``_covered``). Else nothing was missed.
            folders = c._scope.folders
            if not folders.exclude and not folders.is_everything:
                answer = await c.data_source.for_user(mark.id).folders_get_folder_by_id('0', fields='id')
                c._read_complete, c._walk_again = False, c._walk_again or answer.success
                if not answer.success:
                    await c._note_failed_read_as(mark.id, answer)
            return
        c._owner_walks_made += 1
        first = c._owner_walk_calls == 0
        # Only the walk's own calls count: content fetches and previews the process serves meanwhile run in their own
        # contexts, so they neither stop the walk early nor hold a walk that fits.
        with counting_calls() as counted:
            def calls_left() -> bool:
                return (c._owner_walk_calls + counted.calls < OWNER_WALK_CALLS_PER_RUN
                        and (c._walk_budget is None or c._walk_budget()))

            limited = mark.event_type != ACCOUNT_REFUSED
            walk = await c._run_sync_for_user(c._linked_users[mark.id], budget=calls_left if limited else None)
        c._owner_walk_calls += counted.calls
        if not self._can_try(mark) and not self._nothing_left(mark):
            # The account stopped signing in during the walk: Box's refusals from then on read as settled answers.
            c._read_complete = False
        c._owner_walks[mark.id] = c._read_complete
        if walk is None or not walk.report.stopped or c._sign_in_refused:
            return
        unreached = [i for i in mark.items if i not in walk.reached]
        if mark.items and not unreached:
            # Stopped after reading what it is owed for: settled.
            c._read_complete = True
            return
        if first and limited and c._owner_walk_calls >= OWNER_WALK_CALLS_PER_RUN:
            # The whole limit was not enough: walked again within it, it would stop at the same place.
            mark.held = True

    async def _tell_unread(self) -> None:
        """Once, when a change that adds content or access first reaches ``MAX_MARK_ATTEMPTS`` failed runs. The text
        holds no count, so the platform's repeat backoff keeps several such runs to one notice."""
        c = self.c
        try:
            await c.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=c._notification_title("some Box changes could not be read"),
                message=(f"Some new or changed Box files, folders or shares could not be read back after "
                         f"{MAX_MARK_ATTEMPTS} syncs, so they may be missing from search. The connector keeps trying, "
                         "less often over time, and then reads all of the owner's files again."),
            )
        except Exception as e:
            c.logger.warning("box.events.unread_notice_failed", extra={"error_class": type(e).__name__})

    def report(self) -> None:
        """Set or clear the card's items: narrowing changes Box kept refusing, and events the connector could not
        read."""
        stuck = sum(1 for m in self.marks.values() if m.narrowing and m.attempts >= MAX_MARK_ATTEMPTS)
        # An account Box refuses is told by a notice of its own, by account.
        unread = sum(1 for m in self.marks.values() if _stuck(m) and m.event_type != ACCOUNT_REFUSED)
        held, away = self.held_items(), self.out_of_reach_items()
        replace_action_item(self.c, UNREAD_ITEM, ActionItem(
            code=UNREAD_ITEM,
            title="Some new Box content could not be read",
            message=(f"{unread} new or changed Box item(s) could not be read back after {MAX_MARK_ATTEMPTS} syncs. "
                     "The connector keeps trying, less often over time, and then reads the owner's files again."
                     + (f" {held} item(s) wait for a manual Full sync: reading the owner's files again reached a sync's "
                        "limit of Box calls." if held else "")
                     + (f" {away} item(s) wait for a manual Full sync: their owner can no longer sign in to Box."
                        if away else "")),
        ) if unread else None)
        replace_action_item(self.c, UNAPPLIED_ITEM, ActionItem(
            code=UNAPPLIED_ITEM,
            title="Some Box changes could not be applied",
            message=(f"{stuck} change(s) that take access away in Box could not be read back after "
                     f"{MAX_MARK_ATTEMPTS} syncs. The connector keeps trying on every sync."),
        ) if stuck else None)
        if self.unparsable:
            replace_action_item(self.c, UNPARSABLE_ITEM, ActionItem(
                code=UNPARSABLE_ITEM,
                title="Some Box events could not be read",
                message=(f"{sum(self.unparsable.values())} Box sharing or group event(s) named no item or group, so "
                         "they could not be applied. The next full sync reads every item again."),
            ))

    async def _apply_group(self, mark: Mark) -> bool:
        """Read the group's members again and store them; a group Box answers 404 for is deleted with its members'
        links. Unlicensed, no member is read: the stored members stay as they are. False when Box or a store would not
        say who is in it, a refusal that settles the group's own mark (every run reads the groups again) among them."""
        c = self.c
        if await c._copies_no_source_access():
            return True
        processor = c.data_entities_processor
        memberships: list[dict] = []
        offset, limit = 0, 1000
        while True:
            response = await c.data_source.groups_get_group_memberships(group_id=mark.id, limit=limit, offset=offset)
            if not response.success:
                if getattr(response, 'status', None) == 404:
                    if await processor.get_user_group_by_external_id(
                        c.connector_id, mark.id, raise_on_error=True,
                    ) is not None:
                        await processor.on_user_group_deleted(external_group_id=mark.id, connector_id=c.connector_id)
                    c._group_members.pop(mark.id, None)
                    return True
                c._mark_read_incomplete(response)
                return False
            data = c._to_dict(response.data)
            entries = data.get('entries') or []
            memberships.extend(entries)
            offset += len(entries)
            if not entries or offset >= int(data.get('total_count') or 0):
                break
        stored = await processor.get_user_group_by_external_id(c.connector_id, mark.id, raise_on_error=True)
        try:
            stored_users = await processor.get_all_app_users(connector_id=c.connector_id, raise_on_error=True)
        except Exception as e:
            # Answered as no users, saving the group would take its members: the mark stays (the read is incomplete),
            # and the run ends partial.
            c._group_members_unmapped(e)
            return False
        users = {(u.email or '').lower(): u for u in stored_users if u.email}
        members = [users[login] for m in memberships
                   if (login := str(((m.get('user') or {}).get('login')) or '').lower()) in users]
        group = AppUserGroup(
            app_name=c.connector_name, connector_id=c.connector_id, source_user_group_id=mark.id,
            name=(getattr(stored, 'name', None) or mark.name or ''), org_id=processor.org_id,
        )
        await processor.on_new_user_groups([(group, members)])
        c._group_members[mark.id] = [str(m['user']['id']) for m in memberships if (m.get('user') or {}).get('id')]
        return True

    async def _apply_user(self, mark: Mark) -> None:
        """``EDIT_USER``: read the account's status. One that can no longer sign in is withdrawn now, and its content
        hidden from its collaborators when Box hides it. Others are left to the run's user list."""
        c = self.c
        user = c._linked_users.get(mark.id)
        if mark.event_type != 'EDIT_USER' or user is None:
            return
        from app.connectors.sources.box.connector import (
            ACCOUNT_STATUS_FIELDS,
            SIGN_IN_STATUSES,
        )

        response = await c.data_source.users_get_user_by_id(mark.id, fields=ACCOUNT_STATUS_FIELDS)
        if not response.success:
            if getattr(response, 'status', None) == 404:
                return
            c._mark_read_incomplete(response)
            return
        account = c._to_dict(response.data)
        status = account.get('status')
        if status and status not in SIGN_IN_STATUSES:
            c._cannot_sign_in_ids = c._cannot_sign_in_ids | {mark.id}
            await c._withdraw_unable_account(
                user, hidden=account.get('is_collaborated_content_available_when_owner_inactive') is not True,
            )

    async def _apply_item(self, mark: Mark) -> None:
        """Read the item again as an identity that can read all of it (its owner first) and write what Box shows."""
        c = self.c
        processor = c.data_entities_processor
        for group_id in mark.groups:
            stored = await processor.get_user_group_by_external_id(c.connector_id, group_id, raise_on_error=True)
            if stored is None and not await self._apply_group(Mark('group', group_id)):
                # Written all the same, but without the grant of a group that is not stored: the mark stays for it.
                mark.ungranted = True
        existing = await self._linked_record(mark.id)
        is_folder = (mark.item_type or '') == 'folder' or (
            existing is not None and existing.mime_type == MimeTypes.FOLDER.value
        )
        if mark.owner and await c._owner_left_out(mark.owner, [mark.id]):
            # The owner filter leaves the owner's content out: not read; a stored record goes to the scope removal.
            return
        moved_into = await self._moved_into(mark) if existing is not None else None
        candidates = []
        for box_id in (mark.owner, existing.external_record_group_id if existing is not None else None, mark.actor):
            if box_id and box_id not in candidates:
                candidates.append(str(box_id))
        entry, owner = None, None
        owners = {b for b in (mark.owner, existing.external_record_group_id if existing is not None else None) if b}
        # Whose refusal is waited for: an owner's; the actor's only when Box names no owner.
        readers = owners or set(candidates)
        answered: set[str] = set()
        # Box says 404 to someone who has no access: whoever gets a 403 sees the item, and only the app is kept from it.
        closed: set[str] = set()
        for box_id in candidates:
            if c._sign_in_refused or not c._may_act_as(box_id):
                mark.refused |= {box_id} & readers & c._refused_ids
                continue
            response = await c._read_as(box_id, mark.id, is_folder=is_folder)
            if response.success:
                entry, owner = c._to_dict(response.data), box_id
                break
            if response.status == 404 and box_id in owners and await in_trash(
                    c.data_source.for_user(box_id), mark.id, is_folder=is_folder, to_dict=c._to_dict):
                # Box documents a plain 404 as "not found, or no access": only the owner's trash read finding it is
                # taken as gone.
                await c._execute_deletions([mark.id])
                return
            if c._refused_as_user(response) and box_id in c._linked_users:
                # Whose trouble it is: the account's (it left, or Box refuses it now), or the app's.
                await c._settle_refused_as_user(c._linked_users[box_id], response)
                if c._app_refused:
                    return
                mark.refused |= {box_id} & readers & c._refused_ids
            if c._refused_as_user(response):
                # Box will not let the app act as this account (outside the enterprise, deactivated): the next
                # candidate reads it.
                continue
            if not c._is_final_answer(response):
                c._mark_read_incomplete(response)
                return
            if box_id in c._linked_users:
                answered.add(box_id)
                if response.status == 403:
                    closed.add(box_id)
        if entry is None:
            read = False
            if existing is not None:
                reach = self._moved_reach(mark, existing, moved_into, closed)
                # Where it is now is not known: everyone who read it is asked, through a folder too.
                lost = reach == MOVED_ON or (bool(reach) and moved_into is None and mark.moved_to != '0')
                unasked: Optional[set[str]] = set() if lost else None
                read = await self._read_as_grantee(
                    mark, existing, is_folder=is_folder, tried=set(candidates), unasked=unasked, moved_into=moved_into, above=lost,
                )
                if reach and not read and processor.full_sync_running(c.connector_id) is True:
                    # The walk that follows says where it is. Written here it would count as seen, and the unlink pass it by.
                    c._read_complete = False
                elif reach and not read and not c._sign_in_refused and not c._app_refused:
                    await self._settle_moved(mark, existing, moved_into, reach, nobody=read is False and not unasked)
            if existing is None and mark.shared_with:
                # Not stored, and its owner cannot be acted as: the grantee's root is read the walk's way (owner first,
                # each child under the folder it is listed in), later in this run.
                await self._seer_marks(mark.shared_with, now=True)
            if (mark.owner or next(iter(owners), None)) in answered:
                # Its owner answered, finally: nobody else is waited for.
                mark.refused = set()
            if mark.refused and (mark.moved or not read):
                # Who reads it is refused, not the item; and of a move, only its owner says where the item is now.
                mark.waits_for = mark.refused if read is not None else set()
                c._read_complete = False
            return
        if is_gone(entry):
            await c._execute_deletions([mark.id])
            return
        ds = c.data_source.for_user(owner)
        if not await c._in_scope(entry, owner, None, owner_view=True):
            # The folder and owner filters leave it out, or nobody can say yet: not written, and no folder above it is made
            # for it.
            return
        drive = str((entry.get('owned_by') or {}).get('id') or '')
        path = (entry.get('path_collection') or {}).get('entries') or []
        if existing is not None and drive != owner and all(str(above.get('id')) == '0' for above in path):
            # Read by its last owner or by who changed it, whose path stops at what is shared with them: the move says where it is, or
            # who reads the folder it is stored in. An active owner's item keeps its stored place anyway (``_process_box_entry``).
            into = moved_into
            if not mark.moved and drive not in c._synced_box_user_ids:
                into = await self._seen_in_its_folder(mark, existing, owner, is_folder=is_folder)
            if into is not None:
                # By its stored path: a new one would be written to all that a folder holds.
                above = (await c._stored_path(into) or into.record_name).strip('/')
                entry['path_collection'] = {'entries': [{'id': into.external_record_id, 'name': above}]}
        if not is_folder:
            await c._write_owner_entries(owner, [entry], ds=ds)
            await self._taken_away(mark)
        elif existing is None:
            # Not stored: copied, restored or moved in. Its subtree is walked as its owner, by a retry too: the folder itself
            # is stored by then, so a walk cut short would leave out what it holds for good.
            mark.restore = True
            await c._fetch_and_sync_folders_for_owner(owner, [mark.id])
        else:
            # Restored from the trash: its children were trashed with it and come back with a walk of it. Set before the
            # folder is written and kept with the mark, so a retry walks it again though the folder itself is live by then.
            mark.restore = mark.restore or existing.is_deleted
            await self._reread_known_folder(owner, entry, existing, ds, mark=mark)
            await self._taken_away(mark)
            if mark.restore:
                await c._fetch_and_sync_folders_for_owner(owner, [mark.id], path=entry.get('path_collection'))
        if mark.shared_with:
            await self._link_shared_with(mark, entry)
        if mark.moved and mark.owner in mark.refused:
            # Read by someone else, whose view does not say where in its owner's tree the item is now.
            mark.waits_for = mark.refused if c._read_complete else set()
            c._read_complete = False

    async def _seen_in_its_folder(self, mark: Mark, existing: "Record", reader: str, *, is_folder: bool) -> Optional["Record"]:
        """The folder of an item whose owner cannot be asked, and above which ``reader`` sees none: where the first of those who read the
        folder it is stored in sees it. None when none of them sees it in a stored one: it left, by a move of its owner's, say, which Box
        did not log. It stays when nobody can be asked, and while Box does not answer; then the mark stays too."""
        c, folder = self.c, existing.parent_external_record_id
        if not folder:
            return None
        readers = await c._grantees_of(folder, above=True)
        if readers is None:
            c._read_complete = False
        left = False
        for box_id in readers or ():
            if box_id == reader or not c._can_read_as(box_id):
                continue
            response = await c._read_as(box_id, mark.id, is_folder=is_folder)
            if c._refused_as_user(response):
                await c._settle_refused_as_user(c._linked_users[box_id], response)
                if not c._app_refused:
                    continue
            if not response.success and not c._is_final_answer(response):
                c._mark_read_incomplete(response)
                left = False
                break
            seen, _ = await self._seen_place(c._to_dict(response.data) if response.success else {}, None, '')
            if seen is not None:
                return seen
            left = True
        return None if left else await self._linked_record(folder)

    async def _moved_into(self, mark: Mark) -> Optional["Record"]:
        """The stored folder a move put the item in, or None (not stored, the owner's root, or not named)."""
        if not mark.moved or not mark.moved_to or mark.moved_to in ('0', mark.id):
            return None
        return await self._linked_record(mark.moved_to)

    async def _linked_record(self, external_id: str) -> Optional["Record"]:
        """The stored record with this Box id. None too for one a full sync unlinked: written from what its node says of its
        folder and its drive, it would come back."""
        record = await self.c.data_entities_processor.get_record_by_external_id(self.c.connector_id, external_id, raise_on_error=True)
        return record if record is not None and (record.is_deleted or await self.c._linked([record])) else None

    @staticmethod
    def _moved_drive(mark: Mark, moved_into: Optional["Record"]) -> str:
        """The owner a moved item has now: that of the stored folder it went into, which may have moved on since, else the
        one its move names."""
        return str((moved_into.external_record_group_id if moved_into is not None else None) or mark.owner or '')

    @staticmethod
    def _names(folder: Optional["Record"], drive: str) -> Optional[str]:
        """The drive a record stored in this folder names: none in a folder that names none, as its owner was never synced.
        Only what names none, or the same one, inherits from it."""
        return drive if folder is None or folder.external_record_group_id else None

    def _moved_reach(self, mark: Mark, existing: "Record", moved_into: Optional["Record"], closed: set[str]) -> Optional[str]:
        """What a move says about an item its owner's read does not show:
        - ``UNREACHABLE_OWNER``: it belongs now to an owner the app cannot act as (unable to sign in, refused As-User, or
          outside the managed users), or one who sees it where the move put it while Box keeps it from the app (``closed``),
          and is not stored there yet;
        - ``MOVED_ON``: its owner can be acted as and could not read it in the folder the move names, so it moved on since
          (that folder too, say, into a tree the app cannot read), or is gone.
        None: not a move, stored where its move put it, or a move that names no folder."""
        c, drive = self.c, self._moved_drive(mark, moved_into)
        if mark.event_type == LEFT_BEHIND:
            return MOVED_ON
        if not mark.moved or not drive:
            return None
        if drive in closed or not c._may_act_as(drive) or (c._user_list_complete and drive not in c._box_logins):
            parent = moved_into.external_record_id if moved_into is not None else None
            placed = self._names(moved_into, drive) == existing.external_record_group_id and (
                not mark.moved_to or parent == existing.parent_external_record_id
            )
            return None if placed else UNREACHABLE_OWNER
        return MOVED_ON if mark.moved_to and mark.moved_to != '0' else None

    async def _settle_moved(
        self, mark: Mark, existing: "Record", moved_into: Optional["Record"], reach: str, *, nobody: bool,
    ) -> None:
        """A moved item nobody the run can act as could read. The place it left gives nobody it any more: it is stored where
        the move put it, in the drive of its owner now, with what is stored under it, so a later move of that folder takes
        it along.
        - ``UNREACHABLE_OWNER``: the readers of the folder it went into read it there, or nobody, its owner's content hidden.
        - ``MOVED_ON``: it inherits nothing. With its folder not stored, once everyone was asked it leaves the folder it was
          in, which would give it its readers again when it is renamed or moved.
        A grant of its own goes only when everyone who holds one was asked, and Box shows it to none of them (``nobody``).
        Grants go first, so a write that fails after them leaves nothing readable that Box shows to nobody."""
        c = self.c
        processor = c.data_entities_processor
        if mark.event_type == LEFT_BEHIND:
            # The place it had gives nobody it already: only its own grants are left to settle.
            if nobody:
                await processor.remove_grants_from_records([existing.id], c.connector_id)
            if c._read_so_far and existing.parent_external_record_id:
                await c._cut_from_their_place([existing], leave=True)
            mark.placeless, c._read_complete = c._read_so_far, False
            return
        record = await processor.get_file_record_by_id(existing.id)
        if record is None:
            c._read_complete = False
            return
        levels = await self._descendants(mark.id) if record.mime_type == MimeTypes.FOLDER.value else []
        below = [r for level in levels for r in level]
        drive = self._moved_drive(mark, moved_into)
        hidden, moved_on = drive in c._hidden_owners, reach == MOVED_ON
        taken = [record.id] if hidden or (moved_on and nobody) else []
        if hidden:
            taken += [r.id for r in below]
        if taken:
            await processor.remove_grants_from_records(taken, c.connector_id)
        record.inherit_permissions = not moved_on
        if moved_on and moved_into is None:
            await c._cut_from_their_place([record], leave=c._read_so_far)
            # No later move of its folder will settle what is under it: whoever still holds a grant there is asked. After the
            # cut, or everyone who read it through its old place would be asked about each item.
            for r in below:
                unasked: set[str] = set()
                if await self._read_as_grantee(
                    Mark('item', r.external_record_id), r, is_folder=r.mime_type == MimeTypes.FOLDER.value, tried=set(), unasked=unasked,
                ) is False and not unasked:
                    await processor.remove_grants_from_records([r.id], c.connector_id)
        else:
            record.parent_external_record_id = moved_into.external_record_id if moved_into is not None else None
            record.parent_record_type = RecordType.FILE if moved_into is not None else None
            self._keeps_grants(record)
            await self._store_in_drive(record, [], levels, drive, moved_into)
        if not hidden and not (moved_on and nobody and moved_into is not None):
            # Not while an ask of this run failed: that one is made again until Box answers.
            mark.placeless = moved_on and c._read_so_far
            c._read_complete = False

    @staticmethod
    def _keeps_grants(record: "FileRecord") -> None:
        """A record read back from the store and written in another drive: its own grants, its author and its last editor stay
        as stored."""
        record.adds_permissions, record.rewrite_permissions = True, False
        record.people_unknown = [EntityRelations.AUTHORED_BY.value, EntityRelations.LAST_MODIFIED_BY.value]

    async def _store_in_drive(
        self, record: "FileRecord", grants: list[Any], levels: list[list["FileRecord"]], drive: str, folder: Optional["Record"],
    ) -> None:
        """A moved item and what is stored under it, written in this folder as this owner's. As a regroup writes: each
        leaves the old drive while its folder is still there, then everything top-down."""
        from app.connectors.sources.box.connector import box_person

        c, names, below = self.c, self._names(folder, drive), [r for level in levels for r in level]
        # By its owner the hide step finds what names no drive. A managed account's login names the person.
        login = c._box_logins.get(drive) or c._hidden_owners.get(drive)
        owner = box_person({"id": drive, "login": login}) if login else None
        for r in (record, *below):
            # With no group type the processor makes no group for a drive that is not stored.
            r.external_record_group_id, r.record_group_type = names, None
            r.owners = r.owners or ([owner] if owner else [])
        for r in below:
            self._keeps_grants(r)
        if names is None:
            await c._cut_from_their_place([record, *below], drive=NO_DRIVE)
        for level in reversed(levels if names else []):
            await self._write(level)
        await c.data_entities_processor.on_new_records([(record, grants)])
        for level in levels:
            await self._write(level)

    async def _read_as_grantee(
        self, mark: Mark, existing: "Record", *, is_folder: bool, tried: set[str], unasked: Optional[set[str]],
        moved_into: Optional["Record"] = None, above: bool = False,
    ) -> Optional[bool]:
        """No owner the app can act as could read it: one of its stored grantees reads it, and its grants are written
        from that read with its stored place kept, or after a move where it is now (``_seen_place``). With none, it stays
        as stored (a revocation already applied provisionally holds), until a walk reads it. ``above``: those who read it
        through the folders it is stored in are asked too, and one who sees the folder it is in now comes first. Whether one
        read it; None when an ask failed. With ``unasked``, all who hold a grant are asked (``_grantees_of``), and it says who
        could not be."""
        c = self.c
        from app.connectors.sources.box.walk import KEEP_PARENT, Listing

        grantees = await c._grantees_of(mark.id, unasked=unasked, above=above)
        if grantees is None:
            c._read_complete = False
            return None
        best: Optional[tuple[str, dict, Any, Optional[Record], str]] = None         # who read it, and where they see it
        # Who the event just granted it to can read it, whatever the graph holds yet.
        for box_id in [*mark.shared_with, *grantees]:
            if box_id in tried or not c._can_read_as(box_id):
                mark.refused |= {box_id} & c._refused_ids
                continue
            if unasked is not None and not c._asks_where():
                unasked.add(box_id)
                c._read_complete = False
                break
            response = await c._read_as(box_id, mark.id, is_folder=is_folder)
            if not response.success:
                if c._refused_as_user(response):
                    await c._settle_refused_as_user(c._linked_users[box_id], response)
                    if c._app_refused:
                        return None
                    mark.refused |= {box_id} & c._refused_ids
                elif not c._is_final_answer(response):
                    c._mark_read_incomplete(response)
                    if best is None:
                        return None
                    break
                continue
            entry = c._to_dict(response.data)
            acl = await c._read_entry_acl(entry, ds=c.data_source.for_user(box_id))
            if not acl.complete:
                if unasked is not None:
                    unasked.add(box_id)
                continue
            folder, drive = None, existing.external_record_group_id or box_id
            if mark.moved:
                folder, drive = await self._seen_place(entry, moved_into, drive)
            if best is None or folder is not None:
                best = (box_id, entry, acl, folder, drive)
            if folder is not None or not above:
                break
        if best is not None:
            box_id, entry, acl, folder, drive = best
            parent = folder.external_record_id if folder is not None else None
            update = await c._process_box_entry(
                entry, user_id=box_id, user_email=c._linked_users[box_id].email, record_group_id=drive,
                ds=c.data_source.for_user(box_id), listing=Listing(parent if mark.moved else KEEP_PARENT, None, acl),
            )
            # With another owner than that of the drive it is stored in, it left that drive, though no move we know of says so: written there
            # again, it would go on being the old owner's. What is under it goes along. Not in a full sync: its walk follows, and what is
            # written before that would count as seen, what was deleted too.
            named = str((entry.get('owned_by') or {}).get('id') or '')
            rehomed = not mark.moved and (existing.external_record_group_id or named) != named
            if update is not None and (mark.moved or rehomed):
                walked = rehomed and c.data_entities_processor.full_sync_running(c.connector_id) is True
                levels = await self._descendants(mark.id) if is_folder and not walked else []
                await self._store_in_drive(update.record, update.new_permissions or [], levels, named if rehomed else drive, folder)
            elif update is not None:
                await c.data_entities_processor.on_new_records([(update.record, update.new_permissions or [])])
            await self._taken_away(mark)
            if mark.restore and is_folder and not await c._walk_as(entry, box_id):
                c._read_complete = False
            return True
        c.logger.info("box.events.unreadable", extra={"item_id": mark.id})
        if unasked is not None:
            unasked |= mark.refused & {*mark.shared_with, *grantees}
        return False

    async def _seen_place(self, entry: dict, moved_into: Optional["Record"], drive: str) -> tuple[Optional["Record"], str]:
        """The folder and the drive a moved item goes to that someone but its owner read: the nearest stored folder on their
        path to it; else, as that path stops at what is shared with them, the one its move names; else none. And the drive of
        that folder, or its owner's: who reads an item never says whose it is."""
        folder = None
        for above in reversed((entry.get('path_collection') or {}).get('entries') or []):
            if above.get('id') and str(above['id']) != '0':
                folder = await self._linked_record(str(above['id']))
            if folder is not None:
                break
        folder = folder or moved_into
        owner = str((entry.get('owned_by') or {}).get('id') or '') or drive
        return folder, (folder.external_record_group_id if folder is not None else None) or owner

    async def _link_shared_with(self, mark: Mark, entry: dict) -> None:
        """A grant to a linked account: the item joins that account's "Shared with Me" (browse only)."""
        c = self.c
        owner_login = str(((entry.get('owned_by') or {}).get('login')) or '') or None
        items = [
            (mark.id, (mark.item_type or entry.get('type') or 'file'), box_id, c._linked_users[box_id].email, owner_login)
            for box_id in mark.shared_with if box_id in c._linked_users
        ]
        if items:
            await c._fetch_and_sync_items_as_shared_with_me(items)
        mark.refused |= set(mark.shared_with) & c._refused_ids

    # ---- folders ---------------------------------------------------------------------------------------------

    async def _reread_known_folder(
        self, owner: str, entry: dict, existing: "Record", ds: Any, *, mark: Mark,  # noqa: ANN401
    ) -> None:
        """A stored folder, read again on its own. Within its owner (a rename, a move): what is stored under it gets its
        new path from the graph, with no Box call. Into another owner's drive, or with ownership transferred:
        ``_regroup_from_listing``. A regroup an earlier run cut short (the folder in its new drive already) is finished:
        the mark says it began, or, for a move, what the graph stores under the folder is not all in the new drive."""
        c = self.c
        processor = c.data_entities_processor
        update = await c._process_box_entry(
            entry=entry, user_id=owner, user_email="incremental_sync_user", record_group_id=owner, ds=ds,
        )
        if update is None:
            return
        folder = update.record
        new_group = folder.external_record_group_id or None
        regroup = (existing.external_record_group_id or None) != new_group
        levels: list[list[FileRecord]] | None = None
        regroup = regroup or mark.regroup
        if not regroup and mark.moved:
            levels = await self._descendants(existing.external_record_id)
            regroup = any((r.external_record_group_id or None) != new_group for level in levels for r in level)
        if regroup:
            # Out of the drive of an owner whose content Box hides: the grants taken from what is under it come back from
            # a read of each.
            stripped = (existing.external_record_group_id or '') in c._hidden_owners
            await self._regroup_from_listing(owner, entry, update, ds, mark=mark, read_grants=stripped)
            return
        await self._ensure_parent(owner, entry, ds)
        old_path = await c._stored_path(existing)
        if old_path == folder.path or not old_path:
            await processor.on_new_records([(folder, update.new_permissions or [])])
            return
        levels = levels if levels is not None else await self._descendants(existing.external_record_id)
        for level in levels:
            for record in level:
                self._place(record, folder, old_path)
        await processor.on_new_records([(folder, update.new_permissions or [])])
        for level in levels:
            await self._write(level)
        c.logger.info("box.events.paths_rewritten",
                      extra={"item_id": existing.external_record_id, "records": sum(len(lv) for lv in levels)})

    async def _ensure_parent(self, owner: str, entry: dict, ds: Any) -> None:  # noqa: ANN401
        parent_ids = [p.get('id') for p in (entry.get('path_collection') or {}).get('entries') or []
                      if p.get('id') and p.get('id') != '0']
        if parent_ids:
            await self.c._ensure_parent_folders_exist(owner, parent_ids[-1:], ds=ds)

    async def _regroup_from_listing(
        self, owner: str, entry: dict, update: Any, ds: Any, *, mark: Mark | None = None,  # noqa: ANN401
        read_grants: bool = False,
    ) -> None:
        """A folder moved into another owner's drive (or its ownership transferred). What is under it is listed
        as the identity that read the folder, every folder of it, before anything is written, and only what that
        listing returns is handed to the new owner:
        - a stored record listed is regrouped into the new drive with its new owner, under the folder it was listed in,
          its own grants kept (no collaborator read), or, ``read_grants`` or still in a hidden owner's drive, written from a
          read of its collaborators; one Box does not answer for is owed a read of its own;
        - an item listed that the graph does not hold (content no PipesHub user saw, or the folders between a shared
          item and the moved folder) is written with its collaborators read;
        - a stored record not listed (deleted in Box, moved away) is not handed over: it keeps its drive, and so its
          earlier readers only, until a walk or the unlink settles it.
        A folder Box will not list to the app, by a policy say, hands over what is stored in it, and is owed its listing.
        A listing that fails, or is cut short, hands nothing over: the mark stays and the next run lists again. The
        stored records go bottom-up first, so each leaves the old drive while its parent is still there, then the
        folder, then everything top-down. Cost: Σ⌈children/1000⌉ listing calls over the moved folders, plus one
        collaborator read per item the graph did not hold."""
        from app.connectors.sources.box.walk import Listing

        c = self.c
        processor = c.data_entities_processor
        folder = update.record
        closed: list[str] = []
        listed = await self._list_tree(ds, folder.external_record_id, closed)
        if listed is None:
            c._read_complete = False
            c.logger.warning("box.events.regroup_listing_failed", extra={"item_id": folder.external_record_id})
            return
        stored_levels: list[list[Any]] = []
        all_levels: list[list[Any]] = []
        for level in listed:
            stored_level, all_level = [], []
            for child, parent_id in level:
                held = await processor.get_record_by_external_id(c.connector_id, str(child["id"]), raise_on_error=True)
                bare = held is not None and (read_grants or (held.external_record_group_id or '') in c._hidden_owners)
                acl = None if held is not None and not bare else await c._read_entry_acl(child, ds=ds)
                if bare and not acl.complete and not c._is_final_answer(acl.failure):
                    # A retry finds the folder in its new drive, and passes this one by.
                    self._add(Mark('item', str(child["id"]), child.get("type"), actor=owner, acl=True))
                child_update = await c._process_box_entry(
                    entry=child, user_id=owner, user_email="incremental_sync_user", record_group_id=owner, ds=ds,
                    listing=Listing(parent_id, None, acl),
                )
                if child_update is None:
                    continue
                all_level.append(child_update)
                if held is not None:
                    stored_level.append(child_update)
            stored_levels.append(stored_level)
            all_levels.append(all_level)
        if mark is not None:
            # Kept with the mark if a write below fails: the retry lists and writes again.
            mark.regroup = True
        await self._ensure_parent(owner, entry, ds)
        for level in reversed(stored_levels):
            await self._write_updates(level)
        await processor.on_new_records([(folder, update.new_permissions or [])])
        for level in all_levels:
            await self._write_updates(level)
        for closed_id in closed:
            for records in await self._descendants(closed_id):
                for record in records:
                    self._keeps_grants(record)
                    record.external_record_group_id, record.owners = folder.external_record_group_id, folder.owners
                await self._write(records)
            c._refused_listings[closed_id] = (owner, [])
        c.logger.info(
            "box.events.subtree_regrouped",
            extra={"item_id": folder.external_record_id, "records": sum(len(lv) for lv in all_levels),
                   "records_stored_before": sum(len(lv) for lv in stored_levels)},
        )

    async def _list_tree(self, ds: Any, folder_id: str, closed: list[str]) -> list[list[tuple[dict, str]]] | None:  # noqa: ANN401
        """Every item under a folder, level by level (top first), each with the folder it was listed in, through the
        client call the walk lists with. None unless every page of every folder was read, but for those Box refuses to
        list, which go into ``closed`` (not a 404, which Box also gives while a new owner is settling)."""
        from app.connectors.sources.box.walk import LIST_PAGE

        c = self.c
        levels: list[list[tuple[dict, str]]] = []
        frontier, seen = [folder_id], {folder_id}
        for _ in range(MAX_DEPTH):
            level: list[tuple[dict, str]] = []
            for parent_id in frontier:
                marker: Optional[str] = None
                markers: set[str] = set()
                while True:
                    response = await ds.folders_get_folder_items(
                        folder_id=parent_id, limit=LIST_PAGE, fields=c.listing_fields(), usemarker=True, marker=marker,
                    )
                    if not response.success:
                        if response.status == 403 and c._is_final_answer(response):
                            closed.append(parent_id)
                            break
                        c._mark_read_incomplete(response)
                        return None
                    data = c._to_dict(response.data)
                    for child in data.get("entries") or []:
                        if child.get("id") and str(child["id"]) not in seen:
                            seen.add(str(child["id"]))
                            # What the sync filters leave out is not listed into or read further, nor handed over.
                            if await c._listed_in_scope(child):
                                level.append((child, parent_id))
                    marker = data.get("next_marker") or None
                    if marker is None:
                        break
                    if marker in markers:
                        return None
                    markers.add(marker)
            if not level:
                return levels
            levels.append(level)
            frontier = [str(child["id"]) for child, _ in level if child.get("type") == "folder"]
        return None

    async def _descendants(self, folder_id: str) -> list[list["FileRecord"]]:
        """What the graph stores under a folder, level by level (top first), as file records: all of it, however deep, but
        for what a full sync unlinked. Each record is read once, so a loop in stored parents ends."""
        processor = self.c.data_entities_processor
        levels: list[list[FileRecord]] = []
        frontier, visited = [folder_id], {folder_id}
        while frontier:
            level: list[FileRecord] = []
            for parent_id in frontier:
                children = await processor.get_records_by_parent(
                    connector_id=self.c.connector_id, parent_external_record_id=parent_id,
                ) or []
                linked = await self.c._linked(children)
                for child in children:
                    if child.external_record_id in visited or child.id not in linked:
                        continue
                    visited.add(child.external_record_id)
                    record = await processor.get_file_record_by_id(child.id)
                    if record is not None:
                        level.append(record)
            if level:
                levels.append(level)
            frontier = [r.external_record_id for r in level if r.mime_type == MimeTypes.FOLDER.value]
        return levels

    @staticmethod
    def _place(record: "FileRecord", folder: "FileRecord", old_path: Optional[str]) -> None:
        if old_path and record.path and record.path.startswith(old_path.rstrip('/') + '/'):
            record.path = folder.path.rstrip('/') + record.path[len(old_path.rstrip('/')):]
        # Its own grants stay as stored: nothing about who it is shared with directly changed.
        record.adds_permissions = True
        record.rewrite_permissions = False

    async def _write_updates(self, updates: list[Any]) -> None:
        processor = self.c.data_entities_processor
        for start in range(0, len(updates), REWRITE_BATCH):
            await processor.on_new_records(
                [(u.record, u.new_permissions or []) for u in updates[start:start + REWRITE_BATCH]]
            )

    async def _write(self, records: list["FileRecord"]) -> None:
        processor = self.c.data_entities_processor
        for start in range(0, len(records), REWRITE_BATCH):
            await processor.on_new_records([(r, []) for r in records[start:start + REWRITE_BATCH]])

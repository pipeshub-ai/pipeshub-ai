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

from app.config.constants.arangodb import MimeTypes
from app.connectors.core.base.connector.connector_service import (
    ActionItem,
    replace_action_item,
)
from app.models.entities import AppUserGroup
from app.utils import error_class

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector
    from app.models.entities import FileRecord, Record

COLLABORATION_TYPES = frozenset({
    'COLLABORATION_INVITE', 'COLLABORATION_ACCEPT', 'COLLABORATION_ROLE_CHANGE', 'COLLABORATION_REMOVE',
    'COLLABORATION_EXPIRATION',
})
GROUP_TYPES = frozenset({'GROUP_ADD_USER', 'GROUP_REMOVE_USER', 'GROUP_CREATION', 'GROUP_EDITED', 'GROUP_DELETION'})
USER_TYPES = frozenset({'NEW_USER', 'EDIT_USER', 'DELETE_USER'})
# A collaboration that only adds access.
_WIDENING_ACL = frozenset({'COLLABORATION_INVITE', 'COLLABORATION_ACCEPT', 'COLLABORATION_EXPIRATION'})
# Item changes that can take access away: a move out of a shared folder, a link removed or narrowed.
_NARROWING_ITEM = frozenset({'MOVE', 'UNSHARE', 'ITEM_SHARED_UPDATE'})
# Box's role names are capitalised in events ("Uploader"); only this exact role sees names and nothing else.
NAMES_ONLY_ROLE = "uploader"

MARKS_KEY = "box/marks"
# A mark that only widens or refreshes is given up after this many failed runs, as a held batch was; one that narrows
# is retried every run, and the admin is told once it has failed this often.
MAX_MARK_ATTEMPTS = 5
# Replayed history re-reads at most this many items a run; the rest stay marked for later runs.
REPLAY_READS_PER_RUN = 2000
# Descendants written per call when a moved folder's subtree is rewritten.
REWRITE_BATCH = 500
# Folder levels a subtree rewrite follows (Box allows far fewer in practice).
MAX_DEPTH = 64
UNAPPLIED_ITEM = "box_changes_unapplied"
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
    # A stored folder came back from the trash; a retry walks its subtree again whatever the graph shows.
    restore: bool = False
    # Grantees a later event took the item from: not linked by an earlier grant on the same page (not stored).
    unshared: list[str] = field(default_factory=list, compare=False)
    # Removals read from the stream and not applied yet (a graph fault): [principal type, principal Box id], retried
    # before anything else is done for this mark, every run, until they are applied.
    revocations: list[list[str]] = field(default_factory=list)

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
        self.event_type = later.event_type or self.event_type
        self.shared_with = sorted((set(self.shared_with) - set(later.unshared)) | set(later.shared_with))
        self.groups = sorted(set(self.groups) | set(later.groups))
        self.name = later.name or self.name
        self.moved = self.moved or later.moved
        self.regroup = self.regroup or later.regroup
        self.restore = self.restore or later.restore
        # A later live accept by a user ends the removal still owed for them: retried, it would take access Box now
        # gives. An invite is not access until accepted, a replayed accept is not ordered against a live removal, and a
        # mark does not say whether a later group event granted or named only, so those keep it (fails closed).
        regranted = later.shared_with if later.event_type == 'COLLABORATION_ACCEPT' and not later.replay else []
        kept = [r for r in self.revocations if not (r[0] == 'USER' and r[1] in regranted)]
        self.revocations = kept + [r for r in later.revocations if r not in kept]
        # A newer event is read again however often the older one failed.
        self.attempts = 0

    def as_value(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "id": self.id, "item_type": self.item_type or "", "owner": self.owner or "",
            "actor": self.actor or "", "acl": self.acl, "narrowing": self.narrowing, "replay": self.replay,
            "event_type": self.event_type, "shared_with": self.shared_with, "groups": self.groups,
            "name": self.name or "", "attempts": self.attempts, "moved": self.moved,
            "regroup": self.regroup, "restore": self.restore, "revocations": self.revocations,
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
    deleted: Optional[str] = None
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
        elif principal_id:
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
        out.deleted = item_id
        return out
    out.marks.append(Mark(
        'item', item_id, item_type, owner, actor, narrowing=event_type in _NARROWING_ITEM, replay=not live,
        event_type=event_type, moved=event_type == 'MOVE',
    ))
    return out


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
        self._stored = False
        self._seer_marks_unsaved = False
        self.unparsable: Counter[str] = Counter()
        self.replay_reads = 0
        self.revoked = 0
        self._loaded = False
        # Marks that failed in this run: attempts count runs, not applications.
        self._failed_this_run: set[str] = set()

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
        for raw in marks or []:
            mark = Mark.from_value(raw)
            if mark is not None:
                self.marks[mark.key] = mark
        self._stored = bool(self.marks)
        self._loaded = True
        return True

    async def save(self) -> bool:
        """False when the marks could not be stored, or a root read an event owed could not: the stream position must
        not move past them then."""
        if not self._loaded:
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
                return True
            stored = {"marks": [m.as_value() for m in self.marks.values()]}
            saved = await self.c.config_service.update_config(self.path, lambda _current: stored, keep_in_cache=False)
        except Exception as e:
            error_class.log_failure(self.c.logger, "box.events.marks_write_failed", e, include_error_text=False)
            return False
        if saved is False:
            self.c.logger.warning("box.events.marks_not_saved", extra={"marks": len(self.marks)})
            return False
        self._stored = True
        return True

    def new_grantees(self) -> list[str]:
        """The linked accounts a pending grant names (a user's, or a group's members by this run's lists): their roots
        are read before the grant's item is written, so the seer walk, finding no grant of theirs on it in the graph
        yet, lists what the share now opens that no PipesHub user saw before."""
        out: set[str] = set()
        for mark in self.marks.values():
            if mark.kind != 'item' or mark.event_type not in _WIDENING_ACL:
                continue
            out.update(mark.shared_with)
            for group_id in mark.groups:
                out.update(self.c._group_members.get(group_id, ()))
        return sorted(b for b in out if b in self.c._linked_users and self.c._may_act_as(b))

    @property
    def narrowing_pending(self) -> bool:
        return any(m.narrowing for m in self.marks.values())

    def _add(self, mark: Mark) -> None:
        held = self.marks.get(mark.key)
        if held is None:
            self.marks[mark.key] = mark
        else:
            held.merge(mark)

    # ---- reading a page ----------------------------------------------------------------------------------------

    async def read(self, events: list[Any], *, live: bool, reached: Optional[set[str]] = None) -> None:
        """Turn a page into marks, in Box's time order. Live revocations and deletes are applied here, before any mark
        is stored. ``reached``: items a walk of this run just wrote from a complete read; replayed marks on them are
        dropped."""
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
                self.c._forget_reads([out.deleted or ''] + [m.id for m in out.marks if m.kind == 'item'])
            if out.deleted:
                held = self.marks.pop(f"item:{out.deleted}", None)
                if held is not None and held.revocations:
                    # A removal not applied yet goes with the delete, in case the delete fails too.
                    carried.setdefault(out.deleted, []).extend(held.revocations)
                deletes.append(out.deleted)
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
                    if mark.id in deletes:
                        # Restored after its delete on this page: read it again instead.
                        deletes = [d for d in deletes if d != mark.id]
                        if carried.get(mark.id):
                            # The removals the delete carried stay owed until applied or the read writes Box's state.
                            mark.revocations.extend(carried.pop(mark.id))
                            mark.narrowing = True
                    if mark.replay and reached is not None and mark.id in reached:
                        continue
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
        wanted = sorted({b for b in box_ids if b in self.c._linked_users and self.c._may_act_as(b)})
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
        it was, so a mark kept for later does not make a walk's coverage incomplete."""
        run_complete = self.c._read_complete
        self.c._read_complete = True
        try:
            await work
            return self.c._read_complete and not self.c._sign_in_refused
        except Exception as e:
            error_class.log_failure(self.c.logger, "box.events.mark_failed", e, include_error_text=False)
            return False
        finally:
            self.c._read_complete = run_complete

    # ---- applying marks ----------------------------------------------------------------------------------------

    async def apply(self, *, narrowing_only: bool = False) -> None:
        """Apply the pending marks, narrowing ones first (each holding a removal not applied yet retries it before
        anything is read for it): deletes, then groups (an ACL naming a group needs it stored), then users, then items.
        ``narrowing_only``: while a walk is owed, the walk reads what widens. A mark whose work fails stays for the next
        run, and its attempts count once a run."""
        order = {'delete': 0, 'group': 1, 'user': 2, 'item': 3}
        for mark in sorted(self.marks.values(),
                           key=lambda m: (not m.revocations, not m.narrowing, order.get(m.kind, 9), m.id)):
            if self.c._sign_in_refused:
                return
            if narrowing_only and not mark.narrowing:
                continue
            if mark.kind == 'item' and mark.replay:
                if self.replay_reads >= REPLAY_READS_PER_RUN:
                    continue
                self.replay_reads += 1
            left = await self._retry_revocations(mark) if mark.revocations else set()
            if FAILED in left:
                # The graph refused the removal: nothing is read for this mark until the removal is applied.
                settled = False
            elif mark.kind == 'delete':
                settled = await self._settles(self.c._execute_deletions([mark.id]))
            elif mark.kind == 'group':
                settled = await self._settles(self._apply_group(mark))
            elif mark.kind == 'user':
                settled = await self._settles(self._apply_user(mark))
            else:
                settled = await self._settles(self._apply_item(mark))
            if settled:
                if mark.revocations and await self.c._copies_no_source_access():
                    # Unlicensed: the read wrote no grants, so the removal is still owed.
                    continue
                self.marks.pop(mark.key, None)
                continue
            if mark.key in self._failed_this_run:
                continue
            self._failed_this_run.add(mark.key)
            mark.attempts += 1
            self.c.logger.warning(
                "box.events.mark_kept",
                extra={"mark_kind": mark.kind, "item_id": mark.id, "attempts": mark.attempts, "narrowing": mark.narrowing},
            )
            if not mark.narrowing and mark.attempts >= MAX_MARK_ATTEMPTS:
                # As a held batch was passed over: read again when it next changes, or at the next walk.
                self.marks.pop(mark.key, None)
        self.report()

    def report(self) -> None:
        """Set or clear the card's items: narrowing changes Box kept refusing, and events the connector could not
        read."""
        stuck = sum(1 for m in self.marks.values() if m.narrowing and m.attempts >= MAX_MARK_ATTEMPTS)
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

    async def _apply_group(self, mark: Mark) -> None:
        """Read the group's members again and store them; a group Box answers 404 for is deleted with its members'
        links. Unlicensed, no member is read: the stored members stay as they are."""
        c = self.c
        if await c._copies_no_source_access():
            return
        processor = c.data_entities_processor
        memberships: list[dict] = []
        offset, limit = 0, 1000
        while True:
            response = await c.data_source.groups_get_group_memberships(group_id=mark.id, limit=limit, offset=offset)
            if not response.success:
                if getattr(response, 'status', None) == 404:
                    if await processor.get_user_group_by_external_id(c.connector_id, mark.id) is not None:
                        await processor.on_user_group_deleted(external_group_id=mark.id, connector_id=c.connector_id)
                    c._group_members.pop(mark.id, None)
                    return
                c._mark_read_incomplete(response)
                return
            data = c._to_dict(response.data)
            entries = data.get('entries') or []
            memberships.extend(entries)
            offset += len(entries)
            if not entries or offset >= int(data.get('total_count') or 0):
                break
        stored = await processor.get_user_group_by_external_id(c.connector_id, mark.id)
        users = {
            (u.email or '').lower(): u
            for u in await processor.get_all_app_users(connector_id=c.connector_id) if u.email
        }
        members = [users[login] for m in memberships
                   if (login := str(((m.get('user') or {}).get('login')) or '').lower()) in users]
        group = AppUserGroup(
            app_name=c.connector_name, connector_id=c.connector_id, source_user_group_id=mark.id,
            name=(getattr(stored, 'name', None) or mark.name or ''), org_id=processor.org_id,
        )
        await processor.on_new_user_groups([(group, members)])
        c._group_members[mark.id] = [str(m['user']['id']) for m in memberships if (m.get('user') or {}).get('id')]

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
            if await processor.get_user_group_by_external_id(c.connector_id, group_id) is None:
                await self._apply_group(Mark('group', group_id))
        existing = await processor.get_record_by_external_id(c.connector_id, mark.id, raise_on_error=True)
        is_folder = (mark.item_type or '') == 'folder' or (
            existing is not None and existing.mime_type == MimeTypes.FOLDER.value
        )
        if mark.owner and await c._owner_left_out(mark.owner, [mark.id]):
            # The owner filter leaves the owner's content out: not read; a stored record goes to the scope removal.
            return
        candidates = []
        for box_id in (mark.owner, existing.external_record_group_id if existing is not None else None, mark.actor):
            if box_id and box_id not in candidates:
                candidates.append(str(box_id))
        entry, owner = None, None
        owners = {b for b in (mark.owner, existing.external_record_group_id if existing is not None else None) if b}
        for box_id in candidates:
            if c._sign_in_refused or not c._may_act_as(box_id):
                continue
            response = await c._read_as(box_id, mark.id, is_folder=is_folder)
            if response.success:
                entry, owner = c._to_dict(response.data), box_id
                break
            if response.status == 404 and response.code == 'trashed' and box_id in owners:
                # The owner's read names the trash (Box documents a plain 404 as "not found, or no access", so
                # only this answer is taken as gone).
                await c._execute_deletions([mark.id])
                return
            if c._refused_as_user(response):
                # Box will not let the app act as this account (outside the enterprise, deactivated): the next
                # candidate reads it.
                continue
            if not c._is_final_answer(response):
                c._mark_read_incomplete(response)
                return
        if entry is None:
            if existing is not None:
                await self._read_as_grantee(mark, existing, is_folder=is_folder, tried=set(candidates))
            elif mark.shared_with:
                # Not stored, and its owner cannot be acted as: the grantee's root is read the walk's way (owner first,
                # each child under the folder it is listed in), later in this run.
                await self._seer_marks(mark.shared_with, now=True)
            return
        if entry.get('item_status') == 'trashed':
            await c._execute_deletions([mark.id])
            return
        ds = c.data_source.for_user(owner)
        if (existing is not None or not is_folder) and not await c._in_scope(entry, owner, None, owner_view=True):
            # The folder and owner filters leave it out: not written, and no folder above it is made for it.
            return
        if not is_folder:
            await c._write_owner_entries(owner, [entry], ds=ds)
        elif existing is None:
            # Not stored: copied, restored or moved in. Its subtree is walked as its owner.
            await c._fetch_and_sync_folders_for_owner(owner, [mark.id])
        else:
            # Restored from the trash: its children were trashed with it and come back with a walk of it. Set before the
            # folder is written and kept with the mark, so a retry walks it again though the folder itself is live by then.
            mark.restore = mark.restore or existing.is_deleted
            await self._reread_known_folder(owner, entry, existing, ds, mark=mark)
            if mark.restore:
                await c._fetch_and_sync_folders_for_owner(owner, [mark.id])
        if mark.shared_with:
            await self._link_shared_with(mark, entry)

    async def _read_as_grantee(self, mark: Mark, existing: "Record", *, is_folder: bool, tried: set[str]) -> None:
        """No owner the app can act as could read it: one of its stored grantees reads it, and its grants are written
        from that read with its stored place kept. With none, it stays as stored (a revocation already applied
        provisionally holds), until a walk reads it."""
        c = self.c
        from app.connectors.sources.box.walk import KEEP_PARENT, Listing

        grantees = await c._grantees_of(mark.id)
        if grantees is None:
            c._read_complete = False
            return
        # Who the event just granted it to can read it, whatever the graph holds yet.
        for box_id in [*mark.shared_with, *grantees]:
            if box_id in tried or not c._can_read_as(box_id):
                continue
            response = await c._read_as(box_id, mark.id, is_folder=is_folder)
            if not response.success:
                if not c._is_final_answer(response):
                    c._mark_read_incomplete(response)
                    return
                continue
            entry = c._to_dict(response.data)
            ds = c.data_source.for_user(box_id)
            acl = await c._read_entry_acl(entry, ds=ds)
            if not acl.complete:
                continue
            update = await c._process_box_entry(
                entry, user_id=box_id, user_email=c._linked_users[box_id].email,
                record_group_id=existing.external_record_group_id or box_id, ds=ds,
                listing=Listing(KEEP_PARENT, None, acl),
            )
            if update is not None:
                await c.data_entities_processor.on_new_records([(update.record, update.new_permissions or [])])
            return
        c.logger.info("box.events.unreadable", extra={"item_id": mark.id})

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
            await self._regroup_from_listing(owner, entry, update, ds, mark=mark)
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
    ) -> None:
        """A folder moved into another owner's drive (or its ownership transferred). What is under it is listed
        as the identity that read the folder, every folder of it, before anything is written, and only what that
        listing returns is handed to the new owner:
        - a stored record listed is regrouped into the new drive with its new owner, under the folder it was listed in,
          its own grants kept (no collaborator read);
        - an item listed that the graph does not hold (content no PipesHub user saw, or the folders between a shared
          item and the moved folder) is written with its collaborators read;
        - a stored record not listed (deleted in Box, moved away) is not handed over: it keeps its drive, and so its
          earlier readers only, until a walk or the unlink settles it.
        A listing that fails, or is cut short, hands nothing over: the mark stays and the next run lists again. The
        stored records go bottom-up first, so each leaves the old drive while its parent is still there, then the
        folder, then everything top-down. Cost: Σ⌈children/1000⌉ listing calls over the moved folders, plus one
        collaborator read per item the graph did not hold."""
        from app.connectors.sources.box.walk import Listing

        c = self.c
        processor = c.data_entities_processor
        folder = update.record
        listed = await self._list_tree(ds, folder.external_record_id)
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
                acl = None if held is not None else await c._read_entry_acl(child, ds=ds)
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
        c.logger.info(
            "box.events.subtree_regrouped",
            extra={"item_id": folder.external_record_id, "records": sum(len(lv) for lv in all_levels),
                   "records_stored_before": sum(len(lv) for lv in stored_levels)},
        )

    async def _list_tree(self, ds: Any, folder_id: str) -> list[list[tuple[dict, str]]] | None:  # noqa: ANN401
        """Every item under a folder, level by level (top first), each with the folder it was listed in, through the
        client call the walk lists with. None unless every page of every folder was read."""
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
        """What the graph stores under a folder, level by level (top first), as file records."""
        processor = self.c.data_entities_processor
        levels: list[list[FileRecord]] = []
        frontier, visited = [folder_id], {folder_id}
        for _ in range(MAX_DEPTH):
            level: list[FileRecord] = []
            for parent_id in frontier:
                for child in await processor.get_records_by_parent(
                    connector_id=self.c.connector_id, parent_external_record_id=parent_id,
                ) or []:
                    if child.external_record_id in visited:
                        continue
                    visited.add(child.external_record_id)
                    record = await processor.get_file_record_by_id(child.id)
                    if record is not None:
                        level.append(record)
            if not level:
                break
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

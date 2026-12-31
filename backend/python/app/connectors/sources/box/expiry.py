"""When a Box share ends: the end dates of the collaborations the connector read, and what a run does once one passes.

Box removes a collaboration with an ``expires_at`` at that date ("At this date, the collaboration will be automatically
removed from the item", https://developer.box.com/reference/post-collaborations/) and logs nothing then. Its admin event
stream (``admin_logs``) has ``COLLABORATION_EXPIRATION`` for an end date set, ``UPDATE_COLLABORATION_EXPIRATION`` for
one moved and nothing for a date reached (https://developer.box.com/guides/events/enterprise-events/for-enterprise/).
So the dates come from the connector's own complete collaborator reads, and are kept until they pass. A share grants
only by the date Box lists now: none or one still ahead grants, one that has passed does not, a group's as a user's. A
read that finds a passed one still listed is counted, and the owner is told (``connector._report_end_dates``).

- **The schedule** (KV, ``SHARDS`` keys ``box/expiries/<n>``, by a checksum of the item id): for each item, when it was
  last read in full and the end dates of the grants that read gave, ``{"items": {item id: [read_s, [[due_s, principal
  type, principal id], ...]]}}``. Each complete read of an item replaces its entry (``note``), so an end date Box moved or
  removed replaces the old one, and ``read_s`` keeps an older read from overwriting a newer one. A dated share that the new
  read no longer gives has its grant removed, graph only, by the next ``flush`` too: that read's own write may never be made.
  A key holds at most ``SHARD_CAP`` end dates; past that, the shares that end latest keep no grant and are logged.
  Each key is read and written on its own. One the store cannot read, or that holds anything this version did not write
  (``_entries``), holds back only its own items' dates, until a run can read it; the latter is never written over, as
  the dates in it would go with no word. A read that a key cannot take is kept with a mark on its item instead
  (``_hand_to_marks``, ``stored``), so neither the event stream nor a walk waits for that key. Whoever loads the marks
  holds that read (``adopt``): it acts on the dates and writes them on once the key takes them, and reads the item again
  only when one of them comes.
- **A date that had passed when a run started** makes its item a mark to read again, owner first
  (``connector._owe_due_expiries``), at most ``EXPIRY_READS_PER_RUN`` items a run, soonest first. That read leaves the
  collaboration out (``acl.collabs_to_permissions``). When the run does not settle the item by such a read, the grantee's
  own grant is removed provisionally, graph only, and a removal the graph does not apply stays on the item's mark
  (``hand_over``). Either way the dates are dropped from the schedule only once the marks that carry the rest are stored
  (``drop``), so a stop in between hands the same date over again. A passed date past the cap keeps no grant either: it is
  removed the same way, and the date stays in the schedule until a later run reads its item.
"""

from __future__ import annotations

import math
import weakref
import zlib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import InitVar, dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from app.config.configuration_service import NO_CHANGE
from app.utils import error_class

if TYPE_CHECKING:
    from app.connectors.sources.box.acl import AclRead
    from app.connectors.sources.box.connector import BoxConnector
    from app.connectors.sources.box.events import EventReconciler, Mark

EXPIRY_KEY = "box/expiries"
# Fixed: an item's key is found by its id, so a different count would leave entries where nobody looks.
SHARDS = 32
# End dates a key holds. The reads of a key that refuses writes are kept with marks, all in one key (``stored``), so a full
# key's worth of them has to fit there. The store encrypts these keys, which doubles their size, and etcd takes 1.5 MiB in a
# request by default; a replace also sends the value it replaces, to compare it (``etcd3_store._swap``).
# ``test_box_expiry_schedule.py`` measures both, with 20-character ids.
SHARD_CAP = 2000
# The event type of a mark that reads an item again because one of its shares passed its end date (not a Box type).
EXPIRY_PASSED = "expiry_passed"
# The event type of a mark that stands in for a read whose end dates its key could not take: it keeps that read until the
# key takes it (``ExpirySchedule.stored``; not a Box type).
EXPIRY_UNWRITTEN = "expiry_unwritten"
# Items read again in one run for their end dates, soonest first: about 2 Box calls each, so at most about 2,000 calls a
# run. Past it, a passed date's grants still go (graph only) and its item is read by a later run.
EXPIRY_READS_PER_RUN = 1000
_GRANTEE_KINDS = ("USER", "GROUP")
# Shared by every item its read grants no user, or no group: a full walk keeps two of these for each of its items.
_NOBODY: frozenset[str] = frozenset()

# (when it ends, in epoch seconds; "USER" or "GROUP"; the grantee's Box id)
Expiry = tuple[int, str, str]


def utc_now() -> datetime:
    """The clock end dates are read against. Tests, and the simulator's harness, whose world has its own time, set it."""
    return datetime.now(timezone.utc)


def ends_at(collaboration: Mapping[str, Any]) -> Optional[float]:
    """A collaboration's ``expires_at`` in epoch seconds, None when it has none. A value that is not a date reads as
    long passed (minus infinity): a grant whose end cannot be read is not kept."""
    value = collaboration.get("expires_at")
    if value is None or value == "":
        return None
    try:
        when = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return -math.inf
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def passed(collaboration: Mapping[str, Any], now_s: float) -> bool:
    """Whether a collaboration grants nothing at ``now_s`` because its end date has come. A list that still shows it is
    behind Box, which removes it then. A group's is read the same way: Box's help page says auto-expiration is not
    applied to groups (https://docs.box.com/en/box-fundamentals/for-users/collaborating/collaborating-by-inviting-others/managing-collaborators),
    its API that the collaboration "will be automatically removed". So if Box keeps one, PipesHub shows less, never more,
    until a read of the item finds a later date on the share, no date, or a new share. Box logs a date moved or removed,
    and that event has the item read; a date removed with no event waits for the item's next read (a Full sync reads
    every item). A role change, or a Full sync while the date stands, gives nothing back."""
    ends = ends_at(collaboration)
    return ends is not None and ends <= now_s


def next_check(collaboration: Mapping[str, Any], now_s: float) -> Optional[int]:
    """When its item is read again for this collaboration: its end date (epoch s, rounded up, so a read then finds it
    passed), while that is ahead. None otherwise."""
    ends = ends_at(collaboration)
    if ends is None or math.isinf(ends) or ends <= now_s:
        return None
    return math.ceil(ends)


@dataclass(frozen=True)
class Entry:
    """One complete read of an item: when it was made, and the end dates of the grants it gave, soonest first."""

    read_s: int
    expiring: tuple[Expiry, ...] = ()

    @property
    def soonest(self) -> int:
        return self.expiring[0][0] if self.expiring else 0

    def as_value(self) -> list[Any]:
        return [self.read_s, [list(e) for e in self.expiring]]

    @classmethod
    def from_value(cls, value: object) -> Optional["Entry"]:
        """None for what ``as_value`` does not write."""
        try:
            read_s, raw = value  # type: ignore[misc]
            expiring = tuple(sorted((int(due), str(kind), str(grantee)) for due, kind, grantee in raw))
            return cls(int(read_s), expiring) if all(kind in _GRANTEE_KINDS for _, kind, _ in expiring) else None
        except (TypeError, ValueError, OverflowError):
            return None


def _entries(value: object) -> Optional[dict[str, Entry]]:
    """What a key holds, by item id: nothing when it is not there. None when any of it is not what this version writes
    (another version's shape, or junk): what dates it holds is not known then, which is not the same as none."""
    if value is None:
        return {}
    items = value.get("items") if isinstance(value, Mapping) else None
    if not isinstance(items, Mapping):
        return None
    entries: dict[str, Entry] = {}
    for item_id, raw in items.items():
        if (entry := Entry.from_value(raw)) is None:
            return None
        entries[str(item_id)] = entry
    return entries


def _kept_with_marks(stored_marks: object) -> dict[str, Entry]:
    """The reads with end dates kept with stored marks (``ExpirySchedule.stored``), by item."""
    kept: dict[str, Entry] = {}
    for raw in stored_marks if isinstance(stored_marks, list) else ():
        if isinstance(raw, Mapping) and raw.get("kind") == 'item':
            entry = Entry.from_value(raw.get("dates"))
            if entry is not None and entry.expiring:
                kept[str(raw.get("id"))] = entry
    return kept


def shard_of(item_id: str) -> int:
    return zlib.crc32(item_id.encode()) % SHARDS


@dataclass
class _Owed:
    passed: tuple[Expiry, ...]
    # The marks it was handed to: only their save settles it. Held weakly, as the connector holds this schedule and a
    # reconciler holds the connector.
    reconciler: "weakref.ref[EventReconciler]"
    # False: no mark is applied this run (a stale group list), so the removal is not held back for a read.
    read_first: bool = True
    # False: past this run's read cap. No read is owed for it yet; its grants go, and its dates stay for a later run.
    read: bool = True


@dataclass(frozen=True)
class _Handed:
    passed: tuple[Expiry, ...]
    # Whose marks carry it: it leaves the schedule only once those are stored.
    reconciler: "weakref.ref[EventReconciler]"


@dataclass
class ExpirySchedule:
    """One connector's end dates (``held``, read once a run), the reads not written yet (``_notes``), and the dates this
    run handed to its marks."""

    connector: InitVar["BoxConnector"]
    # When this run started: what had passed by then is the run's to settle (``connector._end_shares_left_unread``).
    started_s: int = 0
    held: Optional[dict[str, Entry]] = None
    # Keys this run could not read (their items' dates are held back) or could not write, for the store's fault or for
    # a value this version did not write; the latter alone.
    unreadable: set[int] = field(default_factory=set)
    unwritable: set[int] = field(default_factory=set)
    _not_ours: set[int] = field(default_factory=set)
    # This run could not read what else end dates depend on: the marks that keep the reads their keys refused, or how far
    # the catch-up on older dates is (``connector._catch_up_share_history``).
    elsewhere_unread: bool = False
    # Kept across runs: a read a key could not take stays here, and with its item's stored mark (``stored``), until written.
    _notes: dict[str, Entry] = field(default_factory=dict)
    # The dates the stored marks hold, by item, as of the last load or save of them: not stored again at every flush.
    _standing: dict[str, tuple[Expiry, ...]] = field(default_factory=dict)
    # Passed dates owed this run, by item, until their item is settled or its grantees' grants go.
    owed: dict[str, _Owed] = field(default_factory=dict)
    # Items given a read this run (the cap counts them), and the Box calls those reads made.
    _reads_owed: set[str] = field(default_factory=set)
    read_calls: int = 0
    # Handed over, to be dropped from the schedule once the marks that carry them are stored.
    handed: dict[str, _Handed] = field(default_factory=dict)
    # Items read in full this run: when, and the users and groups their read still grants.
    _read: dict[str, tuple[int, frozenset[str], frozenset[str]]] = field(default_factory=dict)
    # Of those, the items with shares Box still lists past their end date (``passed``), and how many each.
    past_end: dict[str, int] = field(default_factory=dict)
    # Users whose share of an item passed its end date with no read that still grants it: their "Shared with Me" does not
    # keep the item for a root listing that still shows it (Box's removal can lag its date).
    ended_at_root: dict[str, set[str]] = field(default_factory=dict)
    # Dated shares, by item, that the item's last read no longer gives. The next flush takes their grants, as that read may
    # never be written, and only then writes the entry that no longer names them: a stop in between loses no date.
    _gone: dict[str, set[Expiry]] = field(default_factory=dict)
    # Those a full key has no room for: their grants go once the records that give them are written.
    _crowded: dict[str, set[Expiry]] = field(default_factory=dict)
    # The records of the reads noted last are not written yet (``records_unwritten``).
    _records_unwritten: bool = False
    # Passed dates past a run's cap whose grants this process removed: not removed again while their dates wait.
    _withheld: set[tuple[str, Expiry]] = field(default_factory=set)
    _connector: Any = field(init=False, repr=False, default=None)

    def __post_init__(self, connector: "BoxConnector") -> None:
        # Weak: the connector holds its schedule, and a reference back would keep a connector dropped without
        # cleanup(), and its threads, alive until the garbage collector runs.
        self._connector = weakref.ref(connector)

    @property
    def c(self) -> "BoxConnector":
        connector = self._connector()
        if connector is None:
            raise ReferenceError("box.expiry: the schedule's connector is gone")
        return connector

    @property
    def root(self) -> str:
        return f"/services/connectors/{self.c.connector_id}/{EXPIRY_KEY}"

    def path(self, shard: int) -> str:
        return f"{self.root}/{shard}"

    def start_run(self) -> None:
        """Each run reads the schedule again. Reads not written yet stay owed to it."""
        self.started_s = int(utc_now().timestamp())
        self.held = None
        self.unreadable, self.unwritable, self._not_ours, self.elsewhere_unread = set(), set(), set(), False
        self.owed, self.handed, self._read, self.past_end, self.ended_at_root = {}, {}, {}, {}, {}
        self._reads_owed, self.read_calls = set(), 0

    @property
    def faulted(self) -> bool:
        """Whether a key that end dates depend on could not be read or written in this run."""
        return bool(self.unreadable or self.unwritable or self.elsewhere_unread)

    async def _load(self) -> dict[str, Entry]:
        """What the keys hold, read once a run, each on its own: one the store cannot read, or whose value this version
        did not write, gives none of its items, and is read again by the next run."""
        if self.held is not None:
            return self.held
        held: dict[str, Entry] = {}
        failure: Optional[Exception] = None
        not_ours: list[int] = []
        for shard in range(SHARDS):
            try:
                value = await self.c.config_service.get_config(
                    self.path(shard), use_cache=False, keep_in_cache=False, raise_on_error=True,
                )
            except Exception as e:
                self.unreadable.add(shard)
                failure = failure or e
                continue
            if (entries := _entries(value)) is None:
                not_ours.append(shard)
                continue
            held.update(entries)
        if failure is not None:
            error_class.log_skipped_failure(
                self.c.logger, "box.expiry.schedule_read_failed", failure, include_error_text=False,
                keys=len(self.unreadable),
            )
        self.unreadable.update(not_ours)
        self._leave_alone(not_ours)
        self.held = held
        return held

    def _leave_alone(self, shards: list[int]) -> None:
        """Keys whose value this version did not write (``_entries``) stay as they are; each is logged once a run."""
        if new := sorted(set(shards) - self._not_ours):
            self._not_ours.update(new)
            self.c.logger.warning("box.expiry.schedule_shape_unknown", extra={"keys": len(new), "shards": new})

    def adopt(self, stored_marks: object) -> None:
        """Take over the reads kept with the marks just loaded (``stored``), but for an item this process holds or made a
        newer read of. A mark whose read cannot be made out has its item read again (``reads_now``)."""
        kept = _kept_with_marks(stored_marks)
        self._standing = {item_id: entry.expiring for item_id, entry in kept.items()}
        for item_id, entry in kept.items():
            held, made = self._notes.get(item_id), self._read.get(item_id)
            if entry.read_s > max(held.read_s if held else -1, made[0] if made else -1):
                self._notes[item_id] = entry

    def stored(self, mark: "Mark") -> dict[str, Any]:
        """A mark as it is stored: with the last read of its item, when that has end dates its key has not taken, and
        then without its empty fields, so that a whole key's worth (``SHARD_CAP``) fits in one write to the store."""
        entry = self._notes.get(mark.id) if mark.kind == 'item' else None
        if entry is None or not entry.expiring:
            return mark.as_value()
        return {**{name: value for name, value in mark.as_value().items() if value}, "dates": entry.as_value()}

    def holds(self, item_id: str) -> bool:
        """Whether this process holds a read of the item, with end dates, that its key has not taken yet (its own, or
        one it took over from the marks), and no date of it is owed now: a mark that stands in for that read
        (``EXPIRY_UNWRITTEN``) need not read the item again."""
        entry = self._notes.get(item_id)
        return entry is not None and bool(entry.expiring) and item_id not in self.owed

    async def note(self, item_id: str, acl: "AclRead") -> None:
        """A complete collaborator read of ``item_id``: the end dates of the grants it gave replace what is kept for the
        item (nothing kept, when it gave none), as of the time the read left ended shares out by."""
        now_s = acl.read_s if acl.read_s is not None else int(utc_now().timestamp())
        users, groups = set(), set()
        for p in acl.permissions:
            if p.external_id and p.entity_type.value in ("USER", "GROUP"):
                (users if p.entity_type.value == "USER" else groups).add(str(p.external_id))
        self._read[item_id] = (now_s, frozenset(users) or _NOBODY, frozenset(groups) or _NOBODY)
        self.past_end.pop(item_id, None)
        if acl.past_end:
            self.past_end[item_id] = acl.past_end
        before = self._notes.get(item_id) or (await self._load()).get(item_id)
        if acl.expiring:
            self._notes[item_id] = Entry(now_s, tuple(sorted(set(acl.expiring))))
        elif before is not None:
            # Only an item the schedule may hold is written: a walk reads millions that it does not.
            self._notes[item_id] = Entry(now_s)
        gone = {*self._gone.pop(item_id, ()), *self._crowded.pop(item_id, ()), *(before.expiring if before is not None else ())}
        if gone := {e for e in gone if e[2] not in (users if e[1] == "USER" else groups)}:
            self._gone[item_id] = gone

    @contextmanager
    def records_unwritten(self) -> Iterator[None]:
        """While records already read wait to be written: the shares a full key has no room for keep their grants until the
        flush after that write. Taken before it, they would be given back by it, with no end date."""
        before, self._records_unwritten = self._records_unwritten, True
        try:
            yield
        finally:
            self._records_unwritten = before

    async def flush(self, marks: Optional["EventReconciler"] = None) -> bool:
        """Write the reads noted since the last flush, each key on its own, once the grants they no longer give are gone. A
        read whose key cannot take it is handed to the marks instead (``_hand_to_marks``): to ``marks`` when given (a
        reconciler about to store its own), else to the marks stored now. False when that hand-off fails, or while the graph
        refuses to remove such a grant, or that of a share a full key has no room for: what depends on them (the stream
        position, a walk checkpoint) is not saved then, so the reads are made again."""
        if not await self._take(self._gone):
            return False
        written = True
        if self._notes:
            crowded = await self._write_notes(marks)
            if crowded:
                self.c.logger.warning("box.expiry.schedule_full", extra={"shares": len(crowded), "cap": SHARD_CAP})
                for item_id, share in crowded:
                    self._crowded.setdefault(item_id, set()).add(share)
            if any(entry.expiring for entry in self._notes.values()):
                written = await self._hand_to_marks(marks)
        taken = self._records_unwritten or await self._take(self._crowded)
        return written and taken

    async def _take(self, shares: dict[str, set[Expiry]]) -> bool:
        """Remove the grants of these shares, graph only, each leaving ``shares`` once it is gone. False while the graph
        refuses one: only that is tried again. UNSURE (no account or group linked to that Box id, or no licence) is not, and
        no read is scheduled: a grant held by an address alone (an external collaborator's, or that of an account inactive in
        Box) stays until something reads the item again, after the date."""
        from app.connectors.sources.box.events import (
            FAILED,
            EventReconciler,
            Revocation,
        )

        reconciler, refused = EventReconciler(self.c), False
        for item_id, share in sorted((i, share) for i, some in shares.items() for share in some):
            if await reconciler._revoke(Revocation(item_id, share[1], share[2])) == FAILED:
                refused = True
            elif left := shares.pop(item_id, set()) - {share}:
                shares[item_id] = left
        return not refused

    async def _hand_to_marks(self, marks: Optional["EventReconciler"]) -> bool:
        """The reads with end dates that their keys could not take are kept with a mark on their items instead
        (``EXPIRY_UNWRITTEN`` where the item has none), stored with ``marks`` or, when none is given, now. This process
        keeps the reads and acts on their dates; so does any other (another worker, or this one after a restart) once
        it loads the marks (``adopt``). Whether the marks are, or will be, stored."""
        from app.connectors.sources.box.events import EventReconciler, Mark

        if marks is None:
            if all(self._standing.get(i) == entry.expiring for i, entry in self._notes.items() if entry.expiring):
                return True
            marks = EventReconciler(self.c)
            # Its save flushes again, which hands the reads to it before its marks are stored.
            return await marks.load() and await marks.save()
        for item_id in sorted(i for i, entry in self._notes.items() if entry.expiring):
            held = marks.marks.get(f"item:{item_id}")
            if held is None:
                marks._add(Mark('item', item_id, acl=True, narrowing=True, event_type=EXPIRY_UNWRITTEN))
            else:
                # Kept with its own work: it reads the item too.
                held.acl, held.narrowing = True, True
        return True

    async def _write_notes(self, marks: Optional["EventReconciler"]) -> list[tuple[str, Expiry]]:
        """Each key's reads, written with a compare-and-set; a key that fails keeps its reads in ``_notes``. The shares
        a full key had no room for."""
        by_shard: dict[int, dict[str, Entry]] = {}
        for item_id, entry in self._notes.items():
            by_shard.setdefault(shard_of(item_id), {})[item_id] = entry
        crowded: list[tuple[str, Expiry]] = []
        for shard, notes in sorted(by_shard.items()):
            kept: dict[str, Entry] = {}
            out: list[tuple[str, Expiry]] = []

            def replace(
                stored: dict[str, Entry], notes: dict[str, Entry] = notes, kept: dict[str, Entry] = kept,
                out: list[tuple[str, Expiry]] = out,
            ) -> bool:
                changed = False
                kept.clear()
                out.clear()
                for item_id, entry in notes.items():
                    held = stored.get(item_id)
                    if held is not None and (held.read_s > entry.read_s or held.expiring == entry.expiring):
                        # A newer read of it is stored (by another process), or the same dates: it stands.
                        kept[item_id] = held
                        continue
                    if entry.expiring:
                        stored[item_id] = kept[item_id] = entry
                    else:
                        stored.pop(item_id, None)
                    changed = True
                count = sum(len(entry.expiring) for entry in stored.values())
                if count > SHARD_CAP:
                    # The soonest stay; the items whose shares end latest have no room, and their grants are not kept.
                    for item_id in sorted(stored, key=lambda i: (stored[i].soonest, i), reverse=True):
                        if count <= SHARD_CAP:
                            break
                        dropped = stored.pop(item_id)
                        count -= len(dropped.expiring)
                        out.extend((item_id, e) for e in dropped.expiring)
                        kept.pop(item_id, None)
                        changed = True
                return changed

            if not await self._write(shard, replace, items=len(notes)):
                continue
            for item_id in notes:
                self._notes.pop(item_id, None)
                if self.held is not None:
                    # Known now even in a key this run could not read: the swap read what it holds for these items.
                    if item_id in kept:
                        self.held[item_id] = kept[item_id]
                    else:
                        self.held.pop(item_id, None)
                if marks is not None and (mark := marks.marks.get(f"item:{item_id}")) is not None and (
                    mark.event_type == EXPIRY_UNWRITTEN and not mark.revocations
                ):
                    # It stood in for this read, which its key now holds.
                    marks.marks.pop(mark.key)
            crowded.extend(out)
        return crowded

    async def _write(self, shard: int, change: Callable[[dict[str, Entry]], bool], **fields: int) -> bool:
        """One key's compare-and-set: ``change`` edits what the key holds, and answers whether it did. A value this
        version did not write (``_entries``) is left as it is and counts as a write refused. A failure is logged once a
        run for that key."""
        not_ours = False

        def mutate(current: object) -> object:
            nonlocal not_ours
            entries = _entries(current)
            not_ours = entries is None
            if entries is None or not change(entries):
                return NO_CHANGE
            return {"items": {item_id: entry.as_value() for item_id, entry in entries.items()}}

        try:
            saved = await self.c.config_service.update_config(self.path(shard), mutate, keep_in_cache=False)
        except Exception as e:
            if shard not in self.unwritable:
                error_class.log_failure(
                    self.c.logger, "box.expiry.schedule_write_failed", e, include_error_text=False, shard=shard,
                )
            self.unwritable.add(shard)
            return False
        if saved is False:
            if shard not in self.unwritable:
                self.c.logger.warning("box.expiry.schedule_not_saved", extra={"shard": shard, **fields})
            self.unwritable.add(shard)
            return False
        if not_ours:
            self._leave_alone([shard])
            self.unwritable.add(shard)
            return False
        return True

    async def due(self, now_s: int, *, owed_too: bool = False) -> dict[str, tuple[Expiry, ...]]:
        """Items with an end date at or before ``now_s`` not handed over yet this run (nor owed to a run's marks, unless
        ``owed_too``), with those dates, soonest first. A key the store cannot read gives none of its items."""
        merged = {**await self._load(), **self._notes}
        out: dict[str, tuple[Expiry, ...]] = {}
        for item_id, entry in merged.items():
            passed = tuple(e for e in entry.expiring if e[0] <= now_s)
            if passed and item_id not in self.handed and (owed_too or item_id not in self.owed):
                out[item_id] = passed
        return dict(sorted(out.items(), key=lambda kv: (kv[1][0][0], kv[0])))

    def reads_now(self, mark: "Mark") -> Optional[bool]:
        """For a mark that reads its item again for an end date (``EXPIRY_PASSED``, ``EXPIRY_UNWRITTEN``), whether this
        run reads it now: not while this process holds the read it stands for (``holds``), nor past the run's reads for
        end dates (``may_read``). None for any other mark."""
        if mark.kind != 'item' or mark.event_type not in (EXPIRY_PASSED, EXPIRY_UNWRITTEN):
            return None
        return not (mark.event_type == EXPIRY_UNWRITTEN and self.holds(mark.id)) and self.may_read(mark.id)

    def may_read(self, item_id: str) -> bool:
        """Whether this run reads ``item_id`` again for an end date: one it owes that read already, or while fewer than
        ``EXPIRY_READS_PER_RUN`` items are."""
        if item_id in self._reads_owed:
            return True
        if len(self._reads_owed) >= EXPIRY_READS_PER_RUN:
            return False
        self._reads_owed.add(item_id)
        return True

    def within_cap(self, due: Mapping[str, tuple[Expiry, ...]]) -> tuple[list[str], list[str]]:
        """The items of ``due`` (soonest first) this run reads, and the rest."""
        read: list[str] = []
        rest: list[str] = []
        for item_id in due:
            (read if self.may_read(item_id) else rest).append(item_id)
        return read, rest

    @property
    def reads(self) -> int:
        """Items this run read again, or owes a read, for their end dates."""
        return len(self._reads_owed)

    def owe(
        self, due: Mapping[str, tuple[Expiry, ...]], reconciler: "EventReconciler", *, read_first: bool, read: bool = True,
    ) -> None:
        for item_id, passed in due.items():
            self.owed[item_id] = _Owed(passed, weakref.ref(reconciler), read_first, read)
            if read:
                self._reads_owed.add(item_id)

    async def hand_over(self, reconciler: "EventReconciler") -> None:
        """Settle each date owed this run whose item was read or tried: a complete read of the item after the date
        wrote its grants without the share. Otherwise the grantees' own grants on it are removed now (graph only), but
        for those a read after the date still grants, whose write failed; one the graph does not apply is kept on the
        item's mark, retried first every run until applied or read. A user grantee whom the item's read no longer
        reaches, directly or through a group, is owed a check of their "Shared with Me". A date past the run's read cap
        has its grants removed the same way but keeps its date, for a later run's read; a removal the graph does not
        apply is tried again then."""
        from app.connectors.sources.box.events import (
            APPLIED,
            LEFT_TRIGGER,
            Mark,
            Revocation,
        )

        handed: dict[str, _Handed] = {}
        for item_id, owed in list(self.owed.items()):
            if owed.reconciler() is not reconciler:
                continue
            key = f"item:{item_id}"
            mark = reconciler.marks.get(key)
            latest = max(d for d, _, _ in owed.passed)
            read_s, users, groups = self._read.get(item_id, (-1, _NOBODY, _NOBODY))
            fresh = read_s >= latest
            # A mark that was applied is gone: its read was written too.
            settled = fresh and mark is None and key not in reconciler._failed_this_run
            ended = [e for e in owed.passed if not (fresh and e[2] in (users if e[1] == "USER" else groups))]
            if not settled and not owed.read:
                for share in ended:
                    if (item_id, share) in self._withheld:
                        continue
                    # UNSURE is no answer for a later run: an account not linked now may be linked by then, with its grant.
                    if await reconciler._revoke(Revocation(item_id, share[1], share[2])) == APPLIED:
                        self._withheld.add((item_id, share))
                self.owed.pop(item_id, None)
                continue
            if not fresh and owed.read_first and mark is not None and key not in reconciler._failed_this_run:
                continue  # not tried yet this run
            # Gone with the mark's write, or, those that passed, taken below.
            gone = self._gone.pop(item_id, set())
            if not settled and (left := gone.difference(owed.passed)):
                self._gone[item_id] = left
            if not settled:
                for _, kind, principal_id in ended:
                    if await reconciler._revoke(Revocation(item_id, kind, principal_id)) == APPLIED:
                        continue
                    if (held := reconciler.marks.get(key)) is None:
                        held = Mark('item', item_id, acl=True, narrowing=True, event_type=EXPIRY_PASSED)
                        reconciler._add(held)
                    held.narrowing = True
                    if [kind, principal_id] not in held.revocations:
                        held.revocations.append([kind, principal_id])
            for _, kind, principal_id in owed.passed:
                if kind == "USER" and not (fresh and self._still_shared(principal_id, users, groups)):
                    self.ended_at_root.setdefault(principal_id, set()).add(item_id)
            handed[item_id] = _Handed(owed.passed, weakref.ref(reconciler))
            self._withheld.difference_update((item_id, share) for share in owed.passed)
            self.owed.pop(item_id, None)
        users = sorted(user for user, items in self.ended_at_root.items() if items & handed.keys())
        if users:
            await reconciler._seer_marks(users, trigger=LEFT_TRIGGER)
        self.handed.update(handed)

    def _still_shared(self, user: str, users: frozenset[str], groups: frozenset[str]) -> bool:
        """Whether the item's read still grants ``user``: their own grant, or a group's they are in by this run's lists."""
        return user in users or any(user in self.c._group_members.get(group, ()) for group in groups)

    async def drop(self, reconciler: "EventReconciler", stored_marks: list[dict[str, Any]]) -> bool:
        """Once ``reconciler``'s marks are stored (as ``stored_marks``): remove from the schedule, by value, what was
        handed to them. A key that cannot be written keeps them: the next save, or run, drops them again."""
        self._standing = {item_id: entry.expiring for item_id, entry in _kept_with_marks(stored_marks).items()}
        by_shard: dict[int, dict[str, tuple[Expiry, ...]]] = {}
        for item_id, handed in self.handed.items():
            if handed.reconciler() is reconciler:
                by_shard.setdefault(shard_of(item_id), {})[item_id] = handed.passed

        dropped_all = True
        for shard, handed in sorted(by_shard.items()):
            def without(stored: dict[str, Entry], handed: dict[str, tuple[Expiry, ...]] = handed) -> bool:
                changed = False
                for item_id, passed in handed.items():
                    held = stored.get(item_id)
                    left = tuple(e for e in held.expiring if e not in passed) if held is not None else ()
                    if held is None or left == held.expiring:
                        continue
                    if left:
                        stored[item_id] = Entry(held.read_s, left)
                    else:
                        stored.pop(item_id)
                    changed = True
                return changed

            if not await self._write(shard, without, items=len(handed)):
                dropped_all = False
                continue
            for item_id in handed:
                self.handed.pop(item_id, None)
            if self.held is not None:
                without(self.held)
        return dropped_all

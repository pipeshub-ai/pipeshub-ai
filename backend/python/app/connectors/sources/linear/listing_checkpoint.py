"""Where an incremental listing stands.

A listing is "everything changed since the last completed run". The checkpoint moves only
when a run has read its whole list, and then to the moment that run *started*, so a
change made while the list was being read is picked up by the next run. An interrupted
run leaves its cursor behind and the next run continues from it instead of starting over.
"""

import hashlib
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from typing import Any

from app.connectors.core.base.sync_point.sync_point import SyncPoint

# Linear stamps updatedAt when a change commits; a listing that started a moment earlier
# can miss it. Each run re-reads this much before the previous run's start.
OVERLAP_MS = 60_000
#: ``owed_since`` of a listing owed whole.
EVERYTHING = 1
#: Labels a listing remembers waiting for by id. Past it, it remembers which labels the source listed (``OTHER_LABELS``
#: and their signature) and reads again once that changes.
MAX_AWAITED = 200
OTHER_LABELS = "#"
REREAD_WRITES = 20
#: Written only once they are first set.
_VALUE_FIELDS = ("owed_since", "read_whole", "resume_whole", "awaited", "awaited_since")


@dataclass
class ListingRun:
    since: int | None  # read what changed after this instant; None reads everything
    started_at: int
    cursor: str | None = None
    resumed: bool = False
    writes_values: bool = False
    #: What the values are read as (``begin``'s ``reads``), while every item so far was; empty once that broke. Only such
    #: a run pays what is owed: one that continues another cannot say what was owed in between.
    whole: str = ""
    reread_asked: int = 0
    #: Signature of the labels the source listed.
    listed_as: str = ""

    @property
    def is_full(self) -> bool:
        return self.since is None


class ListingCheckpoint:
    """Stored as flat values (the graph stores keep sync points as plain properties):
    ``last_sync_time``; ``resume_cursor``, ``resume_since`` and ``resume_started_at`` of
    an unfinished run; ``held_runs``. Zero and the empty string mean "not set".

    For the values of the items (``_VALUE_FIELDS``): ``owed_since``, from when completed runs stored items without some
    of them; ``awaited`` and ``awaited_since``, the same for labels the source did not list, read again only once it
    lists one, since it may never; ``read_whole``, what the values were read as when every item was read, in one run or
    in several that continued each other (``resume_whole`` meanwhile).

    ``ask_reread`` is stored apart, under its own key: a reindex may ask while a sync writes this one."""

    def __init__(self, sync_point: SyncPoint, key: str, now: Callable[[], int]) -> None:
        self._sync_point = sync_point
        self._key = key
        self._now = now

    async def _read(self) -> dict[str, Any]:
        return await self._sync_point.read_sync_point(self._key) or {}

    async def _write(self, data: dict[str, Any], **changes: int | str) -> None:
        merged = {
            "last_sync_time": data.get("last_sync_time") or 0,
            "resume_cursor": data.get("resume_cursor") or "",
            "resume_since": data.get("resume_since") or 0,
            "resume_started_at": data.get("resume_started_at") or 0,
            "held_runs": data.get("held_runs") or 0,
        }
        merged.update({k: data[k] for k in _VALUE_FIELDS if k in data})
        merged.update(changes)
        await self._sync_point.update_sync_point(self._key, merged)

    async def last_completed(self) -> int | None:
        return (await self._read()).get("last_sync_time") or None

    async def begin(self, *, reads: str | None = None, listed: Collection[str] = (), rereads: bool = False) -> ListingRun:
        """``reads`` names what the values are read as: None while none are written, empty while they cannot be told.
        What is owed is read again once they can be; what waits for a label, once ``listed`` holds it. ``rereads``:
        ``ask_reread`` is used for this listing."""
        data = await self._read()
        writes, whole = reads is not None, reads or ""
        listed_as = hashlib.sha256("\n".join(sorted(listed)).encode()).hexdigest()[:16] if whole else ""
        if data.get("resume_cursor") and data.get("resume_started_at"):
            return ListingRun(data.get("resume_since") or None, data["resume_started_at"], data["resume_cursor"],
                              resumed=True, writes_values=writes,
                              whole=whole if data.get("resume_whole") == whole else "", listed_as=listed_as)
        last = data.get("last_sync_time")
        since = max(1, last - OVERLAP_MS) if last else None
        asked = await self._sync_point.read_sync_point(self._reread_key) or {}
        if rereads and not asked:
            await self._open_rereads()
        back_to = [asked.get("since") or 0]
        if whole:
            back_to.append(data.get("owed_since") or 0)
            awaited = data.get("awaited") or ""
            if awaited.startswith(OTHER_LABELS):
                arrived = awaited != OTHER_LABELS + listed_as
            else:
                arrived = any(label in listed for label in _split(awaited))
            if arrived:
                back_to.append(data.get("awaited_since") or 0)
        for point in filter(None, back_to):
            since = None if since is None or point <= EVERYTHING else min(since, point)
        return ListingRun(since, self._now(), writes_values=writes, whole=whole,
                          reread_asked=asked.get("asked") or 0, listed_as=listed_as)

    async def advance(self, run: ListingRun, cursor: str | None) -> None:
        """Remember how far an unfinished run has got."""
        if not cursor:
            return
        run.cursor = cursor
        data = await self._read()
        if run.whole or data.get("resume_whole"):
            data["resume_whole"] = run.whole
        await self._write(data, resume_cursor=cursor, resume_since=run.since or 0, resume_started_at=run.started_at)

    async def abandon_cursor(self, run: ListingRun) -> None:
        """The saved cursor is no longer accepted: start this run's list from the top."""
        run.cursor, run.resumed = None, False
        await self._write(await self._read(), resume_cursor="", resume_since=0, resume_started_at=0)

    async def hold(self) -> int:
        """Keep the checkpoint where it is for another run. Returns how many runs in a
        row have now been held."""
        data = await self._read()
        held = int(data.get("held_runs") or 0) + 1
        await self._write(data, resume_cursor="", resume_since=0, resume_started_at=0, held_runs=held)
        return held

    async def finish(self, run: ListingRun, *, owes: bool = False, awaits: Iterable[str] = (), clean: bool = True) -> None:
        """``owes``: the run stored items without some of their values. ``awaits``: the labels others wait for.
        ``clean``: every item was stored, with its values. What earlier runs owe stays owed unless this one read back
        to there."""
        data = await self._read()
        kept = {k: v for k, v in data.items() if k in _VALUE_FIELDS and k != "resume_whole"}
        since = run.since or EVERYTHING
        owed, whole = data.get("owed_since") or 0, data.get("read_whole") or ""
        if owed and since <= owed and run.whole:
            owed = 0
        if run.is_full:
            whole = run.whole if clean else ""
            # Read to the end, but not as one thing (what it is read as changed, or values were not written throughout).
            owes = owes or (clean and run.writes_values and not whole)
        if not run.writes_values and (data.get("read_whole") or data.get("resume_whole")):
            whole, owed = "", EVERYTHING  # items change without their values following
        if owes:
            owed = min(owed or since, since)
        kept.update(self._still_awaited(data, run, awaits))
        for key, value in (("owed_since", owed), ("read_whole", whole)):
            if value or key in kept:
                kept[key] = value
        await self._write(kept, last_sync_time=run.started_at)
        if run.reread_asked:  # unless a reindex has asked again since: that one is for the next run
            await self._sync_point.update_sync_point_if(self._reread_key, {"asked": run.reread_asked}, {"since": 0})

    @staticmethod
    def _still_awaited(data: dict[str, Any], run: ListingRun, awaits: Iterable[str]) -> dict[str, int | str]:
        labels, start = set(awaits), run.since or EVERYTHING
        before = data.get("awaited_since") or 0
        if before and (start > before or not run.whole):  # the items that wait since then were not all read again
            start, earlier = min(start, before), data.get("awaited") or ""
            if earlier.startswith(OTHER_LABELS):  # kept as it is: labels listed since are still to be read for
                return {"awaited": earlier, "awaited_since": start}
            labels |= set(_split(earlier))
        if not labels:
            return {"awaited": "", "awaited_since": 0} if "awaited" in data else {}
        if len(labels) > MAX_AWAITED:
            # A continued run read its first items under an earlier list of labels, which no signature matches.
            return {"awaited": OTHER_LABELS + ("" if run.resumed else run.listed_as), "awaited_since": start}
        return {"awaited": ",".join(sorted(labels)), "awaited_since": start}

    async def has_read_whole(self, reads: str) -> bool:
        """Whether every item was read as ``reads``, and no value is owed."""
        data = await self._read()
        return bool(reads) and data.get("read_whole") == reads and not data.get("owed_since") and not data.get("awaited")

    async def forget_whole(self) -> None:
        data = await self._read()
        if data.get("read_whole") or data.get("resume_whole"):
            await self._write({**data, "read_whole": "", "resume_whole": ""})

    async def owe_everything(self) -> None:
        await self._write({**await self._read(), "owed_since": EVERYTHING, "read_whole": "", "resume_whole": ""})

    async def _open_rereads(self) -> None:
        nothing = {"since": 0, "asked": 0}
        try:
            await self._sync_point.create_sync_point_if_absent(self._reread_key, nothing)
        except NotImplementedError:
            # A Neo4j without the sync points' uniqueness constraint. A plain write is safe here only: one sync runs at a
            # time, and a reindex, of which several may, is refused there until this point exists.
            await self._sync_point.update_sync_point(self._reread_key, nothing)

    async def ask_reread(self, changed_at: int) -> None:
        """Have the next run list an item that changed at ``changed_at`` again, if it would not."""
        last = await self.last_completed()
        if last is None or changed_at > last - OVERLAP_MS:
            return
        since = max(EVERYTHING + 1, changed_at - 1)
        for _ in range(REREAD_WRITES):
            stored = await self._sync_point.read_sync_point(self._reread_key)
            if not stored:
                if await self._sync_point.create_sync_point_if_absent(self._reread_key, {"since": since, "asked": 1}):
                    return
                continue
            seen = {"since": stored["since"], "asked": stored["asked"]}
            # A sync that finishes, or another reindex, may write in between
            if await self._sync_point.update_sync_point_if(self._reread_key, seen, {
                    "since": min(seen["since"] or since, since), "asked": seen["asked"] + 1}):
                return
        raise RuntimeError(f"{self._reread_key} kept changing")

    @property
    def _reread_key(self) -> str:
        return f"{self._key}_reread"

    async def reset(self) -> None:
        """The next run reads everything, which leaves nothing owed."""
        data = await self._read()
        await self._write({k: "" if isinstance(data[k], str) else 0 for k in _VALUE_FIELDS if k in data})


def _split(labels: str | None) -> list[str]:
    return [x for x in (labels or "").split(",") if x]

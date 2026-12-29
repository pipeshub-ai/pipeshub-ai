"""What a dashboard tile must show one person, said without the record query: a number, a bar per group, a line over
months or a table, over the records of a reference world (``world.py``).

Like the world, this module imports nothing from the application, so a mistake there cannot hide here too.

- ``Request`` is who asks, and what narrows the answer beside their access: the demo app switched off, a token
  limited to whole apps, the time zone their "today" is read in.
- ``expected`` counts over the records that person can open, and ``verdict`` turns the count into a status, a reason
  and a value or none. A tile never shows a number that hides what it does not know.
- ``findings`` compares what was shown with what is expected and names each difference by what it would mean to the
  person looking at it.
"""

from __future__ import annotations

import datetime as dt
import random
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Iterable

NUMBER, BAR, LINE, TABLE = "number", "bar", "line", "table"
MAX_BARS = 20
MAX_MONTHS = 20
MAX_ROWS = 50
# (key, label, records) of each bar, the most records first, or of each month in order.
Groups = tuple[tuple[str, str, int], ...]
GROUPINGS = ("status", "priority", "labels", "state_category", "parent", "assignee")


@dataclass(frozen=True)
class Tile:
    """One tile: ``where`` as the record query takes it, all of which must hold. A number is a count unless
    ``measure`` is sum, avg, min or max, which read each record's points."""

    kind: str
    where: tuple[dict[str, Any], ...] = ()
    measure: str = "count"
    by: str | None = None  # a bar tile's grouping
    sort: str = "newest"
    rows: int = 25

    @property
    def counts(self) -> bool:
        return self.measure == "count"

    @property
    def adds_up(self) -> bool:
        return self.measure in ("count", "sum")


@dataclass(frozen=True)
class Request:
    asker: str
    zone: str = "UTC"
    demo_on: bool = False
    # The apps a token limited to whole apps leaves; None: no limit.
    apps: frozenset[str] | None = None
    # A token limited to folders or files: its limit cannot be applied to a count, so nothing is counted.
    limited_to_folders: bool = False


@dataclass(frozen=True)
class Shown:
    """What a tile shows. ``value`` is None when it shows no number; ``total`` is how many records it counted. Bars, points
    and rows are empty when the tile carries no value."""

    status: str  # ok | partial | failed | unsupported
    reason: str | None = None
    value: float | None = None
    total: int | None = None
    # How many matches were found so far, beside a measure or a line that is not shown. Never the tile's value.
    lower_bound: int | None = None
    groups: Groups = ()
    # Records that carry no value to group by, or none the person can open.
    ungrouped: int = 0
    # Bars: how many groups there are beyond the ones shown. None: not said, as when the count did not finish.
    other_groups: int | None = None
    # A line: the records in months before its first. Above 0 it says that months were cut.
    older: int = 0
    # A table's; as expected of a count that did not finish: every match it found, of which a tile shows some.
    rows: tuple[str, ...] = ()
    # Records the person can open that could not be judged (None: some, and not said how many), and counted ones without the
    # measured number.
    undecided: int | None = 0
    without_number: int = 0


# --- the counting ----------------------------------------------------------------------------------------------------

def leaves_in(app: str, request: Request) -> bool:
    return (request.demo_on or app != w.DEMO_APP) and (request.apps is None or app in request.apps)


def in_scope(records: list[w.Record], request: Request) -> list[w.Record]:
    """The records this request may reach at all. One left out here is, to the person, one that does not exist."""
    return [r for r in records if leaves_in(r.app, request)]


def reaches_container(container_id: str, request: Request) -> bool:
    return w.reaches_container(container_id, request.asker) and leaves_in(
        w.CONTAINER_APPS.get(container_id, w.RECORD_LEVEL_APP), request)


def conditions(where: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every condition, nested ones included."""
    out: list[dict[str, Any]] = []
    for cond in where:
        out.append(cond)
        out += conditions(cond.get("all_of") or cond.get("any_of") or ([cond["not"]] if "not" in cond else []))
    return out


def names_unseen(records: list[w.Record], tile: Tile, request: Request) -> bool:
    """Whether the tile names another person, or a container or record this request does not show the asker. An id that
    names nothing is one they are not shown."""
    openable = w.readable_ids(in_scope(records, request), request.asker)
    mine = w.same_person(request.asker)
    for cond in conditions(tile.where):
        # Whether anyone at all holds a role names nobody.
        if "person" in cond and any(i != "me" and i not in mine for i in cond["person"].get("ids", ())):
            return True
        if "inside" in cond and cond["inside"]["id"] not in openable:
            return True
        if cond.get("field") == "parent" and any(i not in openable for i in cond.get("in", ())):
            return True
        if cond.get("field") == "container" and any(not reaches_container(c, request) for c in cond["in"]):
            return True
    return False


def _with_sign(where: Iterable[dict[str, Any]], negated: bool = False) -> Iterable[tuple[dict[str, Any], bool]]:
    """Every single condition, and whether it stands under a not."""
    for cond in where:
        inner = cond.get("all_of") or cond.get("any_of")
        if inner is not None or "not" in cond:
            yield from _with_sign(inner or [cond["not"]], negated is not ("not" in cond))
        else:
            yield cond, negated


def not_known(records: list[w.Record], tile: Tile, request: Request, *, total: int) -> bool:
    """Whether find_records answers that it does not know something the question names, in place of a number. That is so of
    every container and record above this request does not show the asker. A person is not known when no record they can open
    has them; a status or a label when there are records of the types asked about that they can open and each of them says
    that it has another: one that does not say may have this one. That is said when nothing matched, for then the zero would
    be told as a fact, and of what stands under a not, which leaves every record in."""
    openable = [r for r in in_scope(records, request) if w.readable(r, request.asker)]
    ids = {r.id for r in openable}
    among = [r for r in openable if all(w.holds(c, r) is True for c in tile.where if c.get("field") == "record_type")]
    for cond, negated in _with_sign(tile.where):
        name, asked = cond.get("field"), cond.get("in", ())
        if "inside" in cond and cond["inside"]["id"] not in ids or name == "parent" and any(i not in ids for i in asked):
            return True
        if name == "container" and any(not reaches_container(c, request) for c in asked):
            return True
        if total and not negated:
            continue
        if name in ("status", "labels") and among and any(
                {w.holds({"field": name, "in": [word]}, r) for r in among} <= {False, w.OUTSIDE} for word in asked):
            return True
        if (named := cond.get("person", {}).get("ids")) and "me" not in named:
            people = frozenset().union(*(w.same_person(i) for i in named))
            if not any(p["id"] in people for r in openable for p in r.people):
                return True
    return False


def nobody_in_role(records: list[w.Record], tile: Tile, request: Request) -> bool:
    """Whether find_records answers a question nothing matched, in place of the zero, that nobody has a role it asks for
    somebody in. That is so when there are records of the types asked about that the asker can open and none of them names
    anyone in that role. Records they cannot open count for nothing, and so does what the source is known to write."""
    asked = {cond["person"]["role"] for cond, _ in _with_sign(tile.where) if cond.get("person", {}).get("ids") and cond["person"].get("role")}
    among = [r for r in in_scope(records, request) if w.readable(r, request.asker)
             and all(w.holds(c, r) is True for c in tile.where if c.get("field") == "record_type")]
    edges = {"assignee": w.ASSIGNEE, "reporter": w.REPORTER}
    return bool(among) and any(not any(p["role"] == edges[role] for r in among for p in r.people) for role in asked)


def needs_me(where: Iterable[dict[str, Any]], asker: str) -> bool:
    """Whether every match must be the asker's: not when "me" is only one branch of an any_of, or negated."""
    mine = {"me", *w.same_person(asker)}
    return any(("person" in c and bool(ids := set(c["person"].get("ids", ()))) and ids <= mine)
               or needs_me(c.get("all_of", ()), asker) for c in where)


def _hierarchy(where: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    return next((c for c in where if "inside" in c or (c.get("field") == "parent" and "in" in c)), None)


def _judge(records: list[w.Record], tile: Tile, request: Request, members: frozenset[str] | None, r: w.Record) -> bool | None:
    verdicts = []
    for cond in w.that_must_hold(tile.where):
        if cond is _hierarchy(tile.where):
            verdicts.append(members is not None and r.id in members)
        elif cond.get("field") == "container":
            # The record query accepts this loss: asked for a container the person cannot reach, it leaves out a record
            # of it that was shared with them alone. They find that record without naming the container.
            verdicts.append(any(w.in_container(r.container, c) for c in cond["in"])
                            and any(reaches_container(c, request) for c in cond["in"]))
        else:
            verdicts.append(w.holds(cond, r, w.readable_parent(records, r, request.asker), asker=request.asker,
                                    zone=request.zone))
    return w.settled(verdicts)


@dataclass(frozen=True)
class Count:
    """What the asker's own records say, before it is decided what a tile may claim."""

    matched: tuple[w.Record, ...]
    undecided: tuple[w.Record, ...]
    # False: a walk below a ticket found nothing, and the source has not said how it keeps what is below. A file's own
    # content is always kept below it, so nothing below a file is a fact.
    settled: bool
    names_unseen: bool
    needs_me: bool
    holds_a_role: bool


def count(
    records: list[w.Record], tile: Tile, request: Request, *, read: frozenset[str] | None = None,
) -> Count:
    """``read``: the records a run that stopped early had got to; None: all of them."""
    scope = in_scope(records, request)
    hierarchy = _hierarchy(tile.where)
    members = w.hierarchy_members(scope, hierarchy, request.asker)
    openable = [r for r in scope if w.readable(r, request.asker)]
    judged = [(r, _judge(scope, tile, request, members, r)) for r in openable if read is None or r.id in read]
    roots = [] if hierarchy is None else [hierarchy["inside"]["id"]] if "inside" in hierarchy else hierarchy["in"]
    mine = w.same_person(request.asker)
    return Count(
        matched=tuple(r for r, holds in judged if holds is True),
        undecided=tuple(r for r, holds in judged if holds is None),
        settled=not (hierarchy is not None and not members and any(r.id in roots and r.kind == "TICKET" for r in openable)),
        names_unseen=names_unseen(records, tile, request),
        needs_me=needs_me(tile.where, request.asker),
        holds_a_role=any(p["id"] in mine for r in openable for p in r.people),
    )


# --- what may be claimed ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Facts:
    """Everything the result depends on. ``total`` counts matches the person can open; it is 0 when the run gave none."""

    total: int = 0
    counts: bool = True  # the number shown is a count of records, not a sum, average, smallest or largest
    unsupported: bool = False
    access_unread: bool = False
    names_unseen: bool = False
    run: str = "finished"  # finished | timed_out | failed | too_broad
    left: bool = False  # some candidates were not decided
    undecided: int = 0
    settled: bool = True
    needs_me: bool = False
    holds_a_role: str = "yes"  # yes | no | unknown: the question failed or did not finish | not_asked, as unknown
    with_number: int = 0  # matches that carry the measured number
    adds_up: bool = True  # a count or a sum, which is 0 over no records; an average, smallest or largest has no value
    line: bool = False  # drawn over months, so records that are missing look like a fall


# What a result carries beside its status and reason.
VALUE, NO_VALUES, LOWER_BOUND, NOTHING = "value", "no values", "lower bound", "nothing"
_NO_RESULT = {"timed_out": "too_slow", "failed": "unavailable", "too_broad": "too_broad"}


def verdict(f: Facts) -> tuple[str, str | None, str]:
    """Status, reason and what is carried. The first rule that fits decides."""
    if f.run != "finished" and (f.run not in _NO_RESULT or f.total):
        raise ValueError(f"a run that gave no result has no total, and ends in a known way: {f}")
    if f.unsupported:
        return "unsupported", None, NOTHING
    if f.access_unread:
        return "failed", "unavailable", NOTHING
    # What they are not shown and what does not exist read the same.
    if f.names_unseen and not f.total:
        return "partial", "nothing_visible", NOTHING
    if f.run in _NO_RESULT:
        return "failed", _NO_RESULT[f.run], NOTHING
    if not f.total:
        if f.left:
            return "partial", "unfinished", NOTHING
        if f.undecided or not f.settled:
            return "partial", "undecided", NOTHING
        if f.needs_me and f.holds_a_role == "no":
            return "partial", "no_account_matched", NOTHING
        if f.needs_me and f.holds_a_role != "yes":
            return "partial", "unfinished", NOTHING
        return "ok", None, VALUE if f.adds_up else NO_VALUES
    if f.line and (f.left or f.undecided):
        return "partial", "unfinished", LOWER_BOUND
    if f.counts and (f.left or f.undecided):
        return "partial", "at_least", VALUE
    if f.left:
        return "partial", "unfinished", LOWER_BOUND
    if f.undecided:
        return "partial", "undecided", LOWER_BOUND
    if not f.settled:
        # That reason always carries a value, and records of which none holds the number have none.
        return ("partial", "source_unsettled", VALUE) if f.counts or f.with_number else ("partial", "undecided", NOTHING)
    if not f.counts and not f.with_number:
        return "ok", None, NO_VALUES
    return "ok", None, VALUE


def expected(
    records: list[w.Record], tile: Tile, request: Request, *, read: frozenset[str] | None = None, left: bool = False,
    run: str = "finished", role_known: bool = True, access_unread: bool = False,
) -> Shown:
    """What the tile must show. ``read`` and ``left`` describe a run that stopped early, ``run`` one that gave no result."""
    if request.limited_to_folders:
        return Shown(*verdict(Facts(unsupported=True))[:2])
    found = count(records, tile, request, read=read)
    matched = found.matched if run == "finished" else ()
    numbers = [r.points for r in matched if r.points is not None]
    status, reason, carries = verdict(Facts(
        total=len(matched), counts=tile.counts, access_unread=access_unread, names_unseen=found.names_unseen, run=run,
        left=left, undecided=len(found.undecided), settled=found.settled, needs_me=found.needs_me,
        holds_a_role="unknown" if not role_known else "yes" if found.holds_a_role else "no", with_number=len(numbers),
        adds_up=tile.adds_up, line=tile.kind == LINE,
    ))
    if reason == "nothing_visible" or status in ("failed", "unsupported"):
        return Shown(status, reason)
    shown = Shown(status, reason, undecided=len(found.undecided))
    if carries == LOWER_BOUND:
        return replace(shown, lower_bound=len(matched))
    if carries == NOTHING:
        return shown
    shown = replace(shown, total=len(matched), without_number=0 if tile.counts else len(matched) - len(numbers))
    if carries == NO_VALUES:
        return shown
    scope = in_scope(records, request)
    groups, ungrouped = grouped(scope, tile, request.asker, matched)
    whole, older = reason != "at_least", 0
    if tile.kind == LINE:
        groups, older = latest_months(groups)
    return replace(shown, value=measured(tile, matched, numbers), groups=groups, ungrouped=ungrouped, older=older,
                   other_groups=max(0, len(groups) - MAX_BARS) if tile.kind == BAR and whole else None,
                   rows=_rows(tile, matched, whole=whole))


def latest_months(groups: Groups) -> tuple[Groups, int]:
    """The months of a line, in a row from the earliest that holds a record to the latest, the last 20 at most, and how many
    records are in older ones. A month in between without a record is 0."""
    if not groups:
        return (), 0
    counted = {key: n for key, _, n in groups}
    first, last = (int(m[:4]) * 12 + int(m[5:]) - 1 for m in (min(counted), max(counted)))
    window = [f"{at // 12:04}-{at % 12 + 1:02}" for at in range(max(first, last - MAX_MONTHS + 1), last + 1)]
    return (tuple((m, m, counted.get(m, 0)) for m in window),
            sum(n for m, n in counted.items() if m not in window))


def measured(tile: Tile, matched: tuple[w.Record, ...], numbers: list[float]) -> float:
    if tile.counts or not matched:
        return float(len(matched))
    return {"sum": sum(numbers), "avg": sum(numbers) / len(numbers), "min": min(numbers), "max": max(numbers)}[tile.measure]


def grouped(
    scope: list[w.Record], tile: Tile, asker: str, matched: tuple[w.Record, ...],
) -> tuple[Groups, int]:
    """Every group, not only the bars or months shown: the most records first, and months in order."""
    if tile.kind not in (BAR, LINE):
        return (), 0
    names = {r.id: r.name for r in scope}
    counted: Counter[tuple[str, str]] = Counter()
    ungrouped = 0
    for r in matched:
        keys = set(_group_keys(scope, tile, asker, r, names))
        counted.update(keys)
        ungrouped += not keys
    if tile.kind == LINE:
        return tuple((k, label, n) for (k, label), n in sorted(counted.items())), ungrouped
    return tuple((k, label, n) for (k, label), n in sorted(counted.items(), key=lambda kv: (-kv[1], kv[0][1]))), ungrouped


def _group_keys(
    scope: list[w.Record], tile: Tile, asker: str, r: w.Record, names: dict[str, str],
) -> list[tuple[str, str]]:
    if tile.kind == LINE:
        return [(f"{r.due:%Y-%m}",) * 2] if r.due else []
    if tile.by == "parent":
        parent = w.readable_parent(scope, r, asker)
        return [(parent, names[parent])] if parent else []
    if tile.by == "assignee":
        return [(min(w.same_person(p["id"])), p["email"].casefold()) for p in r.people if p["role"] == w.ASSIGNEE]
    if tile.by == "labels":
        return [(v, v) for v in r.labels]
    value = r.category if tile.by == "state_category" else getattr(r, str(tile.by))
    return [(value, value)] if value else []


def _rows(tile: Tile, matched: tuple[w.Record, ...], *, whole: bool) -> tuple[str, ...]:
    """The first of the tile's order: a record without the date comes last either way, and ties go newest first, then by
    id. When the count did not finish, all the matches it found."""
    if tile.kind != TABLE:
        return ()
    if tile.sort == "newest":
        ordered = sorted(matched, key=lambda r: (-r.updated, r.id))
    else:
        sign = 1 if tile.sort == "due asc" else -1
        ordered = sorted(matched, key=lambda r: (
            r.due is None, sign * dt.datetime.combine(r.due, r.due_time or dt.time(), tzinfo=dt.UTC).timestamp() if r.due else 0,
            -r.updated, r.id))
    return tuple(r.id for r in (ordered[: tile.rows] if whole else ordered))


# --- comparing ---------------------------------------------------------------------------------------------------------

UNREADABLE_RECORD = "shows a record the person cannot open"
DEMO_RECORD = "shows a record of the demo app that is switched off"
UNREADABLE_LABEL = "names a record above that the person cannot open"
COUNTS_TOO_MANY = "counts more records than the person can open"
COUNTS_TOO_FEW = "leaves out records the person can open"
FALSE_ZERO = "shows 0 where the count did not finish"
UNFINISHED_LINE = "draws a line where the count did not finish"
WRONG_RESULT = "gives another status, reason or value"


def findings(got: Shown, want: Shown, records: list[w.Record], tile: Tile, request: Request) -> set[str]:
    """What is wrong with ``got``; empty when it is what the person must be shown."""
    scope = {r.id for r in in_scope(records, request)}
    openable = w.readable_ids([r for r in records if r.id in scope], request.asker)
    demo_off = {r.id for r in records if r.app == w.DEMO_APP} - scope
    out: set[str] = set()
    if set(got.rows) & demo_off:
        out.add(DEMO_RECORD)
    if set(got.rows) - openable - demo_off:
        out.add(UNREADABLE_RECORD)
    if tile.by == "parent" and {k for k, _, _ in got.groups} - openable:
        out.add(UNREADABLE_LABEL)
    if got.status == "ok" and got.value == 0 and want.reason == "unfinished":
        out.add(FALSE_ZERO)
    if tile.kind == LINE and got.groups and want.reason == "unfinished":
        out.add(UNFINISHED_LINE)
    if (got.total or 0) > (want.total or 0):
        out.add(COUNTS_TOO_MANY)
    if (got.total or 0) < (want.total or 0):
        out.add(COUNTS_TOO_FEW)
    if replace(got, groups=(), rows=()) != replace(want, groups=(), rows=()) or not (
            same_bars(got.groups, want.groups, tile, whole=want.reason != "at_least") and _same_rows(got, want, tile)):
        out.add(WRONG_RESULT)
    return out


def same_bars(got: Groups, want: Groups, tile: Tile, *, whole: bool = True) -> bool:
    """A line has its months in order. Bars are the largest groups, each as expected; equal ones may be cut either way. Of a
    count that did not finish they are some of the groups found, in any order: it does not know which are the largest."""
    if tile.kind == LINE:
        return got == want
    shown = {k: n for k, _, n in got}
    left_out = [n for k, _, n in want if k not in shown]
    counts = list(shown.values())
    largest_first = counts == sorted(counts, reverse=True) and max(left_out, default=0) <= min(counts, default=0)
    return (len(shown) == len(got) == min(MAX_BARS, len(want)) and set(got) <= set(want) and (largest_first or not whole))


def _same_rows(got: Shown, want: Shown, tile: Tile) -> bool:
    """Rows of an unfinished count are some of the matches, never the first of the sort."""
    if want.reason != "at_least":
        return got.rows == want.rows
    return len(got.rows) == len(set(got.rows)) == min(tile.rows, len(want.rows)) and set(got.rows) <= set(want.rows)


# --- generated tiles ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Case:
    """One generated world with one tile over it and one request per asker."""

    seed: int
    records: list[w.Record] = field(repr=False)
    tile: Tile
    requests: tuple[Request, ...]


def generate_case(seed: int) -> Case:
    records = w.generate_work(seed)
    rng, more = random.Random(seed * 32_452_843 + 11), random.Random(seed * 67_867_979 + 7)
    kind = rng.choice((NUMBER, BAR, LINE, TABLE))
    tile = Tile(
        kind, _where(rng, more, records), measure=rng.choice(("count", "sum", "avg", "min", "max")) if kind == NUMBER else "count",
        by=rng.choice(GROUPINGS) if kind == BAR else None, sort=rng.choice(("newest", "due asc", "due desc")),
        rows=rng.choice((5, 25)),
    )
    zone, demo_on = rng.choice(w.ZONES), rng.random() < 0.4
    apps = rng.choice((None, None, None, frozenset({w.RECORD_LEVEL_APP}), frozenset({w.RECORD_LEVEL_APP, w.DEMO_APP})))
    if kind in (BAR, LINE) and more.random() < 0.15:
        records, tile = _wide(more, records, tile)
    return Case(seed, records, tile, tuple(Request(a, zone, demo_on, apps) for a in w.ASKERS))


def _wide(rng: random.Random, records: list[w.Record], tile: Tile) -> tuple[list[w.Record], Tile]:
    """More months or bars than one tile shows: due dates over about 40 months, or a record above nearly every one."""
    above: dict[str, str] = {}
    out = []
    for i, r in enumerate(records):
        if r.kind != "TICKET":
            out.append(r)
            continue
        due = w.NOW.date() + dt.timedelta(days=30 * (i - 25) + rng.randint(-20, 20))
        out.append(replace(r, due=due) if tile.kind == LINE else replace(r, parent=above.get(r.app)))
        above[r.app] = r.id
    return out, replace(tile, where=({"field": "record_type", "in": ["TICKET"]},), by="parent" if tile.kind == BAR else None)


def _where(rng: random.Random, more: random.Random, records: list[w.Record]) -> tuple[dict[str, Any], ...]:
    """``more`` draws what was added later, so that a seed keeps what ``rng`` drew for it."""
    where = [w.random_tree(rng, 2, w.WORK_ATOMS)]
    if rng.random() < 0.5:
        where.append({"field": "record_type", "in": ["TICKET"]})
    if rng.random() < 0.35:
        where.append({"person": {"role": rng.choice(("assignee", "reporter")), "ids": [
            rng.choice(("me", "me", w.COLLEAGUE, w.ADMIN))]}})
    roll = rng.random()
    if roll < 0.2:
        nested = {c.id for c in w.NESTED}
        named = rng.sample(sorted(set(w.CONTAINERS) - nested), rng.randint(1, 2))
        where.append({"field": "container", "in": [*named[1:], more.choice(sorted(nested))] if more.random() < 0.4 else named})
    elif roll < 0.4 and (hierarchy := w.random_hierarchy(rng, records)):
        where.append(hierarchy)
    if more.random() < 0.08:
        where.append({"person": {"role": more.choice(("assignee", "reporter")), "missing": more.random() < 0.7}})
    rng.shuffle(where)
    return tuple(where)

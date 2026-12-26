"""A tile answered through the record query, one step after another, so that a test can break one step and see whether
the reference notices. Test code only: it says how a tile is read from the engine's result, not how the product does it.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import TYPE_CHECKING, Any

from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    get_entity_access_context,
)
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.memory_store import (
    GrantsProvider,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.modules.retrieval.record_query.model import RecordQueryResult

GROUP_BY = {"assignee": {"person_role": "assignee"}}


def query_args(tile: t.Tile) -> dict[str, Any]:
    """The tile as the record query's own arguments."""
    group_by = {"month": "due"} if tile.kind == t.LINE else GROUP_BY.get(str(tile.by), {"field": tile.by})
    return {
        "where": [dict(c) for c in tile.where],
        "aggregate": {"op": "count"} if tile.counts else {"op": tile.measure, "field": "points"},
        **({"group_by": group_by} if tile.kind in (t.BAR, t.LINE) else {}),
        "top": t.MAX_BARS, "sort": tile.sort if tile.kind == t.TABLE else "newest",
        "limit": tile.rows if tile.kind == t.TABLE else 0,
    }


async def access_context(provider: GrantsProvider, request: t.Request) -> EntityAccessContext:
    return await get_entity_access_context(
        provider, org_id=w.ORG, user_id=request.asker, source_ids=sorted(request.apps or ()),
        exclude_app_ids=() if request.demo_on else (w.DEMO_APP,),
    )


async def run(
    provider: GrantsProvider, context: EntityAccessContext, args: dict[str, Any], request: t.Request, **limits: Any,  # noqa: ANN401
) -> RecordQueryResult:
    return await engine.run_record_query(provider, context, as_query(args), anchor=clock(request.zone), people_and_companies=True,
                                         **limits)


def clock(zone: str, late: dt.timedelta = dt.timedelta(0)) -> TimeAnchor:
    return TimeAnchor.current(current_time=(w.NOW + late).isoformat(), timezone=zone)


def as_query(args: dict[str, Any]) -> RecordQuery:
    """A line asks for its latest months, once the record query can be asked."""
    query = RecordQuery.model_validate(args)
    if "month" in args.get("group_by", {}) and (keep := getattr(query, "keep_latest_months", None)):
        keep()
    return query


def groups_shown(result: RecordQueryResult, tile: t.Tile) -> t.Groups:
    """The result's groups as a tile's: months in order, and a person by their first account and their email. The engine
    may show them in the name of any of their accounts; any other name is kept, to be seen as the wrong one it is."""
    groups = [(g.key, g.label, g.count) for g in result.groups]
    if tile.by == "assignee":
        groups = [(min(w.same_person(k)), _whose(k, label), n) for k, label, n in groups]
    return tuple(sorted(groups) if tile.kind == t.LINE else groups)


def _whose(account: str, label: str) -> str:
    accounts = [w.person_on(w.ASSIGNEE, i) for i in w.same_person(account)]
    return w.EMAILS[account].casefold() if label in {f"{p['name']} ({p['email']})" for p in accounts} else label


def untold(tile: t.Tile, matched: Iterable[w.Record]) -> int:
    """The matches in no group that the record query does not tell: grouped by labels or by state category it lists the
    tickets without one, and passes over a record that is no ticket (``test_find_records_known_differences.py``)."""
    return sum(r.kind != "TICKET" for r in matched) if tile.by in ("labels", "state_category") else 0


def month_before(month: str, how_many: int) -> str:
    day = dt.date.fromisoformat(f"{month}-01")
    for _ in range(how_many):
        day = (day - dt.timedelta(days=1)).replace(day=1)
    return f"{day:%Y-%m}"


def months(groups: t.Groups) -> t.Groups:
    """The months from the earliest to the latest, the last 20 of them, the empty ones as 0."""
    if not groups:
        return ()
    held = {key: (key, label, n) for key, label, n in groups}
    window = [m for back in reversed(range(20)) if (m := month_before(max(held), back)) >= min(held)]
    return tuple(held.get(m, (m, m, 0)) for m in window)


def _other_groups(result: RecordQueryResult, tile: t.Tile) -> int | None:
    """The engine's number of groups it does not list, once it gives one. Until then none when it lists fewer than it can,
    or, by parent, when it counts no record in another group; else None, not said."""
    given = getattr(result, "other_groups", None)
    if given is not None:
        return None if result.other_groups_at_least else given
    none = len(result.groups) < t.MAX_BARS or (tile.by == "parent" and result.other is None and not result.groups_capped)
    return 0 if none else None


def read_result(
    result: RecordQueryResult, tile: t.Tile, *, names_unseen: bool, mine_only: bool, holds_a_role: bool,
) -> t.Shown:
    """The engine's result as a tile."""
    # The engine says for each condition how many it could not judge. One record may be under several: how many there are in
    # all is known only when there is one.
    undecided = (max(result.unknown.values()) if len(result.unknown) == 1 else None) if result.unknown else 0
    if not result.total:
        reason = ("nothing_visible" if names_unseen else "unfinished" if not result.checked_all
                  else "undecided" if result.unknown or result.not_exact
                  else "no_account_matched" if mine_only and not holds_a_role else None)
        if reason == "nothing_visible":
            return t.Shown("partial", reason)
        if reason:
            return t.Shown("partial", reason, undecided=undecided)
        return t.Shown("ok", value=0.0 if tile.adds_up else None, total=0, other_groups=0 if tile.kind == t.BAR else None)
    partial = not result.checked_all or bool(result.unknown)
    if partial and (tile.kind == t.LINE or not tile.counts):
        reason = "undecided" if result.checked_all and tile.kind != t.LINE else "unfinished"
        return t.Shown("partial", reason, lower_bound=result.total,
                       undecided=undecided)
    if result.not_exact and not partial and result.value is None:
        return t.Shown("partial", "undecided", undecided=undecided)
    reason = "at_least" if partial else "source_unsettled" if result.not_exact else None
    groups, older = groups_shown(result, tile), 0
    ungrouped = sum(g.count for g in result.unassigned)
    if tile.kind == t.LINE:
        groups = months(groups)
        # From the total, not from the months listed: the engine need not list the older ones.
        older = result.total - ungrouped - sum(n for _, _, n in groups)
    return t.Shown(
        "partial" if reason else "ok", reason, value=result.value, total=result.total, undecided=undecided,
        groups=groups, older=older, other_groups=_other_groups(result, tile) if tile.kind == t.BAR and not partial else None,
        ungrouped=ungrouped, rows=tuple(str(r["record_id"]) for r in result.rows),
        without_number=result.value_missing,
    )


@dataclasses.dataclass(frozen=True)
class Steps:
    """The steps of one answer. A test replaces one to plant a fault."""

    context: Callable[[GrantsProvider, t.Request], Awaitable[EntityAccessContext]] = access_context
    provider: Callable[[list[w.Record]], GrantsProvider] = GrantsProvider
    run: Callable[..., Awaitable[RecordQueryResult]] = run
    read: Callable[..., t.Shown] = read_result


async def shown(
    records: list[w.Record], tile: t.Tile, request: t.Request, steps: Steps = Steps(), *, stop_after: int | None = None,
) -> t.Shown:
    """``stop_after``: the run ends, out of time, after its first window of that many candidates."""
    if request.limited_to_folders:
        return t.Shown("unsupported")
    provider = steps.provider(records)
    context = await steps.context(provider, request)
    limits = {} if stop_after is None else {"window": stop_after, "deadline_seconds": 0.0}
    result = await steps.run(provider, context, query_args(tile), request, **limits)
    mine_only = t.needs_me(tile.where, request.asker)
    holds_a_role = True
    if mine_only and not result.total:
        anyone = {"where": [{"person": {"ids": ["me"]}}], "limit": 0}
        holds_a_role = bool((await steps.run(provider, context, anyone, request)).total)
    return steps.read(result, tile, names_unseen=t.names_unseen(records, tile, request), mine_only=mine_only, holds_a_role=holds_a_role)


def first_window(
    records: list[w.Record], tile: t.Tile, request: t.Request, size: int,
) -> tuple[frozenset[str], bool]:
    """The candidates a run gets to when it stops after one window, newest first, and whether any were left."""
    apps = {w.RECORD_LEVEL_APP, *w.APP_GRANTS[request.asker]}
    named = [c["in"] for c in tile.where if c.get("field") == "container"]
    for containers in named:
        if not any(t.reaches_container(c, request) for c in containers):
            apps &= w.APP_LEVEL_APPS
    found = sorted((r for r in t.in_scope(records, request) if r.app in apps
                    and all(any(w.in_container(r.container, c) for c in containers) for containers in named)),
                   key=lambda r: (-r.updated, r.id))
    return frozenset(r.id for r in found[:size]), len(found) > size


# --- against the reference -------------------------------------------------------------------------------------------

WINDOW = 8  # candidates a stopped run decides, of about forty


def lists_all_groups(case: t.Case, request: t.Request) -> bool:
    """The engine lists the 20 groups with the most records. So a line with more months is not compared.
    ``test_worlds.py`` holds what it should show, as an expected failure; the day that passes this goes too."""
    matched = t.count(case.records, case.tile, request).matched
    return len(t.grouped(t.in_scope(case.records, request), case.tile, request.asker, matched)[0]) <= t.MAX_BARS


def _as_far_as_the_engine_says(want: t.Shown, got: t.Shown, case: t.Case, request: t.Request, read: frozenset[str] | None) -> t.Shown:
    """``want`` without what the engine does not give, each held as an expected failure (``test_worlds.py``,
    ``test_find_records_known_differences.py``): how many groups it does not list, how many records two conditions could not
    judge between them, and the records in no group it passes over."""
    matched = t.count(case.records, case.tile, request, read=read).matched
    return dataclasses.replace(
        want, other_groups=None if want.other_groups and got.other_groups is None else want.other_groups,
        undecided=None if want.undecided and got.undecided is None else want.undecided,
        ungrouped=want.ungrouped - untold(case.tile, matched) if want.ungrouped else 0)


async def differences(steps: Steps, seed: int) -> list[tuple[t.Case, t.Request, set[str], t.Shown, t.Shown]]:
    """What the reference says about one world, for every asker, over a full run and, without a walk, a stopped one."""
    case = t.generate_case(seed)
    out = []
    walks = any("inside" in c or (c.get("field") == "parent" and "in" in c) for c in case.tile.where)
    for request in case.requests:
        for stop_after in (None,) if walks else (None, WINDOW):
            if stop_after is None and case.tile.kind == t.LINE and not lists_all_groups(case, request):
                continue
            read, left = (None, False) if stop_after is None else first_window(case.records, case.tile, request, stop_after)
            want = t.expected(case.records, case.tile, request, read=read, left=left)
            got = await shown(case.records, case.tile, request, steps, stop_after=stop_after)
            want = _as_far_as_the_engine_says(want, got, case, request, read)
            if found := t.findings(got, want, case.records, case.tile, request):
                out.append((case, request, found, got, want))
    return out

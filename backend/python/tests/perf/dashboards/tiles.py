"""How long the queries behind a dashboard take on a real store, by the shape of the query and the size of the source.

- the page: 12 tiles served by 6 queries, 4 at a time, for a person with 500 assigned tickets;
- broad grouping: every ticket the person can open, by status, by label and by assignee;
- the slow tile asked for again on its own: the broad shapes with 20 seconds instead of 8.

For each: the time of the runs that finished, apart from it that of the runs that stopped before every ticket was decided
(their count is then "at least"), and what was counted; beside the page's time, how many of its loads had a query that
stopped. It sets no limit of its own: the numbers are what later limits are set from. It exits 1 when it did not measure
what it says: the source is not of the size asked for, a query that finished counted another number than the seeding gives,
one that stopped counted more, in all or in a group, or a query counted nothing in any run.

    NEO4J_IT_URI=bolt://localhost:17687 python -m tests.perf.dashboards.tiles --store neo4j --sizes 1000 10000

Not collected by pytest. Run from backend/python.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import time
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from app.core import org_context
from app.modules.retrieval.entity_permissions import get_entity_access_context
from app.modules.retrieval.record_query.engine import SCAN_CAP, run_record_query
from app.modules.retrieval.record_query.model import MAX_GROUPS, RecordQuery
from tests.perf.dashboards.big_source import (
    CLOCK,
    Source,
    add_store_arguments,
    facts,
    open_store,
    require_store,
    spread,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from app.modules.retrieval.record_query.model import RecordQueryResult
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

READER = "reader"
TEAM_MATES = ("ana", "ben", "cam")
ASSIGNED, TEAM = 500, 2_000
AT_ONCE = 4
DEADLINE, SLOW_TILE_DEADLINE = 8.0, 20.0

TICKETS = {"field": "record_type", "in": ["TICKET"]}
MINE = {"person": {"role": "assignee", "ids": ["me"]}}
OPEN = {"field": "state_category", "in": ["not_started", "open", "in_progress"]}


def page_queries(source: Source) -> dict[str, dict[str, Any]]:
    """Each serves two tiles: its total, and its rows or its groups."""
    team = {"field": "container", "in": [source.container("team")]}
    return {
        "my open": {"where": [MINE, OPEN], "sort": "newest", "limit": 25},
        "my overdue": {"where": [MINE, OPEN, {"field": "due", "to": "today-1d"}], "sort": "due asc", "limit": 25},
        "mine by status": {"where": [MINE], "group_by": {"field": "status"}, "limit": 0},
        "mine by month": {"where": [MINE], "group_by": {"month": "due"}, "limit": 0},
        "team's open by assignee": {"where": [team, OPEN], "group_by": {"person_role": "assignee"}, "limit": 0},
        "team's points by priority": {"where": [team], "aggregate": {"op": "sum", "field": "points"},
                                      "group_by": {"field": "priority"}, "limit": 0},
    }


BROAD: dict[str, dict[str, Any]] = {
    "all by status": {"where": [TICKETS], "group_by": {"field": "status"}, "limit": 0},
    "all by label": {"where": [TICKETS], "group_by": {"field": "labels"}, "limit": 0},
    "all by assignee": {"where": [TICKETS], "group_by": {"person_role": "assignee"}, "limit": 0},
}
COUNT_ALL: dict[str, Any] = {"where": [TICKETS], "limit": 0}


def seeding(size: int) -> dict[str, tuple[int, Callable[[int], str | None]]]:
    """Per container how many tickets it holds, and who ticket n is assigned to."""
    team = min(TEAM, size // 5)
    return {"team": (team, lambda n: TEAM_MATES[n % len(TEAM_MATES)]),
            "rest": (size - team, lambda n: READER if n < ASSIGNED else None)}


async def write_source(source: Source, size: int) -> None:
    await source.add_people(READER, *TEAM_MATES)
    for container, (how_many, assignee) in seeding(size).items():
        await source.add_container(container, shared_with=(READER,))
        await source.add_tickets(container, how_many, assignee=assignee)
    await source.written()


class Counted(NamedTuple):
    """What a query says beside its rows. ``groups``: each group's key and size, the largest first."""

    total: int
    value: float | None = None
    groups: tuple[tuple[str, int], ...] = ()


def ranked(sizes: Iterable[tuple[str, int]]) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(sizes, key=lambda group: (-group[1], group[0])))


def by_status(query: dict[str, Any]) -> bool:
    return query.get("group_by") == {"field": "status"}


def counted(result: RecordQueryResult, *, any_case: bool = False) -> Counted:
    """``any_case``: for groups by status, where a tracker's own spelling ("Done") is the seeded one ("DONE"). A label, a
    priority or a person is one only as it is stored."""
    return Counted(result.total, result.value, ranked((g.key.casefold() if any_case else g.key, g.count) for g in result.groups))


def wanted(size: int, person: Callable[[str], str]) -> dict[str, Counted]:
    """What each query must count, from the rule the tickets are written by, with every group there is, also those past the
    ``MAX_GROUPS`` an answer shows. ``person``: the id a name is stored under. Statuses are in lower case, as ``counted``
    gives them for a query ``by_status``; every other key is as it is stored."""
    held = [(container, who(n), facts(n)) for container, (how_many, who) in seeding(size).items() for n in range(how_many)]
    mine = [f for _, who, f in held if who == READER]
    team = [(who, f) for container, who, f in held if container == "team"]
    open_ones = [f for f in mine if f.status != "DONE"]

    def groups(keys: Iterable[str | None]) -> tuple[tuple[str, int], ...]:
        return ranked(Counter(k for k in keys if k).items())

    def count(how_many: int, keys: Iterable[str | None] = ()) -> Counted:
        return Counted(how_many, float(how_many), groups(keys))

    team_open = [person(who) for who, f in team if f.status != "DONE"]
    return {
        "my open": count(len(open_ones)), "my overdue": count(sum(f.due_in < 0 for f in open_ones)),
        "mine by status": count(len(mine), (f.status.casefold() for f in mine)),
        "mine by month": count(len(mine), (f"{CLOCK.today() + dt.timedelta(days=f.due_in):%Y-%m}" for f in mine)),
        "team's open by assignee": count(len(team_open), team_open),
        "team's points by priority": Counted(len(team), sum(f.points for _, f in team), groups(f.priority for _, f in team)),
        "all by status": count(size, (f.status.casefold() for *_, f in held)), "all by label": count(size, (f.label for *_, f in held)),
        "all by assignee": count(size, (who and person(who) for _, who, _ in held)),
    }


async def run(graph: IGraphDBProvider, org: str, user: str, args: dict[str, Any], deadline: float) -> tuple[float, RecordQueryResult]:
    start = time.perf_counter()
    with org_context.for_org(org, job="bench"):
        context = await get_entity_access_context(graph, org_id=org, user_id=user)
        query = RecordQuery.model_validate({"top": MAX_GROUPS, **args})  # a bar shows as many as the engine lists
        result = await run_record_query(graph, context, query, anchor=CLOCK, deadline_seconds=deadline, people_and_companies=True)
    return (time.perf_counter() - start) * 1000, result


async def check_source(source: Source, size: int) -> None:
    """Nothing is measured unless the store holds every ticket and the reader finds what they should. One scan reads no more
    than its cap, so of a larger source only the count in the store tells that its seeding was cut short."""
    if (held := await source.how_many()) != size:
        raise SystemExit(f"{source.org} holds {held} tickets, not {size}: not written to the end, or changed since")
    for args, held in ((COUNT_ALL, size), ({"where": [MINE], "limit": 0}, ASSIGNED)):
        _, result = await run(source.graph, source.org, source.person(READER), args, 120)
        if result.total != min(held, SCAN_CAP) or (held < SCAN_CAP and not result.checked_all):
            raise SystemExit(f"the reader should find {held} tickets (at most {SCAN_CAP} in one scan), found {result.total}")


async def load_page(source: Source, queries: dict[str, dict[str, Any]]) -> tuple[float, dict[str, tuple[float, RecordQueryResult]]]:
    """The time of the whole page, and each query's time and result."""
    slots = asyncio.Semaphore(AT_ONCE)

    async def one(query: dict[str, Any]) -> tuple[float, RecordQueryResult]:
        async with slots:
            return await run(source.graph, source.org, source.person(READER), query, DEADLINE)

    start = time.perf_counter()
    done = await asyncio.gather(*(one(q) for q in queries.values()))
    return (time.perf_counter() - start) * 1000, dict(zip(queries, done, strict=True))


def possible(got: Counted, want: Counted, *, whole: bool) -> bool:
    """Whether the source can give this answer. One that finished shows the largest groups, each under its own key; which of
    equal ones it shows last is its own choice. A run that stopped decided some of the tickets, none of them in two groups:
    its total, its sum and each of its groups are at most those of the whole source."""
    holds, shown = dict(want.groups), dict(got.groups)
    if len(shown) != len(got.groups):
        return False
    if whole:
        largest = [n for _, n in want.groups[:MAX_GROUPS]]
        return (got[:2] == want[:2] and [n for _, n in got.groups] == largest
                and all(holds.get(key) == n for key, n in got.groups))
    return (got.total <= want.total and (got.value or 0) <= want.value and sum(shown.values()) <= got.total
            and all(n <= holds.get(key, 0) for key, n in got.groups))


def summary(got: list[tuple[float, RecordQueryResult]], want: Counted, *, any_case: bool) -> dict[str, Any]:
    """The time of a run that stopped early is its deadline's, so it is never among those that finished. ``wrong``: what
    the seeding cannot give."""
    by_end = {end: [ms for ms, r in got if bool(r.checked_all) is whole]
              for end, whole in (("finished ms", True), ("stopped early ms", False))}
    wrong = {c for _, r in got if not possible(c := counted(r, any_case=any_case), want, whole=r.checked_all)}
    return {**{end: spread(ms) if ms else None for end, ms in by_end.items()}, "counted": sorted({r.total for _, r in got}),
            "wrong": [f"{c}, the source holds {want}" for c in sorted(wrong)]}


def not_measured(numbers: dict[str, Any]) -> list[str]:
    """Each query with a wrong count, and each that counted nothing in any run: the source holds tickets for all."""
    asked = {**numbers["page"]["queries"], **{name: n for name, n in numbers.items() if name != "page"}}
    return [f"{name}: {why}" for name, n in asked.items()
            for why in n["wrong"] or ([] if any(n["counted"]) else ["counted 0 in every run"])]


async def measure(source: Source, size: int, *, runs: int) -> dict[str, Any]:
    page, want = page_queries(source), wanted(size, source.person)
    await load_page(source, page)
    pages = [await load_page(source, page) for _ in range(runs)]
    out: dict[str, Any] = {
        "page": {"ms": spread([ms for ms, _ in pages]),
                 "loads with a stopped query": sum(any(not r.checked_all for _, r in done.values()) for _, done in pages),
                 "slowest query ms": spread([max(ms for ms, _ in done.values()) for _, done in pages]),
                 "queries": {name: summary([done[name] for _, done in pages], want[name], any_case=by_status(args))
                             for name, args in page.items()}}}
    for deadline in (DEADLINE, SLOW_TILE_DEADLINE):
        for name, args in BROAD.items():
            got = [await run(source.graph, source.org, source.person(READER), args, deadline) for _ in range(runs)]
            out[f"{name}, {deadline:g} s"] = summary(got, want[name], any_case=by_status(args))
    return out


async def bench(args: argparse.Namespace) -> int:
    numbers: dict[int, Any] = {}
    wrong: list[str] = []
    async with open_store(args.store) as graph:
        for size in args.sizes:
            source = Source.new(graph, args.reuse, size)
            if not args.reuse:
                await write_source(source, size)
            print(f"{size} tickets: organization {source.org}")
            await check_source(source, size)
            numbers[size] = await measure(source, size, runs=args.runs)
            wrong += [f"{size} tickets: {name}" for name in not_measured(numbers[size])]
            print(json.dumps(numbers[size], indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps({"args": vars(args), "numbers": numbers, "not measured": wrong}, indent=1))
    print("\n".join(f"not measured: {line}" for line in wrong), end="\n" if wrong else "")
    return 1 if wrong else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_store_arguments(parser)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1_000, 10_000], help="tickets in the source, each a run of its own")
    parser.add_argument("--runs", type=int, default=30)
    args = parser.parse_args(argv)
    if min(args.sizes) < 1_000:
        parser.error("--sizes: the page needs a source of at least 1000 tickets")
    if args.runs < 1:
        parser.error("--runs: at least 1")
    if args.reuse and len(args.sizes) > 1:
        parser.error("--reuse measures one organization: give one of --sizes")
    require_store(args.store)
    return asyncio.run(bench(args))


if __name__ == "__main__":
    raise SystemExit(main())

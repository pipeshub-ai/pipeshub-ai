"""What one worker of the query service does when many people open a dashboard at the same moment, on a real store.

Each person opens a page of six tiles as the page itself does: it asks what the tiles say, then for the numbers, the queries
that name nothing by its key together and each of the others apart. Beside them somebody chats: the reads a search of a chat
begins with are made ten times a second, over the same connections and the same loop.

Said for each number of turns (``RUNS_OF_A_WORKER``; 0: no limit), beside the same reads with nobody else there: how many
tiles showed their number and how many said why not, when the answers were ready, and how long the chat's reads took. It
exits 1 when a tile that showed a number showed another than the seeding gives. Before that one page is opened alone, over and
over, with and without the limit of turns one person may hold.

    NEO4J_IT_URI=bolt://localhost:17687 python -m tests.perf.dashboards.many_people --store neo4j --turns 0 24

Not collected by pytest. Run from backend/python.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sys
import time
from collections import Counter
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from app.core import org_context
from app.modules.dashboards import availability, limits
from app.modules.dashboards.contract import Definition, check_draft
from app.modules.dashboards.describe import NamesUnread
from app.modules.dashboards.evaluator import (
    Asked,
    answer,
    answer_description,
    apart,
)
from app.modules.dashboards.limits import Limits, OverLimit
from app.modules.dashboards.source import RecordsSource
from app.modules.dashboards.viewer import Viewer
from app.modules.retrieval.entity_permissions import (
    admitted_node_ids,
    get_entity_access_context,
)
from app.utils import clock
from tests.perf.dashboards.big_source import (
    CLOCK,
    Source,
    add_store_arguments,
    facts,
    open_store,
    require_store,
    spread,
)
from tests.unit.modules.dashboards import served

if TYPE_CHECKING:
    from collections.abc import Iterable

    pass

TEAM_SHARE = 5  # one ticket in so many is the team's
WARM_UPS = 6
CHAT_EVERY_SECONDS, CHAT_RECORDS, IDLE_SECONDS = 0.1, 50, 5.0
TICKETS = {"field": "record_type", "in": ["TICKET"]}
MINE = {"person": {"role": "assignee", "is": "me"}}
OPEN = {"field": "status", "in": ["OPEN"]}


def person(n: int) -> str:
    return f"p{n}"


# As the page's route has records counted.
counted = partial(RecordsSource, folded=True)


async def write_source(source: Source, size: int, people: int) -> None:
    names = [person(n) for n in range(people)]
    await source.add_people(*names)
    for container, how_many in (("team", size // TEAM_SHARE), ("rest", size - size // TEAM_SHARE)):
        await source.add_container(container, shared_with=tuple(names))
        await source.add_tickets(container, how_many, assignee=lambda n: person(n % people))
    await source.written()


def page(source: Source) -> Definition:
    team = {"container": {"ids": [source.container("team")]}}
    shapes = {
        "all": ({}, [TICKETS]), "by_priority": ({"type": "bar", "group_by": {"field": "priority"}}, [TICKETS, OPEN]),
        "mine": ({}, [MINE]),
        "my_open": ({"type": "table", "columns": ["title", "due"], "sort": "newest", "rows": 25}, [MINE, OPEN]),
        "team": ({}, [team]), "team_by_label": ({"type": "bar", "group_by": {"field": "labels"}}, [team, OPEN]),
    }
    return check_draft({
        "schemaVersion": 1, "title": "A page", "layout": "grid", "timezone": "viewer", "weekStartsOn": "monday",
        "refreshSeconds": 300, "queries": {name: {"where": where} for name, (_, where) in shapes.items()},
        "tiles": [{"id": f"t{n + 1}", "type": "number", "title": name, "width": "half", "query": name, **shape}
                  for n, (name, (shape, _)) in enumerate(shapes.items())]}, issued=frozenset(f"t{n + 1}" for n in range(len(shapes))))


def wanted(size: int, people: int, who: int) -> list[int]:
    """What each tile of the page counts for person ``who``, from the rule the tickets are written by."""
    team = size // TEAM_SHARE
    numbers = [*range(team), *range(size - team)]
    mine = [n for n in numbers if n % people == who]

    def still_open(some: list[int] | range) -> int:
        return sum(facts(n).status == "OPEN" for n in some)

    return [size, still_open(numbers), len(mine), still_open(mine), team, still_open(range(team))]


async def one_page(
    source: Source, who: int, shared: Limits, settings: Any, unread: list[int],  # noqa: ANN401
) -> tuple[list[dict[str, Any]], list[float]]:
    """The tiles as this person was shown them, and the second each of the page's requests was answered at. ``unread`` gets
    those whose page could not be described in time."""
    definition, user, began = page(source), source.person(person(who)), time.perf_counter()
    tiles: dict[str, dict[str, Any]] = {}
    at: list[float] = []

    def viewer() -> Any:  # noqa: ANN401
        return Viewer.of_request(org_id=source.org, user_id=user, connection_limit=None, graph=source.graph,
                                 config_service=settings, zone="UTC")

    async def ask(refs: list[str]) -> None:
        try:
            got = await answer(Asked(definition, tuple(refs)), viewer, shared, org_id=source.org, user_id=user, source_of=counted,
                               started=clock.monotonic())
        except OverLimit:
            tiles.update({ref: {"tile": ref, "status": "refused", "reason": "too_many_requests", "value": None} for ref in refs})
            return
        at.append(time.perf_counter() - began)
        tiles.update({tile["tile"]: tile for tile in got.body["tiles"]})
        await got.sent()

    with org_context.for_org(source.org, job="bench"):
        try:
            described = await answer_description(definition, viewer, shared, org_id=source.org, user_id=user, started=clock.monotonic())
            await described.sent()
        except NamesUnread:
            unread.append(who)  # a page then shows its tiles without their sentences
        at.append(time.perf_counter() - began)
        await asyncio.gather(*map(ask, apart(definition)))
    return [tiles[f"t{n + 1}"] for n in range(len(tiles))], at


async def chat(source: Source, took: list[float]) -> None:
    """The reads a chat's search begins with, over and over, until it is cancelled."""
    ids = [f"{source.org}-team-{n}" for n in range(CHAT_RECORDS)]

    async def once() -> None:
        start = time.perf_counter()
        try:
            with org_context.for_org(source.org, job="bench"):
                context = await get_entity_access_context(source.graph, org_id=source.org, user_id=source.person(person(0)))
                assert len(await admitted_node_ids(source.graph, context, ids)) == len(ids)
        finally:  # one that is still waiting at the end counts with what it waited so far
            took.append((time.perf_counter() - start) * 1000)

    async with asyncio.TaskGroup() as reads:
        while True:
            reads.create_task(once())
            await asyncio.sleep(CHAT_EVERY_SECONDS)


@contextlib.asynccontextmanager
async def chatting(source: Source) -> Any:  # noqa: ANN401
    took: list[float] = []
    beside = asyncio.create_task(chat(source, took))
    try:
        yield took
    finally:
        beside.cancel()
        with contextlib.suppress(asyncio.CancelledError):  # and nothing else: without its reads there is no measurement
            await beside


async def measure(
    source: Source, *, size: int, people: int, opening: int, turns: int, a_person: int = limits.RUNS_OF_A_PERSON,
) -> dict[str, Any]:
    """``opening`` of the ``people`` of the source open the page now. ``a_person``: the turns one of them may hold."""
    with pytest.MonkeyPatch.context() as env:
        env.setattr(limits, "RUNS_OF_A_WORKER", turns or 10**6)
        env.setattr(limits, "RUNS_OF_A_PERSON", a_person or 10**6)
        limits._turns.clear()
        shared, settings, unread = Limits(served.Leases()), served.config(), []
        start = time.perf_counter()
        async with chatting(source) as took:
            pages = await asyncio.gather(*(one_page(source, who, shared, settings, unread) for who in range(opening)))
        whole = time.perf_counter() - start
    said = Counter(f"{tile['status']}, {tile['reason']}" if tile["reason"] else tile["status"] for tiles, _ in pages for tile in tiles)
    return {
        "tiles": dict(said), "not described": len(unread), "wrong": wrong(pages, size, people), "all pages s": round(whole, 1),
        "described s": seconds(at[0] for _, at in pages), "page complete s": seconds(max(at) for _, at in pages),
        "chat beside it ms": spread(took) if took else None}


def seconds(taken: Iterable[float]) -> dict[str, float]:
    ms = spread([1000 * s for s in taken])
    return {name: n if name == "runs" else round(n / 1000, 3) for name, n in ms.items()}


def wrong(pages: list[tuple[list[dict[str, Any]], list[float]]], size: int, people: int) -> list[str]:
    """The numbers the seeding cannot give: one of a finished count is its number, one of a count that stopped at most that."""
    out = []
    for who, (tiles, _) in enumerate(pages):
        for tile, want in zip(tiles, wanted(size, people, who), strict=True):
            got = tile["value"]
            if got is not None and (got > want or (tile["status"] == "ok" and got != want)):
                out.append(f"{person(who)}, {tile['tile']}: {got}, the source holds {want}")
    return out


async def bench(args: argparse.Namespace) -> int:
    logging.disable(logging.WARNING)
    out: dict[str, Any] = {}
    wrong_numbers: list[str] = []
    async with open_store(args.store) as graph:
        source = Source.new(graph, args.reuse, args.size)
        if not args.reuse:
            await write_source(source, args.size, args.people)
        if (held := await source.how_many()) != args.size:
            raise SystemExit(f"{source.org} holds {held} tickets, not {args.size}: not written to the end, or changed since")
        print(f"{args.size} tickets, {args.people} people: organization {source.org}")
        with pytest.MonkeyPatch.context() as env, clock.use_clock(CLOCK.now_ms):
            env.setattr(availability, "DASHBOARDS_AVAILABLE", True)
            if args.each:
                env.setattr(sys.modules[__name__], "counted", RecordsSource)
            for _ in range(WARM_UPS):  # a store plans each statement when it first meets it
                one = await measure(source, size=args.size, people=args.people, opening=1, turns=0)
                wrong_numbers += one["wrong"]
                if one["tiles"] == {"ok": 6}:
                    break
            else:
                raise SystemExit("the store does not answer one page alone in time: there is nothing to measure")
            async with chatting(source) as took:
                await asyncio.sleep(IDLE_SECONDS)
            out["chat alone ms"] = spread(took)
            alone: dict[int, list[float]] = {0: [], limits.RUNS_OF_A_PERSON: []}
            for _ in range(args.alone):
                for a_person, taken in alone.items():
                    one = await measure(source, size=args.size, people=args.people, opening=1, turns=0, a_person=a_person)
                    wrong_numbers += one["wrong"]
                    taken.append(one["page complete s"]["max"])
            for a_person, taken in alone.items():
                out[name := f"one page alone, {a_person or 'any number of'} turns a person, s"] = seconds(taken)
                print(name, json.dumps(out[name]), flush=True)
            for turns in args.turns:
                out[name := f"{args.people} at once, {turns or 'no limit of'} turns"] = await measure(
                    source, size=args.size, people=args.people, opening=args.people, turns=turns)
                wrong_numbers += out[name]["wrong"]
                print(name, json.dumps(out[name]), flush=True)
    if args.json:
        Path(args.json).write_text(json.dumps({"args": vars(args), "numbers": out, "wrong": wrong_numbers}, indent=1))
    print("\n".join(wrong_numbers), end="\n" if wrong_numbers else "")
    return 1 if wrong_numbers else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_store_arguments(parser)
    parser.add_argument("--size", type=int, default=5_000, help="tickets in the source")
    parser.add_argument("--people", type=int, default=50, help="who open the page at the same moment")
    parser.add_argument("--alone", type=int, default=10, help="how often one page is opened alone, with and without a person's limit")
    parser.add_argument("--each", action="store_true", help="read each record, as the source of a tool does, not what they have in common")
    parser.add_argument("--turns", type=int, nargs="+", default=[0, limits.RUNS_OF_A_WORKER], help="0: no limit")
    args = parser.parse_args(argv)
    if args.people < 2 or args.size < max(20 * args.people, CHAT_RECORDS * TEAM_SHARE):
        parser.error(f"--size, --people: at least 2 people, 20 tickets for each and {CHAT_RECORDS * TEAM_SHARE} in all, for the chat's reads")
    require_store(args.store)
    return asyncio.run(bench(args))


if __name__ == "__main__":
    raise SystemExit(main())

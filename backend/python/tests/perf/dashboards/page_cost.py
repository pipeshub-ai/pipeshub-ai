"""Where the time of one person's dashboard page goes, step by step, on a real store.

The page is that of ``many_people``: six tiles, two of them on a container and so in requests of their own. It is made twice:

- taken apart: one query after the other and without the limits of an answer, so that every millisecond belongs to one step.
  For each step the time it took, the processor time of this process in it (reading rows from the wire and turning them into
  Python objects is processor time of the worker) and the time the store says it worked (PostgreSQL says none: 0);
- as the page does it: the requests side by side, under the limits people have. How long the page took, how much processor
  time it cost, and which tiles showed their number.

Processor time is what this bench compares by: it moves little when the machine is busy, and it is what a worker runs out of
first.

What a person can open and what a tile matches are two sizes, and ``--labels N`` sets them apart: every query of the page then also
asks for N of the source's 40 labels, so a tile matches at most N in 40 of the records open to the person. 40 (the default)
adds no condition: most tiles then read all there is, which is the worst case and not the usual one.

``--variant FILE`` applies a change for the run: a file with a context manager ``variant(monkeypatch)``. A number that is
not the one the source holds ends the bench with 1, so a variant that counts wrong is seen.

    NEO4J_IT_URI=bolt://localhost:17687 python -m tests.perf.dashboards.page_cost --store neo4j --sizes 1000 5000

Not collected by pytest. Run from backend/python.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import cProfile
import importlib.util
import json
import logging
import math
import os
import pstats
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest

from app.core import org_context
from app.modules.dashboards import availability, evaluator, limits
from app.modules.dashboards.contract import Definition, check_draft
from app.modules.dashboards.evaluator import Asked, answer, answer_description, apart
from app.modules.dashboards.limits import Limits
from app.modules.dashboards.source import RecordsSource
from app.modules.dashboards.viewer import Viewer
from app.modules.retrieval.record_query import engine
from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.utils import clock
from tests.perf.dashboards import many_people
from tests.perf.dashboards.big_source import (
    CLOCK,
    Source,
    add_store_arguments,
    facts,
    open_store,
    require_store,
)
from tests.perf.dashboards.many_people import TEAM_SHARE, one_page, person, write_source
from tests.unit.modules.dashboards import served

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

PEOPLE = 50
LABELS = 40  # the source has so many, each on as many tickets
LONG = 600.0
WARM_UPS = 2


@dataclass
class Cost:
    calls: int = 0
    wall: float = 0.0
    cpu: float = 0.0
    store: float = 0.0  # what the store says it worked
    unpack: float = 0.0  # processor time from the wire to Python values
    convert: float = 0.0  # processor time a client spends on those values before it hands them over
    rows: int = 0


class Meter:
    """Costs by step, each without the steps inside it. Only for work that runs one after the other."""

    def __init__(self) -> None:
        self.costs: defaultdict[str, Cost] = defaultdict(Cost)
        self._open: list[tuple[str, list[float]]] = []

    @property
    def step(self) -> Cost:
        return self.costs[self._open[-1][0] if self._open else "the rest"]

    @contextlib.contextmanager
    def within(self, name: str) -> Iterator[None]:
        inside = [0.0, 0.0]
        self._open.append((name, inside))
        wall, cpu = time.perf_counter(), time.thread_time()
        try:
            yield
        finally:
            wall, cpu = time.perf_counter() - wall, time.thread_time() - cpu
            self._open.pop()
            cost = self.costs[name]
            cost.calls += 1
            cost.wall += wall - inside[0]
            cost.cpu += cpu - inside[1]
            if self._open:
                self._open[-1][1][0] += wall
                self._open[-1][1][1] += cpu

    def of(self, name: str, call: Callable[..., Any]) -> Callable[..., Any]:
        if asyncio.iscoroutinefunction(call):
            @wraps(call)
            async def timed(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
                with self.within(name):
                    return await call(*args, **kw)
        else:
            @wraps(call)
            def timed(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
                with self.within(name):
                    return call(*args, **kw)
        return timed


METER: Meter | None = None  # the one that counts now, for a variant with steps of its own


def watch(env: pytest.MonkeyPatch, graph: Any, meter: Meter) -> None:  # noqa: ANN401
    env.setattr(sys.modules[__name__], "METER", meter)
    for name, step in (("get_record_query_candidates", "candidates"), ("check_access", "admission"),
                       ("get_record_query_rows", "rows"), ("count_record_query_rows", "rows"), ("get_knowledge_hub_access_v3", "access")):
        env.setattr(graph, name, meter.of(step, getattr(graph, name)), raising=False)
    env.setattr(Viewer, "of_request", staticmethod(meter.of("access", Viewer.of_request)))
    for name, step in (("tally", "judging"), ("bounded_groups", "grouping"), ("_result", "result")):
        env.setattr(engine, name, meter.of(step, getattr(engine, name)))
    _watch_neo4j(env, meter)
    _watch_arango(env, meter)


def _watch_neo4j(env: pytest.MonkeyPatch, meter: Meter) -> None:
    async def rows(result: Any, *, plain: bool, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        cost, began = meter.step, time.thread_time()
        records = [record async for record in result]
        cost.unpack += time.thread_time() - began
        began = time.thread_time()
        out = [dict(r.items()) for r in records] if plain else [r.data() for r in records]
        cost.convert += time.thread_time() - began
        summary = await result.consume()
        cost.store += ((summary.result_available_after or 0) + (summary.result_consumed_after or 0)) / 1000
        cost.rows += len(out)
        return out

    env.setattr(Neo4jClient, "_rows", staticmethod(rows))


def _watch_arango(env: pytest.MonkeyPatch, meter: Meter) -> None:
    whole = aiohttp.ClientResponse.json

    async def body(self: aiohttp.ClientResponse, **kw: Any) -> Any:  # noqa: ANN401
        await self.read()
        cost, began = meter.step, time.thread_time()
        out = await whole(self, **kw)
        cost.unpack += time.thread_time() - began
        if isinstance(out, dict) and "result" in out:
            cost.store += float(((out.get("extra") or {}).get("stats") or {}).get("executionTime") or 0)
            cost.rows += len(out["result"] or [])
        return out

    env.setattr(aiohttp.ClientResponse, "json", body)


def changed(page: Callable[[Source], Definition], labels: int, *, by_time: bool) -> Callable[[Source], Definition]:
    """``page``, each of its queries also asking for so many of the labels, and with its first bar as a line over time."""
    if labels == LABELS and not by_time:
        return page
    few = {"field": "labels", "in": [f"label-{n}" for n in range(labels)]}

    def made(source: Source) -> Definition:
        whole = page(source)
        data = json.loads(json.dumps(whole.data, default=dict))
        for query in data["queries"].values() if labels < LABELS else ():
            query["where"].append(few)
        if by_time:
            data["tiles"][1] |= {"type": "line", "group_by": {"month": "created"}}
        return check_draft(data, issued=frozenset(t["id"] for t in data["tiles"]))
    return made


def wanted(size: int, labels: int) -> list[int]:
    """What each tile counts for the first person, from the rule the tickets are written by."""
    team = size // TEAM_SHARE
    numbers = [*((n, True) for n in range(team)), *((n, False) for n in range(size - team))]
    asked = [(n, its, facts(n).status == "OPEN") for n, its in numbers if n % LABELS < labels]
    mine = [(n, is_open) for n, _, is_open in asked if n % PEOPLE == 0]
    its_team = [is_open for _, its, is_open in asked if its]
    return [len(asked), sum(o for *_, o in asked), len(mine), sum(o for _, o in mine), len(its_team), sum(its_team)]


async def taken_apart(source: Source, meter: Meter) -> list[dict[str, Any]]:
    """The page's requests and their queries one after the other."""
    definition, user, shared, settings = many_people.page(source), source.person(person(0)), Limits(served.Leases()), served.config()

    def viewer() -> Any:  # noqa: ANN401
        return Viewer.of_request(org_id=source.org, user_id=user, connection_limit=None, graph=source.graph,
                                 config_service=settings, zone="UTC")

    tiles: dict[str, dict[str, Any]] = {}
    with org_context.for_org(source.org, job="bench"):
        with meter.within("describe"):
            await (await answer_description(definition, viewer, shared, org_id=source.org, user_id=user, started=clock.monotonic())).sent()
        for refs in apart(definition):
            with meter.within("the rest"):
                got = await answer(Asked(definition, tuple(refs)), viewer, shared, org_id=source.org, user_id=user,
                                   source_of=many_people.counted, started=clock.monotonic())
                await got.sent()
            tiles.update({tile["tile"]: tile for tile in got.body["tiles"]})
    return [tiles[f"t{n + 1}"] for n in range(len(tiles))]


def wrong(tiles: list[dict[str, Any]], size: int, labels: int, *, whole: bool) -> list[str]:
    """``whole``: nothing but the engine's cap may have stopped a count."""
    out = []
    for tile, want in zip(tiles, wanted(size, labels), strict=True):
        got = tile["value"] if tile["value"] is not None else tile.get("lowerBound")
        if got is None and not whole:
            continue
        if got is None or got > want or (got != want and (tile["status"] == "ok" or (whole and size <= engine.SCAN_CAP))):
            out.append(f"{tile['tile']}: {tile['status']} {tile['reason']} {got}, the source holds {want}")
    return out


@contextlib.contextmanager
def without_limits(env: pytest.MonkeyPatch) -> Iterator[None]:
    with env.context() as own:
        for name in ("ANSWER_SECONDS", "KEYED_SECONDS"):
            own.setattr(evaluator, name, LONG)
        own.setattr(evaluator, "RUNS_AT_ONCE", 1)
        own.setattr(evaluator.asyncio, "sleep", _no_sleep)
        yield


_sleep = asyncio.sleep


async def _no_sleep(seconds: float, *args: Any) -> Any:  # noqa: ANN401
    return await _sleep(min(seconds, 0.05), *args)


def table(costs: list[dict[str, Cost]]) -> dict[str, dict[str, float]]:
    """The median of each step over the runs, in milliseconds."""
    steps = sorted({name for one in costs for name in one}, key=lambda n: -statistics.median(o[n].cpu if n in o else 0 for o in costs))
    out = {}
    for step in steps:
        some = [one.get(step, Cost()) for one in costs]
        out[step] = {name: round(statistics.median(getattr(c, name) for c in some) * (1 if name in ("calls", "rows") else 1000), 1)
                     for name in ("calls", "wall", "cpu", "store", "unpack", "convert", "rows")}
    return out


def load_variant(path: str | None) -> Any:  # noqa: ANN401
    if path is None:
        return lambda _env: contextlib.nullcontext()
    spec = importlib.util.spec_from_file_location("bench_variant", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.variant


async def measure(source: Source, size: int, args: argparse.Namespace, env: pytest.MonkeyPatch) -> tuple[dict[str, Any], list[str]]:
    faults: list[str] = []
    apart_: list[dict[str, Cost]] = []
    whole: list[tuple[float, float]] = []
    with without_limits(env):
        for _ in range(WARM_UPS):
            faults += wrong(await taken_apart(source, Meter()), size, args.labels, whole=True)
        if args.profile:
            with cProfile.Profile() as profile:
                await taken_apart(source, Meter())
            with Path(args.profile).open("a") as out:
                print(f"== {size} tickets, {args.labels} labels", file=out)
                pstats.Stats(profile, stream=out).sort_stats("tottime").print_stats(45)
        for _ in range(args.runs):
            with env.context() as own:
                meter = Meter()
                watch(own, source.graph, meter)
                began = time.perf_counter(), time.thread_time()
                tiles = await taken_apart(source, meter)
                whole.append((time.perf_counter() - began[0], time.thread_time() - began[1]))
            faults += wrong(tiles, size, args.labels, whole=True)
            apart_.append(dict(meter.costs))
    real: list[tuple[float, float]] = []
    said: defaultdict[str, int] = defaultdict(int)
    for _ in range(args.runs):
        limits._turns.clear()
        began = time.thread_time()
        tiles, at = await one_page(source, 0, Limits(served.Leases()), served.config(), [])
        real.append((max(at), time.thread_time() - began))
        faults += wrong(tiles, size, args.labels, whole=False)
        for tile in tiles:
            said[tile["status"] + (f", {tile['reason']}" if tile["reason"] else "")] += 1
        await asyncio.sleep(0.2)
    return {
        "taken apart, ms": {"wall": spread([w for w, _ in whole]), "cpu": spread([c for _, c in whole]), "steps": table(apart_)},
        "as the page does it, ms": {"page": spread([w for w, _ in real]), "cpu": spread([c for _, c in real]), "tiles": dict(said)},
        "load": [round(x) for x in os.getloadavg()[:2]],
    }, faults


def spread(seconds: list[float]) -> dict[str, float]:
    ms = sorted(1000 * s for s in seconds)
    return {"runs": len(ms), "min": round(ms[0]), "p50": round(statistics.median(ms)), "p95": round(ms[math.ceil(0.95 * len(ms)) - 1]), "max": round(ms[-1])}


async def bench(args: argparse.Namespace) -> int:
    logging.disable(logging.WARNING)
    numbers: dict[int, Any] = {}
    faults: list[str] = []
    reuse = dict(zip(args.sizes, args.reuse.split(","), strict=True)) if args.reuse else {}
    async with open_store(args.store) as graph:
        with pytest.MonkeyPatch.context() as env, clock.use_clock(CLOCK.now_ms), load_variant(args.variant)(env):
            env.setattr(availability, "DASHBOARDS_AVAILABLE", True)
            env.setattr(many_people, "page", changed(many_people.page, args.labels, by_time=args.by_time))
            if args.each:
                env.setattr(many_people, "counted", RecordsSource)
            for size in args.sizes:
                source = Source.new(graph, reuse.get(size), size)
                if not reuse:
                    await write_source(source, size, PEOPLE)
                if (held := await source.how_many()) != size:
                    raise SystemExit(f"{source.org} holds {held} tickets, not {size}")
                print(f"{size} tickets: organization {source.org}", flush=True)
                if args.only_write:
                    continue
                numbers[size], some = await measure(source, size, args, env)
                faults += [f"{size}: {line}" for line in some]
                print(json.dumps(numbers[size]), flush=True)
    if args.json:
        Path(args.json).write_text(json.dumps({"args": vars(args), "numbers": numbers, "wrong": faults}, indent=1))
    print("\n".join(sorted(set(faults))))
    return 1 if faults else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_store_arguments(parser)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1_000, 5_000], help="tickets in the source, each a run of its own")
    parser.add_argument("--runs", type=int, default=7)
    parser.add_argument("--labels", type=int, default=LABELS, help=f"of the source's {LABELS}, how many every tile asks for")
    parser.add_argument("--by-time", action="store_true", help="one tile counts by the month a ticket was created in: no two have the same time")
    parser.add_argument("--profile", metavar="FILE", help="profile one page, taken apart, and write the functions that cost most here")
    parser.add_argument("--each", action="store_true", help="read each record, as the source of a tool does, not what they have in common")
    parser.add_argument("--variant", metavar="FILE", help="a change to measure")
    parser.add_argument("--only-write", action="store_true", help="write the sources and say their ids")
    args = parser.parse_args(argv)
    if min(args.sizes) < 20 * PEOPLE:
        parser.error(f"--sizes: at least {20 * PEOPLE} tickets")
    if not 1 <= args.labels <= LABELS:
        parser.error(f"--labels: 1 to {LABELS}")
    require_store(args.store)
    return asyncio.run(bench(args))


if __name__ == "__main__":
    raise SystemExit(main())

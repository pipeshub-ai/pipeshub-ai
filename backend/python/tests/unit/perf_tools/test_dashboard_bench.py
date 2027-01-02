"""The dashboard bench: it stops without a store, counts over its own source what the seeding gives, and never exits 0 when
it measured something else than it says. Its numbers need a real store and are not tested here."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import functools
import inspect
import json
import logging
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.core import org_context
from app.modules.dashboards.evaluator import apart
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.engine import SCAN_CAP
from app.modules.retrieval.record_query.model import MAX_GROUPS, RecordQuery
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.perf.dashboards import many_people, tiles
from tests.perf.dashboards.big_source import CLOCK, Source, spread
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.memory_store import (
    GrantsProvider,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from app.models.entities import TicketRecord


@pytest.mark.parametrize(("store", "variable"), [("neo4j", "NEO4J_IT_URI"), ("arango", "ARANGO_IT_URL"), ("postgres", "PG_CORE_URL")])
def test_the_bench_stops_with_an_error_when_its_store_is_not_given(
    store: str, variable: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(variable, raising=False)
    # The integration helpers under it would skip, which reads as nothing to do.
    with pytest.raises((SystemExit, pytest.skip.Exception)) as stopped:
        tiles.main(["--store", store])
    assert stopped.type is SystemExit
    assert variable in str(stopped.value.code)  # a message as the code: printed, and exits 1


def test_the_bench_has_no_default_store() -> None:
    with pytest.raises(SystemExit) as stopped:
        tiles.main([])
    assert stopped.value.code == 2


async def test_the_page_source_holds_the_tickets_it_was_asked_for() -> None:
    graph = AsyncMock()
    await tiles.write_source(Source(graph, "org-t"), 1_000)
    assert sum(len(call.args[0]) for call in graph.batch_upsert_records.await_args_list) == 1_000
    held = [e["_to"] for call in graph.batch_create_entity_relations.await_args_list for e in call.args[0]]
    assert held.count(f"{C.USERS.value}/org-t-u-reader") == tiles.ASSIGNED


def test_every_measured_query_is_one_the_engine_takes() -> None:
    source = Source(AsyncMock(), "org-t")
    page = tiles.page_queries(source)
    assert len(page) == 6
    for args in (*page.values(), *tiles.BROAD.values(), tiles.COUNT_ALL):
        RecordQuery.model_validate(args)


# --- the bench over the world's own provider ------------------------------------------------------------------------------

# The same store, but it refuses a read made outside the organization it names, as every graph store does.
_OrgChecked = type("_OrgChecked", (GrantsProvider,), {n: read for n, read in vars(GrantsProvider).items() if inspect.iscoroutinefunction(read)})
org_context.instrument_org_methods(_OrgChecked)


class _Written:
    """What the bench writes, read back by the record query as the reference's worlds are: the whole bench, but for a store."""

    def __init__(self) -> None:
        self.tickets: list[TicketRecord] = []
        self.held: dict[str, str] = {}
        self._read: GrantsProvider | None = None

    async def batch_upsert_nodes(self, *_: Any) -> None: ...  # noqa: ANN401

    async def batch_create_edges(self, *_: Any) -> None: ...  # noqa: ANN401

    async def batch_upsert_records(self, tickets: list[TicketRecord]) -> None:
        self.tickets += tickets

    async def count_nodes_by_filters(self, collection: str, filters: dict[str, Any]) -> int:
        return sum(filters == {"orgId": t.org_id} for t in self.tickets) if collection == C.RECORDS.value else 0

    async def batch_create_entity_relations(self, edges: list[dict[str, Any]]) -> None:
        self.held |= {e["_from"].split("/")[1]: e["_to"].split("/")[1] for e in edges}

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        if self._read is None:
            self._read = _OrgChecked([self._record(t) for t in self.tickets])
        return getattr(self._read, name)

    def _record(self, t: TicketRecord) -> w.Record:
        due = dt.datetime.fromtimestamp(t.due_date / 1000, tz=dt.UTC)
        return w.Record(
            id=t.id, app=w.RECORD_LEVEL_APP, container=t.record_group_id, status=_stored(t.status), priority=_stored(t.priority),
            labels=tuple(t.labels), points=t.story_points,
            updated=t.source_updated_at, name=t.record_name, category=_stored(t.state_category), due=due.date(), due_time=due.time(),
            people=[w.person_on(w.ASSIGNEE, self.held[t.id])] if t.id in self.held else [],
        )


def _stored(value: Any) -> str:  # noqa: ANN401
    """An enum as a store keeps it."""
    return str(getattr(value, "value", value))


# Two containers of the worlds the reader can open, as they can the bench's own.
_CONTAINER = {"team": "c-team", "rest": "c-under-hidden"}
_PERSON = {tiles.READER: w.RESTRICTED}


class _InTheWorld(Source):
    def container(self, name: str) -> str:
        return _CONTAINER[name]

    def person(self, name: str) -> str:
        return _PERSON.get(name, f"u-{name}")


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> _Written:
    monkeypatch.delenv("ORG_CONTEXT_MODE", raising=False)
    store = _Written()

    @contextlib.asynccontextmanager
    async def opened(_: str) -> AsyncIterator[_Written]:
        yield store

    for name in tiles.TEAM_MATES:
        monkeypatch.setitem(w.EMAILS, f"u-{name}", f"{name}@org.test")
    for name, value in {"Source": _InTheWorld, "open_store": opened, "require_store": lambda _: None}.items():
        monkeypatch.setattr(tiles, name, value)
    return store


def _numbers(tmp_path: Path) -> dict[str, Any]:
    """Of a source of 1,000 tickets."""
    out = tmp_path / "out.json"
    ended = tiles.main(["--store", "neo4j", "--runs", "1", "--json", str(out), "--sizes", "1000"])
    report = json.loads(out.read_text())
    assert (ended, report["not measured"]) == (0, [])
    return report["numbers"]["1000"]


async def test_the_store_of_these_tests_refuses_a_read_without_its_organization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Else a bench that names none passes here and fails on every real store."""
    monkeypatch.delenv("ORG_CONTEXT_MODE", raising=False)
    store = _OrgChecked([])
    with pytest.raises(org_context.MissingOrgContext):
        await store.get_role_carriers("org-t", [])
    with org_context.for_org("org-t", job="test"):
        await store.get_role_carriers("org-t", [])


@pytest.mark.usefixtures("written")
def test_the_page_bench_counts_what_its_seeding_gives(tmp_path: Path) -> None:
    numbers = _numbers(tmp_path)
    # Worked out by hand: of 500 tickets every fourth is done; 270 were due before the clock, and 66 of those are done.
    assert {name: q["counted"] for name, q in numbers["page"]["queries"].items()} == {
        "my open": [375], "my overdue": [204], "mine by status": [500], "mine by month": [500],
        "team's open by assignee": [150], "team's points by priority": [200]}
    assert numbers["all by status, 8 s"]["counted"] == [1_000]


def test_due_dates_are_calendar_dates_on_both_sides_of_the_clock() -> None:
    source = Source(AsyncMock(), "org-t")
    due = [source._ticket("team", n, 1).due_date for n in range(180)]
    assert {d % 86_400_000 for d in due} == {0}
    assert sum(d < CLOCK.now_ms - 86_400_000 for d in due) == sum(d > CLOCK.now_ms for d in due) + 1 == 90
    assert CLOCK.tz.utcoffset(None) in (None, dt.timedelta(0))


@pytest.mark.usefixtures("written")
def test_every_query_is_read_at_the_same_clock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clocks = []

    async def run(*args: Any, anchor: Any = None, **kw: Any) -> Any:  # noqa: ANN401
        clocks.append(anchor)
        return await engine.run_record_query(*args, anchor=anchor, **kw)

    monkeypatch.setattr(tiles, "run_record_query", run)
    _numbers(tmp_path)
    assert set(clocks) == {CLOCK}


# --- the bench measured something else --------------------------------------------------------------------------------

def _page_run(held: int, *, wrong: dict[str, Any] | None = None, whole: bool = True) -> Any:  # noqa: ANN401
    """Every query counts what the seeding gives, but those in ``wrong``: they count what is said there."""
    @functools.cache
    def seeded_for(org: str) -> dict[str, tiles.Counted]:
        return tiles.wanted(held, Source(AsyncMock(), org).person)

    async def run(_graph: Any, org: str, _user: str, args: dict[str, Any], deadline: float) -> tuple[float, Any]:  # noqa: ANN401
        checking = deadline > tiles.SLOW_TILE_DEADLINE
        if checking:
            counted = tiles.Counted(held if args == tiles.COUNT_ALL else tiles.ASSIGNED)
        else:
            asked = {**tiles.page_queries(Source(AsyncMock(), org)), **tiles.BROAD}
            name = next(n for n, q in asked.items() if q == args)
            counted = (wrong or {}).get(name) or seeded_for(org)[name]
        total = min(counted.total, SCAN_CAP)
        groups = [SimpleNamespace(key=key, count=n * total // counted.total if counted.total else n)
                  for key, n in counted.groups[:MAX_GROUPS]]
        return 1.0, SimpleNamespace(total=total, value=counted.value, groups=groups,
                                    checked_all=total < SCAN_CAP and (checking or whole))
    return run


@pytest.fixture
def page_bench(monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """Runs the page bench over a store that holds ``held`` tickets, of which the reader finds ``found`` (None: all), whatever
    size it is told."""
    def bench(*argv: str, held: int, found: int | None = None, **how: Any) -> int:  # noqa: ANN401
        @contextlib.asynccontextmanager
        async def a_store(store: str) -> AsyncIterator[AsyncMock]:
            bench.opened.append(store)
            yield AsyncMock(**{"count_nodes_by_filters.return_value": held})

        run = _page_run(held if found is None else found, **how)
        for name, value in {"run": run, "open_store": a_store, "require_store": lambda _: None, "write_source": AsyncMock()}.items():
            monkeypatch.setattr(tiles, name, value)
        return tiles.main(["--store", "neo4j", "--runs", "2", *argv])
    bench.opened = []
    return bench


@pytest.mark.parametrize("size", [1_000, 100_000])
def test_a_page_source_of_the_size_asked_for_is_measured(page_bench: Any, size: int) -> None:  # noqa: ANN401
    assert page_bench("--sizes", str(size), held=size) == 0
    assert page_bench.opened == ["neo4j"]
    assert page_bench("--sizes", str(size), "--reuse", f"org-bench-{size}-0a1b2c3d4e", held=size) == 0


@pytest.mark.parametrize("reuse", ["org-bench-1000-0a1b2c3d4e", "org-small"])
def test_a_source_written_with_another_size_is_not_measured(page_bench: Any, reuse: str) -> None:  # noqa: ANN401
    with pytest.raises(SystemExit, match="not written with the size asked for"):
        page_bench("--sizes", "100000", "--reuse", reuse, held=100_000)


# The last two: a scan stops at its cap in both, so only a count of the store tells that the seeding was cut short.
@pytest.mark.parametrize(("size", "held"), [
    (1_000, 999), (1_000, 1_001), (10_000, 1_000), (100_000, 1_000), (100_000, 50_000), (100_000, 99_500)])
def test_a_page_source_that_holds_another_number_of_tickets_is_not_measured(page_bench: Any, size: int, held: int) -> None:  # noqa: ANN401
    with pytest.raises(SystemExit, match=f"holds {held} tickets, not {size}"):
        page_bench("--sizes", str(size), "--reuse", f"org-bench-{size}-0a1b2c3d4e", held=held)


@pytest.mark.parametrize(("size", "found"), [(1_000, 999), (100_000, 19_999)])
def test_a_page_source_the_reader_cannot_read_whole_is_not_measured(page_bench: Any, size: int, found: int) -> None:  # noqa: ANN401
    with pytest.raises(SystemExit, match=f"reader should find {size} tickets"):
        page_bench("--sizes", str(size), held=size, found=found)


@pytest.mark.parametrize("runs", ["0", "-1"])
def test_a_number_of_runs_below_1_is_refused_before_the_store_is_opened(
    page_bench: Any, runs: str, capsys: pytest.CaptureFixture[str],  # noqa: ANN401
) -> None:
    with pytest.raises(SystemExit) as stopped:
        page_bench("--runs", runs, held=1_000)
    assert stopped.value.code == 2
    assert "--runs" in capsys.readouterr().err
    assert page_bench.opened == []
    tiles.write_source.assert_not_awaited()


NOTHING = tiles.Counted(0)


def _groups(**sizes: int) -> tuple[tuple[str, int], ...]:
    return tiles.ranked(sizes.items())


def test_a_page_bench_whose_queries_count_nothing_exits_1_and_names_them(
    page_bench: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str],  # noqa: ANN401
) -> None:
    # Stopped before it counted anything: "at least 0" is not wrong, and says nothing.
    argv = ("--sizes", "1000", "--json", str(tmp_path / "out.json"))
    assert page_bench(*argv, held=1_000, wrong={"mine by month": NOTHING}, whole=False) == 1
    assert "not measured: 1000 tickets: mine by month: counted 0 in every run" in capsys.readouterr().out
    assert "mine by month" in json.loads((tmp_path / "out.json").read_text())["not measured"][0]


@pytest.mark.parametrize(("name", "wrong"), [
    ("my overdue", tiles.Counted(375, 375.0)),  # every open one: due dates read as times, or at another clock
    ("all by assignee", tiles.Counted(1_001, 1_001.0)),
    ("mine by status", tiles.Counted(500, 500.0, _groups(open=126, in_progress=125, done=125, blocked=124))),
    ("mine by status", tiles.Counted(500, 500.0, _groups(open=125, in_progress=125, done=125, closed=125))),
    ("team's points by priority", tiles.Counted(200, 699.0, _groups(LOW=67, MEDIUM=67, HIGH=66))),
    ("team's points by priority", tiles.Counted(200, 700.0, _groups(LOW=67, MEDIUM=66, HIGH=67))),
], ids=["a number", "a total", "a group's size", "a key nothing was seeded with", "a sum", "two keys swapped"])
def test_a_finished_query_that_counts_another_number_than_the_seeding_exits_1(
    page_bench: Any, capsys: pytest.CaptureFixture[str], name: str, wrong: Any,  # noqa: ANN401
) -> None:
    assert page_bench("--sizes", "1000", held=1_000) == 0
    assert page_bench("--sizes", "1000", held=1_000, wrong={name: wrong}) == 1
    said = capsys.readouterr().out
    assert f"not measured: 1000 tickets: {name}" in said
    assert f"the source holds {tiles.wanted(1_000, str)[name]}"[:50] in said


@pytest.mark.parametrize(("name", "ends"), [
    ("mine by status", 0), ("all by status", 0), ("all by label", 1), ("team's points by priority", 1),
    ("all by assignee", 1), ("team's open by assignee", 1)])
def test_only_a_status_may_come_back_in_another_case(page_bench: Any, name: str, ends: int) -> None:  # noqa: ANN401
    """A tracker writes a status its own way; a label, a priority and a person's id come back as they are stored."""
    seeded = tiles.wanted(1_000, Source(AsyncMock(), "").person)[name]
    other_case = seeded._replace(groups=tiles.ranked((key.swapcase(), n) for key, n in seeded.groups))
    assert other_case != seeded
    assert page_bench("--sizes", "1000", held=1_000, wrong={name: other_case}) == ends


# 40 labels of the same size, of which an answer shows 20: any 20 of them are right.
@pytest.mark.parametrize(("labels", "right"), [
    (range(20), True), (range(20, 40), True), (range(19), False), ([*range(19), 40], False), ([*range(19), 0], False),
], ids=["the first", "the last", "one too few", "one that is not there", "one twice"])
def test_which_of_equal_groups_an_answer_shows_is_its_own_choice(labels: Any, *, right: bool) -> None:  # noqa: ANN401
    want = tiles.wanted(1_000, str)["all by label"]
    got = want._replace(groups=tuple((f"label-{n}", 25) for n in labels))
    assert tiles.possible(got, want, whole=True) is right


def test_a_stopped_query_may_count_less_than_the_seeding_and_never_more(page_bench: Any) -> None:  # noqa: ANN401
    assert page_bench("--sizes", "1000", held=1_000, wrong={"my open": tiles.Counted(3)}, whole=False) == 0
    assert page_bench("--sizes", "1000", held=1_000, wrong={"my open": tiles.Counted(376)}, whole=False) == 1


@pytest.mark.usefixtures("written")
def test_a_source_larger_than_one_scan_is_measured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The engine's own stopped answers are ones the source can give."""
    monkeypatch.setattr(tiles, "run_record_query", functools.partial(engine.run_record_query, scan_cap=600))
    monkeypatch.setattr(tiles, "check_source", AsyncMock())  # it expects the engine's own cap
    broad = _numbers(tmp_path)["all by status, 8 s"]
    assert (broad["counted"], broad["finished ms"]) == ([600], None)


# Of 500 tickets, 125 in each of four statuses; of 200, 700 points in groups of 67, 67 and 66.
@pytest.mark.parametrize(("name", "said", "ends"), [
    ("mine by status", tiles.Counted(300, 300.0, _groups(open=125, done=125, blocked=50)), 0),
    ("mine by status", tiles.Counted(500, 500.0, _groups(open=126, in_progress=125, done=125, blocked=124)), 1),
    ("mine by status", tiles.Counted(500, 500.0, _groups(open=125, in_progress=125, done=125, blocked=124, closed=1)), 1),
    ("mine by status", tiles.Counted(10, 10.0, _groups(open=125, in_progress=125, done=125, blocked=125)), 1),
    ("team's points by priority", tiles.Counted(100, 350.0, _groups(LOW=67, HIGH=33)), 0),
    ("team's points by priority", tiles.Counted(100, 701.0, _groups(LOW=67, HIGH=33)), 1),
    ("team's points by priority", tiles.Counted(134, 400.0, _groups(LOW=67, MEDIUM=67)), 0),
    ("team's points by priority", tiles.Counted(134, 400.0, _groups(LOW=67, HIGH=67)), 1),
], ids=["fewer", "a group too large", "a group too many", "more in the groups than counted", "a smaller sum", "a sum too large", "two whole groups",
        "a size only another group has"])
def test_a_stopped_query_has_no_group_and_no_sum_the_source_cannot_give(
    page_bench: Any, name: str, said: Any, ends: int,  # noqa: ANN401
) -> None:
    assert page_bench("--sizes", "1000", held=1_000, wrong={name: said}, whole=False) == ends


@pytest.mark.parametrize(("whole", "stopped"), [(True, 0), (False, 2)])
async def test_the_page_report_keeps_stopped_runs_apart_and_counts_the_loads_they_touched(
    monkeypatch: pytest.MonkeyPatch, *, whole: bool, stopped: int,
) -> None:
    monkeypatch.setattr(tiles, "run", _page_run(1_000, whole=whole))
    source = Source(AsyncMock(), "org-t")
    page = (await tiles.measure(source, 1_000, runs=2))["page"]
    assert set(page["queries"]) == set(tiles.page_queries(source))
    ends = {"finished ms": None, "stopped early ms": spread([1.0, 1.0])}
    if whole:
        ends = dict(zip(ends, reversed(ends.values()), strict=True))
    assert page["queries"]["my open"] == {**ends, "counted": [375], "wrong": []}
    # Beside the page's time: a load whose query stopped has the deadline's time, not the page's.
    assert page["loads with a stopped query"] == stopped


def test_the_spread_of_one_run_is_that_run() -> None:
    assert spread([5.0]) == {"runs": 1, "p50": 5.0, "p95": 5.0, "p99": 5.0, "max": 5.0}
    assert spread([float(n) for n in range(1, 101)]) == {"runs": 100, "p50": 50.0, "p95": 95.0, "p99": 99.0, "max": 100.0}


# --- many people at once ----------------------------------------------------------------------------------------------------------

async def test_the_page_of_many_people_counts_what_was_written() -> None:
    """Six tiles, asked for in three requests, and for each person the numbers their page must show."""
    graph, size, people = AsyncMock(), 1_000, 7
    source = Source(graph, "org-t")
    await many_people.write_source(source, size, people)
    assert [len(group) for group in apart(many_people.page(source))] == [4, 1, 1]
    written = [ticket for call in graph.batch_upsert_records.await_args_list for ticket in call.args[0]]
    held = {e["_from"].split("/")[1]: e["_to"] for call in graph.batch_create_entity_relations.await_args_list for e in call.args[0]}
    for who in range(people):
        mine = [r for r in written if held[r.id].endswith(f"-u-{many_people.person(who)}")]
        team = [r for r in written if r.record_group_id == source.container("team")]
        want = [n for some in (written, mine, team) for n in (len(some), sum(r.status == "OPEN" for r in some))]
        assert many_people.wanted(size, people, who) == want


def test_a_number_the_source_cannot_give_is_named() -> None:
    def said(*values: tuple[str, int | None]) -> list[dict[str, Any]]:
        return [{"tile": f"t{n + 1}", "status": status, "value": value} for n, (status, value) in enumerate(values)]

    whole, part = many_people.wanted(1_000, 50, 0), "partial"
    right = said(("ok", whole[0]), (part, whole[1] - 1), ("ok", whole[2]), ("failed", None), (part, whole[4]), ("ok", whole[5]))
    off = said(("ok", whole[0] - 1), (part, whole[1] + 1), ("ok", whole[2]), ("failed", None), (part, None), ("ok", whole[5]))
    assert many_people.wrong([(right, [])], 1_000, 50) == []
    assert [line.split(":")[0] for line in many_people.wrong([(off, [])], 1_000, 50)] == ["p0, t1", "p0, t2"]


def test_the_load_of_many_people_stops_when_its_store_is_not_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEO4J_IT_URI", raising=False)
    with pytest.raises(SystemExit) as stopped:
        many_people.main(["--store", "neo4j"])
    assert "NEO4J_IT_URI" in str(stopped.value.code)


def test_a_source_too_small_for_the_chat_beside_it_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEO4J_IT_URI", "bolt://nowhere")
    least = many_people.CHAT_RECORDS * many_people.TEAM_SHARE
    with pytest.raises(SystemExit) as stopped:
        many_people.main(["--store", "neo4j", "--people", "2", "--size", str(least - 1)])
    assert stopped.value.code == 2
    run = AsyncMock(return_value=0)
    monkeypatch.setattr(many_people, "bench", run)
    assert many_people.main(["--store", "neo4j", "--people", "2", "--size", str(least)]) == 0


async def test_a_chat_read_that_fails_fails_the_measurement(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = 0

    async def read(*_: Any, **__: Any) -> None:  # noqa: ANN401
        nonlocal reads
        reads += 1
        raise PermissionError("not theirs")

    monkeypatch.setattr(many_people, "get_entity_access_context", read)
    with pytest.raises(ExceptionGroup) as failed:
        async with many_people.chatting(Source(AsyncMock(), "org-t")):
            await asyncio.sleep(0.01)
    assert (failed.group_contains(PermissionError), reads) == (True, 1)


async def test_the_chat_ends_with_what_it_runs_beside(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(*_: Any, **__: Any) -> None:  # noqa: ANN401
        await asyncio.sleep(60)

    monkeypatch.setattr(many_people, "get_entity_access_context", read)
    async with many_people.chatting(Source(AsyncMock(), "org-t")) as took:
        await asyncio.sleep(0.01)
    assert len(took) == 1  # still waiting at the end: it counts with what it waited


@pytest.mark.parametrize("wrong_at", [None, 0, 3, 6])
async def test_a_wrong_number_in_any_page_is_an_exit_code(monkeypatch: pytest.MonkeyPatch, wrong_at: int | None) -> None:
    """Of the page that warms the store up, of one opened alone, and of those opened together."""
    calls = 0

    async def measure(*_: Any, **__: Any) -> dict[str, Any]:  # noqa: ANN401
        nonlocal calls
        calls += 1
        return {"tiles": {"ok": 6}, "wrong": ["p0, t1: 2, the source holds 1"] if calls - 1 == wrong_at else [], "page complete s": {"max": 1.0}}

    @contextlib.asynccontextmanager
    async def beside(_: Any) -> AsyncIterator[list[float]]:  # noqa: ANN401
        yield [1.0]

    @contextlib.asynccontextmanager
    async def store(_: str) -> AsyncIterator[AsyncMock]:
        yield AsyncMock(count_nodes_by_filters=AsyncMock(return_value=1_000))

    monkeypatch.setattr(many_people, "measure", measure)
    monkeypatch.setattr(many_people, "chatting", beside)
    monkeypatch.setattr(many_people, "open_store", store)
    monkeypatch.setattr(many_people, "IDLE_SECONDS", 0)
    args = SimpleNamespace(each=False, store="neo4j", reuse="org-bench-1000-x", size=1_000, people=2, alone=2, turns=[0, 8], json=None)
    try:
        assert await many_people.bench(args) == (wrong_at is not None)
    finally:
        logging.disable(logging.NOTSET)
    assert calls == 7


def test_a_source_in_postgresql_has_an_id_that_store_takes_and_is_reused_with_its_size_only() -> None:
    graph = PostgresGraphProvider(logging.getLogger("test"), MagicMock())
    source = Source.new(graph, None, 1_000)
    assert re.fullmatch("[0-9a-f]{24}", source.org)
    assert Source.new(graph, source.org, 1_000).org == source.org
    with pytest.raises(SystemExit, match="not written with the size asked for"):
        Source.new(graph, source.org, 10_000)

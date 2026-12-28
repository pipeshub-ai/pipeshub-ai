"""One worker runs only so many queries of everybody's dashboards at a time, so that chat and search keep their share of its
connections to the store. Waiting takes no time here: every second below is the loop's own."""

from __future__ import annotations

import asyncio
import itertools
import random
from collections import Counter
from typing import TYPE_CHECKING, Any

import pytest

from app.api.middlewares.turn_gate import TurnGate
from app.modules.dashboards import limits
from app.modules.dashboards.evaluator import Asked, answer, apart
from app.modules.dashboards.limits import (
    ANSWER_SECONDS,
    ANSWERS_AT_ONCE,
    KEYED_SECONDS,
    LEAST_RUN_SECONDS,
    RUNS_AT_ONCE,
    RUNS_OF_A_PERSON,
    RUNS_OF_A_WORKER,
    Limits,
    a_turn,
)
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

READER = t.Request(w.ADMIN)
RECORDS = tickets("t", 5, points=2)
PAGE = served.definition(
    [{"type": "number", "title": "a", "width": "half", "query": f"q{n}"} for n in range(RUNS_AT_ONCE)],
    {f"q{n}": (TICKETS, {"field": "points", "from": -n}) if n else (TICKETS,) for n in range(RUNS_AT_ONCE)})
ALL = tuple(f"t{n + 1}" for n in range(RUNS_AT_ONCE))


_PEOPLE = itertools.count()


class Counting(served.Store):
    """How many of its scans are under way, and the most there were."""

    now = most = 0

    async def get_record_query_candidates(self, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            return await super().get_record_query_candidates(*args, **kw)
        finally:
            self.now -= 1


async def _page(store: served.Store, *refs: str, who: str | None = None) -> tuple[list[Any], float]:
    """The page of ``who``, or of one more person."""
    began, org, user = clock.monotonic(), w.ORG, who or f"person-{next(_PEOPLE)}"
    got = await answer(Asked(PAGE, refs or ALL), lambda: served.viewer(store, READER), Limits(served.Leases()), org_id=org,
                       user_id=user, started=began)
    await got.sent()
    body = got.body
    return [(tile["reason"], tile["value"]) for tile in body["tiles"]], round(clock.monotonic() - began, 3)


@pytest.fixture
async def busy() -> AsyncIterator[asyncio.Event]:
    """Every turn of the worker is taken until the event is set."""
    done, held = asyncio.Event(), []

    async def hold(who: int) -> None:
        async with a_turn("org", f"holder-{who}", 0):
            await done.wait()

    held = [asyncio.create_task(hold(n)) for n in range(RUNS_OF_A_WORKER)]
    await asyncio.sleep(0)
    yield done
    done.set()
    await asyncio.gather(*held)


async def test_the_pages_of_many_people_take_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    people = 2 * RUNS_OF_A_WORKER // RUNS_AT_ONCE
    store = Counting(RECORDS, slow=lambda _: 1.0)
    with served.serving(monkeypatch):
        pages = await asyncio.gather(*(_page(store) for _ in range(people)))
    assert store.most == RUNS_OF_A_WORKER == 8  # a measured number: see the guide of the module before changing it
    # Twice as many runs as there are turns: they waited for each other, inside the time they have, and none is wrong. Whoever
    # came last had four to run and may hold three.
    assert {said for tiles, _ in pages for said in tiles} == {(None, 5)}
    assert max(at for _, at in pages) == 3.0


async def test_one_person_who_asks_for_much_makes_nobody_else_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Four slow pages of one person, as many as they may have at once, and one quick tile of another."""
    slow, quick = Counting(RECORDS, slow=lambda _: 7.0), served.Store(RECORDS)
    with served.serving(monkeypatch):
        much = [asyncio.create_task(_page(slow, who="one")) for _ in range(ANSWERS_AT_ONCE)]
        await asyncio.sleep(0.1)
        assert await _page(quick, "t1", who="another") == ([(None, 5)], 0)
        await asyncio.gather(*much)
    assert slow.most == RUNS_OF_A_PERSON


async def test_one_person_alone_has_their_whole_page_soon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Six tiles, asked for at once in three requests: four queries without a key and two with one. Three run at a time, so
    the page takes two rounds, and those with a key, who have three seconds, are not left waiting behind the others."""
    tile = {"type": "number", "title": "a", "width": "half"}
    keys = [{"field": "container", "in": [c]} for c in ("c-team", "c-shared-deep")]
    page = served.definition([{**tile, "query": f"q{n}"} for n in range(6)], {
        f"q{n}": (TICKETS, keys[n - 4] if n > 3 else {"field": "points", "from": -n}) for n in range(6)})
    store, leases, began = Counting([*RECORDS, *tickets("deep", 2, container="c-shared-deep")], slow=lambda _: 1.0), served.Leases(), {}
    with served.serving(monkeypatch) as passed:
        async def ask(*refs: str) -> list[Any]:
            tiles = (await served.ask(store, Asked(page, refs), READER, leases))["tiles"]
            began.update({tile["tile"]: passed() for tile in tiles})
            return [tile["status"] for tile in tiles]

        said = await asyncio.gather(*(ask(*group) for group in apart(page)))
    assert said == [["ok"] * 4, ["ok"], ["ok"]]
    assert (store.most, set(began.values())) == (RUNS_OF_A_PERSON, {2.0})


async def test_people_take_turns_and_not_their_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every turn is taken when one person asks for four queries, then two others for one each. When there are turns again,
    each person gets one before the first gets a second."""
    began: list[str] = []

    async def run(who: str) -> None:
        async with a_turn("org", who, 0):
            began.append(who)
            await asyncio.sleep(1)

    with served.serving(monkeypatch):
        holding = [asyncio.create_task(run(f"holder-{n}")) for n in range(RUNS_OF_A_WORKER)]
        await asyncio.sleep(0)
        waiting = [asyncio.create_task(run(who)) for who in ("much", "much", "much", "much", "second", "third")]
        await asyncio.gather(*holding, *waiting)
    assert began[RUNS_OF_A_WORKER:] == ["much", "second", "third", "much", "much", "much"]


async def test_of_ones_own_queries_the_one_with_the_least_time_left_goes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """A query with a key has three seconds, the others of the same page have eight."""
    began: list[int] = []

    async def run(until: int) -> None:
        async with a_turn("org", "one", until):
            began.append(until)
            await asyncio.sleep(1)

    with served.serving(monkeypatch):
        await asyncio.gather(*map(run, (8, 8, 8, 8, 3, 3)))
    assert began == [8, 8, 8, 3, 3, 8]


async def test_no_turn_is_lost_and_none_is_given_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs of five people that end, fail or are cancelled while they wait, as they get their turn and while they have it."""
    rng, now, most = random.Random(8), Counter(), [0, 0]

    async def run(who: str) -> None:
        async with a_turn("org", who, rng.random()):
            now[who] += 1
            most[:] = max(most[0], now.total()), max(most[1], *now.values())
            try:
                await asyncio.sleep(rng.choice((0, 0, 1, 2)))
                if rng.random() < 0.2:
                    raise ConnectionError
            finally:
                now[who] -= 1

    with served.serving(monkeypatch):
        for _ in range(40):
            runs = [asyncio.create_task(run(rng.choice("abcde"))) for _ in range(40)]
            for one in rng.sample(runs, 15):
                await asyncio.sleep(rng.choice((0, 0, 0, 0.5)))
                one.cancel()
            await asyncio.gather(*runs, return_exceptions=True)
        assert most == [RUNS_OF_A_WORKER, RUNS_OF_A_PERSON]
        # As many as at first can begin again, and nobody is still in the line.
        store = Counting(RECORDS, slow=lambda _: 1.0)
        assert {at for _, at in await asyncio.gather(*(_page(store, "t1") for _ in range(RUNS_OF_A_WORKER)))} == {1.0}


async def test_a_tile_without_a_turn_is_too_slow(monkeypatch: pytest.MonkeyPatch, busy: asyncio.Event) -> None:
    store = served.Store(RECORDS)
    with served.serving(monkeypatch):
        assert await _page(store) == ([("too_slow", None)] * RUNS_AT_ONCE, ANSWER_SECONDS)
        assert store.counters.scans == 0
        busy.set()
        assert await _page(store) == ([(None, 5)] * RUNS_AT_ONCE, 0)


@pytest.mark.parametrize(("left", "said"), [(LEAST_RUN_SECONDS + 0.1, (None, 5)), (LEAST_RUN_SECONDS - 0.1, ("too_slow", None))])
async def test_a_turn_that_comes_too_late_to_count_anything_is_not_taken(
    monkeypatch: pytest.MonkeyPatch, busy: asyncio.Event, left: float, said: tuple[str | None, int | None],
) -> None:
    """A count begun with no time to finish would say that there is too much to count, or that the store is down."""
    store = served.Store(RECORDS)
    with served.serving(monkeypatch):
        asked = asyncio.create_task(_page(store, "t1"))
        await asyncio.sleep(ANSWER_SECONDS - left)
        busy.set()
        assert (await asked)[0] == [said]
    assert store.counters.scans == (said[1] is not None)


async def test_a_cancelled_answer_gives_its_turns_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Those it holds and those it waits for."""
    store = Counting(RECORDS, slow=lambda _: 1000.0)
    with served.serving(monkeypatch):
        pages = [asyncio.create_task(_page(store)) for _ in range(RUNS_OF_A_WORKER)]
        await asyncio.sleep(1)
        assert store.now == RUNS_OF_A_WORKER
        for page in pages:
            page.cancel()
        assert all(isinstance(e, asyncio.CancelledError) for e in await asyncio.gather(*pages, return_exceptions=True))
        await asyncio.sleep(0.1)
        assert store.now == 0
        store.slow = lambda _: 1.0
        assert {at for _, at in await asyncio.gather(*(_page(store, "t1") for _ in range(RUNS_OF_A_WORKER)))} == {1.0}


async def test_a_run_that_is_out_of_time_gives_its_turn_back(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Counting(RECORDS, slow=lambda _: 1000.0)
    with served.serving(monkeypatch):
        late = await asyncio.gather(*(_page(store) for _ in range(RUNS_OF_A_WORKER)))
        assert {said for tiles, _ in late for said in tiles} == {("too_slow", None)}
        store.slow = None
        assert await _page(store) == ([(None, 5)] * RUNS_AT_ONCE, 0)


async def test_a_query_with_a_key_that_got_no_turn_is_not_silenced(monkeypatch: pytest.MonkeyPatch, busy: asyncio.Event) -> None:
    """It says what every such query says, at the same moment, and is run at the next look: nothing was looked for yet."""
    records = tickets("theirs", 3, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])
    store, leases, said = served.Store(records), served.Leases(), []
    with served.serving(monkeypatch):
        for who in (w.COLLEAGUE, "nobody-1"):
            asked = Asked(served.as_definition(t.Tile(t.NUMBER, ({"person": {"role": "assignee", "ids": [who]}},))), ("t1",))
            began = clock.monotonic()
            body = await served.ask(store, asked, READER, leases)
            (tile,) = body["tiles"]
            del tile["sentence"]  # the one has a name
            said.append((tile, round(clock.monotonic() - began, 3), leases.places("quiet")))
            if who == w.COLLEAGUE:
                theirs = asked
        assert said[0] == said[1]
        assert (said[0][0]["reason"], said[0][1:]) == ("nothing_visible", (KEYED_SECONDS, 0))
        busy.set()
        assert (await served.ask(store, theirs, READER, leases))["tiles"][0]["value"] == 3


async def test_a_query_of_which_only_a_part_was_run_is_not_silenced(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bar per status and one per priority are two runs of one query, and there was a turn for one."""
    bar = {"type": "bar", "title": "a", "width": "half", "query": "q"}
    theirs = served.definition(
        [{**bar, "group_by": {"field": name}} for name in ("status", "priority")],
        {"q": ({"person": {"role": "assignee", "ids": [w.COLLEAGUE]}},)})
    monkeypatch.setattr(limits, "RUNS_OF_A_PERSON", 1)
    store, leases = served.Store([], slow=lambda _: 2.5), served.Leases()
    with served.serving(monkeypatch):
        body = await served.ask(store, Asked(theirs, ("t1", "t2")), READER, leases)
        assert ([tile["reason"] for tile in body["tiles"]], store.counters.scans) == (["nothing_visible"] * 2, 1)
        assert not leases.places("quiet")


async def test_whether_they_hold_a_role_waits_for_a_turn_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """It is a query like the others."""
    mine = Asked(served.as_definition(t.Tile(t.NUMBER, (TICKETS, {"person": {"role": "assignee", "ids": ["me"]}}))), ("t1",))
    store = Counting(RECORDS, slow=lambda _: 0.5)
    with served.serving(monkeypatch):
        got = await asyncio.gather(*(served.ask(store, mine, READER) for _ in range(6)))
    assert {body["tiles"][0]["reason"] for body in got} == {"no_account_matched"}
    assert store.counters.scans == 2 * len(got)
    assert store.most == RUNS_OF_A_PERSON


# --- beside chat ---------------------------------------------------------------------------------------------------------------

async def _through(gate: TurnGate, path: str) -> list[int]:
    sent: list[int] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            sent.append(message["status"])

    scope = {"type": "http", "method": "POST", "path": path, "headers": [], "query_string": b"", "state": {}}
    await gate(scope, None, send)  # type: ignore[arg-type]
    return sent


async def test_chat_and_dashboards_wait_only_for_their_own(monkeypatch: pytest.MonkeyPatch, busy: asyncio.Event) -> None:
    """With every turn of the dashboards taken a chat begins at once, and with every turn of chat taken a tile does."""
    began: list[str] = []
    chat_ends = asyncio.Event()

    async def app(scope: dict[str, Any], _: Any, send: Any) -> None:  # noqa: ANN401
        began.append(scope["path"])
        if scope["path"].endswith("/chat"):
            await chat_ends.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})

    gate = TurnGate(app, limit=1)
    with served.serving(monkeypatch):
        chat = asyncio.create_task(_through(gate, "/api/v1/chat"))
        await asyncio.sleep(0)
        assert began == ["/api/v1/chat"]
        assert await _through(gate, "/api/v1/dashboard-tiles/evaluate") == [200]
        busy.set()
        assert await _page(served.Store(RECORDS)) == ([(None, 5)] * RUNS_AT_ONCE, 0)
        chat_ends.set()
        assert await chat == [200]

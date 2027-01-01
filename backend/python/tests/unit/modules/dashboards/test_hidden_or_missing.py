"""A key that names something hidden and one that names nothing get one answer: the same words, sent at the same moment,
and the same place in the limits until then. Waiting takes no time here: every second below is the loop's own."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.agent_loop.knowledge_graph_policy import KnowledgeGraphMode
from app.modules.dashboards.contract import query_keys
from app.modules.dashboards.describe import NamesUnread, describe
from app.modules.dashboards.evaluator import (
    Asked,
    AskedWrongly,
    _what,
    answer,
    answer_description,
)
from app.modules.dashboards.limits import (
    AGAIN_IN_THE_QUIET,
    ANSWER_SECONDS,
    ANSWERS_AT_ONCE,
    FOLLOW_UP_SECONDS,
    KEYED_SECONDS,
    LAST_SYNC_SECONDS,
    QUIET_MINUTES,
    Limits,
    LimitsUnavailable,
    OverLimit,
)
from app.modules.dashboards.result import RunOutcome
from app.modules.demo_data import access as demo
from app.modules.retrieval.record_query.model import RecordQueryResult
from app.modules.retrieval.selection_scope import SelectionScope
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import Traced
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Callable

READER = t.Request(w.NO_ACCESS)
# Nothing of these can be opened by the reader.
HIDDEN = tickets("hidden", 12, container="c-break", direct=frozenset(), inherits=True, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])
OPEN = tickets("open", 3)
WORLD = [*HIDDEN, *OPEN]
KEYS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "person": ({"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}, {"person": {"role": "assignee", "ids": ["nobody-1"]}}),
    "container": ({"field": "container", "in": ["c-break"]}, {"field": "container", "in": ["no-such"]}),
    "parent": ({"field": "parent", "in": ["hidden-000"]}, {"field": "parent", "in": ["hidden-999"]}),
}
SHAPES = {
    "count": t.Tile(t.NUMBER), "sum": t.Tile(t.NUMBER, measure="sum"), "table": t.Tile(t.TABLE),
    "bar": t.Tile(t.BAR, by="status"), "line": t.Tile(t.LINE),
}


def _asked(key: dict[str, Any], shape: str = "count", **more: Any) -> Asked:  # noqa: ANN401
    tile = SHAPES[shape]
    return Asked(served.as_definition(t.Tile(tile.kind, (TICKETS, key), tile.measure, tile.by)), ("t1",), **more)


async def _timed(ask: Callable[[], Any]) -> tuple[Any, float]:
    began = clock.monotonic()
    return await ask(), round(clock.monotonic() - began, 3)


@pytest.mark.parametrize("kind", KEYS)
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("inside", ["ready at once", "takes a second", "takes longer than there is", "fails"])
async def test_hidden_and_missing_are_one_answer_sent_at_one_time(
    monkeypatch: pytest.MonkeyPatch, kind: str, shape: str, inside: str,
) -> None:
    seconds = {"takes a second": 1.0, "takes longer than there is": 60.0}.get(inside, 0.0)
    fail = "scan" if inside == "fails" else None
    with served.serving(monkeypatch):
        got = [
            await _timed(lambda key=key, slow=slow: served.ask(
                served.Store(WORLD, fail=fail, slow=lambda _: slow), _asked(key, shape), READER))
            for key, slow in zip(KEYS[kind], (seconds, 0.0), strict=True)]
    (hidden, at), (missing, also_at) = got
    assert at == also_at == KEYED_SECONDS
    tile = hidden["tiles"][0]
    assert (tile["status"], tile["reason"], tile["value"]) == ("partial", "nothing_visible", None)
    assert [{**body, "now": None} for body in (hidden,)] == [{**missing, "now": None}]
    # Nothing beside it says how it came about.
    assert set(tile) == {"tile", "type", "status", "reason", "value", "sentence", "checkAgainAfterSeconds"}
    assert "sources" not in hidden
    text = json.dumps(hidden)
    assert all(word not in text for word in ("c-break", w.COLLEAGUE, "hidden", "Colleague"))


@pytest.mark.parametrize(("key", "words"), [("person", "a person"), ("container", "something you can't open")])
async def test_a_key_that_is_not_shown_reads_as_our_own_words(monkeypatch: pytest.MonkeyPatch, key: str, words: str) -> None:
    with served.serving(monkeypatch):
        body = await served.ask(served.Store(WORLD), _asked(KEYS[key][0]), READER)
    assert {"text": words, "kind": "plain"} in body["tiles"][0]["sentence"]


async def test_what_was_found_is_sent_when_it_is_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    key = {"field": "container", "in": ["c-team"]}
    with served.serving(monkeypatch):
        body, at = await _timed(lambda: served.ask(
            served.Store(WORLD, slow=lambda _: 1.25), _asked(key), t.Request(w.RESTRICTED)))
    assert (body["tiles"][0]["value"], at) == (3, 1.25)
    assert {"text": "Container c-team", "kind": "container"} in body["tiles"][0]["sentence"]


async def test_a_container_that_was_shown_is_answered_as_any_other(monkeypatch: pytest.MonkeyPatch) -> None:
    """Slow says slow, and an empty one says 0: that they may see it is known. Both still wait."""
    empty = {"field": "container", "in": ["c-shared-deep"]}
    with served.serving(monkeypatch):
        slow, at = await _timed(lambda: served.ask(served.Store(WORLD, slow=lambda _: 60.0), _asked(empty), READER))
        zero, also_at = await _timed(lambda: served.ask(served.Store(WORLD), _asked(empty), READER))
    assert (slow["tiles"][0]["status"], slow["tiles"][0]["reason"]) == ("failed", "too_slow")
    assert (zero["tiles"][0]["status"], zero["tiles"][0]["value"]) == ("ok", 0)
    assert at == also_at == KEYED_SECONDS


@pytest.mark.parametrize("beside", ["no-such", "c-break"])
async def test_a_place_that_is_not_shown_says_nothing_of_the_one_beside_it(monkeypatch: pytest.MonkeyPatch, beside: str) -> None:
    """Their own project next to one that was deleted or is closed to them: the tile speaks of the project. A slow count is
    slow, the next look counts again, and an empty project holds 0."""
    asked = {container: _asked({"field": "container", "in": [container, beside]}) for container in ("c-team", "c-shared-deep")}
    store, leases, reader = served.Store(tickets("own", 5), slow=lambda _: 30.0), served.Leases(), t.Request(w.RESTRICTED)
    with served.serving(monkeypatch):
        slow, at = await _timed(lambda: served.ask(store, asked["c-team"], reader, leases))
        store.slow = None
        await asyncio.sleep(60)
        again, again_at = await _timed(lambda: served.ask(store, asked["c-team"], reader, leases))
        empty, also_at = await _timed(lambda: served.ask(store, asked["c-shared-deep"], reader, leases))
        store.fail = "scan"
        failed, _ = await _timed(lambda: served.ask(store, asked["c-team"], reader, leases))
        assert not leases.places("quiet")
    said = [(tile["status"], tile["reason"], tile["value"]) for tile in (b["tiles"][0] for b in (slow, again, empty, failed))]
    assert said == [("failed", "too_slow", None), ("ok", None, 5), ("ok", None, 0), ("failed", "unavailable", None)]
    assert (at, again_at, also_at) == (KEYED_SECONDS, KEYED_SECONDS, KEYED_SECONDS)
    assert "checkAgainAfterSeconds" not in slow["tiles"][0]


@pytest.mark.parametrize("how", ["raise", "hang"])
@pytest.mark.parametrize("step", ["check_access", "get_nodes_by_field_in", "get_person_nodes"])
@pytest.mark.parametrize("inside", [["c-team"], ["c-team", "c-break"], ["c-team", "no-such"], ["c-break"]])
async def test_names_that_cannot_be_read_are_no_answer_about_the_records(
    monkeypatch: pytest.MonkeyPatch, inside: list[str], step: str, how: str,
) -> None:
    """Which places take part is then not known, so none does and nothing is counted: the tile says that it could not be read,
    at the usual moment, and the next look asks again."""
    where = ({"field": "container", "in": inside}, *([KEYS["person"][0]] if step == "get_person_nodes" else []))
    asked, leases = Asked(served.as_definition(t.Tile(t.NUMBER, where)), ("t1",)), served.Leases()
    with served.serving(monkeypatch):
        whole = Traced(tickets("own", 5))
        await served.ask(whole, asked, t.Request(w.RESTRICTED))
        demo.clear_caches()  # what was read for the first is read for the second too
        store = Traced(tickets("own", 5), at=whole.calls.index(step), how=how)
        body, at = await _timed(lambda: served.ask(store, asked, t.Request(w.RESTRICTED), leases))
        assert not leases.places("quiet")
    tile = body["tiles"][0]
    assert (tile["status"], tile["reason"], tile["value"], at) == ("failed", "unavailable", None, KEYED_SECONDS)
    # No sentence claims to name what was not read.
    assert set(tile) == {"tile", "type", "status", "reason", "value"}
    assert "get_record_query_candidates" not in store.calls


async def test_what_is_decided_before_any_run_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    key = KEYS["person"][0]
    with served.serving(monkeypatch):
        no_people = served.config(include_demo=False, KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES=False)
        off, at = await _timed(lambda: served.ask(served.Store(WORLD), _asked(key), READER, settings=no_people))
        unread, also_at = await _timed(lambda: served.ask(served.Store(WORLD, fail="context"), _asked(key), READER))
    assert (off["tiles"][0]["status"], off["tiles"][0]["reason"]) == ("unsupported", "people_not_allowed")
    assert (unread["tiles"][0]["status"], unread["tiles"][0]["reason"]) == ("failed", "unavailable")
    assert at == also_at == 0


async def test_the_time_runs_from_the_request_and_not_from_the_first_read(monkeypatch: pytest.MonkeyPatch) -> None:
    class Slow(served.Store):
        async def get_entity_access_context(self, *args: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
            await asyncio.sleep(1.5)
            return await super().get_entity_access_context(*args, **kw)

    with served.serving(monkeypatch):
        for key in KEYS["person"]:
            _, at = await _timed(lambda key=key: served.ask(Slow(WORLD), _asked(key), READER))
            assert at == KEYED_SECONDS
            _, at = await _timed(lambda key=key: _described(Slow(WORLD), (key,)))
            assert at == KEYED_SECONDS


async def test_an_answer_that_could_not_start_in_time_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading what somebody may open is a part of the time an answer has."""

    class Slow(served.Store):
        async def get_entity_access_context(self, *args: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
            await asyncio.sleep(60)
            return await super().get_entity_access_context(*args, **kw)

    with served.serving(monkeypatch):
        body, at = await _timed(lambda: served.ask(Slow(WORLD), _asked(KEYS["person"][0]), READER))
        plain, also_at = await _timed(lambda: served.ask(Slow(WORLD), _asked(TICKETS), READER))
    for tile in (body["tiles"][0], plain["tiles"][0]):
        assert (tile["status"], tile["reason"]) == ("failed", "unavailable")
    assert (at, also_at) == (KEYED_SECONDS, ANSWER_SECONDS)


async def test_a_reach_that_was_cut_is_not_finished_and_never_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    class Cut:
        def __init__(self, *_: Any) -> None: ...  # noqa: ANN401

        async def run(self, *_: Any) -> RunOutcome:  # noqa: ANN401
            return RunOutcome("finished", RecordQueryResult(total=0, checked_all=True), reach_cut=True)

        async def holds_role(self, *_: Any) -> str:  # noqa: ANN401
            raise AssertionError("a zero that may not be one asks nothing")

    leases = served.Leases()
    mine = {"person": {"role": "assignee", "ids": ["me"]}}
    with served.serving(monkeypatch):
        for key in (KEYS["person"][0], TICKETS, mine):
            body = await served.ask(served.Store(WORLD), _asked(key), READER, leases, source_of=Cut)
            assert (body["tiles"][0]["status"], body["tiles"][0]["reason"]) == ("partial", "unfinished")
        assert not leases.places("quiet")


# --- the limits ---------------------------------------------------------------------------------------------------------------

async def _refused(leases: served.Leases, asked: Asked) -> bool:
    try:
        await served.ask(served.Store(WORLD), asked, READER, leases)
    except OverLimit:
        return True
    return False


@pytest.mark.parametrize("scan", [0.0, 0.5, 2.0, 60.0])
@pytest.mark.parametrize("key", [0, 1])
async def test_a_request_beside_others_is_refused_whatever_goes_on_in_them(
    monkeypatch: pytest.MonkeyPatch, scan: float, key: int,
) -> None:
    """Two queries with a key and two without are under way. A second later another is refused, however soon their scans
    ended, and once the answers are sent it is not."""
    asked = [_asked(KEYS["person"][key]), _asked(KEYS["container"][key])]
    leases = served.Leases()
    with served.serving(monkeypatch):
        under_way = [asyncio.create_task(served.ask(served.Store(WORLD, slow=lambda _: scan), a, READER, leases)) for a in asked]
        await asyncio.sleep(1)
        assert await _refused(leases, _asked(KEYS["parent"][key]))
        others = [asyncio.create_task(served.ask(served.Store(WORLD, slow=lambda _: 1.0), _asked(TICKETS), READER, leases))
                  for _ in range(ANSWERS_AT_ONCE - 2)]
        await asyncio.sleep(0.5)
        assert await _refused(leases, _asked(TICKETS))
        await asyncio.gather(*under_way, *others)
        assert not await _refused(leases, _asked(KEYS["parent"][key]))


async def test_a_place_is_kept_until_the_answer_was_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    leases = served.Leases()
    with served.serving(monkeypatch):
        store = served.Store(WORLD)
        got = await answer(_asked(KEYS["person"][0]), lambda: served.viewer(store, READER), Limits(leases), org_id=w.ORG,
                           user_id=READER.asker, started=clock.monotonic())
        assert (leases.places("answers"), leases.places("keyed")) == (1, 1)
        await got.sent()
        assert (leases.places("answers"), leases.places("keyed")) == (0, 0)


async def test_a_place_is_given_back_when_there_is_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nobody() -> Any:  # noqa: ANN401
        raise PermissionError

    leases = served.Leases()
    with served.serving(monkeypatch):
        with pytest.raises(PermissionError):
            await answer(_asked(TICKETS), nobody, Limits(leases), org_id=w.ORG, user_id="u", started=clock.monotonic())
        assert leases.places("answers") == 0


async def test_a_query_that_showed_nothing_is_left_alone_unless_the_person_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    leases, store = served.Leases(), served.Store(WORLD)
    query = KEYS["person"][0]

    async def runs(**more: Any) -> int:  # noqa: ANN401
        before = store.counters.scans
        body, at = await _timed(lambda: served.ask(store, _asked(query, **more), READER, leases))
        assert (body["tiles"][0]["reason"], at) == ("nothing_visible", KEYED_SECONDS)
        assert body["tiles"][0]["checkAgainAfterSeconds"] == QUIET_MINUTES * 60
        return store.counters.scans - before

    with served.serving(monkeypatch) as passed:
        assert await runs() == 1
        assert [await runs(), await runs(shape="table")] == [0, 0]
        assert await runs(by_person=True) == 1
        hushed = passed()
        while passed() < hushed + (QUIET_MINUTES - 1) * 60 - 120:
            # A page that is open looks every few minutes; looking never makes the quiet longer.
            assert await runs() == 0
            await asyncio.sleep(200)
        await asyncio.sleep(max(0.0, hushed + QUIET_MINUTES * 60 - passed()))
        assert await runs() == 1


async def test_a_quiet_query_is_the_persons_own_and_that_question_only(monkeypatch: pytest.MonkeyPatch) -> None:
    leases, store = served.Leases(), served.Store(WORLD)
    with served.serving(monkeypatch):
        await served.ask(store, _asked(KEYS["person"][0]), READER, leases)
        scans = store.counters.scans
        await served.ask(store, _asked(KEYS["person"][1]), READER, leases)
        await served.ask(store, _asked(KEYS["person"][0]), t.Request(w.NO_ACCESS, zone="Pacific/Auckland"), leases)
        assert store.counters.scans == scans + 2
        found = await served.ask(store, _asked(KEYS["person"][0]), t.Request(w.ADMIN), leases)
    assert found["tiles"][0]["value"] == len(HIDDEN)


@pytest.mark.parametrize("key", ["container", "person"])
async def test_what_was_silent_is_counted_once_the_person_is_shown_it(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    """A project shared with them a minute ago, and a colleague's account that turned out to be their own."""
    records = tickets("t", 4, container="c-break", people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])
    asked, leases, reader = _asked(KEYS[key][0]), served.Leases(), t.Request(w.NO_ACCESS)
    with served.serving(monkeypatch):
        store = served.Store(records)
        if key == "person":
            store.slow = lambda _: 60.0
        before = await served.ask(store, asked, reader, leases)
        await asyncio.sleep(60)
        if key == "person":
            store.slow = None
            monkeypatch.setitem(w.EMAILS, w.NO_ACCESS, w.EMAILS[w.COLLEAGUE])
        else:
            store = served.Store(records)
            store._groups["c-break"] = store._groups["c-break"] | {w.NO_ACCESS}
        assert bool(leases.places("quiet")) == (key == "person")
        after = await served.ask(store, asked, reader, leases)
    assert before["tiles"][0]["reason"] == "nothing_visible"
    assert after["tiles"][0]["value"] == 4, after["tiles"][0]


async def test_a_person_has_a_silent_query_run_three_times_in_its_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever asks more often gets the answer of a page that refreshes by itself, at the same moment."""
    leases, store = served.Leases(), served.Store(WORLD)

    async def runs(key: dict[str, Any] = KEYS["person"][0], **more: Any) -> int:  # noqa: ANN401
        before = store.counters.scans
        body, at = await _timed(lambda: served.ask(store, _asked(key, **more), READER, leases))
        assert (body["tiles"][0]["reason"], at) == ("nothing_visible", KEYED_SECONDS)
        return store.counters.scans - before

    with served.serving(monkeypatch):
        assert await runs(by_person=True) == 1  # nothing was silent yet
        assert [await runs(by_person=True) for _ in range(5)] == [1] * AGAIN_IN_THE_QUIET + [0, 0]
        assert await runs(KEYS["person"][1], by_person=True) == 1
        await asyncio.sleep(QUIET_MINUTES * 60)
        assert [await runs(by_person=True) for _ in range(5)] == [1, 1, 1, 1, 0]


async def test_a_silence_ends_with_the_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing of the colleague's is due today at ten to midnight. A minute after it, today is another day."""
    key = {"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}
    definition = served.as_definition(t.Tile(t.NUMBER, (key, {"field": "due", "from": "today", "to": "today"})))
    records = tickets("due", 2, due=dt.date(2026, 6, 16), people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])
    store, leases = served.Store(records), served.Leases()
    with served.serving(monkeypatch):
        await asyncio.sleep((dt.datetime(2026, 6, 15, 23, 50, tzinfo=dt.UTC) - w.NOW).total_seconds())
        said = []
        for pause in (60, 600):
            body = await served.ask(store, Asked(definition, ("t1",)), READER, leases)
            said.append((body["today"], body["tiles"][0]["reason"], body["tiles"][0]["value"]))
            await asyncio.sleep(pause)
        # The zone decides which day it is.
        body = await served.ask(store, Asked(definition, ("t1",)), t.Request(w.NO_ACCESS, zone="Pacific/Auckland"), leases)
        said.append((body["today"], body["tiles"][0]["reason"], body["tiles"][0]["value"]))
        body = await served.ask(store, Asked(definition, ("t1",)), READER, leases)
        said.append((body["today"], body["tiles"][0]["reason"], body["tiles"][0]["value"]))
    assert said == [("2026-06-15", "nothing_visible", None)] * 2 + [("2026-06-16", None, 2), ("2026-06-16", None, 2)]


@pytest.mark.parametrize("fails", ["scan", "rows", "check"])
async def test_an_outage_begins_no_silence(monkeypatch: pytest.MonkeyPatch, fails: str) -> None:
    """The answer is the one of a key that names nothing; the next look counts again."""
    records = tickets("theirs", 2, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])
    store, leases = served.Store(records, fail=fails), served.Leases()
    with served.serving(monkeypatch):
        failed = await served.ask(store, _asked(KEYS["person"][0]), READER, leases)
        assert failed["tiles"][0]["reason"] == "nothing_visible"
        assert not leases.places("quiet")
        store.fail = None
        assert (await served.ask(store, _asked(KEYS["person"][0]), READER, leases))["tiles"][0]["value"] == 2


async def test_a_silence_is_of_everything_that_decides_what_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two questions that differ in anything here are two silences."""
    key = KEYS["person"][0]
    asked = {name: served.as_definition(t.Tile(t.NUMBER, (key, *more)), **said) for name, more, said in (
        ("base", (), {}), ("another week", (), {"weekStartsOn": "sunday"}), ("another zone", (), {"timezone": "Pacific/Auckland"}),
        ("another question", (TICKETS,), {}))}
    with served.serving(monkeypatch):
        viewer = await served.viewer(served.Store([]), t.Request(w.ADMIN))
        context = viewer.context

        def but(**said: Any) -> Any:  # noqa: ANN401
            return dataclasses.replace(viewer, _mint=viewer._mint, **said)

        def inside(**scope: Any) -> Any:  # noqa: ANN401
            return but(context=dataclasses.replace(context, row_scopes=(SelectionScope(**scope),)))

        who = {
            "another person": but(user_id="u-other"), "another organisation": but(org_id="org-other"),
            "their zone": but(zone="America/Los_Angeles"), "the next day": but(now_ms=viewer.now_ms + 86_400_000),
            "fewer apps": but(context=dataclasses.replace(context, app_level_app_ids=frozenset())),
            "one group": inside(groups={"c-team": w.RECORD_LEVEL_APP}), "another group": inside(groups={"c-app": w.RECORD_LEVEL_APP}),
            "one record": inside(records={"r1": ("v1", w.RECORD_LEVEL_APP)}), "no group": inside(),
        }
        marks = {name: _what(viewer, d, d.data["queries"]["q"]) for name, d in asked.items()}
        marks |= {name: _what(v, asked["base"], asked["base"].data["queries"]["q"]) for name, v in who.items()}
    assert len(set(marks.values())) == len(marks), marks


@pytest.mark.parametrize("limited_first", [True, False])
async def test_what_a_limited_app_did_not_find_is_still_looked_for_on_the_persons_own_page(
    monkeypatch: pytest.MonkeyPatch, limited_first: bool,
) -> None:
    """The same question over other apps is another question, whichever way round they are asked."""
    records = [*tickets("theirs", 3, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])]
    asked, leases = _asked(KEYS["person"][0]), served.Leases()
    limited, whole = t.Request(w.ADMIN, apps=frozenset({w.APP_LEVEL_APP})), t.Request(w.ADMIN)
    with served.serving(monkeypatch):
        got = {request: (await served.ask(served.Store(records), asked, request, leases))["tiles"][0]
               for request in ([limited, whole] if limited_first else [whole, limited])}
    assert (got[limited]["reason"], got[whole]["value"]) == ("nothing_visible", 3)


async def test_queries_with_a_key_are_asked_for_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    tiles = [{"type": "number", "title": "a", "width": "half", "query": q} for q in ("plain", "theirs", "theirs", "inside")]
    definition = served.definition(tiles, {
        "plain": (TICKETS,), "theirs": (KEYS["person"][0],), "inside": (KEYS["container"][0],)})
    for wrong in (("t1", "t2"), ("t2", "t4")):
        with pytest.raises(AskedWrongly, match="ask_apart"):
            Asked(definition, wrong)
    with pytest.raises(AskedWrongly, match="ask_apart"):
        Asked(definition, ("t2",), follow_up=True)
    assert Asked(definition, ("t2", "t3")).keyed == "theirs"
    with served.serving(monkeypatch):
        got = await answer_description(definition, lambda: served.viewer(served.Store(WORLD), READER), Limits(served.Leases()),
                                       org_id=w.ORG, user_id=READER.asker, started=clock.monotonic())
    assert got.body["requests"] == [
        {"tiles": ["t1"], "keyed": False}, {"tiles": ["t2", "t3"], "keyed": True}, {"tiles": ["t4"], "keyed": True}]


async def test_a_dashboard_whose_every_query_has_a_key_has_no_request_without_one(monkeypatch: pytest.MonkeyPatch) -> None:
    with served.serving(monkeypatch):
        body, _ = await _described(served.Store(WORLD), (KEYS["container"][0],))
    assert body["requests"] == [{"tiles": ["t1"], "keyed": True}]


# --- the names ------------------------------------------------------------------------------------------------------------------

async def _described(store: served.Store, where: tuple[dict[str, Any], ...], request: t.Request = READER) -> tuple[dict[str, Any], float]:
    definition = served.definition([{"type": "number", "title": "a", "width": "half", "query": "q"}], {"q": where})

    async def ask() -> dict[str, Any]:
        got = await answer_description(definition, lambda: served.viewer(store, request), Limits(served.Leases()),
                                       org_id=w.ORG, user_id=request.asker, started=clock.monotonic())
        await got.sent()
        return got.body

    return await _timed(ask)


@pytest.mark.parametrize("kind", KEYS)
async def test_a_hidden_and_a_missing_key_are_described_alike(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    with served.serving(monkeypatch):
        (hidden, at), (missing, also_at) = [await _described(served.Store(WORLD), (key,)) for key in KEYS[kind]]
    assert at == also_at == KEYED_SECONDS
    assert [n["name"] for n in (*hidden["names"], *missing["names"])] == [None, None]
    assert hidden["tiles"] == missing["tiles"]
    # What the owner's page marks for repair.
    assert hidden["tiles"][0]["namesNothingYouCanOpen"] is True


async def test_what_the_viewer_may_see_is_named_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    where = ({"person": {"role": "assignee", "ids": [w.COLLEAGUE, w.ADMIN]}}, {"field": "container", "in": ["c-team"]},
             {"field": "parent", "in": ["open-001"]})
    records = [*WORLD, *tickets("theirs", 1, people=[w.person_on(w.REPORTER, w.COLLEAGUE)])]
    with served.serving(monkeypatch):
        body, at = await _described(served.Store(records), where, t.Request(w.ADMIN))
    assert {(n["kind"], n["name"]) for n in body["names"]} == {
        ("person", "Colleague"), ("person", "Admin"), ("container", "Container c-team"), ("parent", "open 1")}
    assert (body["tiles"][0]["namesNothingYouCanOpen"], at) == (False, 0)


async def test_a_container_of_an_app_that_opens_as_a_whole_is_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stores do not list it among the containers a person was given: they reach it because they reach the app."""
    where = ({"field": "container", "in": ["c-app"]},)
    records = tickets("other", 2, app=w.APP_LEVEL_APP, container="c-app")
    with served.serving(monkeypatch):
        named, at = await _described(served.Store(records), where, t.Request(w.ADMIN))
        hidden, _ = await _described(served.Store(records), where)
        empty = await served.ask(served.Store([]), _asked(where[0]), t.Request(w.ADMIN))
    assert (named["names"][0]["name"], at, hidden["names"][0]["name"]) == ("Container c-app", 0, None)
    assert (empty["tiles"][0]["status"], empty["tiles"][0]["value"]) == ("ok", 0)


@pytest.mark.parametrize("member", [True, False])
async def test_a_person_without_a_name_is_shown_by_their_email_only_as_a_member(
    monkeypatch: pytest.MonkeyPatch, member: bool,
) -> None:
    class Nameless(served.Store):
        async def get_person_nodes(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            found = await super().get_person_nodes(*args, **kw)
            return [{**n, "name": "", "collection": "users" if member else "person"} for n in found]

    records = tickets("theirs", 1, people=[w.person_on(w.REPORTER, w.COLLEAGUE)])
    with served.serving(monkeypatch):
        body, _ = await _described(Nameless(records), (KEYS["person"][0],), t.Request(w.ADMIN))
    # Nothing is not the same as somebody who is not shown: a copy keeps them, and nothing is there to repair.
    assert body["names"][0]["name"] == (w.EMAILS[w.COLLEAGUE] if member else "")
    assert body["tiles"][0]["namesNothingYouCanOpen"] is False
    assert member or "@" not in json.dumps(body)


async def test_an_app_left_out_of_the_answer_names_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A record of the sample data they switched off is not named either, though they could open it."""
    records = [*WORLD, *tickets("sample", 1, app=w.DEMO_APP, container="c-demo")]
    where = ({"field": "parent", "in": ["sample-000"]},)
    with served.serving(monkeypatch):
        off, _ = await _described(served.Store(records), where)
        on, _ = await _described(served.Store(records), where, t.Request(w.NO_ACCESS, demo_on=True))
        inside = [(await _described(served.Store(records), ({"field": "container", "in": ["c-demo"]},), request))[0]["names"]
                  for request in (READER, t.Request(w.NO_ACCESS, demo_on=True))]
    assert (off["names"][0]["name"], on["names"][0]["name"]) == (None, "sample 0")
    assert [names[0]["name"] for names in inside] == [None, "Container c-demo"]


async def test_a_name_that_takes_too_long_reads_as_not_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    class Slow(served.Store):
        async def get_permitted_entity_records(self, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
            await asyncio.sleep(60)
            return await super().get_permitted_entity_records(*args, **kw)

    where = (KEYS["person"][0], {"field": "container", "in": ["c-team"]})
    with served.serving(monkeypatch):
        body, at = await _described(Slow(WORLD), where, t.Request(w.ADMIN))
    assert ({n["kind"]: n["name"] for n in body["names"]}, at) == ({"person": None, "container": "Container c-team"}, KEYED_SECONDS)


async def test_who_can_count_nothing_is_told_why_and_not_that_it_could_not_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    with served.serving(monkeypatch):
        body, at = await _described(served.Store(WORLD), (KEYS["container"][0],), t.Request(w.ADMIN, limited_to_folders=True))
    assert (body["tiles"], at) == ([{"tile": "t1", "status": "unsupported", "reason": "limited_to_folders"}], 0)
    assert (body["requests"], body["names"]) == ([{"tiles": ["t1"], "keyed": True}], [])


async def test_the_slow_tiles_get_more_time_once(monkeypatch: pytest.MonkeyPatch) -> None:
    with served.serving(monkeypatch):
        store = served.Store(WORLD, slow=lambda _: 12.0)
        first, at = await _timed(lambda: served.ask(store, _asked(TICKETS), READER))
        again, later = await _timed(lambda: served.ask(store, _asked(TICKETS, follow_up=True), READER))
        never, last = await _timed(lambda: served.ask(served.Store(WORLD, slow=lambda _: 60.0), _asked(TICKETS, follow_up=True), READER))
    assert (first["tiles"][0]["reason"], at) == ("too_slow", ANSWER_SECONDS)
    assert (again["tiles"][0]["value"], later) == (3, 12.0)
    assert (never["tiles"][0]["reason"], last) == ("too_slow", FOLLOW_UP_SECONDS)


async def test_a_query_gets_more_time_once_a_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asked for sooner, or together with one that had it, the slow tiles get the time of any answer."""
    tiles = [{"type": "number", "title": "a", "width": "half", "query": q} for q in ("one", "two")]
    definition = served.definition(tiles, {"one": (TICKETS,), "two": (TICKETS, {"field": "status", "in": ["OPEN"]})})
    store, leases = served.Store(WORLD, slow=lambda _: 60.0), served.Leases()

    async def took(*refs: str, who: t.Request = READER) -> float:
        body, at = await _timed(lambda: served.ask(store, Asked(definition, refs, follow_up=True), who, leases))
        assert {tile["reason"] for tile in body["tiles"]} == {"too_slow"}
        return at

    with served.serving(monkeypatch):
        assert await took("t1") == FOLLOW_UP_SECONDS
        assert [await took("t1"), await took("t1", "t2")] == [ANSWER_SECONDS, ANSWER_SECONDS]
        # What was refused with another is not used up, and another person's is their own.
        assert [await took("t2"), await took("t1", who=t.Request(w.ADMIN))] == [FOLLOW_UP_SECONDS, FOLLOW_UP_SECONDS]
        assert await took("t1") == FOLLOW_UP_SECONDS


# --- what an answer waits for, and what it leaves behind -----------------------------------------------------------------------

async def test_the_people_of_an_organisation_that_shows_none_are_not_named(monkeypatch: pytest.MonkeyPatch) -> None:
    where = (KEYS["person"][0], {"field": "container", "in": ["c-team"]})
    with served.serving(monkeypatch):
        viewer = await served.viewer(served.Store(tickets("theirs", 1, people=[w.person_on(w.REPORTER, w.COLLEAGUE)])), t.Request(w.ADMIN))
        definition = served.as_definition(t.Tile(t.NUMBER, where))
        keys = query_keys(definition.data["queries"]["q"])
        named = await describe(viewer, keys, clock.monotonic() + 3)
        policy = dataclasses.replace(viewer.policy, mode=KnowledgeGraphMode.TAXONOMY)
        unnamed = await describe(dataclasses.replace(viewer, policy=policy, _mint=viewer._mint), keys, clock.monotonic() + 3)
    assert ({k.kind: name for k, name in named.of.items()}, {k.kind: name for k, name in unnamed.of.items()}) == (
        {"person": "Colleague", "container": "Container c-team"}, {"person": None, "container": "Container c-team"})


@pytest.mark.parametrize("key", [None, "c-team"])
async def test_no_finished_answer_waits_long_for_when_a_source_was_read(monkeypatch: pytest.MonkeyPatch, key: str | None) -> None:
    class Slow(served.Store):
        async def get_nodes_by_field_in(self, collection: str, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
            if collection == "apps":
                await asyncio.sleep(60)
            return await super().get_nodes_by_field_in(collection, *args, **kw)

    with served.serving(monkeypatch):
        body, at = await _timed(lambda: served.ask(
            Slow(OPEN), _asked({"field": "container", "in": [key]} if key else TICKETS), t.Request(w.ADMIN)))
    assert (body["tiles"][0]["value"], at) == (len(OPEN), LAST_SYNC_SECONDS)
    assert {source["lastSyncedAt"] for source in body["sources"]} == {None}


@pytest.mark.parametrize("asked", [TICKETS, {"person": {"role": "assignee", "ids": ["me"]}}, KEYS["person"][0]])
async def test_a_cancelled_answer_leaves_nothing_running(monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any]) -> None:
    """Whatever it was waiting for: the store is asked nothing more once nobody waits for the answer."""
    with served.serving(monkeypatch) as passed:
        whole = Traced(WORLD, pace=lambda: 0.2)
        await served.ask(whole, _asked(asked), READER)
        for seconds in range(1, 14):
            store, leases = Traced(WORLD, pace=lambda: 0.2), served.Leases()
            answering = asyncio.create_task(served.ask(store, _asked(asked), READER, leases))
            await asyncio.sleep(seconds * 0.2 - 0.1)
            if answering.done():
                break
            answering.cancel()
            with pytest.raises(asyncio.CancelledError):
                await answering
            begun = len(store.calls)
            await asyncio.sleep(30)
            assert (len(store.calls), leases.places("answers")) == (begun, 0), (seconds, store.calls)
        assert seconds > 4, passed()


# --- the store of the limits is slow or stops ----------------------------------------------------------------------------------

class _SlowLeases(served.Leases):
    """Each claim takes ``pace`` seconds."""

    pace = 0.0

    async def try_acquire(self, *args: Any) -> bool:  # noqa: ANN401
        await asyncio.sleep(self.pace)
        return await super().try_acquire(*args)


@pytest.mark.parametrize(("ask", "pace", "in_time"), [
    ("evaluate", 0.5, True), ("evaluate", 1.1, False), ("evaluate", 60.0, False), ("describe", 1.1, True), ("describe", 60.0, False)])
async def test_taking_a_place_is_part_of_the_time_an_answer_has(
    monkeypatch: pytest.MonkeyPatch, ask: str, pace: float, in_time: bool,
) -> None:
    """With a key the answer goes out at its moment, whether it got its places slowly (three for an answer, two for a
    description) or not by then; what was taken meanwhile is given back."""
    leases, store = _SlowLeases(), served.Store(WORLD)
    leases.pace = pace
    asked = _asked(KEYS["container"][0])
    with served.serving(monkeypatch) as passed:
        said, about = (answer, asked) if ask == "evaluate" else (answer_description, asked.definition)
        work = said(about, lambda: served.viewer(store, READER), Limits(leases), org_id=w.ORG, user_id=READER.asker,
                    started=clock.monotonic())
        if in_time:
            got = await work
            assert passed() == KEYED_SECONDS
            await got.sent()
        else:
            with pytest.raises(LimitsUnavailable):
                await work
            assert passed() == KEYED_SECONDS
        await asyncio.sleep(1)
        assert (leases.places("answers"), leases.places("keyed"), leases.places("minute")) == (0, 0, int(in_time))


@pytest.mark.parametrize("follow_up", [True, False])
async def test_more_time_is_asked_for_within_the_time_there_is(monkeypatch: pytest.MonkeyPatch, follow_up: bool) -> None:
    leases = _SlowLeases()
    with served.serving(monkeypatch) as passed:
        leases.pace = 3.0
        asked = _asked(TICKETS, follow_up=follow_up)
        if follow_up:
            with pytest.raises(LimitsUnavailable):
                await served.ask(served.Store(WORLD), asked, READER, leases)
            assert passed() == ANSWER_SECONDS
        else:
            body = await served.ask(served.Store(WORLD), asked, READER, leases)
            assert (body["tiles"][0]["value"], passed()) == (3, 6.0)
        assert not leases.places("answers")


async def test_the_places_are_given_back_when_the_sending_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """While the silence of its query is written down, which here takes long."""
    leases, store = _SlowLeases(), served.Store(WORLD)
    with served.serving(monkeypatch):
        got = await answer(_asked(KEYS["person"][0]), lambda: served.viewer(store, READER), Limits(leases), org_id=w.ORG,
                           user_id=READER.asker, started=clock.monotonic())
        leases.pace = 60.0
        sending = asyncio.create_task(got.sent())
        await asyncio.sleep(1)
        assert leases.places("answers") == 1
        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sending
        assert (leases.places("answers"), leases.places("keyed")) == (0, 0)


async def test_a_name_that_cannot_be_read_ends_the_reads_beside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The containers fail at once; the viewer's own accounts, asked for beside them, would go on for a minute."""
    ended: list[str] = []

    class Failing(served.Store):
        async def check_access(self, *_: Any, **__: Any) -> Any:  # noqa: ANN401
            await asyncio.sleep(0.1)
            raise ConnectionError("no store")

        async def get_person_nodes(self, *_: Any, **__: Any) -> Any:  # noqa: ANN401
            try:
                await asyncio.sleep(60)
            finally:
                ended.append(f"{passed():.1f}")

    where = (KEYS["person"][0], {"field": "container", "in": ["c-team"]})
    with served.serving(monkeypatch) as passed:
        with pytest.raises(NamesUnread):
            await _described(Failing(WORLD), where)
        await asyncio.sleep(1)
        assert ended == ["0.1"]

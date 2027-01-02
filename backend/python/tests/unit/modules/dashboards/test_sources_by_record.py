"""An access context can name apps whose records are to be read one by one, and say that something was left out. What is
read that way is counted as anything else the person can open; what is not read is never counted as nothing."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.actions.dashboards import tools
from app.agents.actions.dashboards import words as said_to_the_model
from app.config.constants.arangodb import Connectors
from app.modules.dashboards.evaluator import Asked
from app.modules.retrieval.record_query import engine, policy
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.selection_scope import SelectionScope
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.test_tiles_against_reference import (
    said_by_a_dashboard,
)
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from app.modules.retrieval.entity_permissions import EntityAccessContext

WORLDS = int(os.environ.get("DASHBOARD_WORLDS", "120"))
SEED = int(os.environ.get("DASHBOARD_SEED", "9300"))
PARTS = 4
ADMIN = t.Request(w.ADMIN)
# It stays one moment: an answer that waits would otherwise read another "now" than the one it is compared with.
NOW_MS = int(w.NOW.timestamp() * 1000)
NUMBER = {"type": "number", "title": "a", "width": "half", "query": "q"}


class Store(served.Store):
    """A store that says of ``by_record`` that each of their records is to be asked about, and of their containers nothing."""

    def __init__(
        self, records: list[w.Record], by_record: frozenset[str] = frozenset(), *, named: bool = True, left_out: bool = False,
        fail: str | None = None,
    ) -> None:
        super().__init__(records, fail=fail)
        self.by_record, self.named, self.left_out = by_record, named, left_out
        self.calls: list[tuple[Any, ...]] = []

    async def get_entity_access_context(self, *args: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        found = await super().get_entity_access_context(*args, **kw)
        apart = [a if self.named else {k: v for k, v in a.items() if k != "name"} for a in found["apps"] if a["id"] in self.by_record]
        return {
            **found, "apps": [a for a in found["apps"] if a["id"] not in self.by_record],
            "record_group_ids": [g for g in found["record_group_ids"] if served._app_of(g) not in self.by_record],
            **({"apps_by_record": apart} if apart else {}), **({"left_out": True} if self.left_out else {})}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, access: Any, scopes: Any = (), **kw: Any) -> Any:  # noqa: ANN401
        ids = list(node_ids)
        self.calls.append(("check", user_key, tuple(ids), repr(scopes)))
        return await super().check_access(user_key, org_id, node_ids=ids, access=access, scopes=scopes, **kw)

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        self.calls.append(("scan", *(repr(kw[k]) for k in ("connector_ids", "pushdown", "scan_cap", "within"))))
        return await super().get_record_query_candidates(org_id, **kw)


def _without_marks(body: dict[str, Any]) -> dict[str, Any]:
    """Page marks are sealed anew each time."""
    return {**body, "tiles": [{**tile, "nextPageMark": "nextPageMark" in tile} for tile in body["tiles"]]}


async def _tile(store: Store, where: tuple[dict[str, Any], ...] = (TICKETS,), request: t.Request = ADMIN, **tile: Any) -> dict[str, Any]:  # noqa: ANN401
    """As the page shows it, whose records are counted by what they have in common. Counted one by one it says the same."""
    definition = served.definition([{**NUMBER, **tile}], {"q": where})
    folded, each = [_without_marks(await served.ask(store, Asked(definition, ("t1",)), request, folded=folded))["tiles"][0] for folded in (True, False)]
    assert folded == each
    return {k: v for k, v in folded.items() if k != "nextPageMark" or v}


EVERY_APP = frozenset({w.RECORD_LEVEL_APP, w.APP_LEVEL_APP, w.DEMO_APP})


@pytest.mark.timeout(900)
@pytest.mark.parametrize("part", range(PARTS))
async def test_read_one_by_one_every_answer_is_the_same(monkeypatch: pytest.MonkeyPatch, part: int) -> None:
    """The answers over ``served.Store`` are the reference's (test_tiles_against_reference.py). These are equal to them in
    every word, and without a name for the app in every number."""
    values = 0
    with served.serving(monkeypatch), clock.use_clock(NOW_MS):
        for case, definition in said_by_a_dashboard(SEED + part, WORLDS // PARTS, PARTS):
            asked = Asked(definition, ("t1",))
            places = {i for c in case.tile.where for i in c.get("in") or () if c.get("field") == "container"}
            for request in case.requests:
                want = _without_marks(await served.ask(Store(case.records), asked, request))
                for apps in (EVERY_APP, frozenset({w.RECORD_LEVEL_APP}), frozenset({w.APP_LEVEL_APP})):
                    got = _without_marks(await served.ask(Store(case.records, apps), asked, request))
                    # Where a container lies is not known of such an app, so each of them is read for it: one more may be listed.
                    more = [a for a in got.get("sources", ()) if a not in want.get("sources", ())]
                    assert places or not more
                    if more:
                        got["sources"] = [a for a in got["sources"] if a not in more]
                    assert got == ({"sources": [], **want} if more else want), (case.seed, request, apps)
                    if not places & EVERY_APP:
                        unnamed = (await served.ask(Store(case.records, apps, named=False), asked, request))["tiles"][0]
                        assert {k: unnamed.get(k) for k in ("status", "reason", "value", "total", "groups", "leftOut")} == {
                            k: want["tiles"][0].get(k) for k in ("status", "reason", "value", "total", "groups", "leftOut")}, (
                                case.seed, request, apps)
                values += want["tiles"][0]["value"] is not None
    assert WORLDS < 40 or values > 10


@pytest.mark.parametrize("seed", range(SEED, SEED + 25))
async def test_with_nothing_named_the_store_is_asked_what_it_was_asked_before(monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    ((case, definition),) = said_by_a_dashboard(seed, 1)

    async def as_it_is(_graph: Any, context: EntityAccessContext, _query: RecordQuery) -> EntityAccessContext:  # noqa: ANN401
        return context

    with served.serving(monkeypatch), clock.use_clock(NOW_MS):
        for request in case.requests:
            now, before = Store(case.records), Store(case.records)
            got = await served.ask(now, Asked(definition, ("t1",)), request)
            with monkeypatch.context() as patched:
                patched.setattr(engine, "_with_named_containers", as_it_is)
                patched.setattr(engine, "_leaves_out", lambda *_: False)
                patched.setattr("app.modules.retrieval.entity_permissions.EntityAccessContext.reading_by_record", lambda self: self)
                want = await served.ask(before, Asked(definition, ("t1",)), request)
            assert (now.calls, _without_marks(got)) == (before.calls, _without_marks(want))
            assert "leftOut" not in got["tiles"][0]


RECORDS = [*tickets("one", 5, points=2.0), *tickets("two", 3, app=w.APP_LEVEL_APP, container="c-app", points=2.0)]


@pytest.mark.parametrize(("tile", "reason", "value"), [
    ({}, "at_least", 8),
    ({"type": "bar", "group_by": {"field": "status"}}, "at_least", 8),
    ({"type": "table", "columns": ["title"], "sort": "newest", "rows": 2}, "at_least", 8),
    ({"measure": {"op": "sum", "field": "points"}}, "unfinished", None),
    ({"type": "line", "group_by": {"month": "created"}}, "unfinished", None),
])
async def test_what_was_left_out_is_said(monkeypatch: pytest.MonkeyPatch, tile: dict[str, Any], reason: str, value: float | None) -> None:
    with served.serving(monkeypatch):
        got = await _tile(Store(RECORDS, left_out=True), **tile)
        whole = await _tile(Store(RECORDS), **tile)
    assert (got["status"], got["reason"], got["value"], got["leftOut"]) == ("partial", reason, value, True)
    assert "nextPageMark" not in got
    assert "otherGroups" not in got
    assert (whole["status"], "leftOut" in whole) == ("ok", False)


@pytest.mark.parametrize("seed", range(SEED, SEED + 25))
async def test_of_any_question_both_ways_of_counting_say_what_was_left_out(monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    ((case, definition),) = said_by_a_dashboard(seed, 1)
    asked = Asked(definition, ("t1",))
    with served.serving(monkeypatch), clock.use_clock(NOW_MS):
        for request in case.requests:
            for store in (Store(case.records, left_out=True), Store(case.records, EVERY_APP, left_out=True)):
                folded, each = [_without_marks(await served.ask(store, asked, request, folded=way)) for way in (True, False)]
                assert folded == each, (seed, request)
                (tile,) = folded["tiles"]
                assert tile["status"] != "ok"
                assert tile.get("leftOut") or tile["value"] is None, (seed, request, tile)


class Chats(Store):
    """Everything comes from a chat source, of whose records some may not name every author yet."""

    async def get_entity_access_context(self, *args: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        found = await super().get_entity_access_context(*args, **kw)
        return {**found, "apps": [{**a, "type": Connectors.SLACK_WORKSPACE.value} for a in found["apps"]]}

    async def get_chat_author_stamps(self, org_id: str, app_ids: list[str]) -> dict[str, int | None]:
        return dict.fromkeys(app_ids)


@pytest.mark.parametrize("tile", [{}, {"type": "bar", "group_by": {"field": "status"}}])
@pytest.mark.parametrize(("where", "left_out", "reason", "value"), [
    ({"person": {"role": "author", "is": "me"}}, False, "at_least", 2), ({"person": {"role": "author", "is": "me"}}, True, "at_least", 2),
    ({"not": {"person": {"role": "author", "is": "me"}}}, False, "source_unsettled", 2),
    ({"not": {"person": {"role": "author", "is": "me"}}}, True, "unfinished", None),
], ids=["mine", "mine, and a source left out", "not mine", "not mine, and a source left out"])
async def test_a_number_that_may_be_too_high_is_no_least_number_beside_a_source_left_out(
    monkeypatch: pytest.MonkeyPatch, where: dict[str, Any], left_out: bool, reason: str, value: int | None, tile: dict[str, Any],
) -> None:
    records = [*tickets("mine", 2, people=[w.person_on("AUTHORED_BY", w.ADMIN)]), *tickets("theirs", 2)]
    with served.serving(monkeypatch):
        got = await _tile(Chats(records, left_out=left_out), (where,), **tile)
    assert (got["status"], got["reason"], got["value"], got.get("leftOut", False)) == ("partial", reason, value, left_out)
    assert "lowerBound" not in got


@pytest.mark.parametrize("where", [
    (TICKETS, {"field": "labels", "in": ["nobody writes this"]}), (TICKETS, {"person": {"role": "assignee", "is": "me"}}),
])
async def test_nothing_found_is_no_zero_while_something_was_left_out(monkeypatch: pytest.MonkeyPatch, where: tuple[dict[str, Any], ...]) -> None:
    with served.serving(monkeypatch):
        got = await _tile(Store(tickets("nobodys", 3), left_out=True), where)
    assert (got["status"], got["reason"], got["value"], got["leftOut"]) == ("partial", "unfinished", None, True)


@pytest.mark.parametrize("named", ["c-closed", "c-nowhere"])
async def test_naming_only_what_they_are_not_shown_is_not_nothing_while_something_was_left_out(
    monkeypatch: pytest.MonkeyPatch, named: str,
) -> None:
    """There is then nothing to run, and what they named may be just what was left out."""
    monkeypatch.setitem(w.CONTAINERS, "c-closed", w.Container("c-closed", None, frozenset()))
    where = ({"field": "container", "in": [named]},)
    with served.serving(monkeypatch):
        got = [await _tile(Store(RECORDS, left_out=said), where, t.Request(w.NO_ACCESS)) for said in (False, True)]
    assert [(g["status"], g["reason"], g.get("leftOut")) for g in got] == [("partial", "nothing_visible", None), ("partial", "unfinished", True)]


async def test_the_model_is_told_what_is_missing_and_that_narrowing_does_not_help() -> None:
    tile = {"tile": "t1", "type": "number", "status": "partial", "reason": "at_least", "value": 8}
    assert tools._said({**tile, "leftOut": True})["says"] == said_to_the_model.LEFT_OUT
    assert tools._said(tile)["says"] == said_to_the_model.why("at_least")


async def test_an_app_that_is_not_to_be_named_is_named_nowhere(monkeypatch: pytest.MonkeyPatch) -> None:
    app = w.RECORD_LEVEL_APP
    table = {"type": "table", "columns": ["title"], "sort": "newest", "rows": 9}
    definition = served.definition([table | {"title": "a", "width": "half", "query": "q"}], {"q": (TICKETS,)})
    with served.serving(monkeypatch):
        told, hidden = [await served.ask(Store(RECORDS, frozenset({app}), named=named), Asked(definition, ("t1",)), ADMIN)
                        for named in (True, False)]
        by_id = [await _tile(Store(RECORDS, frozenset({app}), named=named), (TICKETS, {"field": "container", "in": [app]}))
                 for named in (True, False)]
        nowhere = await _tile(Store(RECORDS), (TICKETS, {"field": "container", "in": ["app-nowhere"]}))
    name = served.APP_NAMES[app]
    assert name in str(told)
    assert name not in str(hidden)
    assert [len(body["tiles"][0]["rows"]) for body in (told, hidden)] == [8, 8]
    assert len(hidden["sources"]) == len(told["sources"]) - 1
    assert (by_id[0]["value"], by_id[1]) == (5, nowhere)


async def test_what_a_count_says_it_read_has_no_app_without_a_name(monkeypatch: pytest.MonkeyPatch) -> None:
    app = w.RECORD_LEVEL_APP
    with served.serving(monkeypatch):
        told, hidden = [
            await engine.run_record_query(store, (await _context(store)).reading_by_record(), _query())
            for store in (Store(RECORDS, frozenset({app}), named=named) for named in (True, False))]
    assert (told.total, hidden.total) == (8, 8)
    assert set(told.connector_ids) - set(hidden.connector_ids) == {app}


async def test_a_check_that_does_not_answer_is_no_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    with served.serving(monkeypatch):
        got = await _tile(Store(RECORDS, EVERY_APP, fail="check"))
    assert (got["status"], got["reason"], got["value"]) == ("failed", "unavailable", None)


# --- a caller that does not read them one by one ---------------------------------------------------------------------------------


async def _context(store: Store) -> EntityAccessContext:
    from app.modules.retrieval.entity_permissions import get_entity_access_context

    return await get_entity_access_context(store, org_id=w.ORG, user_id=w.ADMIN)


def _query(*where: dict[str, Any]) -> RecordQuery:
    return RecordQuery.model_validate({"where": [{"field": "record_type", "in": ["TICKET"]}, *where], "limit": 0})


async def test_a_caller_that_does_not_ask_for_them_is_told_that_they_are_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(RECORDS, frozenset({w.RECORD_LEVEL_APP}))
    with served.serving(monkeypatch):
        context = await _context(store)
        got = await engine.run_record_query(store, context, _query())
        elsewhere = await engine.run_record_query(store, context, _query(), apps=[w.APP_LEVEL_APP])
        there = await engine.run_record_query(store, context, _query(), apps=[w.RECORD_LEVEL_APP])
        whole = await engine.run_record_query(store, context.reading_by_record(), _query())
    assert [(r.total, r.checked_all, r.sources_left_out, policy.SOURCES_LEFT_OUT in r.not_exact) for r in (got, elsewhere, there, whole)] == [
        (3, False, True, True), (3, True, False, False), (0, False, True, True), (8, True, False, False)]


async def test_a_container_they_cannot_open_and_none_at_all_get_one_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Records given one by one lie in a closed container: no count tells that they do."""
    monkeypatch.setitem(w.CONTAINERS, "c-closed", w.Container("c-closed", None, frozenset()))
    store = Store([*RECORDS, *tickets("below", 4, container="c-closed", direct=frozenset({w.ADMIN}))], frozenset({w.RECORD_LEVEL_APP}))
    with served.serving(monkeypatch):
        context = (await _context(store)).reading_by_record()
        for beside in ([], ["c-team"], ["c-app"]):
            closed, missing = [
                await engine.run_record_query(store, context, _query({"field": "container", "in": [*beside, name]}))
                for name in ("c-closed", "c-nowhere")]
            assert (closed.total, closed.not_exact, closed.sources_left_out) == (missing.total, missing.not_exact, missing.sources_left_out)
            assert closed.sources_left_out
        open_one = await engine.run_record_query(store, context, _query({"field": "container", "in": ["c-team"]}))
    assert (open_one.total, open_one.sources_left_out) == (5, False)


async def test_a_limit_of_the_turn_that_has_the_listed_apps_still_holds_for_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.retrieval import entity_permissions

    async def one_whole_app(*_: Any, **__: Any) -> tuple[None, list[SelectionScope]]:  # noqa: ANN401
        return None, [SelectionScope(app_ids=frozenset({w.APP_LEVEL_APP, w.DEMO_APP}))]

    monkeypatch.setattr(entity_permissions, "resolve_request_scopes", one_whole_app)
    with served.serving(monkeypatch):
        alone = await entity_permissions._row_scopes(None, await _context(Store(RECORDS, frozenset())), {})  # type: ignore[arg-type]
        apart = await entity_permissions._row_scopes(None, await _context(Store(RECORDS, frozenset({w.RECORD_LEVEL_APP}))), {})  # type: ignore[arg-type]
    assert len(alone) == len(apart) == 1


async def test_an_app_in_both_lists_is_read_as_the_first_says(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(RECORDS, frozenset({w.APP_LEVEL_APP}))
    with served.serving(monkeypatch):
        context = await _context(store)
        reading = context.reading_by_record()
        assert context.by_record_app_ids == {w.APP_LEVEL_APP}
        assert context.by_record_app_ids.isdisjoint(context.app_ids)
        assert reading.app_ids == context.app_ids | {w.APP_LEVEL_APP}
        assert (reading.reading_by_record(), reading.without_by_record()) == (reading, context)
        plain = await _context(Store(RECORDS))
        assert plain.reading_by_record() is plain

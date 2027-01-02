"""Everything a viewer is made of, one input at a time: the person, what they may open, what the workspace allows, what the
connected app is limited to, the sample data they switched off, the clock and the zone; from a request and from a run."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import fields
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.dashboards import availability, source
from app.modules.dashboards import viewer as viewer_module
from app.modules.dashboards.evaluator import DATES_NOTE, IN_RUN_NOTE, Asked, answer
from app.modules.dashboards.limits import ENGINE_MARGIN_SECONDS, Limits
from app.modules.dashboards.viewer import NoPerson, NoSource, Viewer
from app.modules.dashboards.words import UnknownTimeZone
from app.modules.demo_data.access import preference_key, workspace_key
from app.modules.demo_data.chat import EXCLUDED_APP_IDS_STATE_KEY
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from app.utils import clock
from tests.support.bound_org import bound_like_auth
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.worlds import COUNT, TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Callable

RECORDS = [
    *tickets("tracker", 5), *tickets("other", 3, app=w.APP_LEVEL_APP, container="c-app"),
    *tickets("sample", 7, app=w.DEMO_APP, container="c-demo"),
]
ADMIN = t.Request(w.ADMIN)
FULL = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True)


async def _tile(store: served.Store, request: t.Request, **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return (await served.ask(store, Asked(served.as_definition(COUNT), ("t1",)), request, **more))["tiles"][0]


def test_neither_way_to_make_a_viewer_takes_what_a_caller_wrote() -> None:
    makers = {name for name, member in inspect.getmembers(Viewer, inspect.ismethod) if member.__self__ is Viewer}
    assert makers == {"of_request", "of_run"}
    taken = {name for maker in makers for name in inspect.signature(getattr(Viewer, maker)).parameters}
    assert taken == {"org_id", "user_id", "connection_limit", "graph", "config_service", "zone", "state"}
    with pytest.raises(TypeError, match="only by"):
        Viewer(**{f.name: None for f in fields(Viewer) if f.name != "_mint"})


async def test_nobody_is_not_a_viewer(monkeypatch: pytest.MonkeyPatch) -> None:
    said = {"connection_limit": None, "graph": served.Store([]), "config_service": served.config(), "zone": "UTC"}
    with served.serving(monkeypatch):
        for who in ({"org_id": w.ORG, "user_id": ""}, {"org_id": "", "user_id": w.ADMIN}):
            with pytest.raises(NoPerson):
                await Viewer.of_request(**who, **said)
            with bound_like_auth({"orgId": who["org_id"], "userId": who["user_id"]}), pytest.raises(NoPerson):
                await Viewer.of_run(_state(RECORDS, user_id=who["user_id"]))
        with bound_like_auth({"orgId": "org-other", "userId": w.ADMIN}), pytest.raises(NoPerson):
            await Viewer.of_run(_state(RECORDS))


async def test_a_person_counts_what_they_can_open(monkeypatch: pytest.MonkeyPatch) -> None:
    with served.serving(monkeypatch):
        store = served.Store(RECORDS)
        assert [(await _tile(store, t.Request(asker)))["value"] for asker in (w.ADMIN, w.NO_ACCESS)] == [8, 5]


async def test_an_access_that_cannot_be_read_is_an_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    with served.serving(monkeypatch):
        got = await _tile(served.Store(RECORDS, fail="context"), ADMIN)
    assert (got["status"], got["reason"], got["value"]) == ("failed", "unavailable", None)


@pytest.mark.parametrize(("flags", "tile", "reason"), [
    ({"KNOWLEDGE_GRAPH_RECORD_QUERY": False}, COUNT, "switched_off"),
    ({"KNOWLEDGE_GRAPH_TOOLS": False}, COUNT, "switched_off"),
    ({"KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": False}, t.Tile(t.NUMBER, ({"person": {"role": "assignee", "ids": ["me"]}},)),
     "people_not_allowed"),
    ({"KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": False},
     t.Tile(t.NUMBER, ({"any_of": [TICKETS, {"not": {"person": {"role": "assignee", "ids": ["me"]}}}]},)), "people_not_allowed"),
    ({"KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": False}, t.Tile(t.BAR, (TICKETS,), by="assignee"), "people_not_allowed"),
])
async def test_what_the_workspace_switched_off_is_not_counted(
    monkeypatch: pytest.MonkeyPatch, flags: dict[str, bool], tile: t.Tile, reason: str,
) -> None:
    store = served.Store(RECORDS)
    asked = Asked(served.as_definition(tile), ("t1",))
    with served.serving(monkeypatch):
        got = (await served.ask(store, asked, ADMIN, settings=served.config(include_demo=False, **flags)))["tiles"][0]
        assert (got["status"], got["reason"], got["value"], store.counters.scans) == ("unsupported", reason, None, 0)
        on = (await served.ask(store, asked, ADMIN))["tiles"][0]
    assert on["status"] != "unsupported"


async def test_without_people_the_other_tiles_are_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    with served.serving(monkeypatch):
        settings = served.config(include_demo=False, KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES=False)
        assert (await _tile(served.Store(RECORDS), ADMIN, settings=settings))["value"] == 8


async def test_settings_that_cannot_be_read_never_open_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unread(key: str, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
        if key == served.SETTINGS:
            raise ConnectionError("no settings")
        return await read(key, *args, **kw)

    settings = served.config(include_demo=False)
    read = settings.get_config
    settings.get_config = unread
    store = served.Store(RECORDS)
    with served.serving(monkeypatch):
        got = await _tile(store, ADMIN, settings=settings)
    assert (got["status"], got["value"], store.counters.scans) == ("unsupported", None, 0)


async def test_a_store_that_does_not_serve_the_question_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    store = served.Store(RECORDS)
    store.served = False
    with served.serving(monkeypatch):
        got = await _tile(store, ADMIN)
        monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", False)
        off = await _tile(served.Store(RECORDS), ADMIN)
    assert (got["status"], got["reason"]) == ("unsupported", "store_cannot_answer")
    assert (off["status"], off["reason"]) == ("unsupported", "switched_off")


async def test_a_connected_app_narrows_by_whole_apps_and_by_nothing_smaller(monkeypatch: pytest.MonkeyPatch) -> None:
    store = served.Store(RECORDS)
    asked = Asked(served.as_definition(COUNT), ("t1",))
    with served.serving(monkeypatch):
        one = await served.ask(store, asked, t.Request(w.ADMIN, apps=frozenset({w.RECORD_LEVEL_APP})))
        none = await served.ask(store, asked, t.Request(w.NO_ACCESS, apps=frozenset({w.APP_LEVEL_APP})))
        whole = await served.ask(store, asked, ADMIN)
        scans = store.counters.scans
        folders = await served.ask(store, asked, t.Request(w.ADMIN, limited_to_folders=True))
    assert [(b["tiles"][0]["value"], b["narrowed"]) for b in (one, none, whole)] == [(5, True), (0, True), (8, False)]
    assert (folders["tiles"][0]["reason"], store.counters.scans) == ("limited_to_folders", scans)
    assert [s["name"] for s in one["sources"]] == ["Tracker"]


async def test_sample_data_is_counted_only_while_it_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    with served.serving(monkeypatch):
        store = served.Store(RECORDS)
        off, on = [await _tile(store, t.Request(w.ADMIN, demo_on=on)) for on in (False, True)]
        settings = served.config(include_demo=True)
        settings.values[workspace_key(w.ORG)] = {"enabled": False}
        for_nobody = await _tile(store, ADMIN, settings=settings)
    assert (off["value"], on["value"], for_nobody["value"]) == (8, 15, 8)


class _Lenient(served.Store):
    """Lists apps as the stores do: a listing that fails is an empty one, unless the caller asks for the error."""

    def __init__(self, records: list[w.Record], fails: Callable[[str | None], bool]) -> None:
        super().__init__(records)
        self._fails = fails

    async def get_org_apps(
        self, org_id: str, *, app_type: str | None = None, raise_on_error: bool = False, **kw: Any,  # noqa: ANN401
    ) -> list[dict[str, Any]]:
        if not self._fails(app_type):
            return await super().get_org_apps(org_id, app_type=app_type, **kw)
        if raise_on_error:
            raise ConnectionError("no list")
        return []


@pytest.mark.parametrize("chosen", [True, False, None])
@pytest.mark.parametrize("unread", [
    "which apps are sample data", "whether there is data of their own", "whether an app holds a record",
    "the person's choice", "the workspace's switch"])
async def test_a_read_about_the_sample_data_that_fails_stops_the_answer(
    monkeypatch: pytest.MonkeyPatch, unread: str, chosen: bool | None,
) -> None:
    """With the functions the service calls, and each thing they read failing in turn: a number with sample data in it, or
    without the sample data somebody wants, would look exact."""
    store = _Lenient(RECORDS, lambda app_type: unread == (
        "whether there is data of their own" if app_type is None else "which apps are sample data"))
    if unread == "whether an app holds a record":
        async def down(*_: Any, **__: Any) -> Any:  # noqa: ANN401
            raise ConnectionError("no records")
        store.get_records_by_status = down
    settings = served.config(include_demo=chosen)
    keys = {"the person's choice": preference_key(w.ORG, w.ADMIN), "the workspace's switch": workspace_key(w.ORG)}
    read = settings.get_config

    async def reading(key: str, default: Any = None, use_cache: bool = True, *, raise_on_error: bool = False, **kw: Any) -> Any:  # noqa: ANN401
        """As the configuration service: an outage reads as the default unless the caller asks for the error."""
        if key != keys.get(unread):
            return await read(key, default, use_cache, **kw)
        if raise_on_error:
            raise ConnectionError("no setting")
        return default

    settings.get_config = reading
    with served.serving(monkeypatch):
        got = await _tile(store, ADMIN, settings=settings)
    assert (got["status"], got["reason"], got["value"]) == ("failed", "unavailable", None)


# --- the clock and the zone -----------------------------------------------------------------------------------------------------

# Due on the day it is in Auckland and not yet in Los Angeles.
DUE_TODAY = t.Tile(t.NUMBER, ({"field": "due", "from": "today", "to": "today"},))


async def test_today_is_the_viewers_or_the_dashboards_and_the_answer_says_whose(monkeypatch: pytest.MonkeyPatch) -> None:
    records = tickets("due", 1, due=w.NOW.date())
    with served.serving(monkeypatch):
        store = served.Store(records)
        own = Asked(served.as_definition(DUE_TODAY), ("t1",))
        fixed = Asked(served.as_definition(DUE_TODAY, timezone="America/Los_Angeles"), ("t1",))
        said = [(b["tiles"][0]["value"], b["today"], b["timezone"], b["timezoneOf"]) for b in [
            await served.ask(store, own, t.Request(w.ADMIN, zone="Pacific/Auckland")),
            await served.ask(store, own, t.Request(w.ADMIN, zone="America/Los_Angeles")),
            await served.ask(store, fixed, t.Request(w.ADMIN, zone="Pacific/Auckland"))]]
        with pytest.raises(UnknownTimeZone):
            await served.ask(store, own, t.Request(w.ADMIN, zone="Middle/Earth"))
    assert said == [
        (1, "2026-06-15", "Pacific/Auckland", "viewer"), (0, "2026-06-14", "America/Los_Angeles", "viewer"),
        (0, "2026-06-14", "America/Los_Angeles", "dashboard")]


async def test_archived_records_count_when_it_is_asked_whether_somebody_holds_a_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """They are never counted in a tile, but "you hold no role on any record" would be untrue."""

    class Archived(served.Store):
        async def get_record_query_rows(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            return [{**row, "contentState": "archived"} for row in await super().get_record_query_rows(*args, **kw)]

    mine = t.Tile(t.NUMBER, ({"person": {"role": "assignee", "ids": ["me"]}},))
    records = tickets("mine", 2, people=[w.person_on(w.ASSIGNEE, w.ADMIN)])
    asked = Asked(served.as_definition(mine), ("t1",))
    with served.serving(monkeypatch):
        got = (await served.ask(Archived(records), asked, ADMIN))["tiles"][0]
        nobody = (await served.ask(Archived(tickets("theirs", 2)), asked, ADMIN))["tiles"][0]
    assert (got["status"], got["value"], got["archivedNotCounted"]) == ("ok", 0, 2)
    assert nobody["reason"] == "no_account_matched"


@pytest.mark.parametrize(("more", "seconds"), [({}, 8.0), ({"follow_up": True}, 20.0)])
async def test_the_engine_is_asked_to_end_before_the_answer_is_due(
    monkeypatch: pytest.MonkeyPatch, more: dict[str, bool], seconds: float,
) -> None:
    """A scan that runs out of time then gives what it has, instead of being cut off and giving nothing. What was spent
    before it began is no longer there."""
    given: list[float] = []

    async def run(*args: Any, deadline_seconds: float, **kw: Any) -> Any:  # noqa: ANN401
        given.append(deadline_seconds)
        return await engine.run_record_query(*args, deadline_seconds=deadline_seconds, **kw)

    class Slow(served.Store):
        async def get_entity_access_context(self, *args: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
            await asyncio.sleep(2)
            return await super().get_entity_access_context(*args, **kw)

    monkeypatch.setattr(source, "run_record_query", run)
    with served.serving(monkeypatch):
        await served.ask(Slow(RECORDS), Asked(served.as_definition(COUNT), ("t1",), **more), ADMIN)
    assert given == [pytest.approx(seconds - 2 - ENGINE_MARGIN_SECONDS)]
    assert ENGINE_MARGIN_SECONDS == 0.5


async def test_the_clock_is_read_once_for_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Midnight passes while the page is being counted: every tile still means the same day."""
    records = tickets("due", 1, due=w.NOW.date())
    tiles = [{"type": "number", "title": "a", "width": "half", "query": q} for q in ("first", "second")]
    late = {"field": "priority", "in": ["LOW"]}
    definition = served.definition(tiles, {"first": DUE_TODAY.where, "second": (*DUE_TODAY.where, late)})
    readings: list[int] = []

    def reading() -> int:
        readings.append(1)
        return int(w.NOW.timestamp() * 1000) + (0 if len(readings) == 1 else 86_400_000)

    with served.serving(monkeypatch):
        leases = served.Leases()
        monkeypatch.setattr(leases, "live", lambda pool: leases.held.setdefault(pool, {}))
        monkeypatch.setattr(viewer_module.clock, "now_ms", reading)
        body = await served.ask(served.Store(records), Asked(definition, ("t1", "t2")), ADMIN, _NoClock())
    assert [tile["value"] for tile in body["tiles"]] == [1, 1]
    assert body["now"] == int(w.NOW.timestamp() * 1000)


class _NoClock(served.Leases):
    """Counts without looking at the clock."""

    async def try_acquire(self, *_: Any) -> bool:  # noqa: ANN401
        return True


# --- a run -------------------------------------------------------------------------------------------------------------------------

def _state(records: list[w.Record], **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "graph_provider": served.Store(records), "config_service": served.config(), "org_id": w.ORG, "user_id": w.ADMIN,
        "current_time": w.NOW.isoformat(), "timezone": "UTC", "has_knowledge": True, "filters": {}, EXCLUDED_APP_IDS_STATE_KEY: [w.DEMO_APP],
        KNOWLEDGE_GRAPH_POLICY_STATE_KEY: FULL, **more}


async def _in_run(state: dict[str, Any], tile: t.Tile = COUNT) -> dict[str, Any]:
    with bound_like_auth({"orgId": w.ORG, "userId": w.ADMIN}):
        got = await answer(Asked(served.as_definition(tile), ("t1",)), lambda: Viewer.of_run(state), Limits(served.Leases()),
                           org_id=w.ORG, user_id=w.ADMIN, started=clock.monotonic())
    await got.sent()
    return got.body


async def test_a_run_counts_inside_its_own_limits_and_says_the_saved_one_will_not(monkeypatch: pytest.MonkeyPatch) -> None:
    with served.serving(monkeypatch):
        free = await _in_run(_state(RECORDS))
        limited = await _in_run(_state(RECORDS, filters={"apps": [w.RECORD_LEVEL_APP]}))
        with_demo = await _in_run(_state(RECORDS, **{EXCLUDED_APP_IDS_STATE_KEY: []}))
        undecided = await _in_run(_state(RECORDS, **{KNOWLEDGE_GRAPH_POLICY_STATE_KEY: None}))
    assert [b["tiles"][0]["value"] for b in (free, limited, with_demo)] == [8, 5, 15]
    assert [b["narrowed"] for b in (free, limited, with_demo)] == [False, True, False]
    assert free["note"] == limited["note"] == IN_RUN_NOTE
    # A run that decided no policy gets the closed one.
    assert undecided["tiles"][0]["reason"] == "switched_off"


@pytest.mark.parametrize("reads_as", [{"knowledge_user_id": "u-agent"}, {"service_agent": True},
                                      {"service_agent": True, "knowledge_user_id": "u-agent"}, {"is_service_account": True}])
async def test_a_run_that_reads_as_somebody_else_is_refused(reads_as: dict[str, Any]) -> None:
    with bound_like_auth({"orgId": w.ORG, "userId": w.ADMIN}), pytest.raises(NoPerson):
        await Viewer.of_run(_state(RECORDS, **reads_as))


@pytest.mark.parametrize("state", [
    {"has_knowledge": False}, {"has_knowledge": None}, {"has_knowledge": False, "filters": {"apps": [], "kb": ["NO_KB_SELECTED"]}},
    # An agent whose sources no longer name one: its limit would read as none.
    {"agent_knowledge": [{"type": "JIRA"}]}, {"agent_knowledge": [{"type": "KB", "connectorId": ""}], "filters": {"apps": [], "kb": []}},
], ids=["no source", "a state that does not say", "internal search off", "an agent's source without an id", "a collection without an id"])
async def test_a_run_without_a_source_is_refused_and_never_counts_everything(state: dict[str, Any]) -> None:
    with bound_like_auth({"orgId": w.ORG, "userId": w.ADMIN}), pytest.raises(NoSource):
        await Viewer.of_run(_state(RECORDS, **state))
    said = _state(RECORDS, **state)
    if state.get("has_knowledge", False) is None:
        del said["has_knowledge"]
    with bound_like_auth({"orgId": w.ORG, "userId": w.ADMIN}), pytest.raises(NoSource):
        await Viewer.of_run(said)


async def test_a_preview_says_that_the_dashboard_does_not_keep_to_the_dates_of_the_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    dates = {TURN_TIME_RANGE_STATE_KEY: {"source_updated_after_ms": 1, "source_updated_before_ms": 2}}
    with served.serving(monkeypatch):
        plain, dated = [await _in_run(_state(RECORDS, **more)) for more in ({}, dates)]
    assert (plain["note"], dated["note"]) == (IN_RUN_NOTE, f"{IN_RUN_NOTE} {DATES_NOTE}")
    # They are not applied: what is counted is what the saved dashboard will count.
    assert plain["tiles"][0]["value"] == dated["tiles"][0]["value"] == 8


async def test_a_run_reads_its_own_clock_and_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    records = tickets("due", 1, due=w.NOW.date())
    with served.serving(monkeypatch):
        body = await _in_run(_state(records, timezone="America/Los_Angeles"), DUE_TODAY)
        later = await _in_run(_state(records, current_time="2026-06-16T12:00:00+00:00"), DUE_TODAY)
        with pytest.raises(UnknownTimeZone):
            await _in_run(_state(records, timezone="Middle/Earth"))
    assert (body["tiles"][0]["value"], body["today"], later["today"]) == (0, "2026-06-14", "2026-06-16")

"""The routes of dashboard tiles: what a request may say, whom it is answered for, and that they do not exist while
dashboards are off."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

import pytest

from app import query_main
from app.api.routes import dashboard_tiles as route
from app.config.constants.service import config_node_constants
from app.modules.dashboards import availability
from app.modules.dashboards.limits import (
    ANSWER_SECONDS,
    ANSWERS_AT_ONCE,
    KEYED_AT_ONCE,
    KEYED_SECONDS,
    RUNS_A_MINUTE,
)
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.web import BASE, Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

RECORDS = [*tickets("tracker", 5), *tickets("other", 3, app=w.APP_LEVEL_APP, container="c-app")]
THEIRS = {"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}
TABLE = {"type": "table", "title": "a", "width": "full", "query": "q", "columns": ["title", "due"], "sort": "newest", "rows": 2}
NUMBER = {"type": "number", "title": "a", "width": "half", "query": "q"}


def _definition(*tiles: dict[str, Any], **queries: Any) -> dict[str, Any]:  # noqa: ANN401
    return copy.deepcopy(served.definition(list(tiles) or [NUMBER], {"q": (TICKETS,), **queries}).data)


def _body(*tiles: dict[str, Any], **said: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"definition": _definition(*tiles), "timezone": "UTC", "tiles": ["t1"], **said}


async def test_a_request_is_answered_for_the_person_of_its_token(monkeypatch: pytest.MonkeyPatch) -> None:
    with web(monkeypatch):
        service = Service(served.Store(RECORDS))
        got = [(await service.post("evaluate", _body(), who=who)).json()["tiles"][0]["value"] for who in (w.ADMIN, w.NO_ACCESS)]
        for claimed in ({"userId": w.ADMIN}, {"orgId": "another"}, {"user": w.ADMIN}):
            named = await service.post("evaluate", _body(**claimed), who=w.NO_ACCESS)
            assert (named.status_code, named.json()["details"]["reasonCode"]) == (400, "bad_request")
        described = await service.post("describe", {"definition": _definition(), "timezone": "UTC"})
    assert got == [8, 5]
    assert (described.status_code, described.json()["requests"]) == (200, [{"tiles": ["t1"], "keyed": False}])


@pytest.mark.parametrize("path", ["evaluate", "describe"])
@pytest.mark.parametrize(("claims", "status"), [
    ({"isOAuth": True, "oauthScopes": ["kb:read"]}, 200),
    ({"isOAuth": True, "oauthScopes": ["semantic:read"]}, 403),
    ({"isOAuth": True, "oauthScopes": []}, 403),
    ({"token_type": "scoped", "scopes": ["kb:read"], "principalKind": "service"}, 403),
    ({"orgId": ""}, 401),
])
async def test_who_may_ask(monkeypatch: pytest.MonkeyPatch, path: str, claims: dict[str, Any], status: int) -> None:
    body = _body() if path == "evaluate" else {"definition": _definition(), "timezone": "UTC"}
    with web(monkeypatch):
        got = await Service(served.Store(RECORDS), **claims).post(path, body)
    assert got.status_code == status


async def test_the_limit_of_a_connected_app_comes_from_its_token(monkeypatch: pytest.MonkeyPatch) -> None:
    limit = {"apps": [w.APP_LEVEL_APP], "recordGroups": [], "records": []}
    folders = {"apps": [], "recordGroups": ["c-team"], "records": []}
    with web(monkeypatch):
        got = [(await Service(served.Store(RECORDS), **{route_claim(): said}).post("evaluate", _body())).json()
               for said in (limit, folders)]
    assert (got[0]["tiles"][0]["value"], got[0]["narrowed"]) == (3, True)
    assert got[1]["tiles"][0]["reason"] == "limited_to_folders"


def route_claim() -> str:
    from app.api.middlewares.auth import KNOWLEDGE_LIMIT_CLAIM

    return KNOWLEDGE_LIMIT_CLAIM


# --- while dashboards are off ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["evaluate", "describe"])
@pytest.mark.parametrize("claims", [{}, {"isOAuth": True, "oauthScopes": []}])
async def test_while_off_an_address_answers_as_an_unknown_one(
    monkeypatch: pytest.MonkeyPatch, path: str, claims: dict[str, Any],
) -> None:
    with web(monkeypatch) as leases:
        monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", False)
        service = Service(served.Store(RECORDS), **claims)
        unknown = await service.post("no-such-route", {})
        for said in ({"json": _body()}, {"content": b"not json"}, {"content": b"x" * (route.MAX_BODY_BYTES + 1)}):
            got = await service.post(path, **said)
            assert (got.status_code, got.content, dict(got.headers)) == (404, unknown.content, dict(unknown.headers))
        assert not leases.held
        assert not service.store.counters.scans


@pytest.mark.parametrize("path", ["evaluate", "describe"])
@pytest.mark.parametrize("flag", [False, None, "unreadable"])
async def test_an_organisation_that_did_not_switch_them_on_has_no_such_address(
    monkeypatch: pytest.MonkeyPatch, path: str, flag: object,
) -> None:
    settings = served.config(include_demo=False)
    if flag is None:
        del settings.values[served.SETTINGS]["featureFlags"]["ENABLE_DASHBOARDS"]
    elif flag == "unreadable":
        read = settings.get_config

        async def unread(key: str, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
            if key == served.SETTINGS:
                raise ConnectionError("no settings")
            return await read(key, *args, **kw)

        settings.get_config = unread
    else:
        settings.values[served.SETTINGS]["featureFlags"]["ENABLE_DASHBOARDS"] = flag
    with web(monkeypatch) as leases:
        service = Service(served.Store(RECORDS), settings=settings)
        unknown, got = await service.post("no-such-route", {}), await service.post(path, _body())
        assert (got.status_code, got.content, dict(got.headers)) == (404, unknown.content, dict(unknown.headers))
        assert not leases.held
        assert not service.store.counters.scans


def test_the_service_does_not_mount_them_while_they_are_off() -> None:
    assert availability.DASHBOARDS_AVAILABLE is False
    assert not [r.path for r in query_main.app.routes if BASE in getattr(r, "path", "")]


# --- what a request may say -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("said", "code"), [
    ({"unknown": 1}, "bad_request"), ({"tiles": "t1"}, "bad_request"), ({"tiles": [True]}, "bad_request"),
    ({"tiles": [["t1"]]}, "bad_request"), ({"tiles": None}, "bad_request"), ({"draft": "yes"}, "bad_request"),
    ({"followUp": 1}, "bad_request"), ({"dashboardId": 7}, "bad_request"), ({"dashboardId": "x" * 201}, "bad_request"),
    ({"dashboardId": "\ud800"}, "bad_request"), ({"tiles": ["\ud800"]}, "unknown_tile"), ({"tiles": [10**30]}, "unknown_tile"),
    ({"timezone": "\ud800"}, "unknown_time_zone"), ({"pageMarks": [{"tile": "t1", "mark": "\ud800"}]}, "page_mark_refused"),
    ({"pageMarks": [{"tile": "t1"}]}, "bad_request"), ({"pageMarks": {"t1": "m"}}, "bad_request"),
    ({"pageMarks": [{"tile": "t1", "mark": "m", "sort": "newest"}]}, "bad_request"),
    ({"tiles": []}, "unknown_tile"), ({"tiles": ["t2"]}, "unknown_tile"), ({"tiles": ["t1", "t1"]}, "unknown_tile"),
    ({"tiles": [0]}, "unknown_tile"),
    ({"timezone": "Middle/Earth"}, "unknown_time_zone"), ({"timezone": None}, "unknown_time_zone"),
    ({"pageMarks": [{"tile": "t1", "mark": "m"}]}, "page_mark_refused"),
])
async def test_a_request_that_is_not_understood_is_refused_before_anything_is_read(
    monkeypatch: pytest.MonkeyPatch, said: dict[str, Any], code: str,
) -> None:
    with web(monkeypatch) as leases:
        service = Service(served.Store(RECORDS))
        got = await service.post("evaluate", content=json.dumps(_body(**said)).encode())
        assert (got.status_code, got.json()["details"]["reasonCode"]) == (400, code)
        assert not leases.held
        assert not service.store.counters.grants_reads


@pytest.mark.parametrize("content", [b"", b"[]", b"null", b'{"definition"', b"[" * 200_000, "{\"é\"".encode("latin-1")])
async def test_a_body_that_is_not_one_is_refused(monkeypatch: pytest.MonkeyPatch, content: bytes) -> None:
    with web(monkeypatch):
        for path in ("evaluate", "describe"):
            got = await Service(served.Store(RECORDS)).post(path, content=content)
            assert (got.status_code, got.json()["details"]["reasonCode"]) == (400, "bad_request")


async def test_a_body_is_read_only_as_far_as_it_may_be_long(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    async def endless() -> Any:  # noqa: ANN401
        for _ in range(1000):
            sent.append(1)
            yield b" " * 65_536

    def parsed(_: object) -> None:
        raise AssertionError("a body that is too long is never parsed")

    with web(monkeypatch):
        with monkeypatch.context() as patched:
            patched.setattr(route.json, "loads", parsed)
            got = await Service(served.Store(RECORDS)).post("evaluate", content=endless())
        assert (got.status_code, got.json()["details"]["reasonCode"]) == (413, "too_large")
        # The most a definition may take, with what is asked beside it, still fits.
        padded = json.dumps(_body()).encode().ljust(route.MAX_BODY_BYTES)
        assert (await Service(served.Store(RECORDS)).post("evaluate", content=padded)).status_code == 200


async def test_a_definition_that_is_refused_says_why_and_where(monkeypatch: pytest.MonkeyPatch) -> None:
    draft = _body(draft=True)
    draft["definition"]["queries"]["q"]["where"][0]["field"] = "issue_type"
    with web(monkeypatch):
        got = await Service(served.Store(RECORDS)).post("evaluate", draft)
    assert got.status_code == 400
    assert got.json()["details"] == {
        "reasonCode": "definition_refused",
        "refusal": {"code": "not_canonical", "path": "queries.q.where[0].field", "use": "item_type"}}


async def test_a_stored_part_that_is_not_known_leaves_only_its_tile_out(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _body(NUMBER, NUMBER, tiles=["t1", "t2"])
    body["definition"]["tiles"][1]["glow"] = True
    with web(monkeypatch):
        service = Service(served.Store(RECORDS))
        got = (await service.post("evaluate", body)).json()["tiles"]
        drafted = await service.post("evaluate", {**body, "draft": True})
    assert [(tile["status"], tile["reason"], tile["value"]) for tile in got] == [("ok", None, 8), ("unsupported", "newer_version", None)]
    assert drafted.json()["details"]["reasonCode"] == "definition_refused"


async def test_a_new_tile_of_a_draft_is_known_by_its_place(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _body(NUMBER, TABLE, draft=True, tiles=["t1", 1])
    del body["definition"]["tiles"][1]["id"]
    with web(monkeypatch):
        got = (await Service(served.Store(RECORDS)).post("evaluate", body)).json()["tiles"]
    assert [(tile["tile"], tile["value"]) for tile in got] == [("t1", 8), (1, 8)]


# --- the pages of a table ------------------------------------------------------------------------------------------------------------

async def test_the_pages_of_a_table_go_through_every_record_once(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, marks = [], []
    with web(monkeypatch):
        service = Service(served.Store(RECORDS))
        while True:
            tile = (await service.post("evaluate", _body(TABLE, pageMarks=marks, dashboardId="d-1"))).json()["tiles"][0]
            seen += [r["id"] for r in tile["rows"]]
            if "nextPageMark" not in tile:
                break
            marks = [{"tile": "t1", "mark": tile["nextPageMark"]}]
    assert seen == [r.id for r in sorted(RECORDS, key=lambda r: (-r.updated, r.id))]


async def test_a_page_mark_is_good_only_where_it_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another person, dashboard, tile, query or sort, a changed mark and none of ours: all are refused, though a tile
    beside it sorts alike."""
    other = {**TABLE, "query": "p"}
    queries = {"p": (TICKETS, {"field": "priority", "in": ["LOW"]})}
    body = {"definition": _definition(TABLE, TABLE, other, **queries), "timezone": "UTC", "tiles": ["t1"], "dashboardId": "d-1"}
    changed, sorted_otherwise = copy.deepcopy(body), copy.deepcopy(body)
    changed["definition"]["queries"]["q"]["where"].append({"field": "priority", "in": ["LOW"]})
    sorted_otherwise["definition"]["tiles"][0]["sort"] = "due asc"
    with web(monkeypatch):
        service = Service(served.Store(RECORDS))
        mark = (await service.post("evaluate", body)).json()["tiles"][0]["nextPageMark"]

        async def at(asked: dict[str, Any], tile: str = "t1", mark: str = mark, who: str = w.ADMIN) -> int:
            got = await service.post(
                "evaluate", content=json.dumps({**asked, "tiles": [tile], "pageMarks": [{"tile": tile, "mark": mark}]}).encode(), who=who)
            assert got.status_code == 200 or got.json()["details"]["reasonCode"] == "page_mark_refused"
            return got.status_code

        assert await at(body) == 200
        refused = [
            await at(body, "t2"), await at(body, "t3"), await at({**body, "dashboardId": "d-2"}),
            await at({**body, "dashboardId": None}), await at(changed), await at(sorted_otherwise), await at(body, who=w.NO_ACCESS),
            await at(body, mark=mark[:-2] + ("AA" if mark[-2:] != "AA" else "BB")), await at(body, mark=""), await at(body, mark="é")]
        assert refused == [400] * len(refused)
        assert await at(body, mark="\ud800") == await at(body, mark="A" * 100_000) == 400
        # Nor in another organisation, nor once the secret it was sealed with has changed.
        settings = served.config(include_demo=False)
        settings.values[config_node_constants.SECRET_KEYS.value] = {"scopedJwtSecret": "changed"}
        for other in (Service(served.Store(RECORDS), orgId="org-2"), Service(served.Store(RECORDS), settings=settings)):
            service = other
            assert await at(body) == 400


async def test_a_page_mark_shows_nothing_of_a_record(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    with web(monkeypatch):
        mark = (await Service(served.Store(RECORDS)).post("evaluate", _body(TABLE))).json()["tiles"][0]["nextPageMark"]
    assert b"tracker" not in base64.urlsafe_b64decode(mark + "=" * (-len(mark) % 4))


# --- the limits, over two processes ---------------------------------------------------------------------------------------------------

async def _statuses(*asked: Any) -> list[int]:  # noqa: ANN401
    return sorted(got.status_code for got in await asyncio.gather(*asked))


async def test_the_answers_of_one_person_are_counted_over_every_process(monkeypatch: pytest.MonkeyPatch) -> None:
    with web(monkeypatch) as leases:
        stores = [served.Store(RECORDS, slow=lambda _: 1.0) for _ in range(2)]
        two = [Service(store) for store in stores]
        asked = [two[n % 2].post("evaluate", _body()) for n in range(ANSWERS_AT_ONCE + 3)]
        assert await _statuses(*asked) == [200] * ANSWERS_AT_ONCE + [429] * 3
        assert leases.places("answers") == 0
        # Another person has places of their own.
        both = [two[0].post("evaluate", _body(), who=who) for who in [w.ADMIN] * ANSWERS_AT_ONCE + [w.NO_ACCESS]]
        assert await _statuses(*both) == [200] * (ANSWERS_AT_ONCE + 1)


async def test_queries_with_a_key_are_counted_apart_over_every_process(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"definition": _definition(NUMBER, q=(THEIRS,)), "timezone": "UTC", "tiles": ["t1"]}
    with web(monkeypatch):
        two = [Service(served.Store(RECORDS)) for _ in range(2)]
        began = clock.monotonic()
        assert await _statuses(*(two[n % 2].post("evaluate", body) for n in range(KEYED_AT_ONCE + 1))) == [200] * KEYED_AT_ONCE + [429]
        assert clock.monotonic() - began == pytest.approx(KEYED_SECONDS)


async def test_the_runs_of_a_minute_are_counted_over_every_process(monkeypatch: pytest.MonkeyPatch) -> None:
    queries = {f"q{n}": (TICKETS, {"field": "points", "from": n}) for n in range(10)}
    ten = {"definition": _definition(*({**NUMBER, "query": name} for name in ("q", *list(queries)[:9])), **dict(list(queries.items())[:9])),
           "timezone": "UTC", "tiles": [f"t{n + 1}" for n in range(10)]}
    with web(monkeypatch) as leases:
        two = [Service(served.Store(RECORDS)) for _ in range(2)]
        got = [(await two[n % 2].post("evaluate", ten)).status_code for n in range(RUNS_A_MINUTE // 10)]
        refused = await two[0].post("evaluate", _body())
        assert (got, refused.status_code, refused.headers["retry-after"]) == ([200] * 6, 429, "60")
        assert refused.json()["details"]["reasonCode"] == "too_many_requests"
        assert leases.places("answers") == 0
        await asyncio.sleep(61)
        assert (await two[1].post("evaluate", _body())).status_code == 200


async def test_without_the_shared_store_nothing_is_started(monkeypatch: pytest.MonkeyPatch) -> None:
    with web(monkeypatch) as leases:
        service = Service(served.Store(RECORDS))
        leases.down = True
        for path, body in (("evaluate", _body()), ("describe", {"definition": _definition(), "timezone": "UTC"})):
            got = await service.post(path, body)
            assert (got.status_code, got.json()["details"]["reasonCode"]) == (503, "unavailable")
        monkeypatch.setattr(leases, "initialize", lambda: (_ for _ in ()).throw(ConnectionError("down")))
        assert (await Service(served.Store(RECORDS)).post("evaluate", _body())).status_code == 503
        assert not service.store.counters.scans


async def test_a_shared_store_that_never_answers_is_not_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not for the handle on it, which the first request opens, and not for a place."""
    with web(monkeypatch) as leases:
        for hangs in ("initialize", "try_acquire"):
            service = Service(served.Store(RECORDS))
            with monkeypatch.context() as patched:
                patched.setattr(leases, hangs, lambda *_: asyncio.sleep(10_000))
                for path, where in (("evaluate", (THEIRS,)), ("describe", (THEIRS,))):
                    began = clock.monotonic()
                    got = await service.post(path, {"definition": _definition(NUMBER, q=where), "timezone": "UTC",
                                                    **({"tiles": ["t1"]} if path == "evaluate" else {})})
                    assert (got.status_code, clock.monotonic() - began) == (503, pytest.approx(KEYED_SECONDS)), (hangs, path)
            assert not service.store.counters.scans


async def test_an_answer_that_json_cannot_say_is_an_outage_and_keeps_no_place(monkeypatch: pytest.MonkeyPatch) -> None:
    records = tickets("t", 2)
    records[0].name = "\ud800"
    with web(monkeypatch) as leases:
        got = await Service(served.Store(records)).post("evaluate", _body(TABLE))
        assert (got.status_code, got.json()["details"]["reasonCode"]) == (503, "unavailable")
        assert not leases.places("answers")


@pytest.mark.parametrize("how", ["fails", "has no secret", "hangs"])
@pytest.mark.parametrize("marks", ["sealing", "opening"])
async def test_a_page_mark_that_cannot_be_made_or_read_is_an_outage(monkeypatch: pytest.MonkeyPatch, how: str, marks: str) -> None:
    """The secret of the page marks cannot be read: no error of ours, no answer later than one may be, and no place kept."""
    settings = served.config(include_demo=False)
    with web(monkeypatch) as leases:
        service = Service(served.Store(RECORDS), settings=settings)
        mark = (await service.post("evaluate", _body(TABLE))).json()["tiles"][0]["nextPageMark"]
        read = settings.get_config

        async def unread(key: str, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
            if key == config_node_constants.SECRET_KEYS.value:
                if how == "fails":
                    raise ConnectionError("no settings")
                if how == "hangs":
                    await asyncio.sleep(10_000)
                return None
            return await read(key, *args, **kw)

        settings.get_config = unread
        began = clock.monotonic()
        got = await service.post("evaluate", _body(TABLE, pageMarks=[{"tile": "t1", "mark": mark}] if marks == "opening" else []))
        assert (got.status_code, got.json()["details"]["reasonCode"]) == (503, "unavailable")
        assert (round(clock.monotonic() - began, 6), leases.places("answers")) == (ANSWER_SECONDS if how == "hangs" else 0, 0)


async def test_names_that_cannot_be_read_are_an_outage_and_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    definition = _definition(NUMBER, q=({"field": "container", "in": ["c-team"]},))
    with web(monkeypatch) as leases:
        got = await Service(served.Store(RECORDS, fail="recordGroups")).post("describe", {"definition": definition, "timezone": "UTC"})
        assert (got.status_code, got.json()["details"]["reasonCode"], leases.places("answers")) == (503, "unavailable", 0)


async def test_the_handle_on_the_counts_is_closed_with_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = []
    with web(monkeypatch) as leases:
        monkeypatch.setattr(leases, "cleanup", lambda: _note(closed))
        service = Service(served.Store(RECORDS))
        await route.close_dashboard_limits(service.app)
        await service.post("evaluate", _body())
        await route.close_dashboard_limits(service.app)
        await route.close_dashboard_limits(service.app)
    assert closed == [1]


async def _note(closed: list[int]) -> None:
    closed.append(1)


async def test_the_page_has_its_records_counted_by_what_they_have_in_common(monkeypatch: pytest.MonkeyPatch) -> None:
    """Many records of few kinds come back as few rows, but for a table, which shows them."""
    tiles = [{"type": "number", "title": "a", "width": "half", "query": "q"},
             {"type": "table", "title": "a", "width": "full", "query": "q", "columns": ["title"], "sort": "newest", "rows": 5}]
    data = served.definition(tiles, {"q": (TICKETS,)}).data
    folded = []
    for tile in ("t1", "t2"):
        store = served.Store(tickets("t", 30))
        with web(monkeypatch):
            got = await Service(store).post("evaluate", {"definition": data, "timezone": "UTC", "tiles": [tile]})
        assert got.json()["tiles"][0]["status"] == "ok"
        folded.append(store.counters.combinations)
    assert folded == [[1], []]

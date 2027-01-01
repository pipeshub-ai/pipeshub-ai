"""The routes of a dashboard's reports: whom one is made for and shown to, that making needs the switch and reading does not,
and that every refusal is told apart without a word of what is in the report."""

from __future__ import annotations

import copy
import json
import logging
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import pytest_asyncio

from app.api.middlewares.request_log import RequestLogMiddleware
from app.api.routes import dashboard_reports as route
from app.exceptions.graph_db_exceptions import (
    GraphQueryError,
    PermissionVerificationUnavailableError,
)
from app.modules.dashboards import availability
from app.modules.dashboards.limits import OverLimit
from app.modules.dashboards.opened import NoSuchReport, ReportClosed, open_report
from app.modules.dashboards.report import (
    RecordsChanged,
    TooManySources,
    UnknownReport,
    make_report,
)
from tests.unit.api.routes.test_dashboard_tiles import route_claim
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.reports import (
    ARTIFACTS,
    SHARED_AT,
    USERS,
    Place,
    stored_in,
)
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable

TITLE = "How the pilot at Initech stands"
NUMBER = {"type": "number", "title": "a", "width": "half", "query": "q"}
KEYED = (TICKETS, {"person": {"role": "assignee", "ids": [w.COLLEAGUE]}})


class Reports(Service):
    """The service with its reports in ``place``, whose graph stands beside the store of the world."""

    def __init__(self, place: Place, monkeypatch: pytest.MonkeyPatch, **more: Any) -> None:  # noqa: ANN401
        super().__init__(place.store, **more)
        self.app.include_router(route.router, prefix="/api/v1")
        kept = {"graph": place.graph, "blobs": place.blobs}

        async def make(*args: Any, **said: Any) -> Any:  # noqa: ANN401
            return await make_report(*args, **{**said, **kept})

        async def show(*args: Any, **said: Any) -> Any:  # noqa: ANN401
            return await open_report(*args, **{**said, **kept})

        monkeypatch.setattr(route, "make_report", make)
        monkeypatch.setattr(route, "open_report", show)

    async def make(self, body: Any = None, who: str = w.ADMIN) -> httpx.Response:  # noqa: ANN401
        return await self.ask("POST", "/api/v1/dashboard-reports", who, json=_body() if body is None else body)

    async def show(self, report: str, who: str = w.ADMIN) -> httpx.Response:
        return await self.ask("GET", f"/api/v1/dashboard-reports/{report}", who)

    async def ask(self, method: str, path: str, who: str, **said: Any) -> httpx.Response:  # noqa: ANN401
        async with httpx.AsyncClient(transport=httpx.ASGITransport(self.app), base_url="http://test") as client:
            return await client.request(method, path, headers={"x-as": who}, **said)


def _body(**said: Any) -> dict[str, Any]:  # noqa: ANN401
    definition = served.definition([NUMBER], {"q": said.pop("asks", (TICKETS,))}, title=TITLE)
    return {"definition": copy.deepcopy(definition.data), "timezone": "UTC", **said}


@pytest_asyncio.fixture
async def place(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Place]:
    made = Place(tickets("a", 3, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)]))
    with web(monkeypatch), stored_in(made.blobs):
        yield made


async def test_a_report_is_made_for_the_person_of_the_token_and_shown_to_them(place: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    service = Reports(place, monkeypatch)
    made = await service.make(_body(asks=KEYED))
    assert (made.status_code, made.json()["onlyForMaker"]) == (201, [])
    shown = await service.show(made.json()["id"])
    assert (shown.status_code, shown.json()["title"], shown.json()["own"]) == (200, TITLE, True)
    assert "Colleague" in "".join(word["text"] for word in shown.json()["tiles"][0]["sentence"])
    for claimed in ({"userId": w.COLLEAGUE}, {"orgId": "another"}, {"tiles": ["t1"]}, {"draft": True}):
        refused = await service.make(_body(**claimed))
        assert (refused.status_code, refused.json()["details"]["reasonCode"]) == (400, "bad_request")
    assert len(place.graph.nodes[ARTIFACTS]) == 1


@pytest.mark.parametrize(("claims", "status"), [
    ({"isOAuth": True, "oauthScopes": ["semantic:read"]}, 403),
    ({"token_type": "scoped", "scopes": ["kb:read"], "principalKind": "service"}, 403),
    ({"orgId": ""}, 401),
    ({route_claim(): {"apps": [w.APP_LEVEL_APP], "recordGroups": [], "records": []}}, 403),
], ids=["another-scope", "a-service", "no-organisation", "limited-to-an-app"])
async def test_who_may_ask(place: Place, monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any], status: int) -> None:
    report = (await Reports(place, monkeypatch).make()).json()["id"]
    service = Reports(place, monkeypatch, **claims)
    assert ((await service.make()).status_code, (await service.show(report)).status_code) == (status, status)
    assert len(place.graph.nodes[ARTIFACTS]) == 1


async def test_while_dashboards_are_off_none_is_made_and_those_there_are_stay(place: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    service = Reports(place, monkeypatch)
    report = (await service.make()).json()["id"]
    monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", False)
    unknown = await service.ask("POST", "/api/v1/no-such-route", w.ADMIN, json={})
    got = await service.make()
    assert (got.status_code, got.content) == (404, unknown.content)
    assert (await service.show(report)).json()["tiles"][0]["value"] == 3


async def test_a_closed_report_and_one_that_was_never_theirs(place: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    service = Reports(place, monkeypatch)
    report = (await service.make()).json()["id"]
    never, missing = await service.show(report, w.RESTRICTED), await service.show("no-such-id", w.RESTRICTED)
    assert (never.status_code, never.content) == (404, missing.content)
    await place.graph.batch_create_edges(place.edges(report, w.RESTRICTED), "permission")
    assert (await service.show(report, w.RESTRICTED)).status_code == 200
    place.graph.nodes[USERS][w.ADMIN]["fullName"] = "Ada Maker"
    place.graph.lost |= {(who, "a-0") for who in (w.ADMIN, w.RESTRICTED)} | {(who, r) for r in place.store.records for who in (w.ADMIN, w.RESTRICTED)}
    theirs, own = await service.show(report, w.RESTRICTED), await service.show(report)
    assert (theirs.status_code, theirs.json()["details"]) == (
        403, {"reasonCode": "report_closed", "own": False, "sharedBy": "Ada Maker", "sharedAt": SHARED_AT})
    assert (own.status_code, own.json()["details"]) == (403, {"reasonCode": "report_closed", "own": True, "sharedBy": None, "sharedAt": None})
    assert TITLE not in theirs.text + own.text


@pytest.mark.parametrize(("raised", "status", "code"), [
    (TooManySources(), 409, "too_many_records"),
    (RecordsChanged(), 409, "records_changed"),
    (OverLimit(7), 429, "too_many_requests"),
    (GraphQueryError("a tale of Initech"), 503, "unavailable"),
    (PermissionVerificationUnavailableError("a tale of Initech"), 503, "unavailable"),
])
async def test_why_none_was_made(place: Place, monkeypatch: pytest.MonkeyPatch, raised: Exception, status: int, code: str) -> None:
    async def refuse(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise raised

    service = Reports(place, monkeypatch)
    monkeypatch.setattr(route, "make_report", refuse)
    got = await service.make()
    assert (got.status_code, got.json()["details"]["reasonCode"]) == (status, code)
    assert "Initech" not in json.dumps(got.json())
    assert got.headers.get("retry-after") == ("7" if status == 429 else None)


@pytest.mark.parametrize(("raised", "status", "code"), [
    (NoSuchReport(), 404, "not_found"),
    (UnknownReport("schemaVersion 2"), 409, "newer_version"),
    (ReportClosed(True, None, None), 403, "report_closed"),
    (GraphQueryError("a tale of Initech"), 503, "unavailable"),
])
async def test_why_none_was_shown(place: Place, monkeypatch: pytest.MonkeyPatch, raised: Exception, status: int, code: str) -> None:
    async def refuse(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise raised

    service = Reports(place, monkeypatch)
    monkeypatch.setattr(route, "open_report", refuse)
    got = await service.show("any")
    assert (got.status_code, got.json()["details"]["reasonCode"]) == (status, code)
    assert "Initech" not in got.text


async def test_how_long_a_name_was_looked_for_is_in_no_line(
    place: Place, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither for one made of a query with a key, nor for whoever opens one, given or refused. Any other says it."""
    service = Reports(place, monkeypatch)
    service.app.add_middleware(RequestLogMiddleware)
    caplog.set_level(logging.INFO)

    async def timed(asked: Awaitable[httpx.Response], status: int) -> tuple[bool, httpx.Response]:
        caplog.clear()
        answer = await asked
        [line] = [r for r in caplog.records if r.getMessage() == "http.request.end"]
        assert answer.status_code == status
        return hasattr(line, "duration_ms"), answer

    plain, _ = await timed(service.make(), 201)
    keyed, made = await timed(service.make(_body(asks=KEYED)), 201)
    opened, _ = await timed(service.show(made.json()["id"]), 200)
    refused, _ = await timed(service.show(made.json()["id"], w.COLLEAGUE), 404)
    assert (plain, keyed, opened, refused) == (True, False, False, False)

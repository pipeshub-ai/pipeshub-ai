"""The admin routes of a custom source: who may call them, and what each does.

The app has the real routes; the stores are fakes held to one organization and one source by the tests themselves.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app import edition_services
from app.config.configuration_service import ConfigStoreUnavailable
from app.config.constants.arangodb import UNSEARCHABLE_STATUSES
from app.connectors.sources.custom_source import admin_router, rules
from app.connectors.sources.custom_source.model import SOURCE_TYPE, LedgerRow
from app.core.org_context import for_org
from app.services.featureflag.platform_settings import is_custom_sources_enabled
from app.services.janitor.node_call import NodeCallError
from tests.support.log_capture import assert_not_logged, logged_line
from tests.unit.connectors.sources.custom_source.test_sweep import (
    Store,
    ctx,
    old_source,
    own_app,
    synced,
)

ORG, SOURCE = "org-1", "src-1"
OTHER_ORG = "org-2"
BASE = f"/api/v1/connectors/{SOURCE}/ingest-admin"

ADMIN = {"userId": "boss", "orgId": ORG, "role": "admin", "principalKind": "human"}
#: Who must not get through, with the answer each gets.
CALLERS = {
    "not an admin": ({**ADMIN, "role": "member"}, 404),
    "an admin of another organization": ({**ADMIN, "orgId": "org-2"}, 404),
    "no organization": ({**ADMIN, "orgId": None}, 404),
    "an app token of an admin": ({**ADMIN, "isOAuth": True}, 403),
    "a push client": (
        {"userId": "s", "orgId": ORG, "isOAuth": True, "principalKind": "app",
         "oauthScopes": ["connector:ingest"], "oauthClientId": "ingest-1"}, 403),
    "a service account": ({**ADMIN, "principalKind": "service"}, 403),
    "a kind nobody set": ({"userId": "boss", "orgId": ORG, "role": "admin"}, 403),
}

#: Every route, with a body it would accept. (method, path, body)
ROUTES = [
    ("GET", "/settings", None),
    ("GET", "/problems", None),
    ("GET", "/held-emails", None),
    ("GET", "/full-sync", None),
    ("POST", "/full-sync/h-1/decision", {"decision": "approve"}),
    ("PUT", "/settings", {"itemsPerSource": 5}),
    ("POST", "/readers", {"entity": "item", "id": "a"}),
    ("POST", "/explain", {"email": "dana@acme.com", "entity": "item", "id": "a"}),
    ("POST", "/reopen", {}),
    ("POST", "/held-emails/confirm", {"email": "dana@acme.com", "seen": "s-1"}),
    ("POST", "/credentials/ingest-1/revoke-and-close", {"since": "2026-12-20T00:00:00Z"}),
]


def node(entity: str, external_id: str) -> str:
    return rules.internal_id(ORG, SOURCE, entity, external_id)


def row(entity: str, external_id: str, **more: object) -> LedgerRow:
    fields = {"org_id": ORG, "connector_id": SOURCE, "state": "live", **more}
    return LedgerRow(id=node(entity, external_id), entity=entity, external_id=external_id, **fields)


class Graph:
    def __init__(self) -> None:
        self.apps = {
            SOURCE: {"_key": SOURCE, "orgId": ORG, "type": SOURCE_TYPE, "ingestMode": "push", "isActive": True},
            "drive": {"_key": "drive", "orgId": ORG, "type": "Drive"},
            "theirs": {"_key": "theirs", "orgId": "org-2", "type": SOURCE_TYPE},
        }
        self.edges: dict[str, list[dict]] = {}
        self.writes: list[tuple] = []
        self.raced = False
        self.open = 0
        self.failed: list[str] = []
        self.documents: dict[str, list[dict]] = {}
        self.asked: list[dict] = []
        self.users = {"dana@acme.com": SimpleNamespace(id="k-dana", email="dana@acme.com")}

    async def get_document(self, key: str, collection: str, **_: object) -> dict | None:
        if collection == "apps":
            found = self.apps.get(key)
            return dict(found) if found else None
        return None

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict) -> bool:
        current = self.apps[key]
        if self.raced or any(current.get(k) != v for k, v in expected.items()):
            return False
        self.writes.append((key, updates, expected))
        current.update(updates)
        return True

    async def get_documents_paginated(self, _collection: str, *, filters: dict, **_: object) -> list[dict]:
        self.asked.append(filters)
        status = filters["indexingStatus"]
        return [{"_key": key, "indexingStatus": status} for key in sorted(self.failed) if status == "FAILED"]

    async def get_nodes_by_filters(self, collection: str, filters: dict, *_: object, **__: object) -> list[dict]:
        """As the stores answer: the documents that match every filter; none unless a test put some in."""
        return [dict(d) for d in self.documents.get(collection, []) if all(d.get(k) == v for k, v in filters.items())]

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list, *_: object, **__: object) -> list[dict]:
        return [dict(d) for d in self.documents.get(collection, []) if d.get(field) in values]

    async def begin_transaction(self, **_: object) -> str:
        self.open += 1
        return "tx"

    async def rollback_transaction(self, _tx: str) -> None:
        self.open -= 1

    async def get_edges_to_node(self, node_id: str, collection: str, **kwargs: object) -> list[dict]:
        assert collection == "permission" and kwargs.get("raise_on_error") is True
        return self.edges.get(node_id, [])

    async def get_users_by_emails(self, emails: list[str], *, org_id: str, **_: object) -> dict:
        assert org_id == ORG
        return {e: self.users[e] for e in emails if e in self.users}


class Rows:
    def __init__(self) -> None:
        self.rows: dict[str, LedgerRow] = {}

    async def read_rows(self, _tx: str, org_id: str, connector_id: str, ids: list[str]) -> dict[str, LedgerRow]:
        found = (self.rows.get(i) for i in ids)
        return {r.id: r for r in found if r and (r.org_id, r.connector_id) == (org_id, connector_id)}

    async def page_problems(self, org_id: str, connector_id: str, after: str | None, _limit: int) -> SimpleNamespace:
        return SimpleNamespace(rows=sorted(
            (r for r in self.rows.values() if (r.org_id, r.connector_id) == (org_id, connector_id)
             and r.problem and r.id > (after or "")), key=lambda r: r.id))

    def add(self, *rows: LedgerRow) -> None:
        self.rows |= {r.id: r for r in rows}


class Held:
    """The store side of held addresses, holding to one organization and source. ``None``: waiting, not confirmable."""

    def __init__(self) -> None:
        self.waiting = {(ORG, SOURCE): [("ann@acme.com", "s-ann"), ("bo@acme.com", None), ("cy@acme.com", "s-cy")]}
        self.confirmed: list[tuple] = []

    async def page(self, org_id: str, connector_id: str, after: str, limit: int) -> tuple[list[tuple[str, str]], str | None]:
        found = [r for r in self.waiting.get((org_id, connector_id), []) if r[0] > after]
        page = found[:limit]
        return [r for r in page if r[1]], page[-1][0] if len(found) > limit else None

    async def confirm(self, org_id: str, connector_id: str, address: str, seen: str, confirmed_by: str) -> str:
        if (address, seen) not in self.waiting.get((org_id, connector_id), []):
            return "unchanged"
        self.confirmed.append((org_id, connector_id, address, confirmed_by))
        return "applied"


@pytest.fixture
def held(world) -> Held:
    return world.held


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    held = Held()
    monkeypatch.setattr(admin_router, "held_store", lambda _request: held)
    graph, rows = Graph(), Rows()
    flag = AsyncMock(return_value=True)
    monkeypatch.setattr(admin_router, "is_custom_sources_enabled", flag)
    monkeypatch.setattr(admin_router, "ingest_rows_for", lambda _graph: rows)
    monkeypatch.setattr(admin_router.problems, "_ready", AsyncMock(return_value=[]))
    app = FastAPI()
    who: dict = {"user": ADMIN}

    @app.middleware("http")
    async def signed_in(request: Request, call_next):  # noqa: ANN202
        request.state.user = dict(who["user"])
        request.state.authenticated = True
        if org := request.state.user.get("orgId"):
            with for_org(org, job="admin-router-test"):
                return await call_next(request)
        return await call_next(request)

    app.include_router(admin_router.router)
    app.state.graph_provider = graph
    app.container = SimpleNamespace(config_service=lambda: None, logger=lambda: None)
    client = TestClient(app)

    def call(method: str, path: str, body: object = None, *, source: str = SOURCE, headers: dict | None = None):  # noqa: ANN202
        url = BASE.replace(SOURCE, source) + path
        sent = dict(headers or {})
        content = None
        if body is not None:
            sent.setdefault("content-type", "application/json")
            content = body if isinstance(body, bytes) else __import__("json").dumps(body).encode()
        return client.request(method, url, content=content, headers=sent)

    return SimpleNamespace(graph=graph, rows=rows, call=call, who=who, flag=flag, app=app, held=held)


def code(answer) -> str | None:
    detail = answer.json().get("detail")
    return detail.get("reasonCode") if isinstance(detail, dict) else None


def with_etag(method: str, path: str) -> dict | None:
    return {"if-match": '"none"'} if (method, path) == ("PUT", "/settings") else None


# ---------------------------------------------------------------- who may call


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
@pytest.mark.parametrize("name", list(CALLERS))
def test_nobody_but_a_signed_in_admin_of_its_organization_gets_in(world, name, method, path, body) -> None:
    world.rows.add(row("item", "a"))
    user, status = CALLERS[name]
    world.who["user"] = user

    answer = world.call(method, path, body, headers=with_etag(method, path))

    assert answer.status_code == status, answer.text
    if status == 404:
        assert code(answer) == "not_found"
    assert world.graph.writes == []


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
def test_another_organization_s_source_is_refused_even_if_the_gate_answers_it(
    world, monkeypatch: pytest.MonkeyPatch, method, path, body,
) -> None:
    theirs = AsyncMock(return_value={"_key": SOURCE, "orgId": OTHER_ORG})
    monkeypatch.setattr(admin_router.credentials, "administered", theirs)

    answer = world.call(method, path, body, headers=with_etag(method, path))

    assert (answer.status_code, code(answer)) == (404, "not_found"), answer.text
    assert world.graph.writes == [] and world.graph.asked == []


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
@pytest.mark.parametrize("source", ["drive", "theirs", "missing", "a b"])
def test_another_type_another_organization_or_no_source_all_answer_the_same(world, source, method, path, body) -> None:
    answer = world.call(method, path, body, source=source, headers=with_etag(method, path))

    assert (answer.status_code, code(answer)) == (404, "not_found"), answer.text
    assert answer.json()["detail"]["message"] == "There is no such source."
    assert world.graph.writes == []


CHANGES = {("PUT", "/settings"), ("POST", "/reopen"), ("POST", "/held-emails/confirm"),
           ("POST", "/full-sync/h-1/decision")}


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
def test_with_the_flag_off_a_source_is_still_read_and_revoked_but_not_changed(world, method, path, body) -> None:
    world.rows.add(row("item", "a"))
    on = world.call(method, path, body, headers=with_etag(method, path))
    world.graph.writes.clear()
    world.flag.return_value = False

    off = world.call(method, path, body, headers=with_etag(method, path))

    if (method, path) in CHANGES:
        assert off.status_code == 404 and world.graph.writes == []
    else:
        assert (off.status_code, off.json()) == (on.status_code, on.json())


@pytest.mark.parametrize(("method", "path", "body"), [r for r in ROUTES if (r[0], r[1]) in CHANGES],
                         ids=[f"{m} {p}" for m, p, _ in ROUTES if (m, p) in CHANGES])
def test_with_the_flag_unreadable_a_change_is_a_503_and_writes_nothing(
    world, monkeypatch: pytest.MonkeyPatch, method, path, body,
) -> None:
    class Unreadable:
        async def get_config(self, *_args: object, **_kwargs: object) -> object:
            raise ConfigStoreUnavailable("/services/platform/settings", read=True)

    monkeypatch.setattr(admin_router, "is_custom_sources_enabled", is_custom_sources_enabled)
    world.app.container.config_service = lambda: Unreadable()
    world.rows.add(row("item", "a"))

    answer = world.call(method, path, body, headers=with_etag(method, path))

    assert answer.status_code == 503, answer.text
    assert "Retry-After" in answer.headers
    assert world.graph.writes == []


def test_a_non_admin_is_refused_before_the_body_is_looked_at(world) -> None:
    world.who["user"] = {**ADMIN, "role": "member"}

    for path in ("/readers", "/explain", "/reopen"):
        answer = world.call("POST", path, b"{not json")
        assert (answer.status_code, code(answer)) == (404, "not_found")


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
def test_every_route_takes_a_session_only(method, path, body) -> None:
    from app.api.middlewares.auth import require_interactive_session

    del body
    template = "/api/v1/connectors/{connector_id}/ingest-admin" + path.replace("ingest-1", "{client_id}").replace("h-1", "{hold_id}")
    route = next(r for r in admin_router.router.routes if r.path == template and method in r.methods)
    calls = [d.call for d in route.dependant.dependencies]
    assert require_interactive_session in calls
    assert len(calls) == 2, "and a scope"


# ---------------------------------------------------------------- settings


def test_settings_are_read_with_a_tag_and_saved_with_it(world) -> None:
    first = world.call("GET", "/settings")
    assert first.json() == {"itemsPerSource": None, "reopenNeeded": False, "reopenReason": None}
    tag = first.headers["etag"]

    saved = world.call("PUT", "/settings", {"itemsPerSource": 7}, headers={"if-match": tag})

    assert saved.status_code == 200, saved.text
    assert saved.json() == {"itemsPerSource": 7, "reopenNeeded": False, "reopenReason": None} and saved.headers["etag"] != tag
    assert world.graph.apps[SOURCE]["ingestItemLimit"] == 7
    assert world.graph.writes == [(SOURCE, {"ingestItemLimit": 7}, {"ingestItemLimit": None, "orgId": ORG})]
    again = world.call("GET", "/settings")
    assert (again.json(), again.headers["etag"]) == (saved.json(), saved.headers["etag"])


@pytest.mark.parametrize(("stored", "reason"), [({}, "restore"), ({"resyncReason": "another"}, "another")])
def test_a_source_waiting_for_everything_again_says_so_and_why(world, stored, reason) -> None:
    world.graph.apps[SOURCE] |= {"resyncRequired": True, **stored}
    expected = {"itemsPerSource": None, "reopenNeeded": True, "reopenReason": reason}
    read = world.call("GET", "/settings")
    assert read.json() == expected

    saved = world.call("PUT", "/settings", {"itemsPerSource": 7}, headers={"if-match": read.headers["etag"]})
    assert saved.json() == {**expected, "itemsPerSource": 7}


def test_a_reason_left_behind_says_nothing_once_the_source_is_open(world) -> None:
    world.graph.apps[SOURCE] |= {"resyncRequired": False, "resyncReason": "another"}
    assert world.call("GET", "/settings").json() == {"itemsPerSource": None, "reopenNeeded": False, "reopenReason": None}


def test_saving_without_a_tag_is_refused(world) -> None:
    answer = world.call("PUT", "/settings", {"itemsPerSource": 7})

    assert (answer.status_code, code(answer)) == (428, "if_match_required")
    assert world.graph.writes == []


def test_of_two_admins_saving_at_once_one_is_told(world) -> None:
    tag = world.call("GET", "/settings").headers["etag"]
    assert world.call("PUT", "/settings", {"itemsPerSource": 7}, headers={"if-match": tag}).status_code == 200

    second = world.call("PUT", "/settings", {"itemsPerSource": 9}, headers={"if-match": tag})

    assert (second.status_code, code(second)) == (412, "settings_changed")
    assert world.graph.apps[SOURCE]["ingestItemLimit"] == 7


def test_a_save_that_loses_between_reading_and_writing_is_told(world) -> None:
    tag = world.call("GET", "/settings").headers["etag"]
    world.graph.raced = True

    answer = world.call("PUT", "/settings", {"itemsPerSource": 7}, headers={"if-match": tag})

    assert (answer.status_code, code(answer)) == (412, "settings_changed")


@pytest.mark.parametrize(
    ("body", "headers", "status", "reason"),
    [
        ({"itemsPerSource": 0}, {}, 400, "invalid_request"),
        ({"itemsPerSource": "7"}, {}, 400, "invalid_request"),
        ({}, {}, 400, "invalid_request"),
        ({"itemsPerSource": 7, "orgId": "org-2"}, {}, 400, "invalid_request"),
        (b'{"itemsPerSource": 7, "itemsPerSource": 9}', {}, 400, "invalid_request"),
        (b"[", {}, 400, "invalid_request"),
        ({"itemsPerSource": 7}, {"content-type": "text/plain"}, 415, "unsupported_media_type"),
        (b" " * 2_000_000, {}, 413, "body_too_large"),
    ],
)
def test_a_body_that_is_not_the_settings_changes_nothing(world, body, headers, status, reason) -> None:
    answer = world.call("PUT", "/settings", body, headers={"if-match": '"none"', **headers})

    assert (answer.status_code, code(answer)) == (status, reason), answer.text
    assert world.graph.writes == []


# ---------------------------------------------------------------- readers


def grant(kind: str, address: str | None = None, holder: str = "u1") -> dict:
    return {"from_collection": "users", "from_id": holder, "type": kind, **({"pushAddress": address} if address else {})}


def test_readers_are_listed_a_page_at_a_time(world) -> None:
    world.rows.add(row("item", "a", inherit_from="container", combine="any"))
    world.graph.edges[f"records/{node('item', 'a')}"] = [
        grant("USER", "omar@acme.com", "u2"), grant("USER", "dana@acme.com"), grant("ORG", holder="org-1"),
    ]

    first = world.call("POST", "/readers", {"entity": "item", "id": "a", "limit": 2})
    assert first.status_code == 200, first.text
    page = first.json()
    assert (page["entity"], page["id"], page["inheritFrom"], page["combine"]) == ("item", "a", "container", "any")
    assert page["readers"] == [{"type": "org"}, {"type": "user", "email": "dana@acme.com"}]
    assert page["hasMore"] is True

    rest = world.call("POST", "/readers", {"entity": "item", "id": "a", "limit": 2, "cursor": page["nextCursor"]}).json()
    assert rest["readers"] == [{"type": "user", "email": "omar@acme.com"}]
    assert (rest["hasMore"], rest["nextCursor"]) == (False, None)
    assert world.graph.open == 0


def test_a_container_is_read_from_its_own_node(world) -> None:
    world.rows.add(row("container", "f"))
    world.graph.edges[f"recordGroups/{node('container', 'f')}"] = [grant("USER", "dana@acme.com")]

    answer = world.call("POST", "/readers", {"entity": "container", "id": "f"}).json()

    assert answer["readers"] == [{"type": "user", "email": "dana@acme.com"}]


def test_a_cursor_of_another_entry_is_refused(world) -> None:
    world.rows.add(row("item", "a"), row("item", "b"))
    world.graph.edges[f"records/{node('item', 'a')}"] = [grant("USER", "a@x.com"), grant("USER", "b@x.com", "u2")]
    cursor = world.call("POST", "/readers", {"entity": "item", "id": "a", "limit": 1}).json()["nextCursor"]

    for wrong in (cursor, "not a cursor"):
        answer = world.call("POST", "/readers", {"entity": "item", "id": "b", "cursor": wrong})
        assert (answer.status_code, code(answer)) == (400, "invalid_request")


@pytest.mark.parametrize(
    "stored",
    [
        {"state": "deleted"},
        {"state": "swept"},
        {"state": "deleting"},
        {"state": "undefined"},
        {"connector_id": "src-2"},
        {"org_id": "org-2"},
        None,
    ],
    ids=["deleted", "swept", "deleting", "not-sent", "another-source", "another-org", "nothing"],
)
@pytest.mark.parametrize(("path", "extra"), [("/readers", {}), ("/explain", {"email": "dana@acme.com"})])
def test_only_a_live_entry_of_this_source_is_answered(world, monkeypatch, path, extra, stored) -> None:
    if stored is not None:
        world.rows.add(row("item", "a", **stored))
    world.graph.edges[f"records/{node('item', 'a')}"] = [grant("USER", "dana@acme.com")]
    explained = AsyncMock()
    monkeypatch.setattr(admin_router, "explain_service", lambda *_: SimpleNamespace(explain=explained))
    monkeypatch.setattr(admin_router, "get_user_or_503", AsyncMock(return_value={"_key": "k-boss"}))

    answer = world.call("POST", path, {"entity": "item", "id": "a", **extra})

    assert (answer.status_code, code(answer)) == (404, "not_found"), answer.text
    explained.assert_not_awaited()


# ---------------------------------------------------------------- explain


@pytest.fixture
def explaining(world, monkeypatch) -> AsyncMock:
    world.rows.add(row("item", "a"))
    result = SimpleNamespace(as_dict=lambda: {"admitted": False, "code": "no_grant"})
    explain = AsyncMock(return_value=result)
    monkeypatch.setattr(admin_router, "explain_service", lambda *_: SimpleNamespace(explain=explain))
    monkeypatch.setattr(admin_router, "get_user_or_503", AsyncMock(return_value={"_key": "k-boss"}))
    return explain


def test_explain_asks_the_existing_check_with_ids_of_this_source(world, explaining) -> None:
    answer = world.call("POST", "/explain", {"email": "Dana@acme.com", "entity": "item", "id": "a"})

    assert answer.status_code == 200, answer.text
    assert answer.json() == {"admitted": False, "code": "no_grant"}
    explaining.assert_awaited_once_with(ORG, "k-dana", node("item", "a"), asker_key="k-boss", connector_id=SOURCE)


def test_an_address_nobody_of_the_organization_has_is_not_found(world, explaining) -> None:
    answer = world.call("POST", "/explain", {"email": "eve@else.com", "entity": "item", "id": "a"})

    assert (answer.status_code, code(answer)) == (404, "not_found")
    explaining.assert_not_awaited()


def test_a_check_that_cannot_be_made_asks_to_try_again(world, explaining) -> None:
    from app.services.permissions.errors import ViewerScopesUnavailable

    explaining.side_effect = ViewerScopesUnavailable("graph_error")

    answer = world.call("POST", "/explain", {"email": "dana@acme.com", "entity": "item", "id": "a"})

    assert (answer.status_code, code(answer)) == (503, "server_busy")
    assert answer.headers["retry-after"]


def test_only_items_can_be_explained(world, explaining) -> None:
    answer = world.call("POST", "/explain", {"email": "dana@acme.com", "entity": "container", "id": "a"})

    assert (answer.status_code, code(answer)) == (400, "invalid_request")
    explaining.assert_not_awaited()


# ---------------------------------------------------------------- not yet


@pytest.mark.parametrize(
    ("path", "body"),
    [(p, b) for m, p, b in ROUTES if p in ("/reopen", "/credentials/ingest-1/revoke-and-close")],
)
def test_what_needs_background_work_says_so_and_changes_nothing(world, path, body) -> None:
    before = {key: dict(value) for key, value in world.graph.apps.items()}

    answer = world.call("POST", path, body)

    assert (answer.status_code, code(answer)) == (409, "not_supported_yet"), answer.text
    assert world.graph.apps == before and world.graph.writes == []


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/reopen", {"now": True}),
        ("/held-emails/confirm", {"email": "not an address", "seen": "s"}),
        ("/held-emails/confirm", {"email": "dana@acme.com"}),
        ("/credentials/ingest-1/revoke-and-close", {}),
    ],
)
def test_and_still_reads_its_body(world, path, body) -> None:
    answer = world.call("POST", path, body)

    assert (answer.status_code, code(answer)) == (400, "invalid_request")


def test_problems_are_listed_for_this_source_of_this_organization(world) -> None:
    world.rows.add(row("item", "a", problem="resend_needed"), row("item", "b"))
    world.graph.failed = [node("item", "b")]

    answer = world.call("GET", "/problems")

    assert answer.status_code == 200, answer.text
    assert sorted((p["id"], p["code"]) for p in answer.json()["problems"]) == [
        ("a", "resend_needed"), ("b", "indexing_failed")]
    assert world.graph.asked == [
        {"orgId": ORG, "connectorId": SOURCE, "indexingStatus": status} for status in UNSEARCHABLE_STATUSES]
    assert world.graph.open == 0


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "cursor=nonsense", f"limit={'9' * 5000}",
                                   "cursor=" + "W1tb" * 1000], ids=["0", "101", "junk", "digits", "nested"])
def test_a_page_of_problems_that_cannot_be_asked_for_is_refused(world, query) -> None:
    answer = world.call("GET", f"/problems?{query}")

    assert (answer.status_code, code(answer)) == (400, "invalid_request")


def test_held_addresses_are_listed_a_page_at_a_time(world, held) -> None:
    first = world.call("GET", "/held-emails?limit=2").json()

    # One of the two addresses looked at cannot be confirmed: the page is short and there is more.
    assert first["heldEmails"] == [{"email": "ann@acme.com", "released": True, "seen": "s-ann"}]
    assert first["hasMore"] is True
    last = world.call("GET", f"/held-emails?limit=2&cursor={first['nextCursor']}").json()
    assert last == {"heldEmails": [{"email": "cy@acme.com", "released": True, "seen": "s-cy"}],
                    "nextCursor": None, "hasMore": False}


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "limit=x", "cursor=nonsense"])
def test_a_page_that_cannot_be_asked_for_is_refused(world, held, query) -> None:
    answer = world.call("GET", f"/held-emails?{query}")

    assert (answer.status_code, code(answer)) == (400, "invalid_request")


def test_a_cursor_of_another_source_is_refused(world, held) -> None:
    world.graph.apps["src-2"] = {**world.graph.apps[SOURCE], "_key": "src-2"}
    cursor = world.call("GET", "/held-emails?limit=1").json()["nextCursor"]

    answer = world.call("GET", f"/held-emails?cursor={cursor}", source="src-2")

    assert (answer.status_code, code(answer)) == (400, "invalid_request")


def test_confirming_says_what_happened_and_who_did_it_is_recorded(world, held, caplog) -> None:
    caplog.set_level(logging.INFO)

    done = world.call("POST", "/held-emails/confirm", {"email": "Ann@Acme.com", "seen": "s-ann"})
    nothing = world.call("POST", "/held-emails/confirm", {"email": "zed@acme.com", "seen": "s-ann"})

    assert done.json() == {"email": "Ann@Acme.com", "result": "applied"}
    assert nothing.json() == {"email": "zed@acme.com", "result": "unchanged"}
    assert held.confirmed == [(ORG, SOURCE, "ann@acme.com", "boss")]
    line = logged_line(caplog.records, logging.INFO, "custom_source.held_email_confirmed", "result=applied")
    assert line.getMessage() == f"custom_source.held_email_confirmed connector_id={SOURCE} org_id={ORG} user_id=boss result=applied"
    assert_not_logged(caplog.records, "ann@acme.com", "zed@acme.com")


@pytest.mark.parametrize("error", [NodeCallError("Node answered 503"), httpx.ConnectError("refused")], ids=["status", "down"])
def test_a_user_service_that_does_not_answer_is_a_busy_server_and_nothing_is_recorded(world, held, monkeypatch, error) -> None:
    lines: list = []
    monkeypatch.setattr(admin_router.logger, "info", lambda *args: lines.append(args))
    monkeypatch.setattr(held, "page", AsyncMock(side_effect=error))
    monkeypatch.setattr(held, "confirm", AsyncMock(side_effect=error))

    listed = world.call("GET", "/held-emails")
    confirmed = world.call("POST", "/held-emails/confirm", {"email": "ann@acme.com", "seen": "s-ann"})

    for answer in (listed, confirmed):
        assert (answer.status_code, code(answer)) == (503, "server_busy"), answer.text
    assert lines == []


def test_no_address_takes_an_id_of_the_sender(world) -> None:
    paths = [r.path for r in admin_router.router.routes]
    # ``hold_id`` is made by the server.
    ours = ("{connector_id}", "{client_id}", "{hold_id}")
    assert not [p for p in paths if "{" in functools.reduce(lambda left, name: left.replace(name, ""), ours, p)]


def test_the_service_has_the_routes() -> None:
    from pathlib import Path

    main = (Path(__file__).resolve().parents[5] / "app/connectors_main.py").read_text()
    assert "app.include_router(custom_source_admin_router)" in main


class LockTimeout(Exception):
    """The row was held for longer than a write may wait."""


@pytest.mark.parametrize("stays", [False, True])
def test_saving_the_settings_of_a_source_that_is_being_pushed_to(world, monkeypatch, stays) -> None:
    graph = world.graph
    tag = world.call("GET", "/settings").headers["etag"]
    write, asked = graph.update_node_fields_if_match, []

    async def held(*args: object, **more: object) -> bool:
        asked.append(1)
        if stays or len(asked) < 3:
            raise LockTimeout
        return await write(*args, **more)

    monkeypatch.setattr(graph, "update_node_fields_if_match", held)
    monkeypatch.setattr(graph, "is_write_conflict", lambda e: isinstance(e, LockTimeout), raising=False)
    monkeypatch.setattr(graph, "is_transient_error", lambda _e, explicit=None: False, raising=False)
    if stays:
        monkeypatch.setattr("app.connectors.sources.custom_source.busy.SECONDS", 0.3)
    answer = world.call("PUT", "/settings", {"itemsPerSource": 7}, headers={"if-match": tag})

    if stays:
        assert (answer.status_code, code(answer)) == (503, "server_busy")
        assert answer.json()["detail"]["message"] == "The source is busy. Try again."
        assert answer.headers["retry-after"] == "1"
    else:
        assert answer.status_code == 200
        assert len(asked) == 3


# ---------------------------------------------------------------- a full sync that waits


async def _waiting(world, monkeypatch: pytest.MonkeyPatch) -> tuple[Store, str]:
    """A source whose full sync sent nothing of the one item it has, so it waits."""

    async def capabilities(_org: str) -> frozenset[str]:
        return frozenset({"fullSync"})

    edition = replace(edition_services.custom_source_edition(), capabilities=capabilities)
    monkeypatch.setattr(edition_services, "custom_source_edition", lambda: edition)
    monkeypatch.setattr(admin_router.sweep, "_own_app", own_app)
    store = Store()
    store.source()
    old_source(store, 1)
    session = await synced(store, range(0), declared=0)
    await admin_router.sweep.run(store, ctx(), session)
    world.app.state.custom_source_writer = store
    return store, session


def test_an_admin_sees_a_held_full_sync_and_decides_it(world, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _ = asyncio.run(_waiting(world, monkeypatch))
    held = world.call("GET", "/full-sync").json()["held"]
    assert held["state"] == "held" and held["hold"]["reason"] == "source_empty"

    wrong = world.call("POST", "/full-sync/another/decision", {"decision": "approve"})
    assert (wrong.status_code, code(wrong)) == (409, "hold_changed")
    kept = world.call("POST", f"/full-sync/{held['hold']['holdId']}/decision", {"decision": "reject"})

    assert kept.status_code == 200, kept.text
    assert kept.json()["state"] == "rejected"
    assert world.call("GET", "/full-sync").json() == {"held": None, "failed": None}
    assert all(r.state == "live" for r in store.data["rows"].values())

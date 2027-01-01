"""P2.13 RT-1..RT-3: the query service's publication routes.

The real routes and ``KnowledgePublications``'s authority rules over the in-memory directory; what the graph says
about containers and ownership is a table. The identity is the authenticated request's (and Node's live role for
admins), so tests also send ids in the body to prove they are refused.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.routes import knowledge_publications as routes
from app.harness.knowledge.directory import GraphPublicationDirectory
from app.harness.knowledge.service import Caller, Container, KnowledgePublications
from harness_core.knowledge.memory import InMemoryPublicationDirectory
from tests.unit.api.test_connection_limit_routes import ROWS, _graph

if TYPE_CHECKING:
    from collections.abc import Iterator

    from starlette.types import ASGIApp, Receive, Scope, Send

USERS: dict[str, dict[str, Any]] = {
    "owner": {"userId": "u-owner", "orgId": "org-1"},
    "admin": {"userId": "u-admin", "orgId": "org-1"},
    "member": {"userId": "u-member", "orgId": "org-1"},
    "stranger": {"userId": "u-x", "orgId": "org-2"},
}
CONTAINERS = {("org-1", "apps/kb-hr"), ("org-1", "recordGroups/rg-1")}
OWNERS = {("u-owner", "apps/kb-hr"), ("u-owner", "recordGroups/rg-1")}
NOW = 1_000_000


class _Publications(KnowledgePublications):
    enabled_flag = True

    def __init__(self, directory: InMemoryPublicationDirectory) -> None:
        ids = iter(f"pub-{i}" for i in range(100))
        super().__init__(graph=None, config_service=None, directory=directory, now_ms=lambda: NOW, new_id=lambda: next(ids))  # type: ignore[arg-type]

    async def enabled(self) -> bool:
        return self.enabled_flag

    async def container(self, org_id: str, qualified: str) -> Container | None:
        if (org_id, qualified) not in CONTAINERS:
            return None
        collection, key = qualified.split("/", 1)
        return Container(qualified, collection, key, key if collection == "apps" else "app-in")

    async def _is_owner(self, caller: Caller, container: Container) -> bool:
        return (caller.user_id, container.id) in OWNERS


class _Auth:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            name = dict(scope["headers"]).get(b"x-test-user")
            if name is not None:
                scope.setdefault("state", {})["user"] = dict(USERS[name.decode()])
        await self.app(scope, receive, send)


@pytest.fixture
def directory() -> InMemoryPublicationDirectory:
    return InMemoryPublicationDirectory()


@pytest.fixture
def client(directory: InMemoryPublicationDirectory) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")

    async def graph_provider() -> None:
        return None

    app.container = SimpleNamespace(graph_provider=graph_provider, config_service=lambda: None)  # type: ignore[attr-defined]
    app.add_middleware(_Auth)

    async def role(request: Any, _config: Any) -> CallerRole:  # noqa: ANN401
        admin = request.state.user.get("userId") == "u-admin"
        return CallerRole(CallerRoleStatus.VALID, "admin" if admin else "member")

    with (
        patch.object(routes, "KnowledgePublications", lambda *_: _Publications(directory)),
        patch.object(routes, "fetch_caller_role", AsyncMock(side_effect=role)),
    ):
        yield TestClient(app, raise_server_exceptions=False)
    _Publications.enabled_flag = True


BODY = {"containerKind": "kb", "containerId": "kb-hr", "audience": {"userIds": ["u-alice"], "teamIds": ["t-hr"]}, "mode": "answer_only"}


def _post(client: TestClient, who: str, body: dict[str, Any]) -> Any:  # noqa: ANN401
    return client.post("/api/v1/knowledge/publications", json=body, headers={"x-test-user": who})


def test_rt1_an_owner_and_an_admin_publish(client: TestClient, directory: InMemoryPublicationDirectory) -> None:
    created = _post(client, "owner", {**BODY, "expiresAt": NOW + 60_000})
    assert created.status_code == 201, created.text
    assert created.json() == {
        "id": "pub-0", "containerKind": "kb", "containerId": "kb-hr",
        "audience": {"userIds": ["u-alice"], "teamIds": ["t-hr"], "org": False},
        "mode": "answer_only", "createdBy": "u-owner", "createdAt": NOW, "expiresAt": NOW + 60_000,
        "revokedAt": None, "revokedBy": None,
    }
    admin = _post(client, "admin", {**BODY, "containerKind": "recordGroup", "containerId": "rg-1", "audience": {"org": True}, "mode": "full"})
    assert admin.status_code == 201, admin.text
    assert admin.json()["createdBy"] == "u-admin"


def test_rt1_anyone_else_is_refused(client: TestClient, directory: InMemoryPublicationDirectory) -> None:
    refused = _post(client, "member", BODY)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "publication_forbidden"
    # Another org's container reads as absent, whatever the caller's role.
    assert _post(client, "stranger", BODY).json()["detail"]["code"] == "publication_not_found"


@pytest.mark.parametrize("smuggled", [{"orgId": "org-2"}, {"createdBy": "u-admin"}])
def test_rt1_the_body_never_names_whose_publication_it_is(client: TestClient, smuggled: dict[str, str]) -> None:
    assert _post(client, "owner", {**BODY, **smuggled}).status_code == 422


@pytest.mark.parametrize(
    "bad",
    [{"mode": "everything"}, {"audience": {}}, {"expiresAt": NOW - 1}, {"containerKind": "drive"}],
)
def test_rt1_an_invalid_publication_is_refused(client: TestClient, bad: dict[str, Any]) -> None:
    response = _post(client, "owner", {**BODY, **bad})
    assert response.status_code == 422, response.text


def test_rt2_list_and_revoke(client: TestClient, directory: InMemoryPublicationDirectory) -> None:
    assert _post(client, "owner", BODY).status_code == 201
    listed = client.get("/api/v1/knowledge/publications", params={"containerKind": "kb", "containerId": "kb-hr"}, headers={"x-test-user": "owner"})
    assert [p["id"] for p in listed.json()["publications"]] == ["pub-0"]
    forbidden = client.get("/api/v1/knowledge/publications", params={"containerKind": "kb", "containerId": "kb-hr"}, headers={"x-test-user": "member"})
    assert forbidden.status_code == 403
    assert client.delete("/api/v1/knowledge/publications/pub-0", headers={"x-test-user": "member"}).status_code == 403
    revoked = client.delete("/api/v1/knowledge/publications/pub-0", headers={"x-test-user": "owner"})
    assert revoked.status_code == 200
    assert (revoked.json()["revokedAt"], revoked.json()["revokedBy"]) == (NOW, "u-owner")
    kept = client.get("/api/v1/knowledge/publications", params={"containerKind": "kb", "containerId": "kb-hr"}, headers={"x-test-user": "admin"})
    assert kept.json()["publications"][0]["revokedAt"] == NOW
    assert client.delete("/api/v1/knowledge/publications/pub-9", headers={"x-test-user": "owner"}).status_code == 404


def test_rt3_flag_off_every_route_is_404(client: TestClient, directory: InMemoryPublicationDirectory) -> None:
    _Publications.enabled_flag = False
    responses = [
        _post(client, "owner", BODY),
        client.get("/api/v1/knowledge/publications", params={"containerKind": "kb", "containerId": "kb-hr"}, headers={"x-test-user": "owner"}),
        client.delete("/api/v1/knowledge/publications/pub-0", headers={"x-test-user": "owner"}),
    ]
    assert [(r.status_code, r.json()["detail"]["code"]) for r in responses] == [(404, "publications_disabled")] * 3


def test_rt_unauthenticated_is_401(client: TestClient) -> None:
    assert client.post("/api/v1/knowledge/publications", json=BODY).status_code in (401, 403)


def test_a_failed_read_of_the_list_is_503_not_an_empty_list(client: TestClient) -> None:
    graph = SimpleNamespace(get_nodes_by_filters=AsyncMock(side_effect=ConnectionError("graph unavailable")))
    with patch.object(routes, "KnowledgePublications", lambda *_: _Publications(GraphPublicationDirectory(graph))):  # type: ignore[arg-type]
        answer = client.get(
            "/api/v1/knowledge/publications",
            params={"containerKind": "kb", "containerId": "kb-hr"},
            headers={"x-test-user": "owner"},
        )
    assert answer.status_code == 503
    assert answer.json()["detail"]["code"] == "publications_unavailable"
    assert "graph unavailable" not in answer.text


# A scoped token acts on a connector's containers only with the connector scope; kb scopes cover collections.
COLLECTION, COLLECTION_GROUP = ("kb", "kb-hr"), ("recordGroup", "rg-kb")
CONNECTOR, CONNECTOR_GROUP = ("kb", "app-in"), ("recordGroup", "rg-1")
KB_SCOPES = ("kb:read", "kb:write")
APPS = {
    "kb-hr": {"id": "kb-hr", "orgId": "org-1", "type": "KB"},
    "app-in": {"id": "app-in", "orgId": "org-1", "type": "Drive"},
}


class _SourcedPublications(_Publications):
    """Containers whose app is read from ``APPS``: rg-kb lies in the collection kb-hr, rg-1 in the connector app-in."""

    async def container(self, org_id: str, qualified: str) -> Container | None:
        collection, key = qualified.split("/", 1)
        source = {"kb-hr": "kb-hr", "rg-kb": "kb-hr", "app-in": "app-in", "rg-1": "app-in"}.get(key)
        return Container(qualified, collection, key, source) if org_id == "org-1" and source else None


@pytest.fixture
def app_reads(client: TestClient, directory: InMemoryPublicationDirectory) -> Iterator[AsyncMock]:
    """The routes over ``_SourcedPublications``; the mock is its read of the app."""
    reads = AsyncMock(side_effect=lambda key, _collection, **_: APPS.get(key))

    def service(*_: object) -> _SourcedPublications:
        made = _SourcedPublications(directory)
        made._graph = SimpleNamespace(get_document=reads)  # type: ignore[assignment]
        return made

    with patch.object(routes, "KnowledgePublications", service):
        yield reads


def _scoped(monkeypatch: pytest.MonkeyPatch, *scopes: str, who: str = "admin") -> str:
    monkeypatch.setitem(USERS, "scoped", {**USERS[who], "isOAuth": True, "oauthScopes": list(scopes)})
    return "scoped"


def _all_three(client: TestClient, who: str, container: tuple[str, str]) -> list[Any]:
    """Publish, list and revoke as ``who``; what is revoked was published by an admin's session."""
    body = {**BODY, "containerKind": container[0], "containerId": container[1], "audience": {"org": True}, "mode": "full"}
    made = _post(client, "admin", body)
    assert made.status_code == 201, made.text
    params = {k: body[k] for k in ("containerKind", "containerId")}
    return [
        client.get("/api/v1/knowledge/publications", params=params, headers={"x-test-user": who}),
        client.delete(f"/api/v1/knowledge/publications/{made.json()['id']}", headers={"x-test-user": who}),
        _post(client, who, body),
    ]


@pytest.mark.parametrize("container", [CONNECTOR, CONNECTOR_GROUP], ids=["connector", "its record group"])
def test_a_token_with_only_kb_scopes_is_refused_a_connectors_container(
    client: TestClient, app_reads: AsyncMock, monkeypatch: pytest.MonkeyPatch, container: tuple[str, str],
) -> None:
    answers = _all_three(client, _scoped(monkeypatch, *KB_SCOPES), container)
    assert [(a.status_code, a.json()["detail"]["code"]) for a in answers] == [(403, "publication_forbidden")] * 3
    needed = [a.json()["detail"]["message"].rsplit(" ", 1)[-1] for a in answers]
    assert needed == ["connector:read", "connector:write", "connector:write"]
    params = {"containerKind": container[0], "containerId": container[1]}
    (kept,) = client.get(
        "/api/v1/knowledge/publications", params=params, headers={"x-test-user": "admin"},
    ).json()["publications"]
    assert kept["revokedAt"] is None


@pytest.mark.parametrize(("scopes", "container"), [
    (KB_SCOPES, COLLECTION),
    (KB_SCOPES, COLLECTION_GROUP),
    ((*KB_SCOPES, "connector:read", "connector:write"), CONNECTOR),
    ((*KB_SCOPES, "connector:read", "connector:write"), CONNECTOR_GROUP),
], ids=["collection", "record group of a collection", "connector", "record group of a connector"])
def test_a_token_with_the_scopes_of_the_source_publishes_lists_and_revokes(
    client: TestClient, app_reads: AsyncMock, monkeypatch: pytest.MonkeyPatch,
    scopes: tuple[str, ...], container: tuple[str, str],
) -> None:
    answers = _all_three(client, _scoped(monkeypatch, *scopes), container)
    assert [a.status_code for a in answers] == [200, 200, 201]


def test_reading_a_connectors_publications_does_not_allow_changing_them(
    client: TestClient, app_reads: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = _all_three(client, _scoped(monkeypatch, *KB_SCOPES, "connector:read"), CONNECTOR)
    assert [a.status_code for a in answers] == [200, 403, 403]


def test_someone_who_may_not_publish_learns_nothing_of_the_source(
    client: TestClient, app_reads: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = _scoped(monkeypatch, *KB_SCOPES, who="member")
    connector, collection = (_all_three(client, token, c) for c in (CONNECTOR, COLLECTION))
    assert [a.json() for a in connector] == [a.json() for a in collection]
    app_reads.assert_not_awaited()


def test_a_source_that_cannot_be_read_is_503_and_nothing_is_published(
    client: TestClient, directory: InMemoryPublicationDirectory, app_reads: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_reads.side_effect = ConnectionError("graph unavailable")
    answer = _post(client, _scoped(monkeypatch, *KB_SCOPES), {**BODY, "containerId": "app-in"})
    assert (answer.status_code, answer.json()["detail"]["code"]) == (503, "publications_unavailable")
    listed = client.get(
        "/api/v1/knowledge/publications", params={"containerKind": "kb", "containerId": "app-in"},
        headers={"x-test-user": "admin"},
    )
    assert listed.json()["publications"] == []


# A token limited to some knowledge publishes, lists and revokes only for what its limit covers.
GROUP_BODY = {**BODY, "containerKind": "recordGroup", "containerId": "rg-1"}


def _limited(monkeypatch: pytest.MonkeyPatch, client: TestClient, who: str = "owner", **limit: list[str]) -> str:
    """``who``'s token limited to ``limit``, over a graph where the record group rg-1 lies in the app app-in."""
    name = f"{who}-token"
    monkeypatch.setitem(USERS, name, {**USERS[who], "knowledgeLimit": {"apps": [], "recordGroups": [], "records": [], **limit}})
    monkeypatch.setitem(ROWS, "rg-1", {"id": "rg-1", "connectorId": "app-in"})
    graph = _graph()
    graph.get_selection_nodes = AsyncMock(side_effect=lambda _org, **ids: {
        "groups": [{"id": i, "connectorId": "app-in"} for i in ids["group_ids"]], "records": [],
    })
    client.app.container.graph_provider = AsyncMock(return_value=graph)  # type: ignore[attr-defined]
    return name


def _list(client: TestClient, who: str, body: dict[str, Any]) -> Any:  # noqa: ANN401
    params = {k: body[k] for k in ("containerKind", "containerId")}
    return client.get("/api/v1/knowledge/publications", params=params, headers={"x-test-user": who})


def _answer(response: Any) -> tuple[int, Any]:  # noqa: ANN401
    return response.status_code, response.json()


@pytest.mark.parametrize("who", ["owner", "admin", "member"])
@pytest.mark.parametrize("body", [BODY, GROUP_BODY], ids=["knowledge base", "record group"])
def test_a_container_outside_the_limit_answers_as_one_that_does_not_exist(
    client: TestClient, directory: InMemoryPublicationDirectory, monkeypatch: pytest.MonkeyPatch, who: str, body: dict[str, Any],
) -> None:
    assert _post(client, "owner", body).status_code == 201
    token = _limited(monkeypatch, client, who, apps=["another-app"], records=["a-folder"])
    absent = {**body, "containerId": "no-such-container"}
    assert _answer(_post(client, token, body)) == _answer(_post(client, token, absent))
    assert _answer(_list(client, token, body)) == _answer(_list(client, token, absent))
    revoked, gone = (
        client.delete(f"/api/v1/knowledge/publications/{i}", headers={"x-test-user": token}) for i in ("pub-0", "pub-9")
    )
    assert _answer(revoked) == _answer(gone)
    assert revoked.status_code == _post(client, token, body).status_code == 404
    (kept,) = _list(client, "owner", body).json()["publications"]
    assert kept["revokedAt"] is None


@pytest.mark.parametrize(("body", "limit"), [
    (BODY, {"apps": ["kb-hr"]}), (GROUP_BODY, {"recordGroups": ["rg-1"]}), (GROUP_BODY, {"apps": ["app-in"]}),
], ids=["the knowledge base", "the record group", "the app the record group is in"])
def test_a_container_inside_the_limit_is_published_listed_and_revoked(
    client: TestClient, directory: InMemoryPublicationDirectory, monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any], limit: dict[str, list[str]],
) -> None:
    token = _limited(monkeypatch, client, **limit)
    assert _post(client, token, body).status_code == 201
    assert [p["id"] for p in _list(client, token, body).json()["publications"]] == ["pub-0"]
    assert client.delete("/api/v1/knowledge/publications/pub-0", headers={"x-test-user": token}).status_code == 200
    # The limit adds nothing to what the user may do.
    assert _post(client, _limited(monkeypatch, client, "member", **limit), body).status_code == 403


@pytest.mark.parametrize(("limit", "status"), [
    ({"apps": ["app-in"]}, 201), ({"recordGroups": ["rg-1"]}, 201), ({"apps": ["app-out"]}, 404),
], ids=["the app the record group is in", "the record group", "another app"])
def test_an_admins_limited_token_publishes_a_record_group_the_admin_holds_no_grant_on(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, limit: dict[str, list[str]], status: int,
) -> None:
    token = _limited(monkeypatch, client, "admin", **limit)
    monkeypatch.delitem(ROWS, "rg-1")  # check_access answers only what the user holds a grant on
    assert _post(client, token, GROUP_BODY).status_code == status
    listed = _list(client, token, GROUP_BODY)
    assert listed.status_code == (200 if status == 201 else 404)
    if status == 201:
        assert client.delete("/api/v1/knowledge/publications/pub-0", headers={"x-test-user": token}).status_code == 200


@pytest.mark.parametrize("failing", ["the container", "the publication", "the grants"])
def test_a_limit_that_cannot_be_checked_is_503_and_nothing_is_done(
    client: TestClient, directory: InMemoryPublicationDirectory, monkeypatch: pytest.MonkeyPatch, failing: str,
) -> None:
    assert _post(client, "owner", GROUP_BODY).status_code == 201
    token = _limited(monkeypatch, client, records=["a-folder"])
    down = AsyncMock(side_effect=ConnectionError("graph unavailable"))
    if failing == "the container":
        monkeypatch.setattr(_Publications, "container", down)
    elif failing == "the publication":
        monkeypatch.setattr(directory, "get", down)
    else:
        monkeypatch.setattr(routes, "groups_outside_limit", AsyncMock(side_effect=HTTPException(503, "another text")))
    answers = [client.delete("/api/v1/knowledge/publications/pub-0", headers={"x-test-user": token})]
    if failing != "the publication":
        answers += [_post(client, token, GROUP_BODY), _list(client, token, GROUP_BODY)]
    for answer in answers:
        assert _answer(answer) == (503, {"detail": {"code": "publications_unavailable", "message": "Try again shortly"}})
        assert answer.headers.get("retry-after") == "5"
    monkeypatch.undo()
    (kept,) = _list(client, "owner", GROUP_BODY).json()["publications"]
    assert kept["revokedAt"] is None


def test_with_publications_off_a_limited_token_gets_the_same_answer_for_any_container(
    client: TestClient, directory: InMemoryPublicationDirectory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Publications.enabled_flag = False
    token = _limited(monkeypatch, client, apps=["kb-hr"])
    for container in ("kb-hr", "kb-other"):
        assert _post(client, token, {**BODY, "containerId": container}).json()["detail"]["code"] == "publications_disabled"

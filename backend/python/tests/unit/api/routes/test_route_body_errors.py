"""Toolsets, skills, teams and KB routes: a body they cannot read is 400, a wrong-typed field 422,
a skill that breaks the format 400, never 500 (API1-P6b). Real routers through a TestClient."""

import json
import logging
from collections.abc import Awaitable, Callable, Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from dependency_injector import providers
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import SkillPermissionError
from app.agent_loop_lib.modules.providers.skills.validator import SkillFormatError
from app.agents.constants.toolset_constants import get_toolset_user_instance_path
from app.api.middlewares.request_log import install_request_logging
from app.api.request_body import CLIENT_LEFT, NOT_JSON, NOT_OBJECT
from app.api.routes import entity, skills
from app.api.routes import toolsets as ts
from app.connectors.sources.localKB.api import kb_router as kb
from app.edition_containers import ConnectorAppContainer
from tests.support.in_memory_config import InMemoryConfigService

ORG, USER = "org-1", "user-1"
NOT_AN_OBJECT = b"[1]"
BAD_UTF8 = b'{"instanceName": "\xff\xfe"}'
BAD_JSON = b'{"name": '
JSON = {"content-type": "application/json"}


def _app(*routers) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def _session_user(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.user = {"userId": USER, "orgId": ORG}
        return await call_next(request)

    container = MagicMock()
    container.logger = MagicMock(return_value=logging.getLogger("api1-p6b"))
    app.container = container
    app.state.graph_provider = AsyncMock()
    for router in routers:
        app.include_router(router)
    return app


def _refused(resp, status, detail) -> None:
    assert (resp.status_code, resp.json()) == (status, {"detail": detail})


# --- toolsets -----------------------------------------------------------------------------------

@pytest.fixture
def toolset_config() -> InMemoryConfigService:
    return InMemoryConfigService()


@pytest.fixture
def toolsets(monkeypatch, toolset_config) -> Iterator[TestClient]:
    config = toolset_config
    container = ConnectorAppContainer()
    container.config_service.override(providers.Object(config))
    container.wire(modules=[ts])
    app = _app(ts.router)
    monkeypatch.setattr(ts, "_check_user_is_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(ts, "_get_oauth_config_by_id", AsyncMock(return_value={"_id": "oc1"}))
    config.values[ts._get_instances_path(ORG)] = [
        {"_id": "i1", "orgId": ORG, "toolsetType": "jira", "instanceName": "Jira", "authType": "API_TOKEN"},
        {"_id": "i2", "orgId": ORG, "toolsetType": "jira", "instanceName": "Jira OAuth", "authType": "OAUTH"},
    ]
    config.values[get_toolset_user_instance_path(ORG, USER, "p1")] = {
        "_id": "p1", "orgId": ORG, "createdBy": USER, "scope": "personal", "toolsetType": "jira",
        "instanceName": "Mine", "authType": "API_TOKEN",
    }
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        container.unwire()


@pytest.mark.parametrize("body,detail", [
    (BAD_JSON, NOT_JSON), (BAD_UTF8, NOT_JSON), (b"", NOT_JSON), (NOT_AN_OBJECT, NOT_OBJECT),
])
def test_toolset_create_with_a_body_it_cannot_read_is_400(toolsets, body, detail) -> None:
    _refused(toolsets.post("/api/v1/toolsets/instances", content=body, headers=JSON), 400, detail)


@pytest.mark.parametrize("field", ["baseUrl", "oauthConfigId", "oauthInstanceName"])
def test_toolset_create_with_a_text_field_of_another_type_is_422(toolsets, monkeypatch, field) -> None:
    monkeypatch.setattr(ts, "_get_registry", MagicMock())
    body = {"instanceName": "Jira 2", "toolsetType": "jira", "authType": "API_TOKEN", field: 5}
    _refused(toolsets.post("/api/v1/toolsets/instances", json=body), 422, f"{field} must be text.")


@pytest.mark.parametrize("path", ["/api/v1/toolsets/instances/i1", "/api/v1/toolsets/instances/p1"])
@pytest.mark.parametrize("name", [5, ["Jira"]])
def test_toolset_update_with_a_name_of_another_type_is_422(toolsets, path, name) -> None:
    _refused(toolsets.put(path, json={"instanceName": name}), 422, "instanceName must be text.")


def test_toolset_update_with_a_null_name_keeps_the_name(toolsets, toolset_config) -> None:
    resp = toolsets.put("/api/v1/toolsets/instances/i1", json={"instanceName": None})
    assert resp.status_code == 200
    (stored,) = [i for i in toolset_config.values[ts._get_instances_path(ORG)] if i["_id"] == "i1"]
    assert stored["instanceName"] == "Jira"


TOOLSET_BODY_ROUTES = [
    ("POST", "/api/v1/toolsets/instances/i1/authenticate"),
    ("PUT", "/api/v1/toolsets/instances/i1/credentials"),
    ("POST", "/api/v1/toolsets/agents/a1/instances/i1/authenticate"),
    ("PUT", "/api/v1/toolsets/agents/a1/instances/i1/credentials"),
    ("PUT", "/api/v1/toolsets/instances/p1"),  # a personal instance: its owner's own update path
]


@pytest.mark.parametrize("method,path", TOOLSET_BODY_ROUTES)
@pytest.mark.parametrize("body,detail", [(BAD_JSON, NOT_JSON), (NOT_AN_OBJECT, NOT_OBJECT)])
def test_toolset_body_route_with_a_body_it_cannot_read_is_400(toolsets, monkeypatch, method, path, body, detail) -> None:
    monkeypatch.setattr(ts, "_require_agent_edit_access", AsyncMock())
    _refused(toolsets.request(method, path, content=body, headers=JSON), 400, detail)


def test_toolset_update_with_a_body_that_is_not_an_object_is_400(toolsets) -> None:
    _refused(toolsets.put("/api/v1/toolsets/instances/i1", content=NOT_AN_OBJECT, headers=JSON), 400, NOT_OBJECT)


@pytest.mark.parametrize("body,status,detail", [
    ({"oauthConfigId": ["oc2"]}, 422, "oauthConfigId must be text."),
    ({"baseUrl": 5}, 422, "baseUrl must be text."),
    ({"authConfig": "secret"}, 400, "authConfig must be an object"),
])
def test_toolset_update_of_an_oauth_instance_with_a_field_of_another_type_is_refused(toolsets, body, status, detail) -> None:
    _refused(toolsets.put("/api/v1/toolsets/instances/i2", json=body), status, detail)


@pytest.mark.parametrize("body,status,detail", [
    ({"authConfig": "secret"}, 400, "authConfig must be an object"),
    ({"baseUrl": 5}, 422, "baseUrl must be text."),
])
def test_toolset_oauth_config_update_with_a_field_of_another_type_is_refused(toolsets, body, status, detail) -> None:
    _refused(toolsets.put("/api/v1/toolsets/oauth-configs/jira/oc1", json=body), status, detail)


# --- skills -------------------------------------------------------------------------------------

@pytest.fixture
def manager() -> MagicMock:
    m = MagicMock()
    m.list_skills = AsyncMock(return_value=[])
    return m


@pytest.fixture
def skills_client(monkeypatch, manager) -> TestClient:
    # No sharing read: the owner check leaves the skill to the (mocked) manager.
    store = MagicMock(
        sharings=AsyncMock(return_value={}), labels=AsyncMock(return_value={}), sharing=AsyncMock(return_value=None),
    )
    ctx = {"graph_provider": AsyncMock(), "store": store, "rights": MagicMock(), "userKey": "k1"}
    monkeypatch.setattr(skills, "_build_manager", AsyncMock(return_value=(manager, ctx)))
    monkeypatch.setattr(skills, "sync_builtin_skills", AsyncMock())
    monkeypatch.setattr(skills, "_reject_if_builtin_skill", AsyncMock())
    monkeypatch.setattr(skills, "current_org_id", lambda: ORG)
    monkeypatch.setattr(skills, "_sharing_names", AsyncMock(return_value=({}, {})))
    monkeypatch.setattr(skills, "_review_standings", AsyncMock(return_value={}))
    app = _app()
    app.include_router(skills.router, prefix="/api/v1/skills")
    app.dependency_overrides[skills._require_skills_enabled] = lambda: None
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("param", ["status", "source"])
def test_list_skills_with_an_unknown_filter_value_is_422(skills_client, manager, param) -> None:
    resp = skills_client.get(f"/api/v1/skills/?{param}=bogus")
    assert resp.status_code == 422
    manager.list_skills.assert_not_awaited()


@pytest.mark.parametrize("query", ["status=active", "source=manual", ""])
def test_list_skills_with_a_known_filter_value_is_200(skills_client, query) -> None:
    assert skills_client.get(f"/api/v1/skills/?{query}").status_code == 200


@pytest.mark.parametrize("query", ["status=", "source=", "status=&source="])
def test_list_skills_with_an_empty_filter_value_lists_unfiltered(skills_client, manager, query) -> None:
    assert skills_client.get(f"/api/v1/skills/?{query}").status_code == 200
    filt = manager.list_skills.await_args.args[0]
    assert (filt.status, filt.source) == (None, None)


_PATCH = ("patch", "/api/v1/skills/s1/body", {"old_string": "a", "new_string": ""})
_DEPRECATE = ("post", "/api/v1/skills/s1/deprecate", {"reason": "old"})


@pytest.mark.parametrize("method,path,body", [_PATCH, _DEPRECATE])
@pytest.mark.parametrize("error,status,detail", [
    (SkillFormatError("The skill body is empty."), 400, "The skill body is empty."),
    (RegistryError("Skill 's1' not found"), 404, "Skill not found."),
    (SkillPermissionError("s1"), 403, "You cannot change this skill."),
    (RegistryError("Skill 's1' is deprecated"), 409, "Skill 's1' is deprecated"),
])
def test_skill_patch_and_deprecate_answer_the_shared_skill_errors(
    skills_client, manager, method, path, body, error, status, detail,
) -> None:
    setattr(manager, method if method == "patch" else "deprecate", AsyncMock(side_effect=error))
    _refused(getattr(skills_client, method)(path, json=body), status, detail)


# --- teams --------------------------------------------------------------------------------------

@pytest.fixture
def entity_client() -> TestClient:
    return TestClient(_app(entity.router), raise_server_exceptions=False)


@pytest.mark.parametrize("method,path", [("post", "/api/v1/entity/team"), ("put", "/api/v1/entity/team/t1")])
@pytest.mark.parametrize("body,detail", [(BAD_JSON, NOT_JSON), (BAD_UTF8, NOT_JSON), (NOT_AN_OBJECT, NOT_OBJECT)])
def test_team_write_with_a_body_it_cannot_read_is_400(entity_client, monkeypatch, method, path, body, detail) -> None:
    monkeypatch.setattr(entity, "get_user_or_503", AsyncMock(return_value={"_key": USER}))
    monkeypatch.setattr(entity, "current_org_id", lambda: ORG)
    monkeypatch.setattr(entity, "_caller_is_an_administrator", AsyncMock(return_value=True))
    monkeypatch.setattr(entity, "_authorize_team_change", AsyncMock())
    _refused(entity_client.request(method.upper(), path, content=body, headers=JSON), 400, detail)


# --- knowledge bases ----------------------------------------------------------------------------

@pytest.fixture
def kb_client() -> TestClient:
    app = _app(kb.kb_router)
    app.dependency_overrides[kb.get_kb_service] = lambda: AsyncMock()
    return TestClient(app, raise_server_exceptions=False)


KB_BODY_ROUTES = [
    ("POST", "/api/v1/kb/"),
    ("PUT", "/api/v1/kb/kb1"),
    ("POST", "/api/v1/kb/kb1/upload"),
    ("POST", "/api/v1/kb/kb1/folder/f1/upload"),
    ("POST", "/api/v1/kb/kb1/folder"),
    ("POST", "/api/v1/kb/kb1/folder/f1/subfolder"),
    ("PUT", "/api/v1/kb/kb1/folder/f1"),
    ("POST", "/api/v1/kb/kb1/permissions"),
    ("PUT", "/api/v1/kb/kb1/permissions"),
    ("DELETE", "/api/v1/kb/kb1/permissions"),
    ("PUT", "/api/v1/kb/record/r1"),
    ("DELETE", "/api/v1/kb/kb1/records"),
    ("DELETE", "/api/v1/kb/kb1/folder/f1/records"),
    ("PUT", "/api/v1/kb/kb1/record/r1/move"),
]


@pytest.mark.parametrize("method,path", KB_BODY_ROUTES)
@pytest.mark.parametrize("body,detail", [(BAD_JSON, NOT_JSON), (NOT_AN_OBJECT, NOT_OBJECT)])
def test_kb_write_with_a_body_it_cannot_read_is_400(kb_client, method, path, body, detail) -> None:
    _refused(kb_client.request(method, path, content=body, headers=JSON), 400, detail)


async def test_kb_write_whose_client_left_before_the_body_ended_is_a_400_logged_at_info(caplog) -> None:
    """Before, the route's catch-all answered 500 and logged the disconnect at ERROR with a traceback."""
    app = _app(kb.kb_router)
    app.dependency_overrides[kb.get_kb_service] = lambda: AsyncMock()
    install_request_logging(app)
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/api/v1/kb/", "raw_path": b"/api/v1/kb/", "query_string": b"", "root_path": "",
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
        "client": ("testclient", 50000), "server": ("testserver", 80),
    }
    caplog.set_level(logging.INFO)
    await app(scope, receive, send)

    start, body = sent[0], b"".join(m.get("body", b"") for m in sent[1:])
    assert (start["status"], json.loads(body)) == (400, {"detail": CLIENT_LEFT})
    assert [r.levelno for r in caplog.records if r.getMessage() == "http.request.end"] == [logging.INFO]
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

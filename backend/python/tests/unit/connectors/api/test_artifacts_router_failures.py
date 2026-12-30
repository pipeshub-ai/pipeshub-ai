"""A graph failure behind the gallery routes must surface as 5xx.

An empty 200 reads as "No artifacts yet" in the UI and a 404 reads as "gone",
so neither may stand in for a store or query error.
"""

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.connectors.api.artifacts_router import (
    artifacts_router,
    get_blob_store,
    get_graph_provider,
)
from app.models.entities import ArtifactType
from app.modules.authz.chat_content_access import NoChatContentAccess
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.registry import ArtifactRegistryService
from app.services.janitor.node_call import NodeCallError
from app.utils.user_messages import DATABASE_UNREACHABLE
from tests.support.shared_chats import SharedChats
from tests.unit.services.artifact_registry.fakes import FakeBlobStore, FakeGraphProvider


@pytest.fixture
def graph():
    g = AsyncMock()
    g.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key", "id": "user-key"})
    return g


@pytest.fixture
def client(graph):
    app = FastAPI()

    @app.middleware("http")
    async def _session_user(request: Request, call_next):
        request.state.user = {"userId": "auth-user", "orgId": "org-1"}
        return await call_next(request)

    app.include_router(artifacts_router)
    app.dependency_overrides[get_graph_provider] = lambda: graph
    return TestClient(app, raise_server_exceptions=False)


def test_a_failed_listing_is_a_server_error_not_an_empty_page(client, graph):
    graph.list_accessible_artifacts = AsyncMock(side_effect=RuntimeError("graph down"))
    response = client.get("/api/v1/artifacts")
    assert response.status_code == 500
    assert "graph down" not in response.text


def test_a_failed_detail_read_is_a_server_error_not_a_404(client, graph):
    graph.get_artifact_detail = AsyncMock(side_effect=RuntimeError("graph down"))
    response = client.get("/api/v1/artifacts/art-1")
    assert response.status_code == 500
    assert "graph down" not in response.text


def test_a_failed_versions_read_is_a_server_error_not_a_404(client, graph):
    graph.get_artifact_detail = AsyncMock(side_effect=RuntimeError("graph down"))
    response = client.get("/api/v1/artifacts/art-1/versions")
    assert response.status_code == 500


def test_an_artifact_the_caller_cannot_see_is_still_a_404(client, graph):
    graph.get_artifact_detail = AsyncMock(return_value=None)
    response = client.get("/api/v1/artifacts/art-1")
    assert response.status_code == 404


def test_an_empty_gallery_is_still_a_200(client, graph):
    graph.list_accessible_artifacts = AsyncMock(return_value=([], {"mine": 0, "shared": 0}))
    response = client.get("/api/v1/artifacts")
    assert response.status_code == 200
    assert response.json()["items"] == []


@pytest.mark.parametrize("failure", [
    # An API service from before the route answers 404.
    pytest.param(NodeCallError("Node answered 404"), id="no such route"),
    pytest.param(NodeCallError("Node answered 500"), id="failed"),
    pytest.param(NodeCallError("the service token secret is not available"), id="no secret"),
    pytest.param(TimeoutError(), id="too slow"),
])
@pytest.mark.parametrize("path", ["/api/v1/artifacts", "/api/v1/artifacts/art-1", "/api/v1/artifacts/art-1/versions"])
def test_a_chat_file_whose_chat_could_not_be_checked_is_a_503(
    client: TestClient, graph: AsyncMock, monkeypatch: pytest.MonkeyPatch, path: str, failure: Exception,
) -> None:
    monkeypatch.setattr("app.services.artifact_registry.gallery.get_chat_content_access", NoChatContentAccess)
    SharedChats(monkeypatch).failure = failure
    row = {"id": "art-1", "version": 1, "artifactDoc": {"artifactType": "IMAGE"}, "permission": {"role": "READER"}}
    graph.list_accessible_artifacts = AsyncMock(return_value=([row], {"mine": 0, "shared": 1}))
    graph.get_artifact_detail = AsyncMock(return_value=row)
    graph.get_edges_to_node = AsyncMock(return_value=[
        {"from_id": "owner-key", "from_collection": "users", "role": "OWNER"},
        {"from_id": "user-key", "from_collection": "users", "role": "READER"},
    ])
    graph.get_nodes_by_field_in = AsyncMock(side_effect=lambda _collection, _field, ids, **_: [
        {"id": i, "userId": f"u-{i}"} for i in ids
    ])
    graph.get_user_team_roles = AsyncMock(return_value=[])

    response = client.get(path)

    assert response.status_code == 503
    assert response.json() == {"detail": DATABASE_UNREACHABLE}
    assert response.headers["Retry-After"] == "5"


@pytest.mark.parametrize("read", ["get_user_by_user_id", "get_document"])
@pytest.mark.parametrize("route", ["share", "unshare", "delete", "delete the files of a chat"])
async def test_a_read_that_fails_before_a_file_is_changed_is_a_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str, read: str,
) -> None:
    """The user or the file's record cannot be read for a moment: neither "not found" nor done, and nothing changes."""
    world, blob = FakeGraphProvider(), FakeBlobStore()
    world.add_user("auth-user", key="user-key")
    made = await ArtifactRegistryService(world, blob).register(
        actor=Actor(org_id="org-1", user_id="auth-user"), name="a.pdf", artifact_type=ArtifactType.OTHER,
        mime_type="application/pdf", content=b"x", conversation_id="conv-1",
    )
    client.app.dependency_overrides |= {get_graph_provider: lambda: world, get_blob_store: lambda: blob}
    method, path, body = {
        "share": ("POST", f"{made.artifact_id}/permissions", {"userIds": ["u-2"]}),
        "unshare": ("DELETE", f"{made.artifact_id}/permissions", {"userIds": ["u-2"]}),
        "delete": ("DELETE", made.artifact_id, None),
        "delete the files of a chat": ("DELETE", "conversations/conv-1", None),
    }[route]

    async def away(*_: object, raise_on_error: bool = False, **__: object) -> None:
        if raise_on_error:
            raise ConnectionError("graph down")

    with monkeypatch.context() as down:
        down.setattr(world, read, away)
        response = client.request(method, f"/api/v1/artifacts/{path}", json=body)
    assert (response.status_code, response.headers.get("Retry-After")) == (503, "5")
    assert response.json() == {"detail": DATABASE_UNREACHABLE}
    assert made.artifact_id in world.nodes["records"] and made.artifact_id in world.nodes["artifacts"]

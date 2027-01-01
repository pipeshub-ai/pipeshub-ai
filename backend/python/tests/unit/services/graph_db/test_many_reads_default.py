"""The reads about many records on a store that has no statement for them: the interface asks the store's own reads of one.
Who may open a file must come out as it does for one, and a read that fails must open nothing."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.authz.shared_chat_files import closed_chat_files
from app.services.artifact_registry.gallery import ArtifactGalleryService
from app.services.artifact_registry.models import Actor
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from tests.support.shared_chats import SharedChats

ORG, READER = "org-1", "k-reader"
GRANTS = {
    "given": [("k-owner", "OWNER"), (READER, "READER")],
    "chat closed": [("k-owner", "OWNER"), (READER, "READER")],
    "no owner": [(READER, "READER")],
    "own": [(READER, "OWNER")],
    "another's": [("k-owner", "OWNER")],
}
OPEN = ["given", "own"]


class Store:
    """ArangoDB below its provider: the edges onto a record and the row of one artifact, each asked for by itself."""

    def __init__(self) -> None:
        self.fails: str | None = None
        self.asked: list[tuple[str, str]] = []

    async def execute_aql(self, query: str, bind_vars: dict[str, Any], **_: object) -> list[dict[str, Any]]:
        grants = "node_id" in bind_vars
        record_id = bind_vars["node_id"].removeprefix("records/") if grants else bind_vars["artifact_id"]
        self.asked.append(("grants" if grants else "row", record_id))
        if self.fails == record_id:
            raise ConnectionError("store down")
        edges = GRANTS.get(record_id, [])
        if grants:
            return [{"_from": f"users/{key}", "_to": f"records/{record_id}", "role": role, "type": "USER"} for key, role in edges]
        return [{"id": record_id, "permission": {"role": role}} for key, role in edges if bind_vars["user_from"] == f"users/{key}"]


@pytest.fixture
def store() -> Store:
    return Store()


@pytest.fixture
def graph(store: Store, monkeypatch: pytest.MonkeyPatch) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(logger=MagicMock(), config_service=None)
    provider.http_client = store
    people = {"k-owner": "u-owner", READER: "u-reader"}

    async def by_field(collection: str, _field: str, ids: list[str], **_: object) -> list[dict[str, Any]]:
        return [{"id": key, "userId": people[key]} for key in ids if key in people] if collection == "users" else []

    monkeypatch.setattr(provider, "get_nodes_by_field_in", by_field)
    monkeypatch.setattr(provider, "get_user_team_roles", AsyncMock(return_value=[]))
    return provider


@pytest.fixture
def chats(monkeypatch: pytest.MonkeyPatch) -> SharedChats:
    """A chat opens every file, also the one whose owner nothing names, except the one."""
    stand_in = SharedChats(monkeypatch)
    stand_in.opens = {(ORG, "u-reader", name) for name in GRANTS if name != "chat closed"}
    return stand_in


@pytest.fixture
def gallery(graph: ArangoHTTPProvider, monkeypatch: pytest.MonkeyPatch) -> ArtifactGalleryService:
    service = ArtifactGalleryService(graph)

    async def shown(_actor: Actor, asked: dict[str, dict | None], **_: object) -> dict[str, dict]:
        return {artifact_id: row for artifact_id, row in asked.items() if row}

    monkeypatch.setattr(service, "_resolve_user_key", AsyncMock(return_value=READER))
    monkeypatch.setattr(service, "_opened_among", shown)
    return service


async def _open_among(gallery: ArtifactGalleryService) -> list[str]:
    return [row["id"] for row in await gallery.open_among(Actor(org_id=ORG, user_id="u-reader"), [*GRANTS, "never there", "given"])]


async def test_many_are_decided_as_each_alone(graph: ArangoHTTPProvider, gallery: ArtifactGalleryService, store: Store, chats: SharedChats) -> None:
    among_many = await closed_chat_files(graph, READER, ORG, GRANTS, ask_about_all=True)
    assert among_many.closed == {"chat closed", "no owner"}
    for name in GRANTS:
        assert (name in (await closed_chat_files(graph, READER, ORG, [name])).closed) is (name in among_many.closed)
    store.asked.clear()
    assert await _open_among(gallery) == OPEN
    assert store.asked == [
        *(("grants", name) for name in (*GRANTS, "never there")),
        *(("row", name) for name in ("given", "own", "another's", "never there")),
    ]


@pytest.mark.parametrize("failing", [*GRANTS, "never there"])
async def test_a_read_that_fails_opens_nothing(
    graph: ArangoHTTPProvider, gallery: ArtifactGalleryService, store: Store, chats: SharedChats, failing: str,
) -> None:
    store.fails = failing
    with pytest.raises(ConnectionError):
        await graph.get_record_grants([*GRANTS, "never there"])
    with pytest.raises(ConnectionError):
        await graph.get_artifact_details(READER, ORG, [*GRANTS, "never there"])
    with pytest.raises(PermissionVerificationUnavailableError):
        await _open_among(gallery)

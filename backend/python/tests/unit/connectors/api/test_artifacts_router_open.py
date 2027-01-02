"""Which of many artifacts a person can open: one question of the Node API, with the person's own token, for the files they pinned.
It answers as the route for one artifact does, for each kind of artifact and reader."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.connectors.api.artifacts_router import (
    MAX_PINNED_ASKED,
    artifacts_router,
    get_graph_provider,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.authz.chat_content_access import NoChatContentAccess
from app.modules.authz.shared_chat_files import closed_chat_files
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.services.janitor.node_call import NodeCallError
from tests.support.shared_chats import SharedChats

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import Response

PATH = "/api/v1/artifacts/open"


def _row(artifact_id: str, role: str = "OWNER", **doc: object) -> dict:
    return {
        "id": artifact_id, "recordName": artifact_id, "version": 1, "permission": {"role": role},
        "artifactDoc": {"name": f"{artifact_id}.png", "artifactType": "IMAGE", "mimeType": "image/png", **doc},
    }


ROWS = {
    "mine": _row("mine"),
    "given": _row("given", "READER"),
    "tool": _row("tool", artifactType="TOOL_RESULT"),
    "draft": _row("draft", isTemporary=True),
    "hidden": _row("hidden", visibility="STAGING"),
}


def _hold(graph: AsyncMock, rows: dict[str, dict]) -> None:
    """The store has these artifacts for the reader."""
    graph.get_artifact_detail = AsyncMock(side_effect=lambda _user, _org, artifact_id: rows.get(artifact_id))
    graph.get_artifact_details = AsyncMock(side_effect=lambda _user, _org, ids: [rows[i] for i in ids if i in rows])


def _grant(graph: AsyncMock, edges: dict[str, list[dict]]) -> None:
    """The store has these permission edges, by record."""
    graph.get_edges_to_node = AsyncMock(side_effect=lambda node, *_a, **_k: edges.get(node.split("/")[1], []))
    graph.get_record_grants = AsyncMock(side_effect=lambda ids, *_a: {i: edges[i] for i in ids if i in edges})


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr("app.services.artifact_registry.gallery.get_chat_content_access", NoChatContentAccess)
    SharedChats(monkeypatch)
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key", "id": "user-key"})
    _hold(graph, ROWS)
    graph.get_document = AsyncMock(return_value=None)
    graph.get_nodes_by_field_in = AsyncMock(return_value=[])
    graph.get_typed_records_batch = AsyncMock(return_value={})
    graph.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset()))
    _grant(graph, {})
    return graph


@pytest.fixture
def client(graph: AsyncMock) -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def _session_user(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.user = {"userId": "auth-user", "orgId": "org-1"}
        return await call_next(request)

    app.include_router(artifacts_router)
    app.dependency_overrides[get_graph_provider] = lambda: graph
    return TestClient(app, raise_server_exceptions=False)


def test_answers_for_each_as_the_route_for_one_does(client: TestClient) -> None:
    asked = [*ROWS, "never"]
    answer = client.post(PATH, json={"artifactIds": [*asked, "mine"]})
    assert answer.status_code == 200
    one_by_one = [a for a in asked if client.get(f"/api/v1/artifacts/{a}").status_code == 200]
    assert "mine" in one_by_one
    assert [item["artifactId"] for item in answer.json()["open"]] == one_by_one
    assert answer.json()["open"][0] == {"artifactId": "mine", "name": "mine.png", "artifactType": "IMAGE", "mimeType": "image/png"}
    # nothing is said of the others
    assert set(answer.json()) == {"open"}


@pytest.fixture
def sources_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the files were made from is open to the reader."""
    monkeypatch.setattr("app.services.artifact_registry.gallery.withheld_versions", AsyncMock(return_value={}))


def _held_through_chats(graph: AsyncMock, *files: str) -> None:
    """These are files of somebody else's chats, which the reader was given with the chat."""
    chat_edges = [
        {"from_id": "owner-key", "from_collection": "users", "role": "OWNER"},
        {"from_id": "user-key", "from_collection": "users", "role": "READER"},
    ]
    _grant(graph, dict.fromkeys(files, chat_edges))
    graph.get_nodes_by_field_in = AsyncMock(side_effect=lambda collection, _field, ids, **_: [{"id": i, "userId": f"u-{i}"} for i in ids if collection == "users"])
    graph.get_user_team_roles = AsyncMock(return_value=[])


def test_node_is_asked_once_about_all_of_them_whatever_they_are(client: TestClient, graph: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    chats = SharedChats(monkeypatch)
    asked = [*ROWS, "never"]
    for held in ((), ("given",), ("given", "never", "tool")):
        chats.asked.clear()
        _held_through_chats(graph, *held)
        assert client.post(PATH, json={"artifactIds": asked}).status_code == 200
        assert [sorted(file["recordId"] for file in question["files"]) for question in chats.asked] == [sorted(asked)]
        assert {question["readerId"] for question in chats.asked} == {"u-user-key"}


@pytest.mark.asyncio
async def test_asking_node_about_all_changes_no_answer(graph: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    SharedChats(monkeypatch).undecided = {"given", "mine"}
    _held_through_chats(graph, "given", "tool")
    ids = ["mine", "given", "tool"]
    plain = await closed_chat_files(graph, "user-key", "org-1", ids)
    assert plain == ({"given", "tool"}, {"given"})
    assert await closed_chat_files(graph, "user-key", "org-1", ids, ask_about_all=True) == plain


@pytest.mark.usefixtures("sources_open")
@pytest.mark.parametrize("node", ["closes it", "could not decide it", "is down"])
def test_a_closed_file_and_a_missing_one_get_one_answer(client: TestClient, graph: AsyncMock, monkeypatch: pytest.MonkeyPatch, node: str) -> None:
    chats = SharedChats(monkeypatch)
    if node == "could not decide it":
        chats.undecided = {"given", "mine"}
    if node == "is down":
        chats.failure = NodeCallError("Node answered 500")
    said = []
    for closed in (True, False):
        _held_through_chats(graph, *(["given"] if closed else []))
        there = ROWS if closed else {name: row for name, row in ROWS.items() if name != "given"}
        _hold(graph, there)
        answer = client.post(PATH, json={"artifactIds": ["mine", "given"]})
        said.append((answer.status_code, answer.json()))
    assert said[0] == said[1]
    assert said[0][0] == (503 if node == "is down" else 200)
    if node != "is down":
        assert [item["artifactId"] for item in said[0][1]["open"]] == ["mine"]


@pytest.mark.usefixtures("sources_open")
@pytest.mark.parametrize(("owner", "opens"), [
    pytest.param([], False, id="no owner's edge"),
    pytest.param([("removed-key", "OWNER")], False, id="the owner's account is gone"),
    pytest.param([("owner-key", "READER"), ("owner-key", "OWNER")], False, id="an owner with two edges, a chat's first"),
    pytest.param([("user-key", "OWNER")], True, id="the reader's own beside the chat's"),
])
def test_a_chat_of_the_readers_own_that_names_a_file_opens_it_to_nobody(
    client: TestClient, graph: AsyncMock, monkeypatch: pytest.MonkeyPatch, owner: list[tuple[str, str]], opens: bool,
) -> None:
    """The chat that gave them the file was taken away. Node holds it only for the reader, whose own message names its id."""
    chats = SharedChats(monkeypatch)
    chats.opens, chats.held_for = {("org-1", "u-user-key", "given")}, {"given": "u-user-key"}
    _held_through_chats(graph)
    people = graph.get_nodes_by_field_in.side_effect
    graph.get_nodes_by_field_in = AsyncMock(side_effect=lambda collection, field, ids, **more: people(
        collection, field, [i for i in ids if i != "removed-key"], **more))
    _grant(graph, {"given": [{"from_id": key, "from_collection": "users", "role": role} for key, role in [*owner, ("user-key", "READER")]]})
    among_many = client.post(PATH, json={"artifactIds": ["mine", "given"]})
    assert among_many.status_code == 200
    assert [item["artifactId"] for item in among_many.json()["open"]] == (["mine", "given"] if opens else ["mine"])
    assert client.get("/api/v1/artifacts/given").status_code == (200 if opens else 404)


@pytest.mark.usefixtures("sources_open")
def test_a_file_of_a_chat_that_opens_it_is_open(client: TestClient, graph: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    SharedChats(monkeypatch).opens = {("org-1", "u-user-key", "given")}
    _held_through_chats(graph, "given")
    assert [item["artifactId"] for item in client.post(PATH, json={"artifactIds": ["given"]}).json()["open"]] == ["given"]


@pytest.mark.parametrize("n", [1, 40])
def test_the_work_is_the_same_for_a_closed_file_and_a_missing_one_and_for_one_and_for_many(
    client: TestClient, graph: AsyncMock, monkeypatch: pytest.MonkeyPatch, n: int,
) -> None:
    """Every read and the question to Node, and what each asks for, up to the answer.
    Only the files' own rows, and what they were made from, are not asked for once a file is known to be closed: a missing one has
    none to send either. And the record that a file was made from is asked about beside the files."""
    chats = SharedChats(monkeypatch)
    hidden = [f"h{i}" for i in range(n)]
    edge = {"from_collection": "users", "role": "READER"}
    made_from_a_closed_record = "given, but made from a record they cannot open"
    fates = {
        "never there, or deleted": ({}, {}),
        "of a chat that was taken from the reader": ({i: _row(i, "READER") for i in hidden}, {i: [{**edge, "from_id": "user-key"}] for i in hidden}),
        "somebody else's": ({}, {i: [{**edge, "from_id": "other-key"}] for i in hidden}),
        made_from_a_closed_record: ({i: _row(i, "READER") for i in hidden}, {}),
    }
    provenance = [{"version": 1, "sourceRecordIds": ["closed-record"]}]
    work = {}
    for fate, (rows, edges) in fates.items():
        _hold(graph, {**ROWS, **rows})
        _held_through_chats(graph)
        _grant(graph, edges)
        graph.get_document = AsyncMock(side_effect=lambda i, _collection, there=edges: {"id": i, "recordType": "ARTIFACT", "orgId": "org-1"} if i in there else None)
        users = graph.get_nodes_by_field_in.side_effect
        graph.get_nodes_by_field_in = AsyncMock(side_effect=lambda collection, field, ids, there=rows, users=users, **more: (
            [{"id": i, "provenance": provenance} for i in ids if i in there] if collection == "artifacts" else users(collection, field, ids, **more)))
        records = {"closed-record": {"id": "closed-record", "org_id": "org-1"}} if fate == made_from_a_closed_record else {}
        graph.get_typed_records_batch = AsyncMock(side_effect=lambda ids, there=records, **_: {i: there[i] for i in ids if i in there})
        graph.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset()))
        chats.asked.clear()
        graph.reset_mock()
        assert client.post(PATH, json={"artifactIds": hidden}).json() == {"open": []}
        asked = [(call[0], str([sorted(a) if isinstance(a, list | tuple | set) else a for a in call[1]])) for call in graph.method_calls]
        rows_of = graph.get_artifact_details.await_args.args[2]
        assert sorted(rows_of) == ([] if rows and edges else sorted(hidden)), fate
        beside = [f"no record {i}" for i in range(n + 1)]
        made_from = [ids for collection, _field, ids in (call.args for call in graph.get_nodes_by_field_in.await_args_list)
                     if collection == "artifacts" and beside[0] in ids]
        assert made_from == [[*(hidden if fate == made_from_a_closed_record else []), *beside]], fate
        work[fate] = [
            (name, "" if name == "get_artifact_details" or (what.startswith("['artifacts'") and beside[0] in what) else what.replace("'closed-record', ", ""))
            for name, what in asked
        ], len(chats.asked)
    first, *others = work.values()
    assert all(other == first for other in others), work
    assert len(first[0]) <= 12, "no read is made for each file"


def test_an_outage_that_hides_a_file_is_no_answer(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.artifact_registry.gallery.withheld_versions", AsyncMock(side_effect=PermissionVerificationUnavailableError))
    assert client.post(PATH, json={"artifactIds": ["mine", "given"]}).status_code == 503


def test_a_reader_who_cannot_be_found_has_not_only_closed_files(client: TestClient, graph: AsyncMock) -> None:
    graph.get_user_by_user_id = AsyncMock(return_value=None)
    assert client.post(PATH, json={"artifactIds": ["mine"]}).status_code != 200


def test_a_failed_read_of_the_store_is_no_answer(client: TestClient, graph: AsyncMock) -> None:
    graph.get_artifact_details = AsyncMock(side_effect=RuntimeError("graph down"))
    answer = client.post(PATH, json={"artifactIds": ["mine"]})
    assert answer.status_code == 500
    assert "graph down" not in answer.text


def test_looks_the_person_up_as_often_for_many_files_as_for_one_and_also_for_none(client: TestClient, graph: AsyncMock) -> None:
    assert client.post(PATH, json={"artifactIds": []}).json() == {"open": []}
    assert graph.get_user_by_user_id.await_count == 1
    for asked in (["never"], ["mine"], [*ROWS, "never"]):
        graph.get_user_by_user_id.reset_mock()
        client.post(PATH, json={"artifactIds": asked})
        assert graph.get_user_by_user_id.await_count == 2, "once here, once in the check of the sources"


@pytest.mark.parametrize("body", [
    {}, {"artifactIds": "mine"}, {"artifactIds": [""]}, {"artifactIds": [1]}, {"artifactIds": ["x" * 129]},
    {"artifactIds": ["mine"], "userId": "somebody"}, {"artifactIds": [f"a{i}" for i in range(MAX_PINNED_ASKED + 1)]},
])
def test_a_body_that_is_no_list_of_ids_is_refused(client: TestClient, graph: AsyncMock, body: dict) -> None:
    assert client.post(PATH, json=body).status_code == 422
    assert not graph.get_artifact_details.await_count

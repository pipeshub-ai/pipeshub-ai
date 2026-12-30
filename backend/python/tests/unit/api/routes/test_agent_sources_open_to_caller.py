"""What a save adds to an agent's knowledge must be open to the caller: a source, folder or record they cannot open is
refused in the words of one that does not exist, whatever kind it is and whether or not the agent is a service agent."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from tests.support.agent_routes import (
    AGENTS,
    PERMISSION,
    USERS_COLL,
    InMemoryGraph,
    as_user,
    make_client,
    user_key,
)
from tests.support.edition_defaults import (
    NEW_SERVICE_AGENT,
    REMOVED_SERVICE_ACCOUNT_ANSWER,
    add_service_agent_accounts,
    service_agent_caller,  # noqa: F401 - a fixture, used by name
)

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

pytestmark = pytest.mark.usefixtures("service_agent_caller")

SERVICE_AGENT = [{}, NEW_SERVICE_AGENT]
# What the service agent rule says of a collection somebody else owns, and of an id it does not find.
TELLS_THEM_APART = ("someone else owns", "were not found in your organization")


@pytest.fixture
def graph() -> InMemoryGraph:
    g = InMemoryGraph()
    add_service_agent_accounts(g)
    for key, kind, scope, owner, limit in (
        ("kb-bob", "KB", "personal", "u-bob", None),
        ("drive-bob", "DRIVE", "personal", "u-bob", None),
        ("drive-limited", "DRIVE", "team", "u-bob", "CREATOR"),
        ("drive-team", "DRIVE", "team", "u-bob", None),
        ("feed", "Custom Source", "team", "u-bob", None),  # alice's door to it is closed
    ):
        g.add_node("apps", {"_key": key, "name": f"{key} name", "type": kind, "scope": scope, "orgId": "org-1",
                            "createdBy": owner, "accessLimit": limit})
    g.add_node("apps", {"_key": "their-drive", "name": "their-drive name", "type": "DRIVE", "scope": "team",
                        "orgId": "org-2", "createdBy": "u-eve", "accessLimit": None})
    g.add_agent("private", "alice")
    g.add_agent("sa", "alice", share_with_org=True, isServiceAccount=True)
    g.add_agent("sa-bound", "alice", share_with_org=True, isServiceAccount=True, serviceAccountUserId="u-svc")
    return g


@pytest.fixture
def client(graph: InMemoryGraph) -> TestClient:
    return make_client(graph)[0]


def _create(client: TestClient, knowledge: list[dict[str, Any]], **fields: Any) -> tuple[int, str]:  # noqa: ANN401 - any agent field
    response = client.post("/api/v1/agent/create", headers=as_user("alice"),
                           json={"name": "Mine", "knowledge": knowledge, **fields})
    return response.status_code, str(response.json().get("detail"))


def _update(
    client: TestClient, agent: str, knowledge: list[dict[str, Any]], user: str = "alice", **fields: Any,  # noqa: ANN401 - any agent field
) -> tuple[int, str]:
    response = client.put(f"/api/v1/agent/{agent}", headers=as_user(user), json={"knowledge": knowledge, **fields})
    return response.status_code, str(response.json().get("detail"))


def _attach(graph: InMemoryGraph, agent: str, source: str, filters: str = "{}") -> None:
    graph.add_node("agentKnowledge", {"_key": f"k-{agent}-{source}", "connectorId": source, "filters": filters})
    graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/{agent}", "_to": f"agentKnowledge/k-{agent}-{source}"})


def _share_with_alice(graph: InMemoryGraph, source: str) -> None:
    graph.add_edge(PERMISSION, {"_from": f"{USERS_COLL}/{user_key('alice')}", "_to": f"apps/{source}", "type": "USER", "role": "READER"})


@pytest.mark.parametrize("fields", SERVICE_AGENT, ids=["agent", "service agent"])
@pytest.mark.parametrize("source", ["kb-bob", "drive-bob", "drive-limited", "feed", "their-drive"])
def test_create_answers_a_source_the_caller_cannot_open_as_a_missing_one(client, graph, source, fields) -> None:
    status, detail = _create(client, [{"connectorId": source}], **fields)
    missing_status, missing_detail = _create(client, [{"connectorId": "made-up"}], **fields)

    assert (status, missing_status) == (400, 400)
    assert detail.replace(source, "<id>") == missing_detail.replace("made-up", "<id>")
    assert not any(text in answer for text in TELLS_THEM_APART for answer in (detail, missing_detail))
    assert not graph.calls_to("begin_transaction")


@pytest.mark.parametrize(
    ("agent", "fields"),
    [("private", {}), ("private", {"isServiceAccount": True}), ("sa", {}), ("sa", {"isServiceAccount": True}), ("sa-bound", {})],
    ids=["agent", "becomes a service agent", "unbound service agent", "unbound service agent, said again", "bound service agent"],
)
@pytest.mark.parametrize("source", ["kb-bob", "drive-bob", "drive-limited", "feed", "their-drive"])
def test_update_answers_a_source_the_caller_cannot_open_as_a_missing_one(client, graph, source, agent, fields) -> None:
    status, detail = _update(client, agent, [{"connectorId": source}], **fields)
    missing_status, missing_detail = _update(client, agent, [{"connectorId": "made-up"}], **fields)

    assert (status, missing_status) == (400, 400)
    assert detail.replace(source, "<id>") == missing_detail.replace("made-up", "<id>")
    assert not any(text in answer for text in TELLS_THEM_APART for answer in (detail, missing_detail))
    assert not graph.calls_to("update_agent")


@pytest.mark.parametrize(("agent", "fields"), [("private", {}), ("sa", NEW_SERVICE_AGENT)], ids=["agent", "service agent"])
@pytest.mark.parametrize("key", ["records", "recordGroups"])
def test_a_folder_or_record_the_caller_cannot_open_is_refused_as_a_missing_one(client, graph, key, agent, fields) -> None:
    graph.let_open("alice", "open-item")
    graph.let_open("bob", "bobs-item")

    def limited_to(*ids: str) -> list[dict[str, Any]]:
        return [{"connectorId": "drive-team", "filters": {key: list(ids)}}]

    refused = {i: (400, f"Invalid request: Folder(s) or item(s) not found: {i}.") for i in ("bobs-item", "made-up")}
    assert {i: _create(client, limited_to("open-item", i), **fields) for i in refused} == refused
    assert {i: _update(client, agent, limited_to("open-item", i)) for i in refused} == refused
    assert _create(client, limited_to("open-item"), **fields)[0] == 200


def test_a_shared_collection_and_a_team_connector_are_accepted(client, graph) -> None:
    _share_with_alice(graph, "kb-bob")
    assert _create(client, [{"connectorId": "kb-bob"}, {"connectorId": "drive-team"}])[0] == 200


def test_an_editor_keeps_what_the_agent_already_has(client, graph) -> None:
    _attach(graph, "private", "kb-bob")
    _attach(graph, "private", "drive-team", '{"records": ["bobs-item"]}')
    kept = [{"connectorId": "kb-bob"}, {"connectorId": "drive-team", "filters": {"records": ["bobs-item"]}}]

    assert _update(client, "private", kept)[0] == 200
    status, detail = _update(client, "private", [*kept, {"connectorId": "drive-bob"}])
    assert (status, detail) == (400, "Invalid request: Knowledge source(s) not found: drive-bob.")


def test_an_editor_who_does_not_own_the_agent_is_checked_as_themselves(client, graph) -> None:
    graph.add_agent("shared", "alice")
    graph.add_edge(PERMISSION, {"_from": f"{USERS_COLL}/{user_key('bob')}", "_to": f"{AGENTS}/shared", "type": "USER", "role": "WRITER"})
    graph.let_open("alice", "alices-item")

    status, _ = _update(client, "shared", [{"connectorId": "drive-team", "filters": {"records": ["alices-item"]}}], user="bob")

    assert status == 400


@pytest.mark.parametrize("read", ["get_org_apps", "check_access", "get_user_connector_instances"])
def test_access_that_cannot_be_read_refuses_the_save_as_an_outage(client, graph, read) -> None:
    _share_with_alice(graph, "kb-bob")
    graph.fail(read)

    status, detail = _create(client, [{"connectorId": "kb-bob"}, {"connectorId": "drive-limited"}])

    assert status == 503
    assert "couldn't be checked" in detail
    assert not graph.calls_to("begin_transaction")


def test_a_save_that_adds_nothing_reads_nothing_to_check_it(client, graph) -> None:
    _attach(graph, "private", "kb-bob")
    _attach(graph, "private", "drive-team", '{"records": ["bobs-item"]}')
    kept = [{"connectorId": "kb-bob"}, {"connectorId": "drive-team", "filters": {"records": ["bobs-item"]}}]
    reads = ("get_org_apps", "check_access", "get_user_connector_instances")
    for read in reads:
        graph.fail(read)

    assert _create(client, [])[0] == 200
    assert _update(client, "private", kept)[0] == 200
    assert _update(client, "private", [])[0] == 200
    assert [read for read in reads if graph.calls_to(read)] == []


CLOSED = ["gone", "kb-bob", "drive-bob", "drive-limited", "feed", "their-drive"]


def test_every_source_the_caller_cannot_open_is_looked_up_the_same_way(client, graph) -> None:
    lookups = set()
    for source in CLOSED:
        before = len(graph.calls)
        assert _update(client, "private", [{"connectorId": source}])[0] == 400
        lookups.add(repr([(method, args) for method, args, _ in graph.calls[before:]]).replace(source, "<id>"))
    assert len(lookups) == 1


@pytest.mark.parametrize("agent", ["private", "sa", "sa-bound"])
def test_a_save_answers_the_same_for_every_source_on_the_agent_the_caller_cannot_open(client, graph, agent) -> None:
    """Gone, a closed collection, a closed personal connector or a closed limited one: kept, as on any other agent."""
    answers = set()
    for source in CLOSED:
        graph.add_agent(f"{agent}-{source}", "alice", **{
            k: v for k, v in graph.nodes[AGENTS][agent].items() if k in ("isServiceAccount", "serviceAccountUserId")
        })
        _attach(graph, f"{agent}-{source}", source)
        answers.add(_update(client, f"{agent}-{source}", [{"connectorId": source}, {"connectorId": "drive-team"}]))
    assert {status for status, _ in answers} == {200}
    assert len(answers) == 1


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
@pytest.mark.parametrize("resent", [False, True], ids=["knowledge left out", "knowledge sent"])
def test_making_a_service_agent_answers_the_same_for_every_source_the_caller_cannot_open(client, graph, bound, resent) -> None:
    answers = set()
    for source in CLOSED:
        graph.add_agent(f"plain-{source}", "alice", serviceAccountUserId="u-svc" if bound else None)
        _attach(graph, f"plain-{source}", source)
        body: dict[str, Any] = dict(NEW_SERVICE_AGENT)
        if resent:
            body["knowledge"] = [{"connectorId": source}]
        response = client.put(f"/api/v1/agent/plain-{source}", headers=as_user("alice"), json=body)
        answers.add((response.status_code, str(response.json().get("detail"))))
    assert len(answers) == 1
    ((status, detail),) = answers
    assert status == 400
    assert not any(text in detail for text in TELLS_THEM_APART)
    assert not graph.calls_to("update_agent")


def test_a_source_the_caller_can_open_keeps_its_own_reason(client, graph) -> None:
    _share_with_alice(graph, "kb-bob")
    _attach(graph, "sa", "kb-bob")
    status, detail = _update(client, "sa", [{"connectorId": "kb-bob"}])
    assert status == 400
    assert "Collections (one that someone else owns)" in detail


@pytest.mark.parametrize("resent", [False, True], ids=["knowledge left out", "knowledge sent"])
@pytest.mark.parametrize(("agent", "account"), [("sa", "u-svc"), ("sa-bound", None), ("sa-bound", "u-other")], ids=["bind", "unbind", "another account"])
def test_changing_the_binding_answers_the_same_for_every_source_the_caller_cannot_open(client, graph, agent, account, resent) -> None:
    for user in ("u-svc", "u-other"):
        graph.add_node(USERS_COLL, {"_key": f"k-{user}", "userId": user, "orgId": "org-1", "kind": "service", "isActive": True})
    answers = set()
    for source in CLOSED:
        key = f"{agent}-{source}"
        graph.add_agent(key, "alice", isServiceAccount=True, serviceAccountUserId="u-svc" if agent == "sa-bound" else None)
        _attach(graph, key, source)
        body: dict[str, Any] = {"serviceAccountUserId": account}
        if resent:
            body["knowledge"] = [{"connectorId": source}]
        with patch("app.api.routes.agent._only_an_administrator_may_bind", new_callable=AsyncMock):
            response = client.put(f"/api/v1/agent/{key}", headers=as_user("alice"), json=body)
        answers.add((response.status_code, str(response.json().get("detail"))))
    assert len(answers) == 1
    ((status, detail),) = answers
    assert status == 400
    assert (REMOVED_SERVICE_ACCOUNT_ANSWER if account is None else "what it searches as can't be changed") in detail
    assert not graph.calls_to("update_agent")


def _agent_with(graph: InMemoryGraph, agent: str, source: str) -> str:
    key = f"{agent}-{source}"
    graph.add_agent(key, "alice", **{
        k: v for k, v in graph.nodes[AGENTS][agent].items() if k in ("isServiceAccount", "serviceAccountUserId")
    })
    _attach(graph, key, source)
    return key


def _save_then_roll_back(client: TestClient, agent: str, *saves: dict[str, Any]) -> tuple[int, str]:
    """Saves ``saves`` over the agent, then brings its first version back."""
    for body in saves:
        assert client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json=body).status_code == 200
    with patch("app.api.routes.agent._enrich_agent_models", new_callable=AsyncMock):
        response = client.post(f"/api/v1/agent/{agent}/versions/1/rollback", headers=as_user("alice"), json={})
    return response.status_code, str(response.json().get("detail"))


def _sources(graph: InMemoryGraph, agent: str) -> list[str]:
    return [
        graph.nodes["agentKnowledge"][e["_to"].split("/", 1)[1]]["connectorId"]
        for e in graph.edges_from("agentHasKnowledge", f"{AGENTS}/{agent}")
    ]


@pytest.mark.parametrize("agent", ["private", "sa", "sa-bound"])
@pytest.mark.parametrize("source", CLOSED)
def test_a_rollback_that_adds_a_source_the_caller_cannot_open_is_refused(client, graph, agent, source) -> None:
    """Gone or closed, whatever kind it is: one answer, and the draft stays as it was."""
    key = _agent_with(graph, agent, source)

    answer = _save_then_roll_back(client, key, {"instructions": "with the source"}, {"knowledge": []})

    assert answer == (400, "This version searches a source that is gone or that you can't open, so it can't be brought back.")
    assert _sources(graph, key) == []


@pytest.mark.parametrize("agent", ["private", "sa", "sa-bound"])
@pytest.mark.parametrize("source", CLOSED)
def test_a_rollback_keeps_a_source_still_on_the_agent(client, graph, agent, source) -> None:
    key = _agent_with(graph, agent, source)

    assert _save_then_roll_back(client, key, {"instructions": "one"}, {"instructions": "two"}) == (201, "None")
    assert _sources(graph, key) == [source]


def test_a_rollback_brings_back_a_source_the_caller_can_open(client, graph) -> None:
    """Also when a record it was limited to has gone."""
    _share_with_alice(graph, "kb-bob")
    _attach(graph, "private", "kb-bob")
    _attach(graph, "private", "drive-team", '{"records": ["made-up"]}')

    assert _save_then_roll_back(client, "private", {"instructions": "with the sources"}, {"knowledge": []}) == (201, "None")
    assert sorted(_sources(graph, "private")) == ["drive-team", "kb-bob"]


def test_a_rollback_whose_sources_cannot_be_checked_is_an_outage(client, graph) -> None:
    _attach(graph, "private", "drive-team")
    graph.fail("get_org_apps")

    # Neither save adds a source, so only the rollback reads them, before it writes anything.
    status, detail = _save_then_roll_back(client, "private", {"instructions": "with the source"}, {"knowledge": []})

    assert status == 503
    assert "couldn't be checked" in detail
    assert _sources(graph, "private") == []


def test_a_custom_source_behind_an_open_door_is_accepted(client, graph) -> None:
    graph.open_doors.add("u-alice")
    assert _create(client, [{"connectorId": "feed"}])[0] == 200


@pytest.mark.parametrize("admin", [False, True], ids=["member", "administrator"])
def test_no_role_attaches_a_custom_source_behind_a_closed_door(client, graph, admin) -> None:
    """The limit passes an administrator; a custom source's door does not."""
    with patch("app.api.routes.agent.is_request_admin", return_value=admin):
        answers = {i: _create(client, [{"connectorId": i}]) for i in ("feed", "made-up")}
        assert _create(client, [{"connectorId": "drive-limited"}])[0] == (200 if admin else 400)

    assert answers["feed"] == (400, answers["made-up"][1].replace("made-up", "feed"))


def test_a_door_that_closes_later_leaves_the_source_on_the_agent_and_unnamed(client, graph) -> None:
    graph.open_doors.add("u-alice")
    _attach(graph, "private", "feed", '{"records": ["feed-item"]}')
    graph.open_doors.clear()

    shown = client.get("/api/v1/agent/private", headers=as_user("alice"))
    assert shown.status_code == 200
    assert "feed name" not in shown.text

    assert _update(client, "private", [{"connectorId": "feed", "filters": {"records": ["feed-item"]}}])[0] == 200
    assert _sources(graph, "private") == ["feed"]

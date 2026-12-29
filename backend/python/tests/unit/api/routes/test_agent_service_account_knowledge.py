"""A service-account agent is given only sources shared with the whole org, checked when it
is saved (`app/api/routes/agent.py`). Anyone in the org runs it on one identity, so a personal
connector is refused, and a collection is refused unless it runs as a bound service account.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.custom_source.model import SOURCE_TYPE
from app.modules.agents.qna.chat_state import build_initial_state
from tests.support.agent_routes import AGENTS, InMemoryGraph, as_user, make_client
from tests.unit.api.routes.test_agent_chat_route import FakeLoop

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


@pytest.fixture
def graph() -> InMemoryGraph:
    g = InMemoryGraph()
    for key, kind, scope, owner in (
        ("drive-alice", "DRIVE", "personal", "u-alice"),
        ("pg-alice", "POSTGRESQL", "personal", "u-alice"),
        ("drive-bob", "DRIVE", "personal", "u-bob"),
        ("drive-team", "DRIVE", "team", "u-alice"),
        ("kb-1", "KB", "team", "u-alice"),
    ):
        g.add_node("apps", {"_key": key, "name": f"{key} name", "type": kind, "scope": scope, "orgId": "org-1",
                            "createdBy": owner})
    for key, kind in (("drive-org2", "DRIVE"), ("kb-org2", "KB")):
        g.add_node("apps", {"_key": key, "name": f"{key} name", "type": kind, "scope": "team", "orgId": "org-2",
                            "createdBy": "u-mallory"})
    g.add_agent("private", "alice")
    g.add_agent("sa", "alice", share_with_org=True, isServiceAccount=True)
    g.add_agent("sa-bound", "alice", share_with_org=True, isServiceAccount=True, serviceAccountUserId="u-svc")
    return g


@pytest.fixture
def client(graph: InMemoryGraph) -> TestClient:
    c, _ = make_client(graph)
    return c


def _knowledge(*ids: str) -> list[dict]:
    return [{"connectorId": i} for i in ids]


def _bobs_collection(graph: InMemoryGraph) -> None:
    graph.add_node("apps", {"_key": "kb-bob", "name": "Private plans", "type": "KB", "scope": "team", "orgId": "org-1",
                            "createdBy": "u-bob"})


def _attach(graph: InMemoryGraph, agent: str, *ids: str) -> None:
    for i in ids:
        graph.add_node("agentKnowledge", {"_key": f"k-{agent}-{i}", "connectorId": i})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/{agent}", "_to": f"agentKnowledge/k-{agent}-{i}"})


class TestCreate:
    @pytest.mark.parametrize("source", ["drive-alice", "pg-alice"])
    def test_a_personal_source_is_refused(self, client, graph, source) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helpdesk", "isServiceAccount": True, "knowledge": _knowledge("drive-team", source),
        })
        assert response.status_code == 400
        assert f"Personal sources ({source} name)" in response.json()["detail"]
        assert not graph.calls_to("begin_transaction")

    def test_someone_elses_source_is_answered_as_one_that_does_not_exist(self, client) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helpdesk", "isServiceAccount": True, "knowledge": _knowledge("drive-bob"),
        })
        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid request: Knowledge source(s) not found: drive-bob."

    def test_a_collection_is_refused_without_a_binding(self, client) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helpdesk", "isServiceAccount": True, "knowledge": _knowledge("kb-1"),
        })
        assert response.status_code == 400
        assert "Collections (kb-1 name)" in response.json()["detail"]

    def test_the_orgs_connectors_are_fine(self, client) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helpdesk", "isServiceAccount": True, "knowledge": _knowledge("drive-team"),
        })
        assert response.status_code == 200

    def test_an_agent_the_owner_runs_may_use_their_own_sources(self, client) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Mine", "knowledge": _knowledge("drive-alice", "pg-alice", "kb-1"),
        })
        assert response.status_code == 200

    def test_sources_that_cannot_be_checked_refuse_the_save(self, client, graph) -> None:
        graph.fail("get_org_apps")
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helpdesk", "isServiceAccount": True, "knowledge": _knowledge("drive-team"),
        })
        assert response.status_code == 503
        assert "couldn't be checked" in response.json()["detail"]
        assert not graph.calls_to("begin_transaction")


    @pytest.mark.parametrize("source", ["drive-org2", "no-such-source"])
    def test_a_source_outside_the_organization_is_refused(self, client, graph, source) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Helpdesk", "isServiceAccount": True, "knowledge": _knowledge("drive-team", source),
        })
        assert response.status_code == 400
        assert response.json()["detail"] == f"Invalid request: Knowledge source(s) not found: {source}."
        assert not graph.calls_to("begin_transaction")


@pytest.mark.parametrize(
    ("sources", "searched"),
    [(["src"], []), ([], []), (["src", "s3"], ["s3"])],
    ids=["only-the-custom-source", "no-knowledge", "custom-and-built-in"],
)
def test_an_unbound_agent_takes_no_custom_source_into_the_turn(
    client, graph, monkeypatch, sources, searched,
) -> None:
    # What the tools may reach follows from these: no knowledge means they are not loaded, and a strict scope bounded
    # to the kept sources holds the ones that are. Licensed, so that no other rule drops the source.
    loop = FakeLoop()
    monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", loop)
    monkeypatch.setattr(
        "app.api.routes.agent.get_llm_for_chat",
        AsyncMock(return_value=(object(), {"isMultimodal": False, "provider": "openai"}, {})),
    )
    monkeypatch.setattr("app.api.routes.agent._licensed_for_a_run", AsyncMock(return_value=True))
    for key, kind in (("src", SOURCE_TYPE), ("s3", "S3")):
        graph.add_node("apps", {"_key": key, "orgId": "org-1", "name": key, "type": kind, "scope": "team"})
    graph.open_doors.add("u-alice")
    _attach(graph, "sa", *sources)

    response = client.post("/api/v1/agent/sa/chat/stream", headers=as_user("alice"), json={"query": "hi"})

    assert response.status_code == 200, response.text
    query = loop.calls[0]["query_info"]
    assert [k["connectorId"] for k in query["knowledge"]] == searched
    filters = query["filters"]
    assert filters["strictScope"] is True
    assert (filters["apps"], filters["allowedApps"], filters["kb"]) == (searched, searched, ["NO_KB_SELECTED"])
    state = build_initial_state(
        query, loop.calls[0]["user_info"], MagicMock(), logging.getLogger("t"), MagicMock(), graph, None,
        MagicMock(), "m", "k", {"orgId": "org-1"}, has_sql_connector=False,
    )
    assert state["has_knowledge"] is bool(searched)


@pytest.mark.parametrize("licensed", [True, False], ids=["licensed", "unlicensed"])
def test_a_custom_source_is_refused_without_a_binding(client, graph, monkeypatch, licensed) -> None:
    monkeypatch.setattr(
        "app.modules.agents.service.agent_service.permission_sync_licensed", AsyncMock(return_value=licensed),
    )
    graph.open_doors.add("u-alice")  # alice can open the source, so what refuses it is the missing binding
    graph.add_node("apps", {"_key": "src", "name": "CRM", "type": SOURCE_TYPE, "scope": "team", "orgId": "org-1",
                            "createdBy": "u-alice"})
    response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
        "name": "Helpdesk", "isServiceAccount": True, "knowledge": _knowledge("src"),
    })
    assert response.status_code == 400
    assert "only when it is bound to a service account" in response.json()["detail"]
    assert not graph.calls_to("begin_transaction")


class TestKnowledgeMustExist:
    """Every agent's knowledge connectorIds are checked to exist in the caller's org, not only a
    service agent's: an unknown id would be stored and then resolve to nothing on every turn."""

    def test_create_refuses_an_unknown_connector_id(self, client, graph) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Mine", "knowledge": _knowledge("drive-alice", "no-such-source"),
        })
        assert response.status_code == 400
        assert "Knowledge source(s) not found: no-such-source" in response.json()["detail"]
        assert not graph.calls_to("begin_transaction")

    def test_create_refuses_a_connector_id_from_another_org(self, client, graph) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Mine", "knowledge": _knowledge("drive-org2"),
        })
        assert response.status_code == 400
        assert "Knowledge source(s) not found: drive-org2" in response.json()["detail"]
        assert not graph.calls_to("begin_transaction")

    @pytest.mark.parametrize("source", ["kb-bob", "drive-bob"])
    def test_create_refuses_a_source_the_caller_cannot_open_in_the_same_words(self, client, graph, source) -> None:
        # The agent would show its name to someone who cannot open it.
        _bobs_collection(graph)
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Mine", "knowledge": _knowledge("drive-alice", source),
        })
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert f"Knowledge source(s) not found: {source}." in detail
        assert "name" not in detail
        assert not graph.calls_to("begin_transaction")

    def test_create_accepts_a_collection_shared_with_the_caller(self, client, graph) -> None:
        _bobs_collection(graph)
        graph.add_edge("permission", {"_from": "users/k-alice", "_to": "apps/kb-bob", "type": "USER", "role": "READER"})
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Mine", "knowledge": _knowledge("kb-bob"),
        })
        assert response.status_code == 200, response.json()

    @pytest.mark.parametrize("agent", ["private", "sa-bound"])
    def test_an_editor_keeps_a_source_they_cannot_open_and_cannot_add_one(self, client, graph, agent) -> None:
        _bobs_collection(graph)
        graph.add_node("apps", {"_key": "kb-bob-2", "name": "Second", "type": "KB", "scope": "team", "orgId": "org-1",
                                "createdBy": "u-bob"})
        _attach(graph, agent, "kb-bob")
        kept = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={
            "name": "Renamed", "knowledge": _knowledge("kb-bob"),
        })
        assert kept.status_code == 200, kept.json()
        added = client.put(f"/api/v1/agent/{agent}", headers=as_user("alice"), json={
            "knowledge": _knowledge("kb-bob", "kb-bob-2"),
        })
        assert added.status_code == 400
        assert "Knowledge source(s) not found: kb-bob-2." in added.json()["detail"]

    def test_create_accepts_the_callers_own_sources(self, client) -> None:
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Mine", "knowledge": _knowledge("drive-alice", "kb-1"),
        })
        assert response.status_code == 200

    def test_create_accepts_a_disabled_connector_and_a_team_source(self, client, graph) -> None:
        # A disabled connector still exists (it can be turned back on); only a missing one is refused.
        graph.add_node("apps", {"_key": "drive-off", "name": "off", "type": "DRIVE", "scope": "team", "orgId": "org-1",
                                "createdBy": "u-alice", "isActive": False})
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Mine", "knowledge": _knowledge("drive-off", "drive-team"),
        })
        assert response.status_code == 200

    def test_update_refuses_an_unknown_connector_id(self, client, graph) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "knowledge": _knowledge("no-such-source"),
        })
        assert response.status_code == 400
        assert "Knowledge source(s) not found: no-such-source" in response.json()["detail"]
        assert not graph.calls_to("update_agent")

    def test_update_accepts_a_real_source(self, client) -> None:
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "knowledge": _knowledge("drive-alice"),
        })
        assert response.status_code == 200

    def test_update_keeps_a_source_already_on_the_agent_that_has_since_gone(self, client, graph) -> None:
        # Only the sources a save adds are checked: the builder resends every source, so an agent whose
        # source has since gone stays editable (and the source can be removed).
        _attach(graph, "private", "gone-source")
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "name": "Renamed", "knowledge": _knowledge("gone-source", "drive-alice"),
        })
        assert response.status_code == 200

    def test_update_refuses_an_unknown_source_added_beside_one_already_on_the_agent(self, client, graph) -> None:
        _attach(graph, "private", "gone-source")
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={
            "knowledge": _knowledge("gone-source", "no-such-source"),
        })
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "Knowledge source(s) not found: no-such-source." in detail
        assert "gone-source" not in detail
        assert not graph.calls_to("update_agent")

    def test_a_failed_lookup_refuses_the_save(self, client, graph) -> None:
        graph.fail("get_org_apps")
        response = client.post("/api/v1/agent/create", headers=as_user("alice"), json={
            "name": "Mine", "knowledge": _knowledge("drive-alice"),
        })
        assert response.status_code == 503
        assert "couldn't be checked" in response.json()["detail"]
        assert not graph.calls_to("begin_transaction")


class TestUpdate:
    def test_adding_a_personal_source_is_refused(self, client, graph) -> None:
        response = client.put("/api/v1/agent/sa", headers=as_user("alice"), json={"knowledge": _knowledge("drive-alice")})
        assert response.status_code == 400
        assert not graph.calls_to("update_agent")

    def test_a_bound_agent_may_be_given_a_collection(self, client) -> None:
        response = client.put("/api/v1/agent/sa-bound", headers=as_user("alice"), json={"knowledge": _knowledge("kb-1")})
        assert response.status_code == 200

    def test_a_bound_agent_may_not_be_given_another_organizations_collection(self, client, graph) -> None:
        response = client.put("/api/v1/agent/sa-bound", headers=as_user("alice"), json={"knowledge": _knowledge("kb-org2")})
        assert response.status_code == 400
        assert "Knowledge source(s) not found: kb-org2." in response.json()["detail"]
        assert not graph.calls_to("update_agent")

    def test_turning_an_agent_with_personal_sources_into_a_service_agent_is_refused(self, client, graph) -> None:
        _attach(graph, "private", "drive-alice")
        response = client.put("/api/v1/agent/private", headers=as_user("alice"), json={"isServiceAccount": True})
        assert response.status_code == 400
        assert "Personal sources (drive-alice name)" in response.json()["detail"]
        assert graph.nodes[AGENTS]["private"].get("isServiceAccount") is not True

    def test_other_edits_to_an_existing_agent_still_save(self, client, graph) -> None:
        # Its personal sources are left out on every run; renaming it needs no fix first.
        _attach(graph, "sa", "drive-alice")
        response = client.put("/api/v1/agent/sa", headers=as_user("alice"), json={"name": "Renamed"})
        assert response.status_code == 200
        assert graph.nodes[AGENTS]["sa"]["name"] == "Renamed"

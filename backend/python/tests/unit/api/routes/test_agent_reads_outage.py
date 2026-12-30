"""The agent and template routes answer 503 when the store cannot read the agent, never 404 or an empty list.

Driven through the real agent router (``tests/support/agent_routes.make_client``). ``ContractGraph`` fakes the five agent
reads (``check_agent_permission``, ``get_agent``, ``get_template``, ``get_all_agents``, ``get_all_agent_templates``) and
the creator's user document to the providers' contract: a failed read is None / ``[]``, and it raises only when the
caller passes ``raise_on_error=True``. Every other read answers, as in a blip where the caller's light user read works
and the heavier agent query fails, or on the routes that read the agent first (the Node harness's run-definition).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes import agent as agent_routes
from app.api.routes import toolsets
from app.config.constants.arangodb import CollectionNames
from app.utils import error_class
from app.utils.user_messages import DATABASE_UNREACHABLE
from tests.support.agent_routes import (
    USERS_COLL,
    InMemoryGraph,
    as_user,
    make_client,
    user_key,
)

if TYPE_CHECKING:
    from fastapi.testclient import TestClient
    from httpx import Response


VERSIONS = CollectionNames.AGENT_VERSIONS.value


class Outage(ConnectionError):
    """A store that cannot answer just now (``error_class.retry_later``)."""


class ContractGraph(InMemoryGraph):
    """The agent reads and the creator's document as the providers answer them when a read fails."""

    def __init__(self) -> None:
        super().__init__()
        self.down: dict[str, BaseException] = {}
        self.healthy_calls: dict[str, int] = {}   # calls of a down read that still answer, before it fails
        self.down_documents: set[str] = set()

    def outage(self, method: str, *, after: int = 0, exc: BaseException | None = None) -> None:
        self.down[method] = exc or Outage(f"{method}: connection refused to 10.0.0.7:7687")
        self.healthy_calls[method] = after

    async def _read(self, method: str, absent: Any, raise_on_error: bool, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
        if method in self.down:
            if self.healthy_calls[method] > 0:
                self.healthy_calls[method] -= 1
            elif raise_on_error:
                raise self.down[method]
            else:
                return absent
        return await getattr(InMemoryGraph, method)(self, *args, **kw)

    async def check_agent_permission(self, agent_id: str, user_id: str, org_id: str, transaction: str | None = None,
                                     *, raise_on_error: bool = False) -> dict | None:
        return await self._read("check_agent_permission", None, raise_on_error, agent_id, user_id, org_id)

    async def get_agent(self, agent_id: str, org_id: str | None = None, transaction: str | None = None,
                        *, raise_on_error: bool = False) -> dict | None:
        return await self._read("get_agent", None, raise_on_error, agent_id, org_id)

    async def get_template(self, template_id: str, user_id: str, transaction: str | None = None,
                           *, raise_on_error: bool = False) -> dict | None:
        return await self._read("get_template", None, raise_on_error, template_id, user_id)

    async def get_all_agents(self, user_id: str, org_id: str, *, raise_on_error: bool = False, **kw: Any) -> Any:  # noqa: ANN401
        return await self._read("get_all_agents", [], raise_on_error, user_id, org_id, **kw)

    async def get_all_agent_templates(self, user_id: str, transaction: str | None = None,
                                      *, raise_on_error: bool = False) -> list[dict]:
        return await self._read("get_all_agent_templates", [], raise_on_error, user_id)

    async def get_document(self, document_key: str, collection: str, transaction: str | None = None,
                           *, raise_on_error: bool = False) -> dict | None:
        if collection == USERS_COLL and document_key in self.down_documents:
            if raise_on_error:
                raise Outage("get_document: connection refused to 10.0.0.7:7687")
            return None
        return await super().get_document(document_key, collection, transaction, raise_on_error=raise_on_error)


def _is_503(response: Response) -> None:
    assert response.status_code == 503, f"answered {response.status_code} {response.text[:300]}"
    assert response.headers.get("Retry-After") == "5"
    assert response.json()["detail"] == DATABASE_UNREACHABLE
    assert "10.0.0.7" not in response.text


@pytest.fixture
def graph() -> ContractGraph:
    g = ContractGraph()
    g.add_agent("private", "alice")
    g.add_agent("sa", "alice", share_with_org=True, isServiceAccount=True)
    g.add_template("tpl", "alice")
    return g


@pytest.fixture
def client(graph: ContractGraph) -> TestClient:
    c, _ = make_client(graph)
    return c


def _published(client: TestClient) -> None:
    assert client.post("/api/v1/agent/private/versions", headers=as_user("alice")).status_code in (200, 201)


# (method, path, body, the read that fails) — one case per route read that answers 404 / an empty list on None.
ROUTES = [
    ("GET", "/api/v1/agent/private", None, "check_agent_permission"),
    ("GET", "/api/v1/agent/private", None, "get_agent"),
    ("PUT", "/api/v1/agent/private", {"name": "Renamed"}, "check_agent_permission"),
    ("PUT", "/api/v1/agent/private", {"name": "Renamed"}, "get_agent"),
    ("DELETE", "/api/v1/agent/private", None, "check_agent_permission"),
    ("DELETE", "/api/v1/agent/private", None, "get_agent"),
    ("GET", "/api/v1/agent/private/versions", None, "check_agent_permission"),
    ("GET", "/api/v1/agent/private/versions", None, "get_agent"),
    ("POST", "/api/v1/agent/private/versions", None, "get_agent"),
    ("GET", "/api/v1/agent/private/export", None, "check_agent_permission"),
    ("GET", "/api/v1/agent/private/export", None, "get_agent"),
    ("POST", "/api/v1/agent/private/chat/stream", {"query": "hi"}, "get_agent"),
    ("POST", "/api/v1/agent/private/chat/stream", {"query": "hi"}, "check_agent_permission"),
    # The Node harness's admission reads 404 as "you may not use this agent", 503 as "try again".
    ("GET", "/api/v1/agent/private/run-definition", None, "get_agent"),
    ("GET", "/api/v1/agent/private/run-definition", None, "check_agent_permission"),
    ("GET", "/api/v1/agent/private/readiness", None, "get_agent"),
    ("GET", "/api/v1/agent/private/readiness", None, "check_agent_permission"),
    ("GET", "/api/v1/agent/", None, "get_all_agents"),
    ("GET", "/api/v1/agent/template/tpl", None, "get_template"),
    ("PUT", "/api/v1/agent/template/tpl", {"name": "x"}, "get_template"),
    ("DELETE", "/api/v1/agent/template/tpl", None, "get_template"),
    ("POST", "/api/v1/agent/template/tpl/clone", None, "get_template"),
    ("GET", "/api/v1/agent/template/list", None, "get_all_agent_templates"),
]


@pytest.mark.parametrize(("method", "path", "body", "read"), ROUTES,
                         ids=[f"{m} {p.removeprefix('/api/v1/agent')} {r}" for m, p, _, r in ROUTES])
def test_a_failed_agent_read_answers_503(client: TestClient, graph: ContractGraph, method: str, path: str,
                                         body: dict | None, read: str) -> None:
    graph.outage(read)
    _is_503(client.request(method, path, headers=as_user("alice"), json=body))


@pytest.mark.parametrize("after", [0, None], ids=["the draft read", "the re-read of the rewritten draft"])
def test_a_rollback_whose_agent_read_fails_answers_503(graph: ContractGraph, after: int | None) -> None:
    c, _ = make_client(graph)
    _published(c)
    if after is None:  # every get_agent of a healthy rollback answers but its last
        healthy = ContractGraph()
        healthy.add_agent("private", "alice")
        hc, _ = make_client(healthy)
        _published(hc)
        before = len(healthy.calls_to("get_agent"))
        assert hc.post("/api/v1/agent/private/versions/1/rollback", headers=as_user("alice")).status_code in (200, 201)
        after = len(healthy.calls_to("get_agent")) - before - 1
    graph.outage("get_agent", after=after)
    _is_503(c.post("/api/v1/agent/private/versions/1/rollback", headers=as_user("alice")))


@pytest.mark.parametrize("read", ["check_agent_permission", "get_agent"])
def test_a_rollback_whose_draft_write_cannot_read_the_agent_answers_503(graph: ContractGraph, read: str) -> None:
    # The rollback's own read answers; the second, inside AgentService.update, fails.
    c, _ = make_client(graph)
    _published(c)
    graph.outage(read, after=1)
    _is_503(c.post("/api/v1/agent/private/versions/1/rollback", headers=as_user("alice")))


def test_a_failed_creator_read_on_the_org_check_answers_503(client: TestClient, graph: ContractGraph) -> None:
    # The agent names no org, so its creator's org is read to place it.
    graph.down_documents = {user_key("alice")}
    _is_503(client.post("/api/v1/agent/private/chat/stream", headers=as_user("alice"), json={"query": "hi"}))


def test_a_failed_creator_read_is_not_read_as_no_owner(graph: ContractGraph) -> None:
    graph.add_agent("placed", "alice", orgId="org-1")  # names its org, so only the owner read reads the creator
    graph.down_documents = {user_key("alice")}
    c, _ = make_client(graph)
    with patch("app.agents.mcp.service.is_mcp_enabled", return_value=False):
        _is_503(c.get("/api/v1/agent/placed/run-definition", headers=as_user("alice")))


@pytest.mark.parametrize("mcp_on", [True, False])
def test_a_run_definition_of_an_agent_whose_mcp_servers_cannot_be_read_answers_503(graph: ContractGraph, mcp_on: bool) -> None:
    # get_agent degrades its MCP step to [] with the marker; the run would start without the agent's servers, and the
    # first version made from that read would keep none.
    real = graph.get_agent

    async def unreadable(*args: Any, **kwargs: Any) -> dict | None:  # noqa: ANN401
        agent = await real(*args, **kwargs)
        return {**agent, "mcpServers": [], "mcpServersUnavailable": True} if agent else agent
    graph.get_agent = unreadable  # type: ignore[method-assign]
    c, _ = make_client(graph)
    with patch("app.agents.mcp.service.is_mcp_enabled", return_value=mcp_on):
        _is_503(c.get("/api/v1/agent/private/run-definition", headers=as_user("alice")))
        assert c.get("/api/v1/agent/private/run-definition", headers=as_user("bob")).status_code == 404  # no access first
    assert graph.nodes.get(VERSIONS, {}) == {}


def test_a_run_definition_of_an_agent_whose_mcp_servers_were_read_answers(client: TestClient, graph: ContractGraph) -> None:
    with patch("app.agents.mcp.service.is_mcp_enabled", return_value=True):
        assert client.get("/api/v1/agent/private/run-definition", headers=as_user("alice")).status_code == 200
    assert graph.nodes.get(VERSIONS)  # the first version is made from a full read


async def test_the_owner_is_the_creators_user_id_or_none_for_a_creator_who_is_gone(graph: ContractGraph) -> None:
    assert await agent_routes._owner_user_id({"createdBy": user_key("alice")}, graph) == "u-alice"  # type: ignore[arg-type]
    assert await agent_routes._owner_user_id({"createdBy": "k-gone"}, graph) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("read", ["check_agent_permission", "get_agent"])
async def test_the_agent_toolset_routes_answer_503_when_the_agent_cannot_be_read(graph: ContractGraph, read: str) -> None:
    graph.outage(read)
    with patch.object(toolsets, "_get_user_context", return_value={"user_id": "u-alice", "org_id": "org-1"}), \
            patch.object(toolsets, "_get_graph_provider", return_value=graph), pytest.raises(HTTPException) as exc:
        await toolsets._resolve_agent_with_permission("private", MagicMock())
    assert (exc.value.status_code, exc.value.detail, exc.value.headers) == (503, DATABASE_UNREACHABLE, {"Retry-After": "5"})


async def test_the_agent_toolset_routes_still_find_a_readable_agent(graph: ContractGraph) -> None:
    with patch.object(toolsets, "_get_user_context", return_value={"user_id": "u-alice", "org_id": "org-1"}), \
            patch.object(toolsets, "_get_graph_provider", return_value=graph):
        agent = await toolsets._resolve_agent_with_permission("private", MagicMock())
    assert agent["_key"] == "private"


class TestNotAnOutage:
    @pytest.mark.parametrize(("read", "path"), [("check_agent_permission", "/api/v1/agent/private"),
                                                 ("get_agent", "/api/v1/agent/private"),
                                                 ("get_template", "/api/v1/agent/template/tpl")])
    def test_a_failure_that_is_not_an_outage_keeps_the_routes_500(self, client: TestClient, graph: ContractGraph,
                                                                  read: str, path: str) -> None:
        # Only a store that could not answer just now asks the client to retry; a bug of ours stays a 500.
        graph.outage(read, exc=ValueError("bad document"))
        response = client.get(path, headers=as_user("alice"))
        assert response.status_code == 500
        assert "Retry-After" not in response.headers

    async def test_the_503_keeps_the_store_error_as_its_cause_with_its_text_hidden(self, graph: ContractGraph) -> None:
        from app.utils.user_lookup import get_agent_or_503

        graph.outage("get_agent")
        with pytest.raises(HTTPException) as exc:
            await get_agent_or_503(graph, "private", "org-1")  # type: ignore[arg-type]
        cause = exc.value.__cause__
        assert isinstance(cause, Outage)
        assert error_class._hides_text(cause)


@pytest.mark.parametrize(("helper", "read", "args"), [
    ("check_agent_permission_or_503", "check_agent_permission", ("private", "uk-alice", "org-1")),
    ("get_agent_or_503", "get_agent", ("private", "org-1")),
    ("get_template_or_503", "get_template", ("tpl", "uk-alice")),
])
async def test_each_helper_passes_its_arguments_and_the_flag_to_the_read(helper: str, read: str, args: tuple) -> None:
    from app.utils import user_lookup

    graph = MagicMock()
    setattr(graph, read, AsyncMock(return_value={"_key": args[0]}))
    assert await getattr(user_lookup, helper)(graph, *args) == {"_key": args[0]}
    getattr(graph, read).assert_awaited_once_with(*args, raise_on_error=True)


class TestRealAbsence:
    def test_a_missing_agent_is_404(self, client: TestClient) -> None:
        for path in ("/api/v1/agent/nope", "/api/v1/agent/nope/run-definition", "/api/v1/agent/nope/versions",
                     "/api/v1/agent/nope/readiness"):
            assert client.get(path, headers=as_user("alice")).status_code == 404, path

    def test_someone_elses_private_agent_is_404(self, client: TestClient) -> None:
        assert client.get("/api/v1/agent/private", headers=as_user("bob")).status_code == 404
        assert client.put("/api/v1/agent/private", headers=as_user("bob"), json={"name": "x"}).status_code == 404

    def test_a_missing_template_is_404(self, client: TestClient) -> None:
        assert client.get("/api/v1/agent/template/nope", headers=as_user("alice")).status_code == 404

    def test_the_lists_answer_on_a_healthy_store(self, client: TestClient) -> None:
        agents = client.get("/api/v1/agent/", headers=as_user("alice"))
        templates = client.get("/api/v1/agent/template/list", headers=as_user("alice"))
        assert agents.status_code == templates.status_code == 200
        assert [t["_key"] for t in templates.json()["templates"]] == ["tpl"]

    @pytest.mark.parametrize(("method", "path"), [
        ("GET", "/template/list"), ("GET", "/template/tpl"), ("POST", "/template/tpl/clone"),
        ("PUT", "/template/tpl"), ("DELETE", "/template/tpl"), ("POST", "/template/create"),
    ])
    def test_a_template_route_reads_the_user_in_the_callers_organization(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, method: str, path: str
    ) -> None:
        orgs: list[str | None] = []

        async def lookup(self: object, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None) -> None:
            orgs.append(org_id)

        monkeypatch.setattr(ContractGraph, "get_user_by_user_id", lookup, raising=False)
        body = {"name": "t", "description": "d", "systemPrompt": "p"} if method in ("POST", "PUT") else None
        assert client.request(method, f"/api/v1/agent{path}", headers=as_user("alice"), json=body).status_code == 404
        assert orgs and None not in orgs

    def test_a_user_without_agents_of_their_own_lists_only_the_org_shared_one(self, client: TestClient) -> None:
        response = client.get("/api/v1/agent/", headers=as_user("bob"))
        assert response.status_code == 200
        assert [a["_key"] for a in response.json()["agents"]] == ["sa"]

    def test_an_agent_whose_creator_is_gone_and_names_no_org_is_404(self, client: TestClient, graph: ContractGraph) -> None:
        graph.add_agent("orphan", "alice", createdBy="k-gone")
        with patch("app.agents.mcp.service.is_mcp_enabled", return_value=False):
            assert client.get("/api/v1/agent/orphan/run-definition", headers=as_user("alice")).status_code == 404

"""The agent and template reads raise a failed read when asked (``raise_on_error``), on every store.

``check_agent_permission``, ``get_agent``, ``get_template``, ``get_all_agents`` and ``get_all_agent_templates`` answer a
failed read with the absent value (None or ``[]``) by default, so a route that turns None into 404 ("Agent not found")
or ``[]`` into "you have no agents" passes ``raise_on_error=True`` to tell an outage from a real absence. Each store is
the real provider with only its lowest client faked: every query fails with a connection error (``down``) or matches
nothing (``empty``).
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import OrgContext, bind
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

ORG, USER, USER_KEY, AGENT, TEMPLATE = "org-1", "u1", "uk1", "agent-1", "tpl-1"


class _Down(ConnectionError):
    """What a stopped store raises (Neo4j ServiceUnavailable, aiohttp ClientConnectorError, asyncpg OSError)."""


def _query(mode: str) -> Callable[..., Any]:
    async def answer(*_a: object, **_k: object) -> list:
        if mode == "down":
            raise _Down("graph down at 10.0.0.7:7687")
        return []
    return answer


def _neo4j(mode: str) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(side_effect=_query(mode))
    return p


def _arango(mode: str) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(side_effect=_query(mode))
    return p


def _postgres(mode: str) -> PostgresGraphProvider:
    class _Tx:
        async def fetchrow(self, *_a: object) -> None:
            return None

        async def fetch(self, *_a: object) -> list:
            return []

        async def fetchval(self, *_a: object) -> int:
            return 0

    async def run(fn: Callable, *_a: object, **_k: object) -> object:
        if mode == "down":
            raise _Down("graph down at 10.0.0.7:5432")
        return await fn(_Tx())

    db = MagicMock()
    db.run = AsyncMock(side_effect=run)
    return PostgresGraphProvider(MagicMock(spec=logging.Logger), db)


STORES = {"neo4j": _neo4j, "arango": _arango, "postgres": _postgres}

# (method, positional args, the absent answer)
READS: dict[str, tuple[tuple[Any, ...], Any]] = {
    "check_agent_permission": ((AGENT, USER_KEY, ORG), None),
    "get_agent": ((AGENT, ORG), None),
    "get_template": ((TEMPLATE, USER_KEY), None),
    "get_all_agents": ((USER_KEY, ORG), []),
    "get_all_agent_templates": ((USER_KEY,), []),
}


@pytest.fixture(autouse=True)
def _org() -> Iterator[None]:
    with bind(OrgContext(ORG, USER, "user", f"user:{USER}", "t")):
        yield


def _failure_lines(provider: Any) -> list:  # noqa: ANN401 - any of the three providers
    return [c for c in provider.logger.mock_calls if "graph.provider" in str(c)]


@pytest.mark.parametrize("method", READS)
@pytest.mark.parametrize("store", STORES)
class TestEveryStoreAndRead:
    async def test_a_failed_read_raises_when_asked_and_logs_nothing(self, store: str, method: str) -> None:
        provider = STORES[store]("down")
        with pytest.raises(_Down):
            await getattr(provider, method)(*READS[method][0], raise_on_error=True)
        assert _failure_lines(provider) == []  # the caller that handles the raise logs it, once

    async def test_without_the_flag_a_failed_read_keeps_the_absent_answer_and_logs_it(self, store: str, method: str) -> None:
        provider = STORES[store]("down")
        assert await getattr(provider, method)(*READS[method][0]) == READS[method][1]
        assert _failure_lines(provider)

    @pytest.mark.parametrize("flag", [False, True])
    async def test_a_real_absence_is_the_absent_answer(self, store: str, method: str, flag: bool) -> None:
        flagged = {"raise_on_error": True} if flag else {}
        assert await getattr(STORES[store]("empty"), method)(*READS[method][0], **flagged) == READS[method][1]


@pytest.mark.parametrize("method", ["get_template", "get_all_agent_templates"])
class TestTemplateReadsStayInTheUsersOrganization:
    """Neo4j and ArangoDB do not scope a query by the bound org, so each statement compares the organizations itself.
    What the filters select is checked on real stores: tests/integration/graph_db/test_agent_access_real_backends.py."""

    async def test_neo4j(self, method: str) -> None:
        statements: list[str] = []

        async def answer(query: str, *_a: object, **_k: object) -> list:
            statements.append(query)
            return [{"team_id": "team-1"}] if "RETURN t.id AS team_id" in query else []
        p = _neo4j("empty")
        p.client.execute_query = AsyncMock(side_effect=answer)
        await getattr(p, method)(*READS[method][0], raise_on_error=True)
        teams, own, through_team = statements
        assert "t.orgId = u.orgId" in teams
        assert "template.orgId = u.orgId" in own and "template.orgId = u.orgId" in through_team

    async def test_arango(self, method: str) -> None:
        p = _arango("empty")
        await getattr(p, method)(*READS[method][0], raise_on_error=True)
        (statement,) = [str(c) for c in p.http_client.execute_aql.call_args_list]
        assert statement.count("team.orgId == user_org") == 1
        assert statement.count("template.orgId == user_org") == 2  # their own grants, and their teams'


class TestNeo4jSteps:
    @staticmethod
    def _template_store(*, own_grant: bool = True) -> Neo4jProvider:
        """The caller's user is there and (``own_grant``) holds an OWNER grant on the template; only the team lookup fails."""
        async def answer(query: str, *_a: object, **_k: object) -> list:
            if "RETURN t.id AS team_id" in query:
                raise _Down("graph down at 10.0.0.7:7687")
            if "'INDIVIDUAL' AS access_type" in query and own_grant:
                return [{"template": {"id": TEMPLATE, "name": "Helper"}, "role": "OWNER"}]
            return []
        p = _neo4j("empty")
        p.client.execute_query = AsyncMock(side_effect=answer)
        return p

    async def test_a_template_without_the_users_own_grant_whose_team_lookup_fails_raises_when_asked(self) -> None:
        # Else a template the user reaches only through a team would read "not found" in a partial outage.
        with pytest.raises(_Down):
            await self._template_store(own_grant=False).get_template(TEMPLATE, USER_KEY, raise_on_error=True)

    @pytest.mark.parametrize("flag", [False, True])
    async def test_a_failed_team_lookup_still_finds_the_users_own_grant(self, flag: bool) -> None:
        # The team lookup is needed only when the user's own grant does not answer.
        flagged = {"raise_on_error": True} if flag else {}
        template = await self._template_store().get_template(TEMPLATE, USER_KEY, **flagged)
        assert template is not None and template["access_type"] == "INDIVIDUAL" and template["can_edit"] is True

    async def test_an_agent_whose_mcp_servers_cannot_be_read_is_still_returned_under_the_flag(self) -> None:
        async def answer(query: str, *_a: object, **_k: object) -> list:
            return [{"agent": {"id": AGENT, "name": "Helper"}}] if "RETURN agent\n" in query else []
        p = _neo4j("empty")
        p.client.execute_query = AsyncMock(side_effect=answer)
        p._project_agents_mcp_servers = AsyncMock(side_effect=_Down("graph down"))  # type: ignore[method-assign]

        agent = await p.get_agent(AGENT, ORG, raise_on_error=True)

        assert agent is not None and agent["mcpServers"] == [] and agent["mcpServersUnavailable"] is True


class TestPostgresOrg:
    @pytest.mark.parametrize("method", ["check_agent_permission", "get_agent"])
    async def test_another_orgs_agent_is_absent_not_an_error_under_the_flag(self, method: str) -> None:
        provider = _postgres("down")
        args = (AGENT, USER_KEY, "org-2") if method == "check_agent_permission" else (AGENT, "org-2")
        assert await getattr(provider, method)(*args, raise_on_error=True) is None


class TestDisplayStepsDegradeUnderTheFlag:
    """Toolsets, knowledge and MCP servers only fill in what an agent shows: a failed step must not fail the read."""

    @staticmethod
    def _neo4j_lister(failing: str) -> Neo4jProvider:
        async def answer(query: str, *_a: object, **_k: object) -> list:
            if "UNION ALL" in query:
                return [{"agent": {"id": AGENT, "name": "Helper"}, "role": "OWNER", "access_type": "INDIVIDUAL", "priority": 1}]
            return [{"org_shared_ids": []}] if "org_shared_ids" in query else []
        p = _neo4j("empty")
        p.client.execute_query = AsyncMock(side_effect=answer)
        p._project_agents_toolsets_and_knowledge = AsyncMock(return_value={})  # type: ignore[method-assign]
        p._project_agents_mcp_servers = AsyncMock(return_value={})  # type: ignore[method-assign]
        setattr(p, failing, AsyncMock(side_effect=_Down("graph down")))
        return p

    @staticmethod
    def _postgres_reader(failing: str) -> PostgresGraphProvider:
        p = _postgres("empty")
        row = {"doc": {"id": AGENT, "name": "Helper"}, "role": "OWNER", "kind": "USER", "shared": False}
        p._id_rows = AsyncMock(return_value=[row])  # type: ignore[method-assign]
        p._project_agents_toolsets_and_knowledge = AsyncMock(  # type: ignore[method-assign]
            return_value={AGENT: {"toolsets": [], "knowledge": []}})
        p._project_agent_skills = AsyncMock(return_value=[])  # type: ignore[method-assign]
        p._project_agents_mcp_servers = AsyncMock(return_value={})  # type: ignore[method-assign]
        setattr(p, failing, AsyncMock(side_effect=_Down("graph down")))
        return p

    @pytest.mark.parametrize("store", ["neo4j", "postgres"])
    @pytest.mark.parametrize("step", ["_project_agents_toolsets_and_knowledge", "_project_agents_mcp_servers"])
    async def test_the_agents_list_is_still_answered_when_a_step_fails(self, store: str, step: str) -> None:
        provider = self._neo4j_lister(step) if store == "neo4j" else self._postgres_reader(step)

        agents = await provider.get_all_agents(USER_KEY, ORG, raise_on_error=True)

        assert [a["_key"] for a in agents] == [AGENT]
        assert agents[0]["toolsets"] == agents[0]["knowledge"] == agents[0]["mcpServers"] == []
        assert agents[0].get("mcpServersUnavailable", False) is (step == "_project_agents_mcp_servers")

    async def test_a_postgres_agent_whose_mcp_servers_cannot_be_read_is_still_returned_under_the_flag(self) -> None:
        agent = await self._postgres_reader("_project_agents_mcp_servers").get_agent(AGENT, ORG, raise_on_error=True)

        assert agent is not None and agent["mcpServers"] == [] and agent["mcpServersUnavailable"] is True

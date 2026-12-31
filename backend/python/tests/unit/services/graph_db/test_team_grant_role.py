"""Every query that reads a role through a team reads it from the team's grant.

Both providers took a member's role inside the team as their role on what the team was
granted, so a team OWNER owned every knowledge base shared with the team. The behaviour
is proven on real Neo4j and ArangoDB in
tests/integration/graph_db/test_kb_role_through_team_real_backends.py; these tests pin
that each query path builds its team role from the one shared rule.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common import team_grant_role
from app.services.graph_db.common.team_grant_role import (
    TEAM_GRANT_ROLE_CAP,
    aql_team_grant_role,
    cypher_team_grant_role,
    sql_is_project_files,
    team_level,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres import kb as postgres_kb

CYPHER_RULE = cypher_team_grant_role("team_grant", "team_member", "kb")
AQL_RULE = aql_team_grant_role("team_grant", "team_member", "kb")
RPM = {"OWNER": 4, "WRITER": 3, "READER": 2, "COMMENTER": 1}


@pytest.fixture
def neo4j() -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.client.execute_query = AsyncMock(return_value=[])
    return provider


@pytest.fixture
def arango() -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = AsyncMock()
    provider.http_client.execute_aql = AsyncMock(return_value=[])
    return provider


class TestTheRule:
    def test_a_team_is_never_an_owner(self) -> None:
        assert TEAM_GRANT_ROLE_CAP == "WRITER"
        assert f"= 'OWNER' THEN '{TEAM_GRANT_ROLE_CAP}'" in CYPHER_RULE
        assert f'== "OWNER" ? "{TEAM_GRANT_ROLE_CAP}"' in AQL_RULE

    def test_the_grant_role_comes_before_the_member_role(self) -> None:
        assert re.search(r"team_grant\.role IS NOT NULL AND team_grant\.role <> '' THEN team_grant\.role "
                         r"WHEN .* ELSE team_member\.role", CYPHER_RULE)
        assert re.search(r'team_grant\.role != null AND team_grant\.role != ""\) \? team_grant\.role '
                         r": \(.* : team_member\.role\)", AQL_RULE)

    def test_on_project_files_a_grant_without_a_role_reads(self) -> None:
        """Not the member's role in the team; a flag that is neither missing nor false counts as set. No grant is no role:
        two Neo4j queries look for the grant with an optional match."""
        assert "WHEN team_grant IS NOT NULL AND coalesce(kb.isHidden, false) <> false THEN 'READER' ELSE team_member.role END" in CYPHER_RULE
        assert '((team_grant != null AND kb.isHidden != null AND kb.isHidden != false) ? "READER" : team_member.role)' in AQL_RULE
        assert sql_is_project_files("k.doc") == (
            "(coalesce(k.doc->'isHidden', 'false'::jsonb) NOT IN ('false'::jsonb, 'null'::jsonb))")
        assert sql_is_project_files("k.doc") in postgres_kb._LIST_PERMISSIONS       # written out there, as every statement is

    @pytest.mark.parametrize(("stored", "level"), [
        (None, None), ("", None), ("READER", "READER"), ("WRITER", "WRITER"), ("OWNER", "WRITER"), ("COMMENTER", "READER"),
        ("ADMIN", None)])
    def test_the_level_a_grant_names(self, stored: str | None, level: str | None) -> None:
        assert team_level(stored) == level

    @pytest.mark.parametrize("store", ["neo4j/neo4j_provider.py", "arango/arango_http_provider.py", "postgres/permissions.py",
                                       "postgres/hierarchy.py", "postgres/entity_access.py"])
    def test_no_query_reads_a_members_team_role_on_its_own(self, store: str) -> None:
        """A role taken from the user -> team edge beside a team's grant would go round the rule."""
        text = (Path(team_grant_role.__file__).parents[1] / store).read_text(encoding="utf-8")
        assert not re.findall(r"team_member\.role|(?:ELSE|coalesce\([^)]*,) m\.doc->>'role' END AS role", text)
        if store.startswith("postgres/permissions"):
            # Each of the three reads beside a grant: the direct check, the two role walks, the app's own role.
            assert text.count("WHEN kb.project_files THEN $7 ELSE ut.doc->>'role' END") == 1
            assert text.count(".replace(\"__MEMBER_ROLE__\", _MEMBER_ROLE)") == 2
            assert text.count('r["member_role"]') == 2

    def test_any_other_role_reads_as_no_role(self) -> None:
        assert CYPHER_RULE.endswith("IN ['OWNER', 'WRITER', 'READER'] THEN (CASE WHEN team_grant.role IS NOT NULL "
                                    "AND team_grant.role <> '' THEN team_grant.role "
                                    "WHEN team_grant IS NOT NULL AND coalesce(kb.isHidden, false) <> false THEN 'READER' ELSE team_member.role END) "
                                    "ELSE null END)")
        assert AQL_RULE.endswith('IN ["OWNER", "WRITER", "READER"] ? ((team_grant.role != null AND '
                                 'team_grant.role != "") ? team_grant.role : ((team_grant != null AND kb.isHidden != null AND kb.isHidden != false) '
                                 '? "READER" : team_member.role)) : null)))')

    def test_a_retired_role_reads_as_reader(self) -> None:
        assert "'COMMENTER'" in CYPHER_RULE and "THEN 'READER'" in CYPHER_RULE
        assert '"COMMENTER"' in AQL_RULE and '? "READER"' in AQL_RULE


class TestNeo4jPaths:
    @pytest.mark.asyncio
    async def test_kb_role(self, neo4j: Neo4jProvider) -> None:
        await neo4j.get_user_kb_permission("kb1", "u1", org_id="org-1")

        query = neo4j.client.execute_query.await_args.args[0]
        assert f"collect(DISTINCT {CYPHER_RULE}) AS team_roles" in query
        assert "ut.role" not in query
        assert "direct_role IN ['OWNER', 'WRITER', 'READER']" in query

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored", ["ADMIN", "owner", None])
    async def test_kb_role_other_than_a_kb_role_is_none(self, neo4j: Neo4jProvider, stored: str | None) -> None:
        neo4j.client.execute_query.return_value = [{"role": stored}]

        assert await neo4j.get_user_kb_permission("kb1", "u1", org_id="org-1") is None

    @pytest.mark.asyncio
    async def test_kb_list(self, neo4j: Neo4jProvider) -> None:
        await neo4j.list_user_knowledge_bases("u1", "o1", 0, 10)

        for call in neo4j.client.execute_query.await_args_list:
            assert f"RETURN kb, {CYPHER_RULE} AS stored_role, false AS is_direct" in call.args[0]
            assert "IN ['OWNER', 'WRITER', 'READER']\n" in call.args[0]

    @pytest.mark.parametrize("node_type", ["record", "recordGroup", "app"])
    def test_hub_roles(self, neo4j: Neo4jProvider, node_type: str) -> None:
        cypher = neo4j._get_permission_role_cypher(node_type, "n", "u")

        assert cypher_team_grant_role("team_grant", "team_member", "n" if node_type == "app" else "target") in cypher
        assert "ut.role" not in cypher


class TestArangoPaths:
    @pytest.mark.asyncio
    async def test_kb_role(self, arango: ArangoHTTPProvider) -> None:
        await arango.get_user_kb_permission("kb1", "u1", org_id="org-1")

        query = arango.http_client.execute_aql.await_args.args[0]
        assert f"LET team_role = {aql_team_grant_role('team_grant', 'team_member', 'kb_doc')}" in query
        assert "role: team_info.role" not in query
        assert "FILTER direct_role IN @kb_roles" in query
        assert arango.http_client.execute_aql.await_args.kwargs["bind_vars"]["kb_roles"] == ["OWNER", "WRITER", "READER"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored", ["ADMIN", "owner"])
    async def test_kb_role_other_than_a_kb_role_is_none(self, arango: ArangoHTTPProvider, stored: str) -> None:
        arango.http_client.execute_aql.return_value = [stored]

        assert await arango.get_user_kb_permission("kb1", "u1", org_id="org-1") is None

    @pytest.mark.asyncio
    async def test_kb_list_page_count_and_filters(self, arango: ArangoHTTPProvider) -> None:
        await arango.list_user_knowledge_bases("u1", "o1", 0, 10, permissions=["WRITER"])

        queries = [call.args[0] for call in arango.http_client.execute_aql.await_args_list]
        assert len(queries) == 3
        for query in queries:
            assert f"LET team_role = {AQL_RULE}" in query
            assert 'IN @kb_roles' in query
            assert "team_info" not in query

    @pytest.mark.parametrize("node_type", ["record", "recordGroup", "app"])
    def test_hub_roles(self, arango: ArangoHTTPProvider, node_type: str) -> None:
        aql = arango._get_permission_role_aql(node_type, "n", "u")

        assert aql_team_grant_role("team_grant", "team_member", "n" if node_type == "app" else "org_target_doc") in aql
        assert "RETURN user_team_perm.role" not in aql

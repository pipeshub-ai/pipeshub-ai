"""The role walk of an app returns one row per app, on both graph engines.

A path (a team the user is in that holds the app, a direct grant, the user's own relation, a link) left as a grouping key of
the Cypher walk made it return the app once for each path, and the Knowledge Hub root listed a connector once per team. The
real-graph tests prove the rows; these pin the shape of the generated query, so a change that reintroduces a path as a key
fails without a database.
"""
from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

RPM = "{OWNER: 6, ADMIN: 5, EDITOR: 4, WRITER: 3, READER: 1}"
PATHS = ("own_app_rel", "linked_app", "team_app_rel", "direct_perm", "team_grant", "team_member")


@pytest.fixture
def cypher() -> str:
    return Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._get_app_permission_role_cypher("app", "u", RPM)


@pytest.fixture
def aql() -> str:
    return ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())._get_app_permission_role_aql("app", "u", RPM)


def _collapsed(cypher: str) -> tuple[str, str]:
    """The text up to and including the clause that collapses the paths, and what follows it."""
    head, marker, tail = cypher.partition("AS team_kb_roles_list")
    assert marker, "the paths are collected into one value per app"
    return head + marker, tail


def test_the_paths_are_aggregated_into_one_row_per_app(cypher: str) -> None:
    head, _ = _collapsed(cypher)
    aggregation = head[head.rindex("OPTIONAL MATCH"):]
    for aggregate in ("count(own_app_rel)", "count(linked_app)", "count(team_app_rel)", "count(direct_perm)", "collect(DISTINCT"):
        assert aggregate in aggregation


def test_no_path_is_a_grouping_key_after_the_aggregation(cypher: str) -> None:
    """Only the app and the user are carried; a path variable still bound would again be one row per path."""
    _, tail = _collapsed(cypher)
    for path in PATHS:
        assert not re.search(rf"\b{path}\b", tail), path


def test_the_walk_still_returns_exactly_one_role_column(cypher: str) -> None:
    assert cypher.count("RETURN CASE") == 1 and cypher.rstrip().endswith("}")
    assert "AS permission_role" in cypher


def test_each_arango_path_is_read_as_at_most_one_value(aql: str) -> None:
    for path in ("own_app_rel", "linked_app_rel", "team_app_rel", "direct_perm"):
        assert f"LET {path} = FIRST(" in aql, path
    assert "LET team_kb_roles = (" in aql and "LET team_kb_role = FIRST(" in aql
    # A user not of the app's organisation gets no role before any path is read; then one null check for all paths.
    assert aql.count("RETURN (NOT ") == 1
    # A direct grant on a knowledge base without a knowledge base role counts as no path.
    assert aql.count("(user_app_rel == null AND team_app_rel == null AND team_kb_role == null\n"
                     "                    AND direct_role == null AND (direct_perm == null OR app.type == \"KB\")) ? null") == 1


def test_arango_reads_the_highest_direct_role_when_there_are_several(aql: str) -> None:
    direct = aql[aql.index("LET direct_perm = FIRST("):aql.index("LET team_kb_roles")]
    assert "SORT NOT_NULL(" in direct and "DESC" in direct and "LIMIT 1" in direct

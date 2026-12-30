"""Every org-scope predicate rejects a null or empty organisation, and an unstamped app takes its organisation from its org link."""

from __future__ import annotations

import pytest

from app.services.graph_db.common import org_scope as o

CYPHER = [o.cypher_team_of_org("t", "$o"), o.cypher_group_or_role_of_org("g", "$o"), o.cypher_principal_of_org("p", "$o"),
          o.cypher_app_in_org("a", "$o")]
AQL = [o.aql_team_of_org("t", "@o"), o.aql_group_or_role_of_org("g", "@o"), o.aql_principal_of_org("p", "@o"), o.aql_app_in_org("a", "@o")]


@pytest.mark.parametrize("frag", CYPHER)
def test_every_cypher_predicate_guards_an_empty_org(frag: str) -> None:
    assert o.cypher_has_org("$o") in frag


@pytest.mark.parametrize("frag", AQL)
def test_every_aql_predicate_guards_an_empty_org(frag: str) -> None:
    assert o.aql_has_org("@o") in frag


def test_an_unstamped_app_reads_its_org_from_one_linked_org() -> None:
    assert "ORG_APP_RELATION" in o.cypher_app_org("a") and "all(kh_i IN kh_ids WHERE kh_i = kh_ids[0])" in o.cypher_app_org("a")
    assert "orgAppRelation" in o.aql_app_org("a") and "LENGTH(UNIQUE(" in o.aql_app_org("a") and "== 1" in o.aql_app_org("a")


def test_two_links_from_one_org_still_name_that_org() -> None:
    """Organisations are counted by id, not by link: an unstamped app linked twice from org A is A's. Cypher refuses only a second
    linked organisation with another id; AQL counts the distinct ids of the linking organisations."""
    cypher = o.cypher_app_org("a")
    assert "[(kh_ao:Organization)-[:ORG_APP_RELATION]->(a) WHERE kh_ao.id IS NOT NULL | kh_ao.id]" in cypher
    assert "CASE WHEN all(kh_i IN kh_ids WHERE kh_i = kh_ids[0]) THEN kh_ids[0] END" in cypher
    linked = "UNIQUE(FOR kh_oe IN orgAppRelation FILTER kh_oe._to == a._id RETURN PARSE_IDENTIFIER(kh_oe._from).key)"
    assert f"LENGTH({linked}) == 1 ? FIRST({linked})" in o.aql_app_org("a")


@pytest.mark.parametrize("frag", [o.cypher_principal_of_org("p", "$o"), o.cypher_group_or_role_of_org("g", "$o")])
def test_a_principal_predicate_reads_its_subquery_from_one_case(frag: str) -> None:
    """Neo4j copies what stands under an OR into every term of the WHERE's normal form: with the subquery there, one statement took six
    seconds to plan. One EXISTS, in a CASE branch, is planned once."""
    assert frag.startswith("CASE WHEN ") and frag.endswith(" END")
    assert frag.count("EXISTS {") == 1
    before = frag[:frag.index("EXISTS {")]
    assert before.endswith((" THEN ", " ELSE "))
    assert " OR EXISTS" not in frag and " AND EXISTS" not in frag

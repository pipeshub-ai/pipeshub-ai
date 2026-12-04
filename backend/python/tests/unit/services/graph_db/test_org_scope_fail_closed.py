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


def test_an_unstamped_app_reads_its_org_from_one_link() -> None:
    assert "ORG_APP_RELATION" in o.cypher_app_org("a") and "= 1" in o.cypher_app_org("a")
    assert "orgAppRelation" in o.aql_app_org("a") and "== 1" in o.aql_app_org("a")

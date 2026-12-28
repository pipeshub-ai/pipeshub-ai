"""Neo4j's connector gate reads a grantee's App grants from the grantee up to ``GATE_GRANTEE_SCAN_MAX`` PERMISSION edges and from the
org's Apps beyond, both ways with the same edge test and one App test after them; ArangoDB's reads a membership edge's type only after the edge index has kept
it. A failed gate read raises instead of reading as no App.
The answers are compared on real stores in ``tests/permissions/test_connector_gate_by_org.py``."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.app_visibility import cypher_app_served
from app.services.graph_db.common.org_scope import cypher_app_in_org
from app.services.graph_db.interface.graph_db_provider import GATE_GRANTEE_SCAN_MAX
from app.services.graph_db.neo4j.neo4j_provider import (
    Neo4jProvider,
    _cypher_links_count,
)


@pytest.mark.parametrize("org", ["$org_id", "gateOrg"])
def test_neo4j_admits_the_same_apps_whichever_side_it_reads(org: str) -> None:
    cypher = Neo4jProvider._kh_gate_cypher(org=org, carry="gateOrg" if org == "gateOrg" else "")
    first = cypher[cypher.index("OPTIONAL MATCH (grantee)-[gateRel:USER_APP_RELATION]->(gatedApp:App)"):]
    edge_test = first[first.index("WHERE ") + len("WHERE "):first.index("RETURN gatedApp")].strip()
    assert "'KB'" in edge_test and "gateRel.role" in edge_test
    assert cypher.count(edge_test) == 3, "each way of reading the grants must test the edge the same way"
    # The App's own test (org, limit, served) is dear to plan: once, after the arms, and before anything is called gated.
    arms, after = first.split("AS kh_heldIds")
    app_tests = (cypher_app_in_org("gatedApp", org), _cypher_links_count("gatedApp", "u"), cypher_app_served("gatedApp"))
    admission = after[:after.index("AS gatedApps")]
    assert "gatedApp.id IN kh_heldIds" in admission
    for test in app_tests:
        assert test not in arms
        assert admission.count(test) == 1
        assert cypher.count(test) == 1
    # One degree read for both arms: read in each, a grant committed between the two reads could make both skip.
    assert cypher.count("COUNT { (grantee)-[:PERMISSION]->() }") == 1
    assert "COUNT { (grantee)-[:PERMISSION]->() } AS kh_deg" in cypher
    assert f"kh_deg <= {GATE_GRANTEE_SCAN_MAX}" in cypher and f"kh_deg > {GATE_GRANTEE_SCAN_MAX}" in cypher
    assert f"MATCH (kh_ga:App {{orgId: {org}}})" in cypher
    assert f"MATCH (:Organization {{id: {org}}})-[:ORG_APP_RELATION]->(kh_ga:App)" in cypher


async def test_neo4j_gate_read_failure_raises() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(side_effect=RuntimeError("down"))
    with pytest.raises(RuntimeError):
        await provider.get_gated_apps("u1", "o1")
    with pytest.raises(RuntimeError):
        await provider.get_knowledge_hub_access_context_v2("u1", "o1")


async def test_arango_gate_read_failure_raises() -> None:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock(side_effect=RuntimeError("down"))
    with pytest.raises(RuntimeError):
        await provider.get_gated_apps("u1", "o1")
    with pytest.raises(RuntimeError):
        await provider.get_knowledge_hub_access_context_v2("u1", "o1")


def test_arango_reads_a_membership_edge_only_once_its_target_is_a_principal() -> None:
    """The type of the viewer's PERMISSION edges is read after the edge index has kept those to a group, role or team: reading it
    first would load every edge the viewer holds, grants on records included."""
    aql = ArangoHTTPProvider._kh_gate_aql()
    membership = aql[aql.index("LET kh_via_membership"):aql.index("LET kh_via_org")]
    assert "p.type" not in membership
    assert membership.index('STARTS_WITH(p._to, "teams/")') < membership.index('FILTER DOCUMENT(p._id).type == "USER"')

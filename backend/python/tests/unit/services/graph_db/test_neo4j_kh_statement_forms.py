"""The text rewrites a knowledge-hub statement goes through before it is sent.

Three pure functions decide what Neo4j is asked: lists moved inside one map
parameter, lists a statement does not read left out, and a grant tested from
the node instead of a list of the user's grants. A slip in any of them changes
a permission query silently, so their output is pinned here.
"""

import pytest

from app.models.permission import ORG_SHARE_PERMISSION_TYPES
from app.services.graph_db.neo4j import kh_scope
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

# An organization's edge is a grant only when it is an org-wide share.
ORG_SHARE_TYPES = "[" + ", ".join(f"'{t}'" for t in ORG_SHARE_PERMISSION_TYPES) + "]"


def test_lists_move_inside_one_map_and_longer_names_win() -> None:
    query = "MATCH (n) WHERE n.id IN $ids AND n.g IN $ids_granted AND n.o = $org RETURN n"
    out = kh_scope.lists_in_map(query, ("ids", "ids_granted"))
    assert out == "MATCH (n) WHERE n.id IN $kh_lists.ids AND n.g IN $kh_lists.ids_granted AND n.o = $org RETURN n"


def test_no_list_leaves_the_statement_as_it_is() -> None:
    query = "MATCH (n {id: $id}) RETURN n"
    assert kh_scope.lists_in_map(query, ()) == query


def test_only_the_lists_a_statement_reads_are_sent() -> None:
    query = "UNWIND $kh_page AS item MATCH (n {id: item.id}) WHERE n.x IN $gatedAppIds RETURN n"
    names = ("gatedAppIds", "grantedIds", "kh_page", "kh_placed")
    assert Neo4jProvider._kh_lists_read(query, names) == ("gatedAppIds", "kh_page")


def test_a_name_that_is_a_prefix_of_another_is_not_taken_for_it() -> None:
    assert Neo4jProvider._kh_lists_read("RETURN $granteeIds", ("grant", "granteeIds")) == ("granteeIds",)


_CROSS_CA = " OR ca.id IN $kh_cross"


def test_a_grant_test_is_read_from_the_node() -> None:
    out = Neo4jProvider._kh_grants_by_probe("MATCH (ca) WHERE ca.id IN $grantedIds RETURN ca")
    assert out == (
        "MATCH (ca) WHERE (((ca:Record OR ca:RecordGroup) AND ca.connectorId = $kh_conn"
        " AND NOT coalesce(ca.isDeleted, false)"
        " AND EXISTS { (ca)<-[kh_gp0:PERMISSION]-(kh_gr0)"
        " WHERE (kh_gr0:User OR kh_gr0:Group OR kh_gr0:Role OR kh_gr0:Teams"
        " OR (kh_gr0:Organization AND kh_gp0.type IN ['ORG', 'ORGANIZATION']))"
        " AND kh_gr0.id IN $kh_grantees })" + _CROSS_CA + ") RETURN ca"
    )


def test_a_grant_on_a_node_of_another_connector_is_tested_on_that_node_once() -> None:
    """A grant test also holds for a node of another gated connector the viewer is granted there; written once, however often it is applied
    (the probe form applies it, and the statement runner again)."""
    once = Neo4jProvider._kh_grants_cross("MATCH (ca) WHERE ca.id IN $grantedIds RETURN ca")
    assert once == "MATCH (ca) WHERE (ca.id IN $grantedIds" + _CROSS_CA + ") RETURN ca"
    assert Neo4jProvider._kh_grants_cross(once) == once


def test_the_cross_connector_grant_is_one_list_membership_per_test_never_a_pattern() -> None:
    """The cross-connector half of a grant test is a list membership. A subquery or a pattern per test (one per hop of every walk a
    statement holds) made the browse statements too costly for the planner. Pinned on the real browse rule, in both forms: each
    test adds one membership and no pattern, so the probe form holds one PERMISSION pattern per test, its own."""
    provider = Neo4jProvider.__new__(Neo4jProvider)
    rule = provider._kh_v3_child_rule("c", "p", from_app="FROM", opens="OPENS", state=True, grant_once=True)
    tests = rule.count("$grantedIds")
    assert tests > 3
    listed = Neo4jProvider._kh_grants_cross(rule)
    assert listed.count("$kh_cross") == tests
    assert listed.count("EXISTS") == rule.count("EXISTS") and ":PERMISSION]" not in listed
    # Six of the tests are grant tests of the below-a-seed walk (the check's hop and the seed hop, over two grant tests each, and the walk's own seed test twice),
    # written over the walk's own five-character node names (`kh_zc`, `kh_yc`, so that no name meets the statement's): four characters longer than `c` each.
    walk_names = 6 * (len("kh_zc") - len("c"))
    assert len(listed) - len(rule) <= tests * len("( OR c.id IN $kh_cross)") + walk_names
    probed = Neo4jProvider._kh_grants_by_probe(rule)
    assert probed.count(":PERMISSION]") == tests and probed.count("$kh_cross") == tests


def test_each_grant_test_takes_its_own_grantee_variable() -> None:
    # Fragments nest (a test inside an EXISTS inside a quantified pattern): a
    # reused name would bind to the outer one. The edge is named for the same reason.
    out = Neo4jProvider._kh_grants_by_probe(
        "WHERE a.id IN $grantedIds OR EXISTS { MATCH (b) WHERE b.id IN $grantedIds } OR NOT start.id IN $grantedIds"
    )
    assert "$grantedIds" not in out
    for i, node in enumerate(("a", "b", "start")):
        assert f"({node})<-[kh_gp{i}:PERMISSION]-(kh_gr{i}) WHERE (kh_gr{i}:User OR" in out
        assert f"OR (kh_gr{i}:Organization AND kh_gp{i}.type IN {ORG_SHARE_TYPES}))" in out
        assert f"AND kh_gr{i}.id IN $kh_grantees }}" in out


async def test_a_viewer_linked_to_no_source_account_runs_the_probe_without_the_account_test() -> None:
    """The source-account half of each probe is sent only for a viewer linked to one, by its bare id: every other viewer's statement is the
    one without source accounts, so it plans as it did before they existed."""
    provider = Neo4jProvider.__new__(Neo4jProvider)
    sent: list[tuple[str, dict]] = []

    async def run(query: str, parameters: dict, txn_id: str | None, *, timeout: float | None = None, behind: bool = False) -> list:
        sent.append((query, parameters))
        return []

    provider._kh_run = run
    probe = Neo4jProvider._kh_grants_by_probe("MATCH (ca) WHERE ca.id IN $grantedIds RETURN ca")
    await provider._kh_query(probe, {"kh_conn": "c", "kh_grantees": ["u", "g"]})
    await provider._kh_query(probe, {"kh_conn": "c", "kh_grantees": ["u", "sourceAccounts/u"]})
    (alone, alone_params), (linked, linked_params) = sent
    assert alone == Neo4jProvider._kh_grants_cross(probe).replace("$kh_grantees", "$kh_lists.kh_grantees").replace(
        "$kh_cross", "$kh_lists.kh_cross") and "kh_sa" not in alone_params[Neo4jProvider._KH_LISTS]
    assert ("WHERE (kh_gr0:User|Group|Role|Teams OR (kh_gr0:Organization AND kh_gp0.type IN ['ORG', 'ORGANIZATION']))"
            " AND kh_gr0.id IN $kh_lists.kh_grantees OR kh_gr0:SourceAccount AND kh_gr0.id IN $kh_lists.kh_sa }") in linked
    # the account shares the viewer's id: each is tested under its own label, a User never against the prefixed name
    assert {k: linked_params[Neo4jProvider._KH_LISTS][k] for k in ("kh_grantees", "kh_sa")} == {
        "kh_grantees": ["u", "sourceAccounts/u"], "kh_sa": ["u"]}


def test_a_grant_test_of_another_shape_is_refused_not_dropped() -> None:
    with pytest.raises(ValueError):
        Neo4jProvider._kh_grants_by_probe("WHERE any(g IN $grantedIds WHERE g = n.id)")


def test_the_probe_names_what_makes_a_grant() -> None:
    """The node test must agree with the list it replaces: a record or record
    group of the connector, not deleted, granted by one of the grantees; and an
    organization's edge only when it is an org-wide share."""
    grants = Neo4jProvider._kh_v3_connector_grants_cypher()
    assert "(kh_grantee)-[kh_ge:PERMISSION]->(kh_g:Record|RecordGroup)" in grants
    assert "kh_g.connectorId = $connector_id AND NOT coalesce(kh_g.isDeleted, false)" in grants
    assert f"AND (NOT kh_grantee:Organization OR kh_ge.type IN {ORG_SHARE_TYPES})" in grants
    probe = Neo4jProvider._kh_grants_by_probe("x.id IN $grantedIds")
    assert "(x:Record OR x:RecordGroup)" in probe
    assert "x.connectorId = $kh_conn AND NOT coalesce(x.isDeleted, false)" in probe
    assert f"OR (kh_gr0:Organization AND kh_gp0.type IN {ORG_SHARE_TYPES}))" in probe
    # No other PERMISSION edge reaches the grant list from a grantee that can be
    # an organization: the linked source account's are a user's and its badges'.
    assert grants.count(":PERMISSION]->(") == grants.count("(kh_src)-[kh_e:PERMISSION]->(") + grants.count(
        "(kh_badge)-[:PERMISSION]->("
    ) + 1


def test_the_grantees_of_the_probe_are_the_grantees_of_the_grant_list() -> None:
    """Two statements derive who holds grants for a user in a connector: the grant
    list and the grantee ids the node-side test compares against. They must name
    the same badges and the same linked account."""
    import inspect

    grants = Neo4jProvider._kh_v3_connector_grants_cypher()
    grantees = inspect.getsource(Neo4jProvider._kh_v3_connector_grantees).replace("{{", "{").replace("}}", "}")
    # Every principal the user holds counts, whatever connector it came from, as in the batch check and get_knowledge_hub_access_v3.
    assert "kh_b.connectorId IS NULL" not in grants and "kh_b.connectorId IS NULL" not in grantees
    for fragment in (
        "(u)-[:PERMISSION {{type: 'USER'}}]->(kh_b:Group|Role|Teams)",
        "(u)-[:BELONGS_TO]->(kh_org:Organization)",
        "(u)-[kh_link:AUTHENTICATED_AS]->(kh_src:User|SourceAccount)",
        "WHERE kh_link.connectorId = $connector_id",
        "(kh_src)-[kh_e:PERMISSION]->(kh_b)",
    ):
        assert fragment.replace("{{", "{").replace("}}", "}") in grantees, fragment
        assert fragment.replace("{{", "{").replace("}}", "}") in grants, fragment
    # The source account's organization grants nothing in either.
    assert "(kh_src)-[:BELONGS_TO]" not in grants and "(kh_src)-[:BELONGS_TO]" not in grantees


def test_the_below_a_seed_walk_binds_no_name_the_frontier_binds() -> None:
    """The inline form of `_kh_v3_below_a_seed` is written inside the frontier's quantified pattern, which binds `fp` (and `kh_fs`): a walk that reused one of
    those names would be constrained to the frontier's node and never climb. Written for the parent `fp` and for another name, the text differs by that
    name alone."""
    provider = Neo4jProvider.__new__(Neo4jProvider)
    for state in (False, True):
        for inline in (False, True):
            as_fp = provider._kh_v3_below_a_seed("fp", state=state, inline=inline)
            as_other = provider._kh_v3_below_a_seed("zzparent", state=state, inline=inline)
            assert as_fp.replace("fp", "zzparent") == as_other, (state, inline)

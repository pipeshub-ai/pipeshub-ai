"""A record group the source deleted, kept only while trashed records belong to it (``isDeletedAtSource``), is no row of a knowledge-hub listing on any
store, and PostgreSQL's typed graph holds it as deleted (so its listings skip it and its access check refuses it). The real-store cases are in
``tests/integration/test_record_group_trash_e2e.py`` and ``tests/integration/graph_db/postgres/test_group_deleted_at_source.py``."""
from __future__ import annotations

from app.services.graph_db.arango.arango_http_provider import _aql_read_by_app
from app.services.graph_db.neo4j.neo4j_provider import _cypher_read_by_app
from app.services.graph_db.postgres.kg.model import Snapshot, record_row


def test_every_listing_arm_leaves_out_a_group_deleted_at_the_source() -> None:
    assert "v.isDeletedAtSource != true" in _aql_read_by_app("v")
    assert "NOT coalesce(v.isDeletedAtSource, false)" in _cypher_read_by_app("v")


def test_kg_holds_a_group_deleted_at_the_source_as_deleted_and_nothing_else() -> None:
    org = "org1"
    nodes = {("apps", "a"): {"orgId": org}, ("recordGroups", "gone"): {"connectorId": "a", "orgId": org, "isDeletedAtSource": True},
             ("recordGroups", "live"): {"connectorId": "a", "orgId": org, "isDeletedAtSource": False},
             ("records", "r"): {"connectorId": "a", "orgId": org, "isDeletedAtSource": True}}
    snap = Snapshot(nodes=nodes, edges_to={}, edges_from={}, sk={k: i for i, k in enumerate(nodes, 1)}, org=org)
    assert {k[1]: record_row(k, d, snap)["deleted"] for k, d in nodes.items() if k[0] != "apps"} == {"gone": True, "live": False, "r": False}

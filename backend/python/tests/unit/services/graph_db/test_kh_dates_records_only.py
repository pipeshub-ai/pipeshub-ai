"""A Knowledge listing's date window marked ``KH_DATES_RECORDS_ONLY`` bounds records alone on every store: apps, record
groups and folders pass whatever their own dates. Without the mark the window bounds every node, as before.

These check the condition text; ``tests/integration/graph_db/kh_author_support.py::check_dates_hold_records_not_containers``
lists a real tree on each store."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.utils import KH_DATES_RECORDS_ONLY
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.kg.listing import Params, filters_sql

WINDOW = {"gte": 10, "lte": 20}


def _neo4j(**dates: dict) -> list[str]:
    conditions, _ = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._kh_v2_filters_cypher(**dates)
    return [c for c in conditions if "createdAt" in c or "updatedAt" in c]


def _arango(**dates: dict) -> list[str]:
    conditions, _ = ArangoHTTPProvider(MagicMock(), MagicMock())._kh_v2_filters_aql(**dates)
    return [c for c in conditions if "createdAt" in c or "updatedAt" in c]


def test_neo4j_bounds_every_node_unless_marked() -> None:
    assert _neo4j(created_at=WINDOW) == ["node.createdAt >= $kh_created_gte", "node.createdAt <= $kh_created_lte"]
    assert _neo4j(created_at={**WINDOW, KH_DATES_RECORDS_ONLY: True}, updated_at={"gte": 5, KH_DATES_RECORDS_ONLY: True}) == [
        "(node.nodeType <> 'record' OR (node.createdAt >= $kh_created_gte AND node.createdAt <= $kh_created_lte))",
        "(node.nodeType <> 'record' OR (node.updatedAt >= $kh_updated_gte))",
    ]


def test_arango_bounds_every_node_unless_marked() -> None:
    assert _arango(created_at=WINDOW) == ["node.createdAt >= @kh_created_gte", "node.createdAt <= @kh_created_lte"]
    assert _arango(created_at={**WINDOW, KH_DATES_RECORDS_ONLY: True}) == [
        '(node.nodeType != "record" OR (node.createdAt >= @kh_created_gte AND node.createdAt <= @kh_created_lte))',
    ]


@pytest.mark.parametrize("label", ["created_at", "updated_at"])
def test_postgres_bounds_every_node_unless_marked(label: str) -> None:
    col = "created_ms" if label == "created_at" else "updated_ms"
    p = Params()
    assert filters_sql({label: WINDOW}, p) == f" AND r.{col} >= $1::bigint AND r.{col} <= $2::bigint"
    p = Params()
    assert filters_sql({label: {**WINDOW, KH_DATES_RECORDS_ONLY: True}}, p) == (
        f" AND (r.kind <> 3 OR r.folder OR (r.{col} >= $1::bigint AND r.{col} <= $2::bigint))"
    )
    assert p.values == [10, 20]


def test_a_mark_without_bounds_adds_nothing() -> None:
    assert _neo4j(created_at={KH_DATES_RECORDS_ONLY: True}) == []
    assert _arango(created_at={KH_DATES_RECORDS_ONLY: True}) == []
    assert filters_sql({"created_at": {KH_DATES_RECORDS_ONLY: True}}, Params()) == ""


@pytest.mark.parametrize(("label", "col", "added"), [("created_at", "created_ms", "doc_created_ms"), ("updated_at", "updated_ms", "doc_updated_ms")])
def test_postgres_dates_a_collections_records_by_when_they_were_added(label: str, col: str, added: str) -> None:
    """As Neo4j and ArangoDB date a collection item (``_cypher_kh_date``: the ingest time, else 0): a missing time is 0, a stored 0 stays 0, and a record whose times kg
    could not copy (``kb_odd``) has no date, so no bound admits it. Other rows (a group, a record of another connector) keep the listing's own date. A connector
    listing is unchanged."""
    date = f"(CASE WHEN r.kind = 3 AND r.kb_odd THEN NULL WHEN r.connector_name = 'KB' THEN coalesce(r.{added}, 0) ELSE r.{col} END)"
    p = Params()
    assert filters_sql({label: {**WINDOW, KH_DATES_RECORDS_ONLY: True}}, p, collection=True) == (
        f" AND (r.kind <> 3 OR r.folder OR ({date} >= $1::bigint AND {date} <= $2::bigint))"
    )
    assert p.values == [10, 20]
    assert filters_sql({label: WINDOW}, Params(), collection=False) == f" AND r.{col} >= $1::bigint AND r.{col} <= $2::bigint"
    assert filters_sql({}, Params(), collection=True) == ""

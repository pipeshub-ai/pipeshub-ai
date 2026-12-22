"""The trash purge's store work: each backend's walk names its held parents and hands them to the shared live-child rule;
the failure time; and the shared stuck-purge reset and trash timestamp backfill (``common/trash_rules.py``) on a fake
graph. The real-store behaviour is in the cleanup contract (``tests/cleanup_contract``)."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common import trash_rules
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

LOG = logging.getLogger("trash-purge-store-queries")


def _rows(id_key: str) -> list[dict[str, Any]]:
    rec = lambda key: {id_key: key, "orgId": "org-1", "deletedAtTimestamp": 5, "connectorId": "c"}  # noqa: E731
    return [
        {"rec": rec("free"), "type_doc": None, "skip": False, "held": False},
        {"rec": rec("dead-children"), "type_doc": None, "skip": False, "held": True},
        {"rec": rec("live-child"), "type_doc": None, "skip": False, "held": True},
        {"rec": rec("deleting-connector"), "type_doc": None, "skip": True, "held": True},
    ]


def _live_rule() -> Any:  # noqa: ANN401
    return patch.object(trash_rules, "live_held_records", AsyncMock(return_value=["live-child"]))


# ---- each walk feeds the shared rule ----------------------------------------------------------------------------------------------

def _neo4j(execute: AsyncMock) -> Neo4jProvider:
    provider = Neo4jProvider(LOG, MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = execute
    return provider


async def test_neo4j_walk_hands_its_held_parents_to_the_live_child_rule() -> None:
    execute = AsyncMock(return_value=_rows("id"))
    with patch("app.services.graph_db.neo4j.neo4j_provider.live_held_records", AsyncMock(return_value=["live-child"])) as rule:
        page = await _neo4j(execute).get_purgeable_trashed_records("org-1", 10, limit=5)

    assert page["held"] == 2 and page["liveHeld"] == ["live-child"]
    assert rule.await_args.args[1] == ["dead-children", "live-child"]
    assert "live_child" not in execute.await_args.args[0]


async def test_neo4j_failure_stamps_its_time() -> None:
    execute = AsyncMock(return_value=[{"id": "r1"}])
    assert await _neo4j(execute).record_purge_failure(["r1"], "org-1", "boom", failed_at=42) == 1

    assert "r.purgeLastFailedAt = $failed_at" in execute.await_args.args[0]
    assert execute.await_args.kwargs["parameters"]["failed_at"] == 42


def _arango(rows: Any) -> tuple[ArangoHTTPProvider, AsyncMock]:  # noqa: ANN401
    provider = ArangoHTTPProvider(LOG, MagicMock())
    execute = AsyncMock(return_value=rows)
    provider.execute_query = execute
    return provider, execute


async def test_arango_walk_hands_its_held_parents_to_the_live_child_rule_and_a_dangling_edge_holds_nothing() -> None:
    provider, execute = _arango(_rows("_key"))
    with patch("app.services.graph_db.arango.arango_http_provider.live_held_records", AsyncMock(return_value=["live-child"])) as rule:
        page = await provider.get_purgeable_trashed_records("org-1", 10, limit=5)

    assert page["held"] == 2 and page["liveHeld"] == ["live-child"]
    assert rule.await_args.args[1] == ["dead-children", "live-child"]
    assert "e.relationshipType IN @containment AND child != null" in execute.await_args.args[0]


async def test_arango_failure_stamps_its_time() -> None:
    provider, execute = _arango(["r1"])
    assert await provider.record_purge_failure(["r1"], "org-1", "boom", failed_at=42) == 1

    assert "purgeLastFailedAt: @failed_at" in execute.await_args.args[0]
    assert execute.await_args.kwargs["bind_vars"]["failed_at"] == 42


pg = pytest.importorskip("app.services.graph_db.postgres.provider")

from test_postgres_schema_enforcement import ORG, Harness  # noqa: E402

from app.core.org_context import OrgContext, bind  # noqa: E402


async def test_postgres_walk_hands_its_held_parents_to_the_live_child_rule() -> None:
    provider = pg.PostgresGraphProvider(LOG, MagicMock())
    provider._qrows = AsyncMock(return_value=[{**row, "typ": None} for row in _rows("id")])
    with bind(OrgContext(ORG, "user-1", "job", "job:test", "t")), \
            patch("app.services.graph_db.postgres.trash.live_held_records", AsyncMock(return_value=["live-child"])) as rule:
        page = await provider.get_purgeable_trashed_records(ORG, 10, limit=5)

    assert page["held"] == 2 and page["liveHeld"] == ["live-child"]
    assert rule.await_args.args[1] == ["dead-children", "live-child"]
    assert "live_child" not in provider._qrows.await_args.args[0]


async def test_postgres_failure_stamps_its_time() -> None:
    h = Harness()
    await h.call("record_purge_failure", ["r1"], ORG, "boom", failed_at=42)

    [write] = h.writes
    assert "'purgeLastFailedAt', $5::bigint" in write.sql
    assert write.args[-1] == 42


# ---- the shared rules ---------------------------------------------------------------------------------------------------------------

class FakeGraph:
    """Pages answer ``rows``; ``update_nodes_if`` applies to the keys in ``still`` (the rest changed meanwhile)."""

    def __init__(self, rows: list[dict[str, Any]], still: set[str] | None = None) -> None:
        self.rows, self.still = rows, still
        self.page_kw: dict[str, Any] = {}
        self.updates: dict[str, Any] = {}
        self.update_conds: list = []

    async def get_documents_paginated(self, collection: str, **kw: Any) -> list[dict]:  # noqa: ANN401
        self.page_kw = kw
        return self.rows[: kw["limit"]]

    async def update_nodes_if(self, collection: str, updates: dict, conditions: list) -> list[str]:
        self.updates, self.update_conds = updates, conditions
        return [k for k in updates if self.still is None or k in self.still]


def _ops(conds: list) -> set[tuple[str, str]]:
    return {(c.field, c.op) for c in conds}


async def test_reset_reads_a_bounded_page_and_rechecks_in_the_write() -> None:
    g = FakeGraph([{"_key": "a"}, {"_key": "b"}, {"_key": "c"}], still={"a", "c"})
    assert await trash_rules.reset_stuck_purges(g, "org-1", 5, 1000, limit=3) == 2

    assert g.page_kw["limit"] == 3 and g.page_kw["filters"] == {"orgId": "org-1"}
    assert g.updates == {k: {"purgeAttempts": 0} for k in "abc"}
    assert g.update_conds == g.page_kw["conditions"]
    assert _ops(g.update_conds) == {("orgId", "eq"), ("isDeleted", "is_true"), ("deletedAtTimestamp", "ge"),
                                    ("purgeAttempts", "ge"), ("purgeLastFailedAt", "null_or_le")}


async def test_reset_without_room_or_with_a_caller_transaction() -> None:
    g = FakeGraph([{"_key": "a"}])
    assert await trash_rules.reset_stuck_purges(g, "org-1", 5, 1000, limit=0) == 0
    with pytest.raises(ValueError):
        await trash_rules.reset_stuck_purges(g, "org-1", 5, 1000, limit=5, transaction="t1")


async def test_backfill_stamps_the_update_time_or_now() -> None:
    g = FakeGraph([{"_key": "a", "updatedAtTimestamp": 42}, {"_key": "b"}, {"_key": "c", "updatedAtTimestamp": True}])
    with patch.object(trash_rules, "get_epoch_timestamp_in_ms", return_value=7):
        stamped = await trash_rules.backfill_trash_timestamps(g, "org-1", record_type="ARTIFACT", reasons=["A", "B"], limit=10)

    assert stamped == 3
    assert {k: v["deletedAtTimestamp"] for k, v in g.updates.items()} == {"a": 42, "b": 7, "c": 7}
    assert {v["deleteSource"] for v in g.updates.values()} == {"SYSTEM"}
    assert _ops(g.update_conds) >= {("deletedAtTimestamp", "is_null"), ("recordType", "eq"), ("reason", "one_of")}


async def test_backfill_without_reasons_reads_nothing() -> None:
    g = FakeGraph([{"_key": "a"}])
    assert await trash_rules.backfill_trash_timestamps(g, "org-1", record_type="ARTIFACT", reasons=[], limit=10) == 0
    assert g.page_kw == {}


async def test_live_held_counts_a_live_record_child_only() -> None:
    graph = MagicMock()
    graph.edge_neighbors = AsyncMock(return_value={"p1": ["records/live"], "p2": ["records/trashed"], "p3": ["records/gone"]})
    graph.get_nodes_by_field_in = AsyncMock(return_value=[{"_key": "live", "isDeleted": False}, {"_key": "trashed", "isDeleted": True}])
    assert await trash_rules.live_held_records(graph, ["p1", "p2", "p3", "p4"]) == ["p1"]
    spec = graph.edge_neighbors.await_args.kwargs["match"]
    assert (spec.direction, spec.other_collection, spec.relationship_types) == ("out", "records", ("PARENT_CHILD",))

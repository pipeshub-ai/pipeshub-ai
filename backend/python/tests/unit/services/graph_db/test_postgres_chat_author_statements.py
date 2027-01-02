"""The statements the PostgreSQL chat-author backfill sends, as sent: their shape, which the mocked provider tests cannot show."""
from __future__ import annotations

import re

from tests.unit.services.graph_db.record_query_statements import sent_statements

_CHAT = ("graph.claim_chat_authors", "graph.lock_chat_records", "graph.bare_chat_records", "graph.copy_chat_authors",
         "graph.advance_chat_authors", "graph.get_chat_author_stamps", "graph.unmarked_chat_records")


def _sent(tag: str) -> str:
    found = [sql for sql, t in sent_statements().items() if t == tag]
    assert len(found) == 1, (tag, len(found))
    return " ".join(found[0].split())


def test_every_statement_of_the_backfill_is_sent() -> None:
    for tag in _CHAT:
        _sent(tag)


def test_the_records_are_locked_in_id_order_in_a_statement_of_their_own() -> None:
    lock = _sent("graph.lock_chat_records")
    assert lock.endswith("ORDER BY n.id FOR NO KEY UPDATE")
    assert "graph.edges" not in lock


def test_no_aggregate_sits_beside_an_order_by_of_its_own_select() -> None:
    """PostgreSQL refuses ``count(*) ... ORDER BY`` with no GROUP BY in one SELECT: the copy counts what it inserted outside."""
    copy = _sent("graph.copy_chat_authors")
    inner, outer = copy.rsplit(" SELECT ", 1)
    assert "count(" not in inner and outer.strip() == "count(*) AS added FROM c"
    assert "ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING RETURNING 1" in inner
    for tag in _CHAT:
        sql = _sent(tag)
        for select in re.split(r"\(\s*SELECT|\bSELECT\b", sql):
            if "ORDER BY" in select.split(")")[0] and "GROUP BY" not in select:
                assert not re.search(r"\b(count|sum|max|min|array_agg|jsonb_agg)\s*\(", select.split("ORDER BY")[0]), (tag, select)


def test_no_page_of_records_is_read_by_id_with_a_constant_collection() -> None:
    """A constant ``coll = 'records'`` lets the planner take a partial index of the records led by the org alone (the baseline's
    ``nodes_record_*``), which on the statistics of a first sync reads every record of the org for each page looked up.
    The collection is a subselect, as ``sql_node`` gives it, so only the primary key applies."""
    for tag in _CHAT:
        sql = _sent(tag)
        for found in re.finditer(r"\b(\w+\.)?coll = '(\w+)' AND \1?id =", sql):
            assert found.group(2) != "records", (tag, found.group(0))


def test_the_claim_and_the_cursor_lock_the_app_row_first() -> None:
    for tag in ("graph.claim_chat_authors", "graph.advance_chat_authors"):
        sql = _sent(tag)
        assert re.search(r"WITH a AS \(SELECT n\.id, n\.doc FROM graph\.nodes n WHERE n\.org_id = \$1 AND n\.coll = 'apps' AND n\.id = \$2 AND .* FOR UPDATE\)", sql), tag


def test_the_copied_edge_is_the_connector_writers_edge() -> None:
    copy = _sent("graph.copy_chat_authors")
    for key in ("'edgeType', $4::text", "'origin', $6::text", "'source', r.doc->'connectorId'", "'sourceTimestamp', r.doc->'sourceCreatedAtTimestamp'",
                "'createdAtTimestamp'", "'updatedAtTimestamp'", "jsonb_strip_nulls("):
        assert key in copy, key


def test_only_people_are_found_bare_and_copied() -> None:
    """A member node that is a service account (by ``kind`` or, before ``kind``, by the reserved address) is never an author."""
    for tag in ("graph.bare_chat_records", "graph.copy_chat_authors"):
        sql = _sent(tag)
        assert "coalesce(u.doc->>'kind', '') <> 'service'" in sql, tag
        assert "<> '@service.pipeshub.internal'" in sql, tag


def test_the_unmarked_check_reads_one_page_by_primary_key_and_stops_at_the_first() -> None:
    """The settle step's check: a page of ids the vetted read gave, by primary key (row-level security keeps a condition
    on the document from any other index), stopping at the first chat record that lacks the mark."""
    sql = _sent("graph.unmarked_chat_records")
    assert "n.org_id = $1 AND n.coll = (SELECT 'records'::text) AND n.id = ANY($2::text[])" in sql
    assert "n.doc->>'recordType' = $3 AND NOT (n.doc ? 'authorsPartial')" in sql
    assert sql.endswith("LIMIT 1") and "ORDER BY" not in sql and "count(" not in sql


async def test_the_page_reads_its_edges_under_the_by_key_settings() -> None:
    """Every edge read of the page goes through ``sql_edges_at``, which keeps its endpoint lookup on the index only under
    ``_BY_KEY``: without it a page run on stale statistics can scan the org's edges for each record."""
    from unittest.mock import AsyncMock

    from app.core.org_context import for_org
    from app.services.graph_db.postgres import record_query as rq

    provider = object.__new__(rq.RecordQueryMixin)
    provider._q = AsyncMock(side_effect=[{"done": False, "free": True, "after": None}, 0])  # type: ignore[method-assign]
    with for_org("org-1", job="chat_authors"):
        assert await provider.backfill_chat_authors("org-1", "app-1", limit=10) is True
    claim, page = provider._q.await_args_list
    assert claim.kwargs.get("write") is True
    assert page.kwargs.get("write") is True and page.kwargs.get("settings") == rq._BY_KEY

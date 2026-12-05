"""The page of a job that walks a large graph comes from what the store can hold and what a row measures."""
import pytest

from app.services.graph_db.page_budget import (
    deep_size,
    is_timeout,
    measured_row_bytes,
    next_chunk_rows,
    parse_byte_size,
    process_memory_budget,
    rows_per_page,
)


@pytest.mark.parametrize(("text", "size"), [
    ("2.00GiB", 2 << 30), ("512MiB", 512 << 20), ("512m", 512 << 20), ("1024", 1024), (1024, 1024), ("64KiB", 64 << 10),
    ("0B", 0), ("", 0), (None, 0), ("unbounded", 0), ("12 parsecs", 0),
])
def test_a_size_setting_is_read_as_bytes_and_anything_else_as_none(text, size) -> None:
    assert parse_byte_size(text) == size


def test_a_row_is_measured_as_it_sits_in_memory_on_the_largest_of_the_sample_and_counted_for_each_copy() -> None:
    small, big = {"_key": "a"}, {"_key": "a" * 100, "ids": ["x" * 50, "y" * 50]}
    assert deep_size(big) > deep_size(small) + 200  # the strings and the list inside it count, not only the dict
    assert measured_row_bytes([small, big]) == deep_size(big)
    assert measured_row_bytes([small, big], copies=3) == 3 * deep_size(big)
    assert measured_row_bytes([]) == 0


def test_the_page_is_the_budget_over_the_row_and_the_fallback_when_either_is_unknown() -> None:
    assert rows_per_page(1_000_000, 400, fallback=500) == 2500
    assert rows_per_page(10, 400, fallback=500) == 1  # never an empty page
    assert rows_per_page(0, 400, fallback=500) == 500  # no budget
    assert rows_per_page(1_000_000, 0, fallback=500) == 500  # nothing was measured


def test_the_process_budget_is_a_share_of_the_tighter_of_available_memory_and_the_cgroup_limit(tmp_path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 99999999 kB\nMemAvailable:    8388608 kB\n")  # 8 GiB
    cgroup = tmp_path / "memory.max"
    share = 64
    assert process_memory_budget(meminfo=str(meminfo), cgroup_limits=(str(cgroup),)) == (8 << 30) // share  # no cgroup file
    cgroup.write_text("max\n")
    assert process_memory_budget(meminfo=str(meminfo), cgroup_limits=(str(cgroup),)) == (8 << 30) // share  # no limit
    cgroup.write_text(str(2 << 30))
    assert process_memory_budget(meminfo=str(meminfo), cgroup_limits=(str(cgroup),)) == (2 << 30) // share  # a tighter limit
    cgroup.write_text(str(64 << 30))
    assert process_memory_budget(meminfo=str(meminfo), cgroup_limits=(str(cgroup),)) == (8 << 30) // share  # a looser one
    assert process_memory_budget(meminfo=str(tmp_path / "none"), cgroup_limits=()) == 0  # nothing readable


async def test_neo4j_reads_its_per_transaction_cap_once_and_zero_when_it_cannot() -> None:
    """The shipped Neo4j answers ``0B`` (no cap); a configured one answers a size. Mutant: a cap that is always 0."""
    from unittest.mock import AsyncMock, MagicMock

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    def provider(answer: object) -> Neo4jProvider:
        p = object.__new__(Neo4jProvider)
        p.logger = MagicMock()  # a failed read is logged
        p.client = MagicMock()
        p.client.execute_query = answer
        return p

    configured = provider(AsyncMock(return_value=[{"value": "2.00GiB"}]))
    assert await configured.transaction_memory_cap() == 2 << 30
    assert await configured.transaction_memory_cap() == 2 << 30
    assert configured.client.execute_query.await_count == 1  # read once
    assert "db.memory.transaction.max" in configured.client.execute_query.await_args.args[0]
    assert await provider(AsyncMock(return_value=[{"value": "0B"}])).transaction_memory_cap() == 0
    assert await provider(AsyncMock(return_value=[])).transaction_memory_cap() == 0
    assert await provider(AsyncMock(side_effect=RuntimeError("no such setting"))).transaction_memory_cap() == 0


def test_the_next_chunk_is_the_stores_timeout_share_over_the_time_per_row_of_the_one_before() -> None:
    # 100 rows took 1 s: 0.01 s a row; a 120 s timeout allows 30 s of it, 3000 rows, but not more than 4x the last chunk
    assert next_chunk_rows(100, 1.0, 120.0, 10_000) == 400
    assert next_chunk_rows(1000, 10.0, 120.0, 10_000) == 3000
    assert next_chunk_rows(1000, 10.0, 120.0, 500) == 500  # never more than is left
    assert next_chunk_rows(1000, 600.0, 120.0, 10_000) == 50  # a slow chunk shrinks the next
    assert next_chunk_rows(1000, 1e6, 120.0, 10_000) == 1  # never an empty chunk
    assert next_chunk_rows(100, 1.0, 0.0, 777) == 777  # no timeout reported: the rest, and a timeout halves it
    assert next_chunk_rows(100, 1.0, 120.0, 0) == 0


@pytest.mark.parametrize(("error", "timed_out"), [
    (RuntimeError("TransactionTimedOutClientConfiguration: terminated"), True),
    (TimeoutError("read timeout"), True),
    (RuntimeError("the statement timed out"), True),
    (ValueError("DeadlockDetected"), False),
])
def test_a_cancelled_for_time_error_is_told_from_any_other(error, timed_out) -> None:
    assert is_timeout(error) is timed_out


def test_arango_gives_every_writer_the_same_key_for_the_same_edge_and_a_different_one_for_another() -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    p = object.__new__(ArangoHTTPProvider)
    key = p.deterministic_edge_key("records/r1", "recordGroups/g1", "belongsTo")
    assert key == p.deterministic_edge_key("records/r1", "recordGroups/g1", "belongsTo")
    assert key != p.deterministic_edge_key("records/r1", "recordGroups/g1", "PARENT_CHILD")
    assert key != p.deterministic_edge_key("records/r2", "recordGroups/g1", "belongsTo")
    assert key.startswith("u1-") and len(key) == 35 and key[3:].isalnum()  # a valid, bounded _key


def test_neo4j_needs_no_edge_key_and_reports_its_transaction_timeout() -> None:
    from unittest.mock import MagicMock

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    p = object.__new__(Neo4jProvider)
    p.client = MagicMock(_transaction_timeout=120.0)
    assert p.deterministic_edge_key("a/1", "b/2", "k") is None
    import asyncio
    assert asyncio.run(p.transaction_timeout_seconds()) == 120.0


def test_the_neo4j_walk_index_of_a_record_group_is_built_for_the_walk_and_not_with_the_schema() -> None:
    """Without (orgId, recordGroupId, id) each page of the backfill sorts what is left of the group (4.75x on 300k); it is not a permanent index."""
    import asyncio
    from unittest.mock import AsyncMock

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    p = object.__new__(Neo4jProvider)
    assert "record_org_group_id" not in " ".join(p._generate_performance_indexes())
    p.client = AsyncMock()
    asyncio.run(p.ensure_record_group_walk_index())
    asyncio.run(p.drop_record_group_walk_index())
    statements = [c.args[0] for c in p.client.execute_query.await_args_list]
    assert "CREATE INDEX record_org_group_id IF NOT EXISTS FOR (n:Record) ON (n.orgId, n.recordGroupId, n.id)" in statements
    assert "DROP INDEX record_org_group_id IF EXISTS" in statements
    # the wait is for this index, not for every index of the database (an unrelated failed one would fail the migration)
    waits = [c for c in p.client.execute_query.await_args_list if "awaitIndex" in c.args[0]]
    assert [(c.args[0], c.kwargs["parameters"]) for c in waits] == [("CALL db.awaitIndex($name, 600)", {"name": "record_org_group_id"})]


def test_a_cgroup_that_is_nearly_full_leaves_a_share_of_what_is_left_not_of_its_limit(tmp_path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemAvailable: {8 << 20} kB\n")
    limit = tmp_path / "memory.max"
    limit.write_text(str(2 << 30))
    (tmp_path / "memory.current").write_text(str((2 << 30) - (64 << 20)))
    assert process_memory_budget(meminfo=str(meminfo), cgroup_limits=(str(limit),)) == (64 << 20) // 64
    # file cache the group can drop is not in use
    (tmp_path / "memory.stat").write_text(f"anon 1\ninactive_file {1 << 30}\n")
    assert process_memory_budget(meminfo=str(meminfo), cgroup_limits=(str(limit),)) == ((64 << 20) + (1 << 30)) // 64


def test_a_cgroup_with_nothing_left_is_the_smallest_page_not_the_default_one(tmp_path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemAvailable: {8 << 20} kB\n")
    limit = tmp_path / "memory.max"
    limit.write_text(str(2 << 30))
    (tmp_path / "memory.current").write_text(str(2 << 30))      # everything in use
    budget = process_memory_budget(meminfo=str(meminfo), cgroup_limits=(str(limit),))
    assert budget == 1
    assert rows_per_page(budget, 1000, fallback=5000) == 1      # not the fallback an unreadable budget gets
    assert process_memory_budget(meminfo=str(tmp_path / "none"), cgroup_limits=()) == 0


def test_the_arango_walk_index_is_the_groups_records_in_key_order_and_is_dropped_by_name() -> None:
    import asyncio
    import logging
    from unittest.mock import AsyncMock, MagicMock

    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    p = ArangoHTTPProvider(logging.getLogger("t"), MagicMock())
    p.http_client = AsyncMock()
    p.http_client.get_indexes.return_value = [
        {"id": "records/1", "name": "other", "fields": ["orgId", "recordGroupId", "indexingStatus"]},
        {"id": "records/2", "name": "records_org_group_key", "fields": ["orgId", "recordGroupId", "_key"]},
    ]
    asyncio.run(p.ensure_record_group_walk_index())
    asyncio.run(p.drop_record_group_walk_index())
    p.http_client.ensure_persistent_index.assert_awaited_once_with("records", ["orgId", "recordGroupId", "_key"], name="records_org_group_key")
    p.http_client.drop_index.assert_awaited_once_with("records/2")

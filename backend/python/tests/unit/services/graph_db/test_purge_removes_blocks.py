"""The trash purge removes the code blocks of the records it purged (CG24), after its commit, on Neo4j and ArangoDB.

Blocks join their record by ``recordId``, not by an edge, so the purge statement leaves them. The block delete is
guarded (a record re-created under the same id keeps its blocks), runs only for the due ids, is logged and not raised
without a caller transaction, and is raised inside one. The real-store checks are in
``tests/integration/graph_db/test_purge_blocks_real_backends.py``.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import for_org
from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.services.graph_db.arango import arango_http_provider as arango_module
from app.services.graph_db.neo4j import neo4j_provider as neo4j_module
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.log_capture import assert_not_logged_mock, warnings_of
from tests.unit.services.graph_db.test_arango_purge_locks import _purging

GUARDED = {"only_if_record_gone": True, "raise_edge_errors": True}


def _neo4j(monkeypatch: pytest.MonkeyPatch) -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(spec=logging.Logger), MagicMock())
    provider._purge_write = AsyncMock(return_value=[
        {"id": "due", "due": True, "rec": {"id": "due"}, "type_doc": None},
        {"id": "kept", "due": False, "rec": {"id": "kept"}, "type_doc": None},
    ])
    provider._trash_purge_row = AsyncMock(side_effect=lambda rec, *_: {"id": rec["id"]})
    provider.delete_blocks_for_records = AsyncMock(return_value=3)
    monkeypatch.setattr(neo4j_module, "record_taxonomy_refs", AsyncMock(return_value={}))
    return provider


class TestNeo4j:
    async def test_the_due_records_blocks_go_guarded_and_the_kept_ones_stay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = _neo4j(monkeypatch)
        result = await provider.purge_trashed_records(["due", "kept"], "org-1", 10)
        assert result == {"purged": [{"id": "due"}], "kept": ["kept"]}
        provider.delete_blocks_for_records.assert_awaited_once_with(["due"], transaction=None, **GUARDED)

    async def test_nothing_due_deletes_no_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = _neo4j(monkeypatch)
        provider._purge_write.return_value = [{"id": "kept", "due": False, "rec": {"id": "kept"}, "type_doc": None}]
        await provider.purge_trashed_records(["kept"], "org-1", 10)
        provider.delete_blocks_for_records.assert_not_awaited()

    async def test_a_failed_block_delete_is_logged_and_the_purge_still_answers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = _neo4j(monkeypatch)
        provider.delete_blocks_for_records.side_effect = RuntimeError("secret query text")
        result = await provider.purge_trashed_records(["due", "kept"], "org-1", 10)
        assert result["purged"] == [{"id": "due"}]
        (call,) = warnings_of(provider.logger)
        assert call.args[1] == "graph.provider.step_failed"
        assert_not_logged_mock(provider.logger, "secret query text")

    async def test_inside_a_callers_transaction_the_failure_is_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = _neo4j(monkeypatch)
        provider.delete_blocks_for_records.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            await provider.purge_trashed_records(["due"], "org-1", 10, transaction="callers")

    async def test_the_guard_is_in_the_deleting_statement(self) -> None:
        provider = Neo4jProvider(MagicMock(spec=logging.Logger), MagicMock())
        provider._delete_blocks_where = AsyncMock(return_value=0)
        await provider.delete_blocks_for_records(["r1"], only_if_record_gone=True)
        assert "NOT EXISTS { MATCH (:Record {id: n.recordId}) }" in provider._delete_blocks_where.await_args.args[0]
        await provider.delete_blocks_for_records(["r1"])
        assert "NOT EXISTS" not in provider._delete_blocks_where.await_args.args[0]

    async def test_the_janitor_does_not_scan_while_its_index_is_not_online(self) -> None:
        """The walk is a background scan: with the index still building it is skipped for the pass, not run as a label scan."""
        provider = Neo4jProvider(MagicMock(spec=logging.Logger), MagicMock())
        provider._index_ready = AsyncMock(return_value=False)
        provider.client = MagicMock(execute_query=AsyncMock(return_value=[]))
        with pytest.raises(GraphIndexNotReady):
            await provider.delete_orphan_blocks("org-1", after=None, limit=10, older_than_ms=0, dry_run=True)
        provider.client.execute_query.assert_not_awaited()


class TestArango:
    async def test_the_due_records_blocks_go_guarded_after_the_commit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = _purging(monkeypatch, [[1]])
        provider.execute_query.return_value = [
            {"record": {"_key": "r1"}, "due": True, "type_target": None},
            {"record": {"_key": "k1"}, "due": False, "type_target": None},
        ]
        order: list[str] = []
        provider.http_client.commit_transaction.side_effect = lambda *_: order.append("commit")
        provider.delete_blocks_for_records = AsyncMock(side_effect=lambda *_, **__: order.append("blocks"))
        result = await provider.purge_trashed_records(["r1"], "org-1", 10)
        assert result == {"purged": [{"id": "r1"}], "kept": ["k1"]}
        provider.delete_blocks_for_records.assert_awaited_once_with(["r1"], transaction=None, **GUARDED)
        assert order == ["commit", "blocks"]

    async def test_a_failed_block_delete_is_logged_and_the_purge_still_answers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = _purging(monkeypatch, [[1]])
        provider.logger = MagicMock(spec=logging.Logger)
        provider.delete_blocks_for_records = AsyncMock(side_effect=RuntimeError("write-write conflict"))
        result = await provider.purge_trashed_records(["r1"], "org-1", 10)
        assert result["purged"] == [{"id": "r1"}]
        assert len(warnings_of(provider.logger)) == 1
        assert_not_logged_mock(provider.logger, "write-write conflict")

    async def test_inside_a_callers_transaction_the_failure_is_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = _purging(monkeypatch, [[1]])
        provider.delete_blocks_for_records = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError):
            await provider.purge_trashed_records(["r1"], "org-1", 10, transaction="callers")

    async def test_the_guard_and_raise_edge_errors_reach_the_delete(self) -> None:
        provider = arango_module.ArangoHTTPProvider(logging.getLogger("t"), MagicMock())
        provider._delete_blocks_where = AsyncMock(return_value=0)
        await provider.delete_blocks_for_records(["r1"], only_if_record_gone=True, raise_edge_errors=True)
        args = provider._delete_blocks_where.await_args
        assert "FILTER r._key == block.recordId LIMIT 1 RETURN 1) == 0" in args.args[0]
        assert args.kwargs == {"raise_edge_errors": True}


class TestPostgres:
    async def test_a_run_for_one_org_reads_and_deletes_in_that_org_only(self) -> None:
        """Every statement of an org-A run gets org A as $1, which binds each graph table it names, so org B's orphan blocks are never seen or deleted."""
        from app.services.graph_db.postgres.codegraph import CodeGraphMixin

        calls: list[tuple[str, tuple]] = []

        class Tx:
            async def fetch(self, sql: str, *args: object) -> list[dict]:
                calls.append((sql, args))
                return [{"id": "b1", "rid": "gone"}] if "orphan_blocks_page" in sql else []

            async def fetchval(self, sql: str, *args: object) -> int:
                calls.append((sql, args))
                return 1

        async def q(fn: object, _txn: object, **_k: object) -> object:
            return await fn(Tx())  # type: ignore[operator]

        pg = CodeGraphMixin.__new__(CodeGraphMixin)
        pg._q = q  # type: ignore[method-assign]
        for dry_run in (True, False):
            with for_org("org-A", job="janitor.orphanCodeBlocks"):      # the bound org counts, not the argument (shadow mode lets it by)
                await pg.delete_orphan_blocks("org-B", after=None, limit=10, older_than_ms=0, dry_run=dry_run)
        assert len(calls) == 7 and any("delete_orphan_blocks" in sql for sql, _ in calls)
        at = next(i for i, (sql, _) in enumerate(calls) if "delete_orphan_blocks" in sql)
        assert "orphan_blocks_lock" in calls[at - 1][0] and "FOR UPDATE" in calls[at - 1][0]  # the rows are locked before the delete reads them
        for sql, args in calls:
            assert args[0] == "org-A" and "$1" in sql, sql      # test_postgres_org_predicates checks each table binds $1

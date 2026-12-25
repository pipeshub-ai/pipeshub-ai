"""Every delete says, of each record it removed, whether the connector's record counts held it (``counted_in_stats``).

A sync's "removed" is the number of those. A removal also takes folders, internal records (a table's columns) and
records already in the trash, which the counts never showed: one dropped table read "4 removed".
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import FOLDER_MIME_TYPES, MimeTypes
from app.core.org_context import for_org
from app.services.graph_db.common.utils import counted_in_stats, soft_delete_result
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.unit.services.graph_db.test_delete_payload_taxonomy_refs import (
    _arango,
    _arango_recursive,
    _neo4j,
    _neo4j_inventory,
    _run_with,
)

# What one removal reaches, and which of it the counts held.
REMOVED = {
    "folder": ({"mimeType": MimeTypes.FOLDER.value}, False),
    "file": ({"mimeType": "application/pdf"}, True),
    "page": ({}, True),
    "column": ({"isInternal": True}, False),
    "stand-in": ({"isPlaceholder": True}, False),
    "trashed": ({"isDeleted": True}, False),
}
COUNTED = {key: counted for key, (_, counted) in REMOVED.items()}


def _records(key_field: str) -> list[dict]:
    return [{key_field: key, "recordName": key, "connectorId": "conn-1", **fields} for key, (fields, _) in REMOVED.items()]


def _said(entries: list[dict]) -> dict[str, bool]:
    return {e["record_id"]: e["counted"] for e in entries}


@pytest.mark.parametrize(
    ("record", "counted"),
    [*REMOVED.values(), *[({"mimeType": mime}, False) for mime in FOLDER_MIME_TYPES], ({"mimeType": None}, True)],
)
def test_the_rule_is_the_filter_of_the_connector_stats(record: dict, counted: bool) -> None:
    assert counted_in_stats(record) is counted


def test_a_soft_delete_result_says_it_of_each_record_it_marked() -> None:
    marked = [{"id": key, **fields} for key, (fields, _) in REMOVED.items() if key != "trashed"]
    result = soft_delete_result(["folder"], ["folder"], marked, "batch-1")
    assert _said(result["soft_deleted_records"]) == {k: v for k, v in COUNTED.items() if k != "trashed"}


class TestArango:
    @pytest.mark.parametrize("call", ["recursive", "single"])
    async def test_a_hard_delete_says_it_of_each_record(self, call: str) -> None:
        provider = _arango()
        result = await _run_with(
            _arango_recursive(provider, _records("_key"), []),
            lambda: provider.delete_records_recursive(["folder"], "conn-1") if call == "recursive"
            else provider.delete_single_record("folder"),
        )
        assert _said(result["deleted_records"]) == COUNTED

    async def test_a_soft_delete_reads_the_fields_the_rule_needs(self) -> None:
        provider = _arango()
        provider.begin_transaction = AsyncMock(return_value="txn1")
        provider.commit_transaction = AsyncMock()
        marked = [{"id": "folder", "mimeType": MimeTypes.FOLDER.value}, {"id": "file", "mimeType": "application/pdf"},
                  {"id": "column", "isInternal": True}]
        provider.execute_query = AsyncMock(side_effect=[
            [{"root_keys": ["folder"], "tree_keys": ["folder", "file", "column"], "keys": ["folder", "file", "column"], "guard_edges": []}],
            marked,
            [],     # the marked records' link key edges move in the same transaction
        ])

        result = await provider.soft_delete_records(["folder"], "conn-1", delete_source="CONNECTOR", batch_id="b1")

        mark_statement = provider.execute_query.await_args_list[1].args[0]
        for field in ("isInternal: NEW.isInternal", "isPlaceholder: NEW.isPlaceholder", "mimeType: NEW.mimeType"):
            assert field in mark_statement
        assert _said(result["soft_deleted_records"]) == {"folder": False, "file": True, "column": False}


class TestNeo4j:
    @pytest.mark.parametrize("call", ["recursive", "single"])
    async def test_a_hard_delete_says_it_of_each_record(self, call: str) -> None:
        provider = _neo4j([], inventory=_neo4j_inventory(_records("id")))
        result = await (
            provider.delete_records_recursive(["folder"], "conn-1") if call == "recursive"
            else provider.delete_single_record("folder")
        )
        assert _said(result["deleted_records"]) == COUNTED

    async def test_a_soft_delete_reads_the_fields_the_rule_needs(self) -> None:
        provider = _neo4j([])
        marked = [{"id": "folder", "mimeType": MimeTypes.FOLDER.value}, {"id": "file", "mimeType": "application/pdf"},
                  {"id": "column", "isInternal": True}]
        provider.client.execute_query = AsyncMock(side_effect=[
            [{"root_keys": ["folder"]}], [{"root_keys": ["folder"], "marked": marked}],
        ])

        result = await provider.soft_delete_records(["folder"], "conn-1", delete_source="CONNECTOR", batch_id="b1")

        mark_statement = provider.client.execute_query.await_args_list[1].args[0]
        for field in ("isInternal: r.isInternal", "isPlaceholder: r.isPlaceholder", "mimeType: r.mimeType"):
            assert field in mark_statement
        assert _said(result["soft_deleted_records"]) == {"folder": False, "file": True, "column": False}


class TestPostgres:
    @staticmethod
    def _provider() -> PostgresGraphProvider:
        provider = PostgresGraphProvider(logging.getLogger("t"), MagicMock())
        provider.commit_transaction = AsyncMock()
        provider.rollback_transaction = AsyncMock()
        return provider

    @pytest.mark.parametrize("call", ["recursive", "single"])
    async def test_a_hard_delete_says_it_of_each_record(self, call: str) -> None:
        provider = self._provider()
        provider._inventory = AsyncMock(return_value=(["folder"], [(r, None) for r in _records("id")]))
        provider._q = AsyncMock()
        with for_org("org-1", job="t"):
            result = await (
                provider.delete_records_recursive(["folder"], "conn-1", transaction="txn1") if call == "recursive"
                else provider.delete_single_record("folder", transaction="txn1")
            )
        assert result["success"] is True
        assert _said(result["deleted_records"]) == COUNTED

    async def test_a_soft_delete_says_it_from_the_documents_it_walked(self) -> None:
        provider = self._provider()
        live = {r["id"]: r for r in _records("id") if r["id"] != "trashed"}
        provider._walk_subtree = AsyncMock(return_value=(["folder"], live, {}))
        marked = [{"id": key, "name": key, "vrid": None, "oid": "org-1"} for key in live]
        # The mark, then the move of the marked records' link key edges (no key edges here).
        tx = MagicMock(fetch=AsyncMock(side_effect=[marked, []]))

        async def q(fn: object, _transaction: object, *, write: bool = False) -> object:
            return await fn(tx)

        provider._q = q
        with for_org("org-1", job="t"):
            result = await provider.soft_delete_records(
                ["folder"], "conn-1", delete_source="CONNECTOR", batch_id="b1", transaction="txn1",
            )
        assert _said(result["soft_deleted_records"]) == {k: v for k, v in COUNTED.items() if k != "trashed"}

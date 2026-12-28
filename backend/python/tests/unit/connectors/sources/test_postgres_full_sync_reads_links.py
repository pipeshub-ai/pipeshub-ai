"""A full PostgreSQL sync hands every table to the save with its foreign keys read, changed or not.

A full sync starts with the connector's sync points deleted. A link repair relies on
that sync re-reading the links of a table unchanged since the last sync: a table
skipped as unchanged, or handed over with ``related_external_records`` None, keeps
whatever links were stored.
"""

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.postgres.connector import (
    PostgreSQLConnector,
    PostgresTableState,
)
from app.models.entities import SQLTableRecord
from app.sources.client.postgres.postgres import PostgreSQLResponse
from tests.support.data_store import runs_in_its_transaction

TABLES = {"public.orders": ["id", "customer_id"], "public.customers": ["id"]}


def _response(data: list | dict) -> PostgreSQLResponse:
    return PostgreSQLResponse(success=True, data=data, error=None)


class _World:
    """A database whose tables never change, and the records the processor keeps of it."""

    def __init__(self) -> None:
        self.records: dict[str, Any] = {}
        self.handed: list[Any] = []
        processor = MagicMock()
        processor.org_id = "org-pg-1"
        processor.on_new_app_users = AsyncMock()
        processor.on_new_record_groups = AsyncMock()
        processor.on_sql_records_deleted = AsyncMock(return_value=[])
        processor.on_sql_record_groups_deleted = AsyncMock()
        processor.sql_tables_to_relate_again = AsyncMock(return_value=set())
        processor.get_all_active_users = AsyncMock(return_value=[])
        processor.full_sync_running = MagicMock(return_value=True)
        processor.note_kept_records = MagicMock()
        processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_record_id, **_: self.records.get(external_record_id)
        )
        processor.get_records_by_record_type = AsyncMock(
            side_effect=lambda connector_id, record_type: [
                r for r in self.records.values() if r.record_type == record_type
            ]
        )
        processor.on_new_records = AsyncMock(side_effect=self._write)
        config = MagicMock()
        config.get_config = AsyncMock()
        self.connector = connector = PostgreSQLConnector(
            logger=logging.getLogger("test.postgres.full_sync_links"),
            data_entities_processor=processor,
            data_store_provider=runs_in_its_transaction(MagicMock()),
            config_service=config,
            connector_id="conn-pg-1",
        )
        connector.database_oid = 16384
        connector.database_name = "testdb"
        connector.data_source = self._source()
        connector._create_app_users = AsyncMock()
        connector._get_current_table_states = AsyncMock(side_effect=lambda *_: ({
            fqn: PostgresTableState(
                schema_name=fqn.split(".")[0], table_name=fqn.split(".")[1], column_hash="h", n_tup_ins=1,
            )
            for fqn in TABLES
        }, set()))
        # A full sync runs after its sync points were deleted.
        connector.tables_sync_point = MagicMock()
        connector.tables_sync_point.read_sync_point = AsyncMock(return_value={})
        connector.tables_sync_point.update_sync_point = AsyncMock()
        world = self

        class Tx:
            async def __aenter__(self) -> "Tx":
                return self

            async def __aexit__(self, *exc) -> bool:
                return False

            async def get_records_by_parent(self, connector_id, parent, record_type=None) -> list:
                return [r for r in world.records.values() if r.parent_external_record_id == parent]

            async def get_nodes_by_filters(self, collection, filters) -> list:
                return []

        connector.data_store_provider.transaction = MagicMock(side_effect=lambda: Tx())

    @staticmethod
    def _source() -> MagicMock:
        ds = MagicMock()
        ds.list_schemas = AsyncMock(return_value=_response([{"name": "public"}]))
        ds.list_tables = AsyncMock(return_value=_response([{"name": fqn.split(".")[1]} for fqn in sorted(TABLES)]))
        ds.get_table_info = AsyncMock(side_effect=lambda schema, table: _response({
            "name": table,
            "columns": [{"name": c, "data_type": "integer"} for c in TABLES[f"{schema}.{table}"]],
        }))
        ds.get_foreign_keys = AsyncMock(side_effect=lambda schema, table: _response([
            {
                "constraint_name": "orders_customer_fk",
                "column_name": "customer_id",
                "foreign_table_schema": "public",
                "foreign_table_name": "customers",
                "foreign_column_name": "id",
            },
        ] if table == "orders" else []))
        ds.get_primary_keys = AsyncMock(return_value=_response([{"column_name": "id"}]))
        ds.fetch_column_statistics = AsyncMock(return_value=None)
        return ds

    async def _write(self, batch, **_) -> None:
        for record, _ in batch:
            self.handed.append(record)
            stored = self.records.get(record.external_record_id)
            if stored is not None:
                record.id = stored.id
            self.records[record.external_record_id] = record

    async def full_sync(self) -> None:
        self.handed = []
        with patch(
            "app.connectors.sources.postgres.connector.load_connector_filters",
            new_callable=AsyncMock, return_value=(FilterCollection(), FilterCollection()),
        ), patch("app.connectors.sources.postgres.connector.asyncio.sleep", new_callable=AsyncMock):
            await self.connector.run_sync()


@pytest.mark.asyncio
async def test_a_full_sync_hands_an_unchanged_table_to_the_save_with_its_links_read() -> None:
    world = _World()
    await world.full_sync()
    before = world.records["public.orders"]

    await world.full_sync()

    assert world.connector.sync_stats.errors == 0
    tables = [r for r in world.handed if isinstance(r, SQLTableRecord) and r.external_record_id == "public.orders"]
    assert len(tables) == 1
    table = tables[0]
    # Unchanged: the stored record and revision are the ones the first sync wrote.
    assert table.id == before.id
    assert table.external_revision_id == before.external_revision_id
    assert table.related_external_records is not None
    assert [
        (r.external_record_id, r.relation_type, r.source_column, r.target_column)
        for r in table.related_external_records
    ] == [("public.customers", RecordRelations.FOREIGN_KEY, "customer_id", "id")]

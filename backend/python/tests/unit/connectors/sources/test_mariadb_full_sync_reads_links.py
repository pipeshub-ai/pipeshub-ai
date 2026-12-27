"""A full MariaDB sync hands every table to the save with its foreign keys read, changed or not.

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
from app.connectors.sources.mariadb.connector import MariaDBConnector
from app.models.entities import SQLTableRecord
from app.sources.client.mariadb.mariadb import MariaDBResponse
from app.sources.external.mariadb.mariadb_ import (
    CatalogTable,
    ColumnInfo,
    ForeignKeyInfo,
)

DB = "shop"
COLUMNS = {"orders": ["id", "customer_id"], "customers": ["id"]}
FOREIGN_KEYS = {
    "orders": [{
        "constraint_name": "orders_customer_fk",
        "column_name": "customer_id",
        "foreign_database": DB,
        "foreign_table_name": "customers",
        "foreign_column_name": "id",
    }],
    "customers": [],
}


def _ok(data: Any) -> MariaDBResponse:  # noqa: ANN401
    return MariaDBResponse(success=True, data=data)


class _Source:
    """A database whose tables never change."""

    @staticmethod
    def _columns(name: str) -> list[ColumnInfo]:
        return [
            ColumnInfo(name=c, data_type="int", nullable=c != "id", is_primary_key=c == "id", is_unique=c == "id")
            for c in COLUMNS[name]
        ]

    async def read_catalog(self, database: str) -> dict[str, CatalogTable]:
        return {
            name: CatalogTable(
                columns=self._columns(name), primary_keys=["id"],
                foreign_keys=[ForeignKeyInfo.model_validate(fk) for fk in FOREIGN_KEYS[name]],
            )
            for name in COLUMNS
        }

    async def read_table_ids(self, database: str) -> dict[str, int]:
        return {name: 100 + i for i, name in enumerate(sorted(COLUMNS))}

    async def get_table_stats(self, databases: Any = None) -> MariaDBResponse:  # noqa: ANN401
        return _ok([
            {"database_name": DB, "table_name": name, "n_live_tup": 1, "last_updated": "2026-01-01T00:00:00",
             "create_time": "2025-01-01T00:00:00", "auto_increment": 10}
            for name in sorted(COLUMNS)
        ])

    async def get_table_info(self, table: str, database: str | None = None) -> MariaDBResponse:
        return _ok({"name": table, "columns": [c.model_dump() for c in self._columns(table)]})

    async def get_foreign_keys(self, table: str, database: str | None = None) -> MariaDBResponse:
        return _ok(list(FOREIGN_KEYS[table]))

    async def get_primary_keys(self, table: str, database: str | None = None) -> MariaDBResponse:
        return _ok([{"column_name": "id"}])

    async def fetch_table_rows(self, database: str, table: str, limit: int | None = None, **_: Any) -> list[dict]:  # noqa: ANN401
        return [dict.fromkeys(COLUMNS[table], 1)]

    async def get_table_ddl(self, table: str, database: str | None = None) -> MariaDBResponse:
        return _ok({"ddl": f"CREATE TABLE `{table}` ({', '.join(COLUMNS[table])})"})


class _SyncPoint:
    def __init__(self) -> None:
        self.data: dict[str, dict] = {}

    async def read_sync_point(self, key: str) -> dict:
        return self.data.get(key, {})

    async def update_sync_point(self, key: str, value: dict) -> None:
        self.data[key] = dict(value)


class _World:
    """The connector over the database, and the records the processor keeps of it."""

    def __init__(self) -> None:
        self.records: dict[str, Any] = {}
        self.handed: list[Any] = []
        processor = MagicMock()
        processor.org_id = "org-1"
        processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_record_id, **_: self.records.get(external_record_id)
        )
        processor.get_records_by_record_type = AsyncMock(
            side_effect=lambda connector_id, record_type, **_: [
                r for r in self.records.values() if r.record_type == record_type
            ]
        )
        processor.on_new_records = AsyncMock(side_effect=self._write)
        processor.on_record_content_update = AsyncMock(side_effect=lambda record, *_, **__: self._write([(record, [])]))
        processor.on_sql_records_deleted = AsyncMock(return_value=[])
        processor.sql_tables_to_relate_again = AsyncMock(return_value=set())
        processor.get_typed_records_by_ids = AsyncMock(
            side_effect=lambda ids, **_: {r.id: r for r in self.records.values() if r.id in ids}
        )
        processor.full_sync_running = MagicMock(return_value=True)
        processor.note_kept_records = MagicMock()
        world = self

        class Tx:
            async def __aenter__(self) -> "Tx":
                return self

            async def __aexit__(self, *exc) -> bool:
                return False

            async def get_records_by_parent(self, connector_id, parent, record_type=None, **_) -> list:
                return [r for r in world.records.values() if r.parent_external_record_id == parent]

            async def get_record_by_external_id(self, connector_id, external_id, **_) -> Any:  # noqa: ANN401
                return world.records.get(external_id)

        provider = MagicMock()
        provider.transaction = MagicMock(side_effect=lambda **_: Tx())
        self.connector = connector = MariaDBConnector(
            logger=logging.getLogger("test.mariadb.full_sync_links"),
            data_entities_processor=processor,
            data_store_provider=provider,
            config_service=MagicMock(),
            connector_id="conn-1",
        )
        connector.data_source = _Source()
        connector.database_name = DB
        connector._create_app_users = AsyncMock()
        connector._ensure_database_record_groups = AsyncMock()
        connector.tables_sync_point = self.sync_point = _SyncPoint()

    async def _write(self, batch, **_) -> None:
        for record, _ in batch:
            self.handed.append(record)
            self.records[record.external_record_id] = record

    async def full_sync(self) -> None:
        # A full sync runs after its sync points were deleted.
        self.sync_point.data.clear()
        self.handed = []
        with patch(
            "app.connectors.sources.mariadb.connector.load_connector_filters",
            new_callable=AsyncMock, return_value=(FilterCollection(), FilterCollection()),
        ):
            await self.connector.run_sync()


@pytest.mark.asyncio
async def test_a_full_sync_hands_an_unchanged_table_to_the_save_with_its_links_read() -> None:
    world = _World()
    await world.full_sync()
    before = world.records[f"{DB}.orders"]

    await world.full_sync()

    assert world.connector.sync_stats.errors == 0
    tables = [r for r in world.handed if isinstance(r, SQLTableRecord) and r.external_record_id == f"{DB}.orders"]
    assert len(tables) == 1
    table = tables[0]
    # Unchanged: the stored record and revision are the ones the first sync wrote.
    assert table.id == before.id
    assert table.external_revision_id == before.external_revision_id
    assert table.related_external_records is not None
    assert [
        (r.external_record_id, r.relation_type, r.source_column, r.target_column)
        for r in table.related_external_records
    ] == [(f"{DB}.customers", RecordRelations.FOREIGN_KEY, "customer_id", "id")]

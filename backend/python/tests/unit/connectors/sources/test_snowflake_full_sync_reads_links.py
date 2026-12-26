"""A full Snowflake sync hands every table and view to the save with its links read, changed or not.

A full sync starts with the connector's sync points deleted. A link repair relies on
that sync re-reading the links of a table or view unchanged since the last sync: one
skipped as unchanged, or handed over with ``related_external_records`` None, keeps
whatever links were stored.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.snowflake.connector import SnowflakeConnector
from app.connectors.sources.snowflake.data_fetcher import (
    ForeignKey,
    SnowflakeColumnInfo,
    SnowflakeDatabase,
    SnowflakeHierarchy,
    SnowflakeSchema,
    SnowflakeTable,
    SnowflakeView,
    schema_key,
)
from app.connectors.sources.snowflake.sync_state import SnowflakeStateStore
from app.models.entities import RecordType, SQLTableRecord, SQLViewRecord
from app.sources.external.snowflake.profiling import TableProfile
from tests.support.data_store import runs_in_its_transaction

ALTERED = "2024-01-01T00:00:00+00:00"


def _table(name: str, fks: tuple[tuple[str, str], ...] = ()) -> SnowflakeTable:
    t = SnowflakeTable(name, "DB", "S", row_count=0, bytes=0, table_type="BASE TABLE",
                       created_at=f"created-DB.S.{name}", last_altered=ALTERED)
    t.columns = [SnowflakeColumnInfo(name=n, ordinal_position=i + 1, data_type="NUMBER(38,0)")
                 for i, n in enumerate(("ID", "CUSTOMER_ID"))]
    t.foreign_keys = [ForeignKey("FK_ORDERS_CUSTOMER", "DB", "S", name, src, "DB", "S", target, "ID") for src, target in fks]
    t.columns_read = t.keys_read = t.foreign_keys_read = True
    return t


def _catalog() -> SnowflakeHierarchy:
    """An account whose tables and view never change."""
    h = SnowflakeHierarchy(databases=[SnowflakeDatabase("DB")])
    h.schemas["DB"] = [SnowflakeSchema("S", "DB")]
    h.tables[schema_key("DB", "S")] = [_table("CUSTOMERS"), _table("ORDERS", fks=(("CUSTOMER_ID", "CUSTOMERS"),))]
    h.views[schema_key("DB", "S")] = [SnowflakeView(
        "BIG_ORDERS", "DB", "S", created_at="created-view", last_altered=ALTERED,
        definition="CREATE VIEW BIG_ORDERS AS SELECT * FROM ORDERS WHERE ID > 10",
    )]
    return h


class _SyncPoint:
    def __init__(self) -> None:
        self.data: dict[str, dict] = {}

    async def read_sync_point(self, key: str) -> dict:
        return self.data.get(key, {})

    async def update_sync_point(self, key: str, value: dict) -> None:
        self.data[key] = dict(value)

    async def delete_sync_point(self, key: str) -> None:
        self.data.pop(key, None)


class _World:
    """The connector over the account, and the records the processor keeps of it."""

    def __init__(self) -> None:
        self.records: dict[str, Any] = {}  # external id -> record
        self.handed: list[Any] = []
        world = self

        class Tx:
            async def __aenter__(self) -> "Tx":
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

            async def get_record_by_external_id(self, connector_id, external_id, **_) -> Any:  # noqa: ANN401
                return world.records.get(external_id)

            async def get_records_by_parent(self, connector_id, parent, record_type=None) -> list:
                return [r for r in world.records.values() if getattr(r, "parent_external_record_id", None) == parent]

            async def get_nodes_by_filters(self, collection, filters) -> list:
                return []

        p = MagicMock()
        p.org_id = "org-1"
        p.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_record_id, **_: self.records.get(external_record_id)
        )
        p.on_new_records = AsyncMock(side_effect=self._write)
        p.on_new_record_groups = AsyncMock()
        p.on_sql_records_deleted = AsyncMock(return_value=[])
        p.on_sql_record_groups_deleted = AsyncMock()
        p.get_records_by_record_type = AsyncMock(
            side_effect=lambda connector_id, record_type: [
                r for r in self.records.values() if r.record_type == record_type
            ]
        )
        p.get_typed_records_by_ids = AsyncMock(
            side_effect=lambda ids, **_: {r.id: r for r in self.records.values() if r.id in ids}
        )
        p.ensure_team_app_edge = AsyncMock()
        p.sql_tables_to_relate_again = AsyncMock(return_value=set())
        p.move_incoming_relations = AsyncMock()
        p.full_sync_running = MagicMock(return_value=True)
        p.note_kept_records = MagicMock()

        config_service = MagicMock()
        config_service.get_config = AsyncMock(
            return_value={"auth": {"accountIdentifier": "acct", "warehouse": "WH", "patToken": "pat"}}
        )
        data_store = MagicMock()
        data_store.transaction = MagicMock(side_effect=lambda: Tx())
        runs_in_its_transaction(data_store)
        self.connector = SnowflakeConnector(MagicMock(), p, data_store, config_service, "conn-1")
        self.connector.account_identifier = "acct"
        self.sync_point = _SyncPoint()
        self.connector._state_store = SnowflakeStateStore(self.sync_point)
        self.connector.data_fetcher = MagicMock()
        self.connector.data_fetcher.fetch_all = AsyncMock(side_effect=lambda **_: _catalog())
        self.connector.profiler = MagicMock()
        self.connector.profiler.profile_table = AsyncMock(return_value=TableProfile())

    async def _write(self, batch, **_) -> None:
        for record, _ in batch:
            self.handed.append(record)
            self.records[record.external_record_id] = record

    async def full_sync(self) -> None:
        # A full sync runs after its sync points were deleted.
        self.sync_point.data.clear()
        self.handed = []
        with patch(
            "app.connectors.sources.snowflake.connector.load_connector_filters",
            new_callable=AsyncMock, return_value=(FilterCollection(), FilterCollection()),
        ):
            await self.connector.run_sync()


def _links(record: Any) -> list[tuple]:  # noqa: ANN401
    assert record.related_external_records is not None
    return [(r.external_record_id, r.record_type, r.relation_type) for r in record.related_external_records]


@pytest.mark.asyncio
async def test_a_full_sync_hands_an_unchanged_table_to_the_save_with_its_links_read() -> None:
    world = _World()
    await world.full_sync()
    before = world.records["DB.S.ORDERS"]

    await world.full_sync()

    assert world.connector.sync_stats.errors == 0
    tables = [r for r in world.handed if isinstance(r, SQLTableRecord) and r.external_record_id == "DB.S.ORDERS"]
    assert len(tables) == 1
    # Unchanged: the stored record and revision are the ones the first sync wrote.
    assert (tables[0].id, tables[0].external_revision_id) == (before.id, before.external_revision_id)
    assert _links(tables[0]) == [("DB.S.CUSTOMERS", RecordType.SQL_TABLE, RecordRelations.FOREIGN_KEY)]


@pytest.mark.asyncio
async def test_a_full_sync_hands_an_unchanged_view_to_the_save_with_its_links_read() -> None:
    world = _World()
    await world.full_sync()
    before = world.records["DB.S.BIG_ORDERS"]

    await world.full_sync()

    assert world.connector.sync_stats.errors == 0
    views = [r for r in world.handed if isinstance(r, SQLViewRecord)]
    assert [v.external_record_id for v in views] == ["DB.S.BIG_ORDERS"]
    assert (views[0].id, views[0].external_revision_id) == (before.id, before.external_revision_id)
    assert _links(views[0]) == [("DB.S.ORDERS", RecordType.SQL_TABLE, RecordRelations.DEPENDS_ON)]

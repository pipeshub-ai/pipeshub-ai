"""A SharePoint library's columns are catalog attributes keyed per library, every one restricted, and a file's values come
with the delta listing (``common/column_attributes.py``, ``common/column_sync.py``)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.microsoft.common import column_attributes
from app.connectors.sources.microsoft.common.column_sync import (
    MAX_COLUMN_PAGES,
    LibraryColumnSync,
)
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import is_unreadable
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.attributes import sharepoint_world as world

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

ORG, CONNECTOR, NAME = "org-1", "sp-1", Connectors.SHAREPOINT_ONLINE.value
LOG = logging.getLogger("test.sharepoint.columns")


def _key(drive: str, name: str) -> str:
    return f"{CONNECTOR}/{world.ref(drive, name)}"


def _page(columns: list[Any], next_link: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(value=columns, odata_next_link=next_link)


def _reader(*pages: SimpleNamespace) -> Callable[[str | None], Awaitable[SimpleNamespace]]:
    calls: list[str | None] = []

    async def read(link: str | None) -> SimpleNamespace:
        calls.append(link)
        return pages[len(calls) - 1]

    read.calls = calls  # type: ignore[attr-defined]
    return read


def _columns_of(drive: str) -> list[dict[str, Any]]:
    return [i["column"] for i in world.DEFINITIONS if i[column_attributes.DRIVE_KEY] == drive]


def _item(drive: str, fields: dict[str, Any] | None) -> SimpleNamespace:
    list_item = None if fields is None else SimpleNamespace(fields=SimpleNamespace(additional_data=fields))
    return SimpleNamespace(list_item=list_item, parent_reference=SimpleNamespace(drive_id=drive))


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.SHAREPOINT_ONLINE}))


def test_each_column_kind_maps_as_the_table_says() -> None:
    found = column_attributes.attribute_kit_for(CONNECTOR, NAME).definitions(world.DEFINITIONS)
    by_key = {d.key: d for d in found.definitions}
    status = by_key[_key(world.LIB_CONTRACTS, "Status")]
    assert (status.type, status.cardinality) == (AttributeType.ENUM, Cardinality.ONE)
    assert [v for v, _ in status.enum_values] == ["Draft", "Signed", "Expired"]
    regions = by_key[_key(world.LIB_CONTRACTS, "Regions")]
    assert (regions.type, regions.cardinality) == (AttributeType.ENUM, Cardinality.MANY)
    assert by_key[_key(world.LIB_CONTRACTS, "Value")].type is AttributeType.NUMBER
    assert by_key[_key(world.LIB_CONTRACTS, "Value")].label == "Contract value"
    assert by_key[_key(world.LIB_CONTRACTS, "Renewal")].type is AttributeType.BOOL
    assert by_key[_key(world.LIB_CONTRACTS, "EndDate")].type is AttributeType.DATE
    assert by_key[_key(world.LIB_CONTRACTS, "Vendor")].type is AttributeType.KEYWORD
    assert by_key[_key(world.LIB_CONTRACTS, "Margin")].type is AttributeType.NUMBER
    assert by_key[_key(world.LIB_INVOICES, "Status")].type is AttributeType.NUMBER
    left_out = ("Title", "FileLeafRef", "Created", "Author", "_UIVersionString", "ComplianceFlags", "Notes",
                "Reviewer", "Project", "Topic")
    assert not any(_key(world.LIB_CONTRACTS, name) in by_key for name in left_out)
    assert all(d.visibility is Visibility.RESTRICTED for d in found.definitions)


def test_a_renamed_column_keeps_its_key() -> None:
    kit = column_attributes.attribute_kit_for(CONNECTOR, NAME)
    before = {d.key for d in kit.definitions(world.DEFINITIONS).definitions}
    after = kit.definitions(world.renamed(world.DEFINITIONS)).definitions
    assert {d.key for d in after} == before
    assert all(d.label.endswith("(renamed)") for d in after)


def test_the_graph_clients_datetime_and_uuid_are_read_as_text() -> None:
    source = column_attributes.SOURCE
    assert source.plain_value(datetime(2027, 3, 31, 7, tzinfo=timezone.utc)) == "2027-03-31T07:00:00Z"
    assert source.plain_value(UUID("5b1f0000-0000-4000-8000-000000000001")) == "5b1f0000-0000-4000-8000-000000000001"
    assert source.plain_value({"Label": "Legal"}) is column_attributes.Unreadable.READ_FAILED


async def test_no_values_are_read_while_the_connector_writes_none() -> None:
    sync = LibraryColumnSync(InMemoryConfigService(), ORG, CONNECTOR, NAME, LOG)
    await sync.start()
    assert sync.delta_query() == ""
    assert sync.values(_item(world.LIB_CONTRACTS, {"Status": "Signed"}), world.LIB_CONTRACTS) is None


async def test_every_library_read_saves_the_catalog_even_before_values_are_written() -> None:
    config = InMemoryConfigService()
    sync = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
    await sync.start()
    for drive in (world.LIB_CONTRACTS, world.LIB_INVOICES):
        await sync.read_library(drive, _reader(_page(_columns_of(drive))))
    await sync.finish(complete=True)
    stored = await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR)
    assert {d.key for d in stored} == {f"{CONNECTOR}/{ref}" for ref in world.ATTRIBUTE_IDS}


async def test_one_unread_library_saves_nothing_so_no_other_librarys_keys_are_dropped() -> None:
    config = InMemoryConfigService()
    sync = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
    await sync.read_library(world.LIB_CONTRACTS, _reader(_page(_columns_of(world.LIB_CONTRACTS))))
    await sync.read_library(world.LIB_INVOICES, _reader(_page(_columns_of(world.LIB_INVOICES))))
    await sync.finish(complete=True)

    again = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
    await again.read_library(world.LIB_CONTRACTS, _reader(_page(_columns_of(world.LIB_CONTRACTS))))

    async def fails(_link: str | None) -> Any:  # noqa: ANN401
        raise RuntimeError("503")

    await again.read_library(world.LIB_INVOICES, fails)
    await again.finish(complete=True)
    stored = await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR)
    assert _key(world.LIB_INVOICES, "Paid") in {d.key for d in stored}


async def test_a_site_whose_libraries_were_not_listed_saves_nothing() -> None:
    config = InMemoryConfigService()
    sync = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
    await sync.read_library(world.LIB_CONTRACTS, _reader(_page(_columns_of(world.LIB_CONTRACTS))))
    sync.unread()
    await sync.finish(complete=False)
    assert await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR) == ()


async def test_columns_are_read_page_by_page_and_a_library_past_the_bound_is_unread() -> None:
    sync = LibraryColumnSync(InMemoryConfigService(), ORG, CONNECTOR, NAME, LOG)
    columns = _columns_of(world.LIB_CONTRACTS)
    read = _reader(_page(columns[:5], "https://graph.microsoft.com/next"), _page(columns[5:]))
    await sync.read_library(world.LIB_CONTRACTS, read)
    assert read.calls == [None, "https://graph.microsoft.com/next"]
    assert len(sync.state.items) == len(columns) and sync.state.unread == 0

    endless = _reader(*[_page([], "https://graph.microsoft.com/next")] * (MAX_COLUMN_PAGES + 1))
    await sync.read_library(world.LIB_INVOICES, endless)
    assert sync.state.unread == 1


async def _registered(config: InMemoryConfigService) -> None:
    first = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
    for drive in (world.LIB_CONTRACTS, world.LIB_INVOICES):
        await first.read_library(drive, _reader(_page(_columns_of(drive))))
    await first.finish(complete=False)


@pytest.mark.usefixtures("writes")
async def test_a_files_values_come_from_the_delta_item_against_the_stored_catalog() -> None:
    config = InMemoryConfigService()
    await _registered(config)
    sync = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
    await sync.start()
    assert sync.delta_query() == "?$expand=listItem($expand=fields)"
    values = sync.values(_item(world.LIB_CONTRACTS, {
        "Status": "Signed", "Regions": ["EMEA", "APAC"], "Value": 125000.5, "Renewal": True,
        "EndDate": datetime(2027, 3, 31, 7, tzinfo=timezone.utc), "Vendor": "Northwind", "ReviewerLookupId": "12",
    }), world.LIB_CONTRACTS)
    assert values == {
        _key(world.LIB_CONTRACTS, "Status"): "Signed", _key(world.LIB_CONTRACTS, "Regions"): ["EMEA", "APAC"],
        _key(world.LIB_CONTRACTS, "Value"): 125000.5, _key(world.LIB_CONTRACTS, "Renewal"): True,
        _key(world.LIB_CONTRACTS, "EndDate"): "2027-03-31T07:00:00Z", _key(world.LIB_CONTRACTS, "Vendor"): "Northwind",
    }


@pytest.mark.usefixtures("writes")
async def test_a_delta_item_without_its_fields_stores_every_column_of_its_library_as_unread() -> None:
    config = InMemoryConfigService()
    await _registered(config)
    sync = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
    await sync.start()
    values = sync.values(_item(world.LIB_INVOICES, None), world.LIB_INVOICES)
    assert set(values) == {_key(world.LIB_INVOICES, "Status"), _key(world.LIB_INVOICES, "Paid")}
    assert all(is_unreadable(v) for v in values.values())


@pytest.mark.usefixtures("writes")
async def test_a_catalog_that_cannot_be_read_keeps_what_records_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
        raise ConnectionError("store down")

    monkeypatch.setattr(GenerationalCatalogStore, "load_scope", down)
    sync = LibraryColumnSync(InMemoryConfigService(), ORG, CONNECTOR, NAME, LOG)
    await sync.start()
    assert sync.delta_query() == ""
    assert sync.values(_item(world.LIB_CONTRACTS, {"Status": "Signed"}), world.LIB_CONTRACTS) is None


async def _coverage(config: InMemoryConfigService) -> dict[str, str]:
    return await CoverageStore(config).load(ORG, CONNECTOR)


@pytest.mark.usefixtures("writes")
async def test_keys_are_indexed_only_after_every_library_was_listed_in_full() -> None:
    config = InMemoryConfigService()
    await _registered(config)
    paid, status = _key(world.LIB_INVOICES, "Paid"), _key(world.LIB_CONTRACTS, "Status")

    async def run(*, whole: set[str], listed: set[str], complete: bool = True) -> dict[str, str]:
        sync = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
        await sync.start()
        for drive in (world.LIB_CONTRACTS, world.LIB_INVOICES):
            await sync.read_library(drive, _reader(_page(_columns_of(drive))))
            if drive in listed:
                sync.listed(drive, whole=drive in whole)
        await sync.finish(complete=complete)
        return await _coverage(config)

    changes = {world.LIB_CONTRACTS, world.LIB_INVOICES}
    assert (await run(whole=set(), listed=changes))[paid] == BUILDING
    assert (await run(whole={world.LIB_CONTRACTS}, listed=changes))[paid] == BUILDING
    assert (await run(whole=changes, listed=changes, complete=False))[paid] == BUILDING
    indexed = await run(whole=changes, listed=changes)
    assert indexed[paid] == indexed[status] == INDEXED
    # A run of changes keeps it for the libraries it read to the end; one that stopped short gives it up.
    kept = await run(whole=set(), listed={world.LIB_CONTRACTS}, complete=False)
    assert (kept[status], kept[paid]) == (INDEXED, BUILDING)


@pytest.mark.usefixtures("writes")
async def test_a_run_that_could_not_save_the_catalog_demotes_every_key() -> None:
    config = InMemoryConfigService()
    await _registered(config)
    sync = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
    await sync.start()
    for drive in (world.LIB_CONTRACTS, world.LIB_INVOICES):
        await sync.read_library(drive, _reader(_page(_columns_of(drive))))
        sync.listed(drive, whole=True)
    await sync.finish(complete=True)
    assert set((await _coverage(config)).values()) == {INDEXED}

    broken = LibraryColumnSync(config, ORG, CONNECTOR, NAME, LOG)
    await broken.start()
    broken.unread()
    await broken.finish(complete=False)
    assert set((await _coverage(config)).values()) == {BUILDING}

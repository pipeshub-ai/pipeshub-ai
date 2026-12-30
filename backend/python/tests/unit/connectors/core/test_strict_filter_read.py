"""A connector's saved filters that cannot be read stop its sync and its reindex: they never read as "no filters".

An exclusion read as no filters would sync and index what it excludes. The strict read raises
FilterSettingsUnavailableError for a store failure, a missing config, a section that is not what a save writes and a
filter that does not parse; only a config holding no filters reads as none. The default read is unchanged for the
connectors that do not opt in.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import AppStatus, ProgressStatus
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
    load_connector_filters,
    read_saved_filters,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.sync_runner import run_sync_task
from tests.unit.connectors.core.folder_id_world import (
    CONFIG_PATH,
    CONNECTOR_ID,
    ORG_ID,
    ScopedConnector,
    World,
    config_service,
    record,
    reindex_service,
    saved_config,
    serve_batches,
)

LOG = logging.getLogger("test.strict_filter_read")
FOLDERS = {"operator": "not_in", "type": "list", "value": ["x"]}


def _config(doc: object) -> object:
    return config_service({CONFIG_PATH: doc})


@pytest.mark.parametrize("doc", [
    None,
    "not a config",
    {"filters": "not a section"},
    {"filters": {"sync": "not a section"}},
    {"filters": {"sync": {"values": ["folder_ids"]}}},
    {"filters": {"indexing": {"values": "x"}}},
    {"filters": {"sync": {"values": {"folder_ids": "x"}}}},
    {"filters": {"sync": {"values": {"folder_ids": {"value": ["x"], "type": "list"}}}}},
    {"filters": {"sync": {"values": {"folder_ids": {"operator": "is_after", "type": "list", "value": ["x"]}}}}},
    {"filters": {"sync": {"values": {"folder_ids": {"operator": "not_in", "type": "folders", "value": ["x"]}}}}},
    {"filters": {"sync": {"values": {"folder_ids": {"operator": "not_in", "type": "list", "value": 5}}}}},
], ids=["no-config", "config-not-a-dict", "filters-not-a-dict", "sync-not-a-dict", "values-not-a-dict",
        "indexing-values-not-a-dict", "entry-not-a-dict", "entry-without-operator", "operator-of-another-type",
        "unknown-type", "value-that-does-not-parse"])
async def test_settings_that_cannot_be_read_raise(doc: object) -> None:
    with pytest.raises(FilterSettingsUnavailableError):
        await read_saved_filters(_config(doc), CONNECTOR_ID, LOG)
    with pytest.raises(FilterSettingsUnavailableError):
        await load_connector_filters(_config(doc), "box", CONNECTOR_ID, LOG, strict=True)


async def test_a_store_that_cannot_be_read_raises_and_the_cause_is_kept() -> None:
    with pytest.raises(FilterSettingsUnavailableError) as raised:
        await read_saved_filters(config_service(unreadable=True), CONNECTOR_ID, LOG)
    assert isinstance(raised.value.__cause__, ConnectionError)


async def test_the_error_names_the_filter_but_never_its_saved_value() -> None:
    doc = {"filters": {"sync": {"values": {"folder_ids": {"operator": "bogus", "type": "list", "value": ["Payroll 2026"]}}}}}
    with pytest.raises(FilterSettingsUnavailableError) as raised:
        await read_saved_filters(_config(doc), CONNECTOR_ID, LOG)
    assert "folder_ids" in str(raised.value) and "Payroll" not in str(raised.value)


@pytest.mark.parametrize(("doc", "count"), [
    ({"auth": {}}, 0),
    ({"filters": {}}, 0),
    ({"filters": {"sync": {}, "indexing": None}}, 0),
    ({"filters": {"sync": {"values": {"folder_ids": {"operator": "", "type": "list", "value": []}}}}}, 0),
    (saved_config("not_in", ["x"]), 1),
    ({"enabled": False, **saved_config("not_in", ["x"])}, 1),
], ids=["no-filters-saved", "empty-filters", "empty-sections", "unset-operator", "a-filter", "disabled-still-read"])
async def test_a_config_holding_no_filters_reads_as_none_and_the_rest_is_read(doc: dict, count: int) -> None:
    sync_filters, indexing_filters = await read_saved_filters(_config(doc), CONNECTOR_ID, LOG)
    assert len(sync_filters) == count and len(indexing_filters) == 0
    if count:
        assert sync_filters.get("folder_ids").operator_value == "not_in"


async def test_the_strict_read_asks_the_store_not_a_cache() -> None:
    config = _config(saved_config())
    await read_saved_filters(config, CONNECTOR_ID, LOG)
    call = config.get_config.await_args
    assert call.args == (CONFIG_PATH,) and call.kwargs == {"use_cache": False, "raise_on_error": True}


@pytest.mark.parametrize("config", [
    config_service({CONFIG_PATH: {"filters": {"sync": {"values": {"folder_ids": "x"}}}}}),
], ids=["entry-not-a-dict"])
async def test_the_default_read_is_unchanged(config: object) -> None:
    """Connectors that do not opt in keep today's answer for a config they can read: no filters."""
    sync_filters, indexing_filters = await load_connector_filters(config, "slack", CONNECTOR_ID, LOG)
    assert len(sync_filters) == 0 and len(indexing_filters) == 0


async def test_the_default_read_stops_when_the_store_is_down() -> None:
    """No filters would mean manual indexing off: the run would queue every record (CC-T07-F2)."""
    with pytest.raises(FilterSettingsUnavailableError):
        await load_connector_filters(config_service(unreadable=True), "slack", CONNECTOR_ID, LOG)


async def test_a_failed_read_stops_the_sync() -> None:
    """Sync: the run fails, so a platform full run unlinks nothing and stays owed."""
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"id": CONNECTOR_ID, "status": AppStatus.FULL_SYNCING.value})
    graph.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(0, True))
    connector = MagicMock()
    connector.data_entities_processor = DataSourceEntitiesProcessor(LOG, MagicMock(), MagicMock())
    connector.full_sync_coverage = MagicMock(return_value=FullSyncCoverage())
    read: list[object] = []

    async def run_sync() -> None:
        read.append(await load_connector_filters(config_service(unreadable=True), "box", CONNECTOR_ID, LOG, strict=True))

    connector.run_sync = run_sync

    with pytest.raises(FilterSettingsUnavailableError):
        await run_sync_task(connector, CONNECTOR_ID, graph, LOG, start_status=AppStatus.FULL_SYNCING.value)

    assert read == [], "nothing ran past the read"
    graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert any(c.args[2].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in graph.update_node.await_args_list)


async def test_a_failed_read_stops_the_reindex() -> None:
    """Reindex: it stops before any status is reset, anything is queued, or anything is removed; the
    instance's own filters are no fallback."""
    failed = ProgressStatus.FAILED.value
    world = World(record("top", folder=True), record("x", "top", folder=True),
                  record("x1", "x", status=failed), record("k1", "top", status=failed))
    connector = ScopedConnector(world, config_service(unreadable=True))
    connector.sync_filters = FilterCollection.from_dict({"folder_ids": FOLDERS})
    service = reindex_service()
    serve_batches(service, "status", [[world.records["rec-x1"], world.records["rec-k1"]]])

    with pytest.raises(FilterSettingsUnavailableError):
        await service._run_reindex(
            connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=ORG_ID,
            record_id=None, record_group_id=None, depth=0, user_key=None, status_filters=[failed],
        )

    service.graph_provider.update_indexing_status_for_record_ids.assert_not_awaited()
    connector.reindex_records.assert_not_awaited()
    assert world.deleted == []


def _values(**entries: object) -> object:
    return config_service({CONFIG_PATH: {"filters": {"sync": {"values": entries}}}})


@pytest.mark.parametrize("entry", [
    {"operator": "", "type": "list", "value": ["secret-folder"]},
    {"operator": None, "type": "list", "value": ["secret-folder"]},
    {"operator": "  ", "type": "multiselect", "value": [{"id": "secret-folder", "label": "/Secret"}]},
    {"operator": "", "type": "boolean", "value": False},
    {"operator": "", "type": "datetime", "value": {"start": 1700000000000, "end": None}},
], ids=["blank", "null", "spaces-and-labels", "boolean", "date-range"])
async def test_values_saved_without_an_operator_stop_the_strict_read(entry: dict) -> None:
    """Read as unset, an exclusion saved without an operator (through the API) would be dropped."""
    with pytest.raises(FilterSettingsUnavailableError) as raised:
        await read_saved_filters(_values(folder_ids=entry), CONNECTOR_ID, LOG)
    assert "secret" not in str(raised.value).lower(), "the message never quotes a saved value"


@pytest.mark.parametrize("entry", [
    {"operator": "", "type": "list", "value": []},
    {"operator": "", "type": "list"},
    {"operator": "", "type": "string", "value": "  "},
    {"operator": "", "type": "datetime", "value": {"start": None, "end": None}},
    {"operator": "", "type": "list", "value": [{"id": "", "label": ""}]},
], ids=["empty-list", "no-value", "blank-string", "range-of-nulls", "blank-option"])
async def test_a_row_never_configured_still_reads_as_unset(entry: dict) -> None:
    """The dashboard leaves a row it never configured with an empty operator and nothing in it (a date range of
    nulls): that is unset, not unreadable."""
    sync_filters, _ = await read_saved_filters(_values(folder_ids=entry), CONNECTOR_ID, LOG)
    assert len(sync_filters) == 0


@pytest.mark.parametrize("value", ["yesterday", ["x"], 1700000000000], ids=["string", "list", "number"])
async def test_a_date_value_that_is_not_a_range_stops_the_strict_read(value: object) -> None:
    """The model reads a date value that is not a {start, end} range as no range at all."""
    config = config_service({CONFIG_PATH: saved_config(
        "not_in", ["x"], modified_after={"operator": "is_after", "type": "datetime", "value": value},
    )})
    with pytest.raises(FilterSettingsUnavailableError) as raised:
        await read_saved_filters(config, CONNECTOR_ID, LOG)
    assert "yesterday" not in str(raised.value) and "1700000000000" not in str(raised.value)


async def test_the_default_read_takes_both_as_it_did() -> None:
    """Connectors that do not read strictly are unchanged: a blank operator is unset and a bad date is no window."""
    config = config_service({CONFIG_PATH: saved_config(
        modified_after={"operator": "is_after", "type": "datetime", "value": "yesterday"},
        folder_ids={"operator": "", "type": "list", "value": ["secret-folder"]},
    )})
    sync_filters, _ = await load_connector_filters(config, "box", CONNECTOR_ID, LOG)
    assert sync_filters.get("folder_ids") is None
    assert sync_filters.get("modified_after").is_empty()


def _dated(value: object) -> object:
    return config_service({CONFIG_PATH: saved_config(
        "not_in", ["x"], modified_after={"operator": "is_after", "type": "datetime", "value": value},
    )})


@pytest.mark.parametrize("value", [
    {"from": 1700000000000},
    {"start": 1700000000000, "until": 1800000000000},
    {"end": 1800000000000, "after": 1700000000000},
], ids=["other-key", "start-and-another-key", "end-and-another-key"])
async def test_a_date_object_that_is_not_a_range_stops_the_strict_read(value: dict) -> None:
    """The model reads a key it does not know as nothing, so such a value would read as no date window at all."""
    with pytest.raises(FilterSettingsUnavailableError) as raised:
        await read_saved_filters(_dated(value), CONNECTOR_ID, LOG)
    assert "1700000000000" not in str(raised.value) and "1800000000000" not in str(raised.value)


@pytest.mark.parametrize(("value", "window"), [
    ({"start": 1700000000000}, (1700000000000, None)),
    ({"end": 1800000000000}, (None, 1800000000000)),
    ({"start": 1700000000000, "end": 1800000000000}, (1700000000000, 1800000000000)),
    ({"start": None, "end": None}, (None, None)),
    ({}, (None, None)),
    ({"start": None, "end": None, "from": None}, (None, None)),
], ids=["start", "end", "both", "nulls", "empty", "nulls-beside-another-key"])
async def test_a_date_range_or_half_of_one_still_reads(value: dict, window: tuple) -> None:
    sync_filters, _ = await read_saved_filters(_dated(value), CONNECTOR_ID, LOG)
    assert sync_filters.get("modified_after").value == window


async def test_a_date_row_with_an_operator_and_no_value_reads_as_no_window() -> None:
    """A date filter's default value is None, so a saved row can hold an operator and nothing else: no window."""
    sync_filters, _ = await read_saved_filters(_dated(None), CONNECTOR_ID, LOG)
    modified_after = sync_filters.get("modified_after")
    assert modified_after is not None and modified_after.value is None and modified_after.is_empty()


@pytest.mark.parametrize("value", [
    {"start": [1700000000000]},
    {"end": {"ms": 1800000000000}},
    {"start": float("inf")},
], ids=["a-list-inside", "an-object-inside", "infinity"])
async def test_a_date_bound_that_is_not_a_number_stops_the_strict_read(value: dict) -> None:
    """The model's int() raises TypeError or OverflowError for these, not ValueError: they are unreadable too."""
    with pytest.raises(FilterSettingsUnavailableError) as raised:
        await read_saved_filters(_dated(value), CONNECTOR_ID, LOG)
    assert isinstance(raised.value.__cause__, (TypeError, OverflowError))
    assert "1700000000000" not in str(raised.value) and "1800000000000" not in str(raised.value)


@pytest.mark.parametrize(("value", "error"), [
    ({"start": [1700000000000]}, TypeError),
    ({"start": float("inf")}, OverflowError),
], ids=["a-list-inside", "infinity"])
async def test_the_default_read_still_fails_on_them_as_it_did(value: dict, error: type[Exception]) -> None:
    """Connectors that do not read strictly are unchanged, here too: their read raised these errors before."""
    with pytest.raises(error):
        await load_connector_filters(_dated(value), "box", CONNECTOR_ID, LOG)


@pytest.mark.parametrize("row", [{"value": True}, {"value": True, "operator": "is"}, {"value": True, "type": "boolean"}])
def test_the_default_parse_keeps_a_toggle_saved_without_type_or_operator(row: dict) -> None:
    """Skipped, "enable manual indexing: true" reads as off and every record is queued."""
    filters = FilterCollection.from_dict({"enable_manual_sync": row})
    assert filters.get_value("enable_manual_sync") is True

"""The start-up clean-up of saved filter rows that a strict read refuses (GitHub, GitHub Teams, Box, SharePoint Online).

The 31 stored shapes are cycle 81's 29 plus two rolling-window dates: 11 of them stop a strict run. For GitHub and GitHub Teams, whose run read leniently before,
nine of the refused rows had no effect, so the migration moves each verbatim to ``legacyIgnoredFilters`` (a null row is dropped); the other two are a rolling
window with a bare value, which the old read applied through its operator: its active row keeps the operator with a null value. The strict run then reads
exactly what the old read applied. Box and SharePoint Online already stopped on such a row: theirs are left and logged. A pin or an Include row is never touched,
and a second run changes nothing.
"""

import copy
import logging
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
)
from app.connectors.core.registry.strict_filter_rows import (
    LEGACY_FIELD,
    LENIENT_BEFORE,
    STRICT_FILTER_CONNECTORS,
)
from app.migrations.strict_filter_rows_migration import (
    MIGRATION_FLAG_KEY,
    run_strict_filter_rows_migration,
)

LOGGER = logging.getLogger("test-strict-filter-rows-migration")
ORG = "org-1"
L = "list"

SHAPES = {
    "repo select list": ("sync", {"repo_ids": {"operator": "in", "type": "select", "value": ["1"]}}),
    "repo list typed list": ("sync", {"repo_ids": {"operator": "in", "type": "list", "value": ["1"]}}),
    "repo no type": ("sync", {"repo_ids": {"operator": "in", "value": ["1"]}}),
    "branch select str": ("sync", {"branch": {"operator": "is", "type": "select", "value": "main"}}),
    "branch select list": ("sync", {"branch": {"operator": "in", "type": "select", "value": ["main"]}}),
    "branch select empty op, empty": ("sync", {"branch": {"operator": "", "type": "select", "value": ""}}),
    "branch select empty op, value": ("sync", {"branch": {"operator": "", "type": "select", "value": "main"}}),
    "branch null row": ("sync", {"branch": None}),
    "modified unset (nulls)": ("sync", {"modified": {"operator": "", "type": "datetime", "value": {"start": None, "end": None}}}),
    "modified is_after range": ("sync", {"modified": {"operator": "is_after", "type": "datetime", "value": {"start": 1700000000000, "end": None}}}),
    "modified is_after epoch int": ("sync", {"modified": {"operator": "is_after", "type": "datetime", "value": 1700000000000}}),
    "modified is_after iso str": ("sync", {"modified": {"operator": "is_after", "type": "datetime", "value": "2024-01-01"}}),
    "modified last_7_days null": ("sync", {"modified": {"operator": "last_7_days", "type": "datetime", "value": None}}),
    "modified last_30_days no value": ("sync", {"modified": {"operator": "last_30_days", "type": "datetime"}}),
    "exclude typed": ("sync", {"exclude_paths": {"operator": "not_in", "type": L, "value": ["docs/"]}}),
    "exclude no type": ("sync", {"exclude_paths": {"operator": "not_in", "value": ["docs/"]}}),
    "exclude op in": ("sync", {"exclude_paths": {"operator": "in", "type": L, "value": ["docs/"]}}),
    "exclude empty list": ("sync", {"exclude_paths": {"operator": "not_in", "type": L, "value": []}}),
    "exclude null value": ("sync", {"exclude_paths": {"operator": "not_in", "type": L, "value": None}}),
    "exclude null row": ("sync", {"exclude_paths": None}),
    "include empty list": ("sync", {"include_paths": {"operator": "in", "type": L, "value": []}}),
    "manual sync bool": ("sync", {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}),
    "issues bool true": ("indexing", {"issues": {"operator": "is", "type": "boolean", "value": True}}),
    "issues bool, value null": ("indexing", {"issues": {"operator": "is", "type": "boolean", "value": None}}),
    "issues bool, no value key": ("indexing", {"issues": {"operator": "is", "type": "boolean"}}),
    "issues bool, no type": ("indexing", {"issues": {"operator": "is", "value": True}}),
    "issues bool, op equals": ("indexing", {"issues": {"operator": "equals", "type": "boolean", "value": True}}),
    "issues bool str 'true'": ("indexing", {"issues": {"operator": "is", "type": "boolean", "value": "true"}}),
    "unknown key": ("indexing", {"no_such_switch": {"operator": "is", "type": "boolean", "value": True}}),
    # the rolling window with a bare value: strict refuses it, but the old read applied its operator (sync_window_start)
    "modified last_7_days bare epoch": ("sync", {"modified": {"operator": "last_7_days", "type": "datetime", "value": 1700000000000}}),
    "modified last_30_days bare str": ("sync", {"modified": {"operator": "last_30_days", "type": "datetime", "value": "2024-01-01"}}),
    # a range with an extra key and a rolling window with an empty range plus an extra key: strict refuses both, the old read applied both
    "modified is_after range with label": ("sync", {"modified": {"operator": "is_after", "type": "datetime", "value": {"start": 1700000000000, "end": None, "label": "since"}}}),
    "modified last_7_days empty range with label": ("sync", {"modified": {"operator": "last_7_days", "type": "datetime", "value": {"start": None, "end": None, "label": "since"}}}),
}
#: The 9 that a strict read refuses.
REFUSED = {
    "repo no type", "branch select str", "branch select empty op, value", "branch null row", "modified is_after epoch int",
    "modified is_after iso str", "exclude no type", "exclude null row", "issues bool, no type",
    "modified last_7_days bare epoch", "modified last_30_days bare str", "modified is_after range with label", "modified last_7_days empty range with label",
}
#: The dates the old read kept as a filter: shape -> the value it kept. They stay active with that value; the stored row goes to the legacy field.
KEPT_DATES = {
    "modified is_after epoch int": None, "modified is_after iso str": None,
    "modified last_7_days bare epoch": None, "modified last_30_days bare str": None,
    "modified is_after range with label": {"start": 1700000000000, "end": None},
    "modified last_7_days empty range with label": None,
}
ROLLING_WINDOWS = {
    "modified last_7_days bare epoch": "last_7_days", "modified last_30_days bare str": "last_30_days", "modified last_7_days empty range with label": "last_7_days",
}
#: A pin or an Include row a strict read refuses: left, so the run stops.
KEPT_REFUSED = {
    "include no type": ("sync", {"include_paths": {"operator": "in", "value": ["acme/app:src/"]}}),
    "pin null row": ("sync", {"pinned_revisions": None}),
    "include empty operator over values": ("sync", {"include_paths": {"operator": "", "type": "list", "value": ["acme/app:src/"]}}),
}


def _strict_reads(config: dict) -> bool:
    try:
        for section in ("sync", "indexing"):
            FilterCollection.from_dict(((config.get("filters") or {}).get(section) or {}).get("values") or {}, None, strict=True)
    except FilterSettingsUnavailableError:
        return False
    return True


class _MemoryConfigService:
    def __init__(self, store: dict) -> None:
        self.store, self.writes = store, []

    async def get_config(self, path, default=None, use_cache=True, *, raise_on_error=False) -> object:
        return copy.deepcopy(self.store.get(path, default))

    async def set_config(self, path, value) -> bool:
        self.writes.append(path)
        self.store[path] = copy.deepcopy(value)
        return True


def _graph(by_type: dict[str, list[str]]) -> AsyncMock:
    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": ORG}, {"_key": "org-2"}])
    graph.get_nodes_by_filters = AsyncMock(
        side_effect=lambda collection, filters, **_: [{"_key": c, "orgId": ORG} for c in by_type.get(filters["type"], [])]
    )
    return graph


def _path(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/config"


def _config(section: str, values: dict) -> dict:
    other = {"sync": {"values": {}}, "indexing": {"values": {}}}
    return {"auth": {"token": "t"}, "filters": {**other, section: {"values": copy.deepcopy(values)}}}


#: The refused shapes whose lenient read gave no filter at all, and the ones it kept as a filter that bounds nothing (a bare date).
SKIPPED_BY_THE_OLD_READ = {
    "repo no type", "branch select str", "branch select empty op, value", "branch null row", "exclude no type", "exclude null row", "issues bool, no type",
}
KEPT_AS_AN_UNBOUNDED_FILTER = {"modified is_after epoch int", "modified is_after iso str", *ROLLING_WINDOWS, "modified is_after range with label"}
WITH_A_START = {"modified is_after range with label"}
NULL_ROWS = {"branch null row", "exclude null row"}


def _old_read(section: str, values: dict) -> FilterCollection:
    return FilterCollection.from_dict(values, None)      # the lenient read: ``filters.py:1063-1099``


@pytest.mark.parametrize("shape", sorted(REFUSED))
def test_what_the_old_read_did_with_each_refused_shape(shape: str) -> None:
    """Why only the null rows are touched: every other refused shape either gave no filter or an unbounded one, so a repair would apply a filter the old read did not."""
    section, row = SHAPES[shape]
    old = _old_read(section, row)
    key = next(iter(row))
    if shape in SKIPPED_BY_THE_OLD_READ:
        assert len(old) == 0      # the row was ignored: no filter applied
    else:
        assert shape in KEPT_AS_AN_UNBOUNDED_FILTER
        kept = old.get(key)
        assert kept is not None
        if shape in WITH_A_START:
            assert kept.get_datetime_start() == 1700000000000      # read with its start: sync_window_start enforces it
            return
        assert kept.get_datetime_start() is None and kept.get_datetime_end() is None      # read, but it has no bound of its own
        if shape in ROLLING_WINDOWS:
            assert kept.operator_value == ROLLING_WINDOWS[shape]      # and its operator is what sync_window_start applies


def _applied(config: dict, section: str) -> list:
    """What a read of the section applies: the lenient read of the stored values (the old behaviour) as comparable tuples."""
    values = config["filters"][section]["values"]
    rows = [
        (f.key, f.operator_value, None if f.get_value() == (None, None) else f.get_value(), f.get_datetime_start(), f.get_datetime_end())
        for f in _old_read(section, values).filters
    ]
    return [r for r in rows if r[2:] != (None, None, None) or str(r[1]).startswith("last_")]      # no value, no bound and no rolling operator applies nothing


@pytest.mark.asyncio
@pytest.mark.parametrize("connector_type", sorted(LENIENT_BEFORE))
@pytest.mark.parametrize("shape", list(SHAPES))
async def test_a_github_connector_applies_after_the_migration_exactly_what_the_old_read_applied_and_does_not_stop(shape: str, connector_type: str) -> None:
    section, row = SHAPES[shape]
    config = _config(section, row)
    store = {_path("c1"): copy.deepcopy(config)}
    applied_before = _applied(config, section)      # the old read of the stored row

    result = await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({connector_type: ["c1"]}), LOGGER)

    assert result["success"] is True
    migrated = store[_path("c1")]
    assert _strict_reads(migrated), "the connector's run still stops"
    assert _applied(migrated, section) == applied_before      # the strict read applies what the old read applied
    key = next(iter(row))
    if shape in NULL_ROWS:
        assert key not in migrated["filters"][section]["values"] and LEGACY_FIELD not in migrated      # nothing to keep
    elif shape in KEPT_DATES:
        assert migrated["filters"][section]["values"][key] == {**row[key], "value": KEPT_DATES[shape]}      # active as the old read had it
        assert migrated[LEGACY_FIELD] == {section: row}
    elif shape in REFUSED:
        assert key not in migrated["filters"][section]["values"]
        assert migrated[LEGACY_FIELD] == {section: row}      # verbatim: nothing the admin entered is lost
    else:
        assert migrated == config      # a readable row, and the config around it, untouched


@pytest.mark.asyncio
@pytest.mark.parametrize("connector_type", sorted(LENIENT_BEFORE))
@pytest.mark.parametrize("shape", sorted(KEPT_DATES))
async def test_the_sync_window_after_the_migration_is_the_one_the_old_read_gave(shape: str, connector_type: str) -> None:
    """``sync_window_start`` and ``relative_window`` (what a repository lists from) on the migrated config equal those on the stored row read leniently."""
    from datetime import timedelta

    from app.connectors.sources.github_teams.common.utils import (
        relative_window,
        sync_window_start,
    )

    section, row = SHAPES[shape]
    config = _config(section, row)
    store = {_path("c1"): copy.deepcopy(config)}
    before = _old_read(section, config["filters"][section]["values"])

    await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({connector_type: ["c1"]}), LOGGER)

    after = FilterCollection.from_dict(store[_path("c1")]["filters"][section]["values"], None, strict=True)
    old_start, new_start = sync_window_start(before), sync_window_start(after)
    assert (old_start is None) is (new_start is None)
    if old_start is not None:
        assert abs(old_start - new_start) < timedelta(seconds=5)      # a rolling window is counted back from now
    assert relative_window(before) == relative_window(after)


@pytest.mark.asyncio
@pytest.mark.parametrize("connector_type", sorted(STRICT_FILTER_CONNECTORS - LENIENT_BEFORE))
@pytest.mark.parametrize("shape", list(SHAPES))
async def test_box_and_sharepoint_keep_a_refused_row_as_before_and_drop_only_a_null_row(shape: str, connector_type: str) -> None:
    """Their run already stopped on the row, so leaving it is what it was; moving it would widen what they sync."""
    section, row = SHAPES[shape]
    config = _config(section, row)
    store = {_path("c1"): copy.deepcopy(config)}

    await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({connector_type: ["c1"]}), LOGGER)

    migrated = store[_path("c1")]
    assert LEGACY_FIELD not in migrated
    key = next(iter(row))
    if shape in NULL_ROWS:
        assert key not in migrated["filters"][section]["values"]
    else:
        assert migrated == config      # untouched: a refused row still stops the run, as it did


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(REFUSED - NULL_ROWS))
async def test_a_refused_row_that_is_moved_or_left_is_logged_with_its_connector_and_key_and_never_its_value(shape: str, caplog: pytest.LogCaptureFixture) -> None:
    section, row = SHAPES[shape]
    caplog.set_level(logging.INFO)
    for connector_type in ("GitHub Teams", "Box"):
        store = {_path("c1"): _config(section, row)}
        await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({connector_type: ["c1"]}), LOGGER)

    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "c1" in logged and next(iter(row)) in logged
    assert "docs/" not in logged and "main" not in logged and "2024" not in logged and "1700000000000" not in logged


@pytest.mark.asyncio
async def test_a_second_run_of_the_moving_pass_is_a_no_op() -> None:
    config = _config("sync", {**SHAPES["exclude no type"][1], **SHAPES["modified is_after epoch int"][1], **SHAPES["branch null row"][1]})
    store = {_path("c1"): config}
    service = _MemoryConfigService(store)
    await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)
    after_first = copy.deepcopy(store[_path("c1")])
    assert set(after_first[LEGACY_FIELD]["sync"]) == {"exclude_paths", "modified"}

    del store[MIGRATION_FLAG_KEY]
    service.writes.clear()
    again = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)

    assert again["migrated"] == 0 and service.writes == [MIGRATION_FLAG_KEY]
    assert store[_path("c1")] == after_first


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", list(KEPT_REFUSED))
async def test_a_refused_pin_or_include_row_is_left_and_its_connector_is_logged(shape: str, caplog: pytest.LogCaptureFixture) -> None:
    section, row = KEPT_REFUSED[shape]
    store = {_path("c1"): _config(section, row)}
    caplog.set_level(logging.WARNING)

    await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({"GitHub Teams": ["c1"]}), LOGGER)

    assert store[_path("c1")]["filters"][section]["values"] == row      # not repaired or dropped: the run stops on it
    assert _strict_reads(store[_path("c1")]) is False
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "c1" in logged and next(iter(row)) in logged
    assert "acme/app" not in logged and "src/" not in logged      # keys and ids, never a value


@pytest.mark.asyncio
async def test_a_second_run_changes_nothing_and_the_flag_skips_it() -> None:
    store = {_path("c1"): _config("sync", {**SHAPES["exclude null row"][1], **SHAPES["branch null row"][1]})}
    service = _MemoryConfigService(store)
    first = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)
    assert first["migrated"] == 1 and store[MIGRATION_FLAG_KEY] == {"done": True, "migrated": 1}
    after_first = copy.deepcopy(store)

    skipped = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)
    assert skipped["skipped"] is True

    del store[MIGRATION_FLAG_KEY]      # the flag lost: the pass runs again and finds nothing to do
    service.writes.clear()
    again = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)
    assert again["migrated"] == 0 and service.writes == [MIGRATION_FLAG_KEY]
    assert {k: v for k, v in store.items() if k != MIGRATION_FLAG_KEY} == {k: v for k, v in after_first.items() if k != MIGRATION_FLAG_KEY}


@pytest.mark.asyncio
async def test_a_connector_of_another_type_is_not_touched() -> None:
    store = {_path("c1"): _config("sync", SHAPES["exclude null row"][1])}
    result = await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({"Jira": ["c1"]}), LOGGER)
    assert result["migrated"] == 0 and store[_path("c1")]["filters"]["sync"]["values"] == SHAPES["exclude null row"][1]

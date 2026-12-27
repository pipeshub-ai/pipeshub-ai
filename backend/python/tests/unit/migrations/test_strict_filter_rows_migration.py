"""The start-up clean-up of saved filter rows that a strict read refuses (GitHub, GitHub Teams, Box, SharePoint Online, Notion; all of them read leniently in v1.3.0).

The 31 stored shapes are cycle 81's 29 plus two rolling-window dates: 11 of them stop a strict run. For GitHub and GitHub Teams, whose run read leniently before,
nine of the refused rows had no effect, so the migration moves each verbatim to ``legacyIgnoredFilters`` (a null row is dropped); the other two are a rolling
window with a bare value, which the old read applied through its operator: its active row keeps the operator with a null value. The strict run then reads
exactly what the old read applied. A pin or an Include row is never touched,
and a second run changes nothing.
"""

import asyncio
import copy
import inspect
import logging
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
)
from app.connectors.core.registry.strict_filter_rows import (
    LEGACY_FIELD,
    STRICT_FILTER_CONNECTORS,
)
from app.core import org_context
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
        self.read_in: dict[str, set] = {}
        self.fail_writes: set[str] = set()
        self.before_cas = None

    async def get_config(self, path, default=None, use_cache=True, *, raise_on_error=False) -> object:
        if path.startswith("/services/connectors/") and path.endswith("/config"):
            try:
                org = org_context.current_org_id()
            except Exception:      # outside any organisation (the refresher)
                org = None
            self.read_in.setdefault(path, set()).add(org)
        return copy.deepcopy(self.store.get(path, default))

    async def set_config(self, path, value) -> bool:
        """A plain overwrite. The real store refuses one of a secret-bearing key (``SecretOverwrite``), which a connector's config is: only ``update_config``
        writes it, so a migration that goes back to ``get_config`` + ``set_config`` fails here and not only in the lint."""
        assert not (path.startswith("/services/connectors/") and path.endswith("/config")), f"set_config of a secret-bearing key: {path}"
        return await self._write(path, value)

    async def _write(self, path, value) -> bool:
        if path in self.fail_writes:
            return False
        self.writes.append(path)
        self.store[path] = copy.deepcopy(value)
        return True

    async def update_config(self, path, mutate, *, default=None, max_attempts=3, **_) -> bool:
        """Compare-and-set as the real one: the value is read, ``mutate`` runs on a copy (it may be async), and the write lands only if the stored value is still
        the one read; else it reads again, and raises after ``max_attempts``. ``before_cas`` is a hook that runs between the read and the write."""
        from app.config.configuration_service import NO_CHANGE

        for _ in range(max_attempts):
            snapshot = await self.get_config(path, default)      # records the organisation the read ran in, as the real store's read does
            updated = mutate(copy.deepcopy(snapshot))
            if inspect.isawaitable(updated):
                updated = await updated
            if updated is NO_CHANGE:
                return True
            if self.before_cas is not None:
                self.before_cas(path)
            if self.store.get(path, default) != snapshot:
                continue      # lost the race: read again
            if not await self._write(path, updated):
                raise RuntimeError(f"could not save {path}")      # the real update_config raises when it cannot store
            return True
        raise RuntimeError(f"update_config of {path} kept losing the race")

    async def create_config_if_absent(self, path, value, ttl_seconds=None) -> bool:
        if path in self.store:
            return False
        self.store[path] = copy.deepcopy(value)
        return True

    async def delete_config(self, path) -> bool:
        self.store.pop(path, None)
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
@pytest.mark.parametrize("connector_type", sorted(STRICT_FILTER_CONNECTORS))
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
@pytest.mark.parametrize("connector_type", sorted(STRICT_FILTER_CONNECTORS))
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
    assert first["migrated"] == 1 and store[MIGRATION_FLAG_KEY] == {"done": True, "types": sorted(STRICT_FILTER_CONNECTORS), "migrated": 1}
    after_first = copy.deepcopy(store)

    skipped = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)
    assert skipped["skipped"] is True

    del store[MIGRATION_FLAG_KEY]      # the flag lost: the pass runs again and finds nothing to do
    service.writes.clear()
    again = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)
    assert again["migrated"] == 0 and service.writes == [MIGRATION_FLAG_KEY]
    assert {k: v for k, v in store.items() if k != MIGRATION_FLAG_KEY} == {k: v for k, v in after_first.items() if k != MIGRATION_FLAG_KEY}


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [{"done": True, "migrated": 4}, {"done": True, "types": ["Box", "GitHub Teams", "Github", "SharePoint Online"], "migrated": 4}],
                         ids=["written before the flag named the types", "names the others"])
async def test_a_connector_that_reads_strictly_since_the_last_pass_gets_its_own(flag: dict) -> None:
    """Notion joined after deployments had run the pass: its rows are settled there too, and nothing of the others is read or written again."""
    rows = SHAPES["exclude no type"][1]
    store = {_path("n1"): _config("sync", rows), _path("b1"): _config("sync", rows), MIGRATION_FLAG_KEY: flag}
    service, graph = _MemoryConfigService(store), _graph({"Notion": ["n1"], "Box": ["b1"]})

    first = await run_strict_filter_rows_migration(service, graph, LOGGER)
    assert first["migrated"] == 1 and service.writes == [_path("n1"), MIGRATION_FLAG_KEY]
    assert store[_path("n1")]["filters"]["sync"]["values"] == {} and store[_path("b1")] == _config("sync", rows)

    assert (await run_strict_filter_rows_migration(service, graph, LOGGER))["skipped"] is True


@pytest.mark.asyncio
async def test_a_connector_of_another_type_is_not_touched() -> None:
    store = {_path("c1"): _config("sync", SHAPES["exclude null row"][1])}
    result = await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({"Jira": ["c1"]}), LOGGER)
    assert result["migrated"] == 0 and store[_path("c1")]["filters"]["sync"]["values"] == SHAPES["exclude null row"][1]


# ---- cycle 84 -----------------------------------------------------------------------------------------------------------------------------------

BAD_BOUND = {"modified": {"operator": "is_after", "type": "datetime", "value": {"start": [1]}}}      # int() cannot take it: the lenient read raises TypeError


@pytest.mark.asyncio
@pytest.mark.parametrize("connector_type", sorted(STRICT_FILTER_CONNECTORS))
async def test_a_row_that_crashed_the_old_read_is_left_and_logged_and_never_blocks_the_migration(connector_type: str, caplog: pytest.LogCaptureFixture) -> None:
    """In v1.3.0 the lenient read RAISED on a bound ``int()`` cannot take and the connector's sync crashed: it never ran with the row. Moving the row out would make it run
    without what the row says (wider than the release), so the row stays and the strict read stops the run, as the crash did."""
    caplog.set_level(logging.INFO)
    config = _config("sync", {**BAD_BOUND, **SHAPES["exclude no type"][1]})
    store = {_path("c1"): copy.deepcopy(config), _path("c2"): _config("sync", SHAPES["exclude no type"][1])}
    with pytest.raises((TypeError, OverflowError)):      # the premise: the lenient read raises on this row
        FilterCollection.from_dict(BAD_BOUND, None)

    result = await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({connector_type: ["c1", "c2"]}), LOGGER)

    assert result["success"] is True and result["failures"] == 0
    assert store[MIGRATION_FLAG_KEY]["done"] is True      # one such row does not stop the deployment's migration
    c1 = store[_path("c1")]
    assert c1["filters"]["sync"]["values"]["modified"] == BAD_BOUND["modified"]      # left in place: its run stops
    assert not _strict_reads(c1)
    assert "exclude_paths" in c1[LEGACY_FIELD]["sync"] and "modified" not in c1[LEGACY_FIELD]["sync"]      # the other refused row on that connector still moves
    assert _strict_reads(store[_path("c2")])      # and the other connector is migrated
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "c1" in logged and "modified" in logged


@pytest.mark.asyncio
@pytest.mark.parametrize("connector_type", ["Box", "SharePoint Online", "Notion"])
@pytest.mark.parametrize("key", ["include_paths", "pinned_revisions"])
async def test_the_pin_and_include_exemption_is_the_github_connectors_only(connector_type: str, key: str) -> None:
    """Box, SharePoint Online and Notion have no pins or Include paths: a row of theirs that carries such a key is moved like any other refused row."""
    row = {key: {"operator": "in", "value": ["x"]}}      # no type
    store = {_path("c1"): _config("sync", row)}

    await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({connector_type: ["c1"]}), LOGGER)

    assert key not in store[_path("c1")]["filters"]["sync"]["values"]
    assert store[_path("c1")][LEGACY_FIELD]["sync"] == row
    assert _strict_reads(store[_path("c1")])


@pytest.mark.asyncio
async def test_one_row_that_cannot_be_judged_is_left_and_the_others_still_migrate(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from app.connectors.core.registry import strict_filter_rows

    real = strict_filter_rows.refusal_of

    def refusal(key: str, row: object) -> object:
        if key == "boom":
            raise RuntimeError("an error nobody foresaw")
        return real(key, row)

    monkeypatch.setattr(strict_filter_rows, "refusal_of", refusal)
    store = {_path("c1"): _config("sync", {"boom": {"operator": "in", "type": "list", "value": ["x"]}, **SHAPES["exclude no type"][1]})}
    result = await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({"Github": ["c1"]}), LOGGER)

    assert result["success"] is True and MIGRATION_FLAG_KEY in store
    values = store[_path("c1")]["filters"]["sync"]["values"]
    assert "boom" in values and "exclude_paths" not in values      # the unjudged row stays; the refused one moved


@pytest.mark.asyncio
async def test_no_stored_value_reaches_a_log_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    secret = "SEKRIT-9f3a"
    rows = {
        "modified": {"operator": "is_after", "type": "datetime", "value": {"start": secret}},      # int() cannot take it: the lenient read's message quotes it
        "exclude_paths": {"operator": "not_in", "value": [secret]},
        "branch": {"operator": "is", "type": "select", "value": secret},
    }
    for connector_type in sorted(STRICT_FILTER_CONNECTORS):
        store = {_path("c1"): _config("sync", rows)}
        await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({connector_type: ["c1"]}), LOGGER)

    assert "c1" in " ".join(r.getMessage() for r in caplog.records)
    for record in caplog.records:
        assert secret not in record.getMessage() and secret not in str(record.__dict__), record.getMessage()


@pytest.mark.asyncio
async def test_the_migration_does_not_write_back_a_token_the_refresher_rotated_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refresher reads the config, rotates the token and writes the whole config back, under the cluster lock. The migration takes the same lock."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        connector_refresh_lock_key,
    )
    from app.utils import cluster_refresh_lock as lock_module
    from app.utils.cluster_refresh_lock import cluster_refresh_lock

    monkeypatch.setattr(lock_module, "CLUSTER_LOCK_POLL_SECONDS", 0.01)
    config = {**_config("sync", SHAPES["exclude no type"][1]), "credentials": {"refresh_token": "old"}}
    store = {_path("c1"): config}
    service = _MemoryConfigService(store)
    refresher_has_read = asyncio.Event()

    async def refresher() -> None:
        async with cluster_refresh_lock(service, connector_refresh_lock_key("c1")):
            seen = await service.get_config(_path("c1"))
            refresher_has_read.set()
            await asyncio.sleep(0.2)      # the token request
            await service._write(_path("c1"), {**seen, "credentials": {"refresh_token": "rotated"}})

    task = asyncio.create_task(refresher())
    await refresher_has_read.wait()
    result = await run_strict_filter_rows_migration(service, _graph({"Box": ["c1"]}), LOGGER)
    await task

    assert result["success"] is True
    final = store[_path("c1")]
    assert final["credentials"] == {"refresh_token": "rotated"}      # the rotation survived
    assert "exclude_paths" in final[LEGACY_FIELD]["sync"]      # and the migration's change is there too


@pytest.mark.asyncio
async def test_a_connector_that_cannot_be_saved_keeps_the_flag_unset_and_the_others_migrate() -> None:
    store = {_path("c1"): _config("sync", SHAPES["exclude no type"][1]), _path("c2"): _config("sync", SHAPES["exclude no type"][1])}
    service = _MemoryConfigService(store)
    service.fail_writes.add(_path("c1"))

    result = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1", "c2"]}), LOGGER)

    assert result["success"] is False and result["failures"] == 1
    assert MIGRATION_FLAG_KEY not in store      # the next start tries again
    assert LEGACY_FIELD in store[_path("c2")]


@pytest.mark.asyncio
async def test_each_connector_is_read_only_in_its_own_organisation() -> None:
    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": ORG}, {"_key": "org-2"}])
    graph.get_nodes_by_filters = AsyncMock(side_effect=lambda collection, filters, **_: (
        [{"_key": "c1", "orgId": ORG}, {"_key": "c2", "orgId": "org-2"}] if filters["type"] == "Github" else []
    ))
    store = {_path("c1"): _config("sync", SHAPES["exclude null row"][1]), _path("c2"): _config("sync", SHAPES["exclude null row"][1])}
    service = _MemoryConfigService(store)

    await run_strict_filter_rows_migration(service, graph, LOGGER)

    assert service.read_in[_path("c1")] == {ORG} and service.read_in[_path("c2")] == {"org-2"}      # Arango and Neo4j list every org's apps


@pytest.mark.asyncio
async def test_rows_moved_now_join_the_ones_moved_before() -> None:
    config = _config("sync", {**SHAPES["exclude no type"][1], **SHAPES["branch select str"][1]})
    config[LEGACY_FIELD] = {"sync": {"older": {"operator": "in", "value": ["x"]}}, "indexing": {"kept": {"operator": "is"}}}
    store = {_path("c1"): config}

    await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({"GitHub Teams": ["c1"]}), LOGGER)

    legacy = store[_path("c1")][LEGACY_FIELD]
    assert set(legacy["sync"]) == {"older", "exclude_paths", "branch"} and set(legacy["indexing"]) == {"kept"}


@pytest.mark.asyncio
async def test_a_lock_that_expired_before_the_write_fails_that_connector_and_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock has a TTL: past it the write could put back a token the refresher stored meanwhile, so the connector fails and the next start retries."""
    from app.utils.cluster_refresh_lock import HeldLock

    async def lost(self: HeldLock) -> None:
        from app.utils.cluster_refresh_lock import RefreshLockLostError

        raise RefreshLockLostError("expired")

    monkeypatch.setattr(HeldLock, "ensure_held", lost)
    store = {_path("c1"): _config("sync", SHAPES["exclude no type"][1])}
    before = copy.deepcopy(store[_path("c1")])
    service = _MemoryConfigService(store)

    result = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)

    assert result["success"] is False and result["failures"] == 1 and MIGRATION_FLAG_KEY not in store
    assert store[_path("c1")] == before and service.writes == []


def _count_lock_checks(monkeypatch: pytest.MonkeyPatch, service: _MemoryConfigService, *, expires_after_the_read: bool) -> list[int]:
    """Replace ``HeldLock.ensure_held`` by one that records how many reads of the connector's config had happened when it ran, and that raises
    ``RefreshLockLostError`` once any had (the TTL ran out between the read and the write) when ``expires_after_the_read``."""
    from app.utils.cluster_refresh_lock import HeldLock, RefreshLockLostError

    reads_at_check: list[int] = []
    reads = [0]
    original_get = service.get_config

    async def counting_get(path: str, *args: object, **kwargs: object) -> object:
        if path.startswith("/services/connectors/") and path.endswith("/config"):
            reads[0] += 1
        return await original_get(path, *args, **kwargs)

    async def ensure_held(self: HeldLock) -> None:
        reads_at_check.append(reads[0])
        if expires_after_the_read and reads[0] > 0:
            raise RefreshLockLostError("expired between the read and the write")

    service.get_config = counting_get      # type: ignore[method-assign]
    monkeypatch.setattr(HeldLock, "ensure_held", ensure_held)
    return reads_at_check


@pytest.mark.asyncio
async def test_a_lock_that_expires_between_the_read_and_the_write_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock is checked after the stored config is read, just before the write: a check moved before the read passes while the lock is still held and
    lets a write through after the TTL ran out, which this fails."""
    store = {_path("c1"): _config("sync", SHAPES["exclude no type"][1])}
    before = copy.deepcopy(store[_path("c1")])
    service = _MemoryConfigService(store)
    checks = _count_lock_checks(monkeypatch, service, expires_after_the_read=True)

    result = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)

    assert result["success"] is False and result["failures"] == 1 and MIGRATION_FLAG_KEY not in store
    assert store[_path("c1")] == before and service.writes == []
    assert checks == [1]      # one check, made after the one read


@pytest.mark.asyncio
async def test_the_lock_is_checked_once_per_attempt_after_that_attempt_s_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lost compare-and-set race reads again, and the check runs again after that read."""
    store = {_path("c1"): _config("sync", SHAPES["exclude no type"][1])}
    service = _MemoryConfigService(store)
    raced = []

    def lose_once(path: str) -> None:
        if not raced:
            raced.append(path)
            store[path] = {**store[path], "someOtherField": 1}      # another writer changed the config after the read

    service.before_cas = lose_once
    checks = _count_lock_checks(monkeypatch, service, expires_after_the_read=False)

    result = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)

    assert result["success"] is True and service.writes.count(_path("c1")) == 1
    assert checks == [1, 2]      # the second attempt read once more, then checked once more


#: Rows that are not dates and still make the lenient read raise (the ``type`` is a list, so the type lookup raises ``TypeError``): found on a GitHub and a SharePoint row.
NON_DATE_CRASH_ROWS = {
    "Github": {"branch": {"type": ["list"], "operator": "not_in", "value": 1.5}},
    "GitHub Teams": {"branch": {"type": ["list"], "operator": "not_in", "value": 1.5}},
    "Box": {"folder_ids": {"type": ["list"], "operator": "greater_than", "value": {"start": 1700000000000}}},
    "SharePoint Online": {"folder_ids": {"type": ["list"], "operator": "greater_than", "value": {"start": 1700000000000}}},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("connector_type", sorted(NON_DATE_CRASH_ROWS))
async def test_a_crash_row_that_is_not_a_date_is_left_by_the_crash_rule(connector_type: str) -> None:
    """A date row is also left by the date path's own failure; a row that is not a date is left only by the crash rule, so it pins that rule."""
    crash = NON_DATE_CRASH_ROWS[connector_type]
    with pytest.raises((TypeError, OverflowError)):      # the premise: the lenient read raises on it
        FilterCollection.from_dict(crash, None)
    store = {_path("c1"): _config("sync", {**crash, **SHAPES["exclude no type"][1]})}

    result = await run_strict_filter_rows_migration(_MemoryConfigService(store), _graph({connector_type: ["c1"]}), LOGGER)

    assert result["success"] is True
    migrated = store[_path("c1")]
    key = next(iter(crash))
    assert migrated["filters"]["sync"]["values"][key] == crash[key]      # left in place: its lenient read raised
    assert key not in migrated.get(LEGACY_FIELD, {}).get("sync", {})
    assert "exclude_paths" in migrated[LEGACY_FIELD]["sync"]      # the refused row beside it still moves


@pytest.mark.asyncio
async def test_a_write_that_lost_the_race_is_made_again_on_what_was_stored_meanwhile() -> None:
    """``update_config`` is a compare-and-set: a token rotated between the read and the write is not written over."""
    store = {_path("c1"): {**_config("sync", SHAPES["exclude no type"][1]), "credentials": {"refresh_token": "old"}}}
    service = _MemoryConfigService(store)
    raced = []

    def rotate(path: str) -> None:
        if not raced:      # once: the refresher stores a new token between this migration's read and its write
            raced.append(1)
            store[path] = {**store[path], "credentials": {"refresh_token": "rotated"}}

    service.before_cas = rotate

    result = await run_strict_filter_rows_migration(service, _graph({"Github": ["c1"]}), LOGGER)

    assert result["success"] is True
    final = store[_path("c1")]
    assert final["credentials"] == {"refresh_token": "rotated"} and "exclude_paths" in final[LEGACY_FIELD]["sync"]


@pytest.mark.asyncio
async def test_a_migration_that_wrote_with_set_config_would_fail_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """The double refuses a plain overwrite of a connector's config, as the real store does: pin that the refusal is in force."""
    service = _MemoryConfigService({_path("c1"): _config("sync", {})})
    with pytest.raises(AssertionError, match="secret-bearing"):
        await service.set_config(_path("c1"), {})

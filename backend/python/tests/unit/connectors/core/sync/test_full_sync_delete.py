"""A complete full sync hard-deletes what it no longer saw, where the connector opted in and the valve allows it."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import AppStatus, CollectionNames
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync import full_sync_delete, sync_runner
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage, FullSyncSeen
from app.connectors.core.sync.full_sync_delete import (
    FullSyncDeleteSettings,
    decide,
    delete_what_full_sync_missed,
)
from app.connectors.core.sync.sync_runner import run_sync_task
from app.services.graph_db.common.full_sync_unlink import (
    FullSyncRemovalPlan,
    removal_plan,
)
from tests.support.log_capture import logged_line

_LOG = logging.getLogger("test")
RECORDS = CollectionNames.RECORDS.value
RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
GROUPS = CollectionNames.GROUPS.value
ROLES = CollectionNames.ROLES.value
LIVE = FullSyncDeleteSettings(dry_run=False)
SEEN = {RECORDS: 1, RECORD_GROUPS: 1, GROUPS: 1, ROLES: 1}


def _plan(records: int, live: int, **more: list[str]) -> FullSyncRemovalPlan:
    unlink = {RECORDS: [f"r{i}" for i in range(records)], RECORD_GROUPS: [], GROUPS: [], ROLES: [], **more}
    return FullSyncRemovalPlan(unlink=unlink, outside_window={}, live_records=live)


def test_decide_deletes_when_under_valve() -> None:
    decision = decide(_plan(10, 100, **{GROUPS: ["g1"]}), set(), LIVE, scope_changed=False, seen_counts=SEEN)
    assert decision.delete and decision.reason == "deleted"
    assert decision.records == [f"r{i}" for i in range(10)]
    assert decision.groups == ["g1"]


def test_decide_valve_trips_over_fraction() -> None:
    decision = decide(_plan(60, 100, **{RECORD_GROUPS: ["rg"]}), set(), LIVE, scope_changed=False, seen_counts=SEEN)
    assert not decision.delete and decision.reason == "valve"
    assert decision.record_groups == [] and decision.groups == [] and decision.roles == []


def test_decide_valve_ignored_below_min_deletes() -> None:
    decision = decide(_plan(5, 6), set(), LIVE, scope_changed=False, seen_counts=SEEN)
    assert decision.delete


def test_decide_scope_change_uses_relaxed_limit_below_everything() -> None:
    assert decide(_plan(85, 100), set(), LIVE, scope_changed=True, seen_counts=SEEN).delete
    assert decide(_plan(85, 100), set(), LIVE, scope_changed=False, seen_counts=SEEN).reason == "valve"
    assert decide(_plan(95, 100), set(), LIVE, scope_changed=True, seen_counts=SEEN).reason == "valve"


def test_decide_valve_trips_for_groups_and_roles() -> None:
    many = {GROUPS: [f"g{i}" for i in range(20)]}
    assert decide(_plan(1, 100, **many), set(), LIVE, scope_changed=False, seen_counts={**SEEN, GROUPS: 5}).reason == "valve"
    assert decide(_plan(1, 100, **many), set(), LIVE, scope_changed=False, seen_counts={**SEEN, GROUPS: 50}).delete
    # A listing that saw no role at all while the connector had some: valve at any size.
    decision = decide(_plan(1, 100, **{ROLES: ["ro1"]}), set(), LIVE, scope_changed=True, seen_counts={**SEEN, ROLES: 0})
    assert decision.reason == "valve" and decision.roles == []


def test_decide_keeps_groups_holding_records_outside_the_window() -> None:
    plan = FullSyncRemovalPlan(
        unlink={RECORDS: ["r0"], RECORD_GROUPS: ["rg"], GROUPS: [], ROLES: []},
        outside_window={RECORDS: ["old"]}, live_records=100,
    )
    decision = decide(plan, {"r9"}, LIVE, scope_changed=False, seen_counts=SEEN)
    assert decision.records == ["r0"] and decision.kept == frozenset({"r9", "old"})


def test_decide_excludes_trashed_uploads_and_kept_parents() -> None:
    decision = decide(_plan(4, 100), {"r1", "r3"}, LIVE, scope_changed=False, seen_counts=SEEN)
    assert decision.records == ["r0", "r2"]
    assert decision.kept == frozenset({"r1", "r3"})


def test_decide_dry_run_reports_without_delete() -> None:
    decision = decide(_plan(3, 100), set(), FullSyncDeleteSettings(), scope_changed=False, seen_counts=SEEN)
    assert not decision.delete and decision.reason == "dry_run" and decision.records == ["r0", "r1", "r2"]


def test_decide_nothing_to_delete() -> None:
    assert decide(_plan(0, 100), set(), LIVE, scope_changed=False, seen_counts=SEEN).reason == "nothing"


def test_removal_plan_splits_by_collection() -> None:
    plan = removal_plan(["records/a", "recordGroups/b"], ["records/c"], 7)
    assert plan.unlink[RECORDS] == ["a"] and plan.unlink[RECORD_GROUPS] == ["b"]
    assert plan.outside_window[RECORDS] == ["c"] and plan.live_records == 7


# ---- delete_what_full_sync_missed --------------------------------------------------------------------------------


def _settings(monkeypatch: pytest.MonkeyPatch, **values: object) -> None:
    switches = {"enabled": True, "dryRun": False, "maxDeleteFraction": 0.5, "minDeletesForValve": 10,
                "maxDeleteFractionAfterScopeChange": 0.9, **values}
    monkeypatch.setattr(full_sync_delete, "load_switches", AsyncMock(return_value=switches))


def _connector(opted_in: bool = True) -> MagicMock:
    connector = MagicMock()
    connector.full_sync_deletes_unseen = opted_in
    processor = MagicMock()
    processor.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    processor.delete_unseen_record_groups = AsyncMock(return_value=True)
    processor.on_user_group_deleted = AsyncMock(return_value=True)
    processor.on_app_role_deleted = AsyncMock(return_value=True)
    connector.data_entities_processor = processor
    return connector


def _graph(plan: FullSyncRemovalPlan, *, keep: set[str] | None = None, app: dict | None = None) -> AsyncMock:
    gp = AsyncMock()
    gp.plan_nodes_missed_by_full_sync = AsyncMock(return_value=plan)
    gp.get_unseen_records_to_keep = AsyncMock(return_value=keep or set())
    gp.get_document = AsyncMock(return_value=app or {})

    async def nodes(collection: str, field: str, ids: list[str], return_fields: list[str] | None = None, **_: object) -> list[dict]:
        name = "externalRoleId" if collection == ROLES else "externalGroupId"
        return [{"id": i, name: f"ext-{i}"} for i in ids]

    gp.get_nodes_by_field_in = AsyncMock(side_effect=nodes)
    return gp


async def _run(connector: MagicMock, gp: AsyncMock) -> bool:
    seen = FullSyncSeen()
    for collection in (RECORDS, RECORD_GROUPS, GROUPS, ROLES):
        seen.add(collection, "seen1")
    return await delete_what_full_sync_missed(connector, "c1", gp, _LOG, seen, FullSyncCoverage())


@pytest.mark.asyncio
async def test_not_opted_in_connector_only_unlinks(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    connector = _connector(opted_in=False)
    gp = _graph(_plan(1, 10))
    assert await _run(connector, gp)
    gp.plan_nodes_missed_by_full_sync.assert_not_awaited()
    connector.data_entities_processor.on_records_deleted_cascade.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_setting_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, enabled=False)
    connector = _connector()
    gp = _graph(_plan(1, 10))
    assert await _run(connector, gp)
    gp.plan_nodes_missed_by_full_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_plan_read_failure_falls_back_to_unlink(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    connector = _connector()
    gp = _graph(_plan(1, 10))
    gp.plan_nodes_missed_by_full_sync.side_effect = RuntimeError("db down")
    assert await _run(connector, gp)
    connector.data_entities_processor.on_records_deleted_cascade.assert_not_awaited()


@pytest.mark.asyncio
async def test_dry_run_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, dryRun=True)
    connector = _connector()
    gp = _graph(_plan(3, 10))
    assert await _run(connector, gp)
    connector.data_entities_processor.on_records_deleted_cascade.assert_not_awaited()
    gp.update_node.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("records", "more", "tripped_by"),
    [
        (43, {RECORD_GROUPS: [f"rg{i}" for i in range(20)], GROUPS: ["g1"]}, "record_groups:20/21"),
        (60, {RECORD_GROUPS: ["rg0"], ROLES: [f"ro{i}" for i in range(12)]}, "records:60/100,roles:12/13"),
    ],
    ids=["record_groups_only", "records_and_roles"],
)
async def test_valve_warning_reports_every_count_and_what_tripped_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    records: int, more: dict[str, list[str]], tripped_by: str,
) -> None:
    _settings(monkeypatch)
    connector = _connector()
    with caplog.at_level(logging.INFO, logger="test"):
        assert await _run(connector, _graph(_plan(records, 100, **more)))
    record_groups, groups, roles = (len(more.get(collection, [])) for collection in (RECORD_GROUPS, GROUPS, ROLES))
    logged_line(
        caplog.records, logging.WARNING,
        f"would_delete records={records} record_groups={record_groups} groups={groups} roles={roles} ",
        f"outcome=valve tripped_by={tripped_by}; raise ",
    )
    connector.data_entities_processor.on_records_deleted_cascade.assert_not_awaited()
    connector.data_entities_processor.delete_unseen_record_groups.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_failure_returns_false_and_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, minDeletesForValve=1000)
    connector = _connector()
    processor = connector.data_entities_processor
    processor.on_records_deleted_cascade.side_effect = [{"success": True}, {"success": False, "reason": "x"}, {"success": True}]
    gp = _graph(_plan(250, 300, **{RECORD_GROUPS: ["rg1"], GROUPS: ["g1"]}))
    assert not await _run(connector, gp)
    assert processor.on_records_deleted_cascade.await_count == 2
    first = processor.on_records_deleted_cascade.await_args_list[0]
    assert len(first.args[0]) == 100 and first.kwargs["cascade_children"] is False
    processor.delete_unseen_record_groups.assert_not_awaited()
    processor.on_user_group_deleted.assert_not_awaited()
    gp.update_node.assert_not_awaited()


@pytest.mark.asyncio
async def test_groups_deleted_only_after_records_and_with_the_kept_set(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    connector = _connector()
    processor = connector.data_entities_processor
    order: list[str] = []
    processor.on_records_deleted_cascade.side_effect = lambda *a, **k: order.append("records") or {"success": True}
    processor.delete_unseen_record_groups.side_effect = lambda *a, **k: order.append("record_groups") or True
    processor.on_user_group_deleted.side_effect = lambda *a, **k: order.append("group") or True
    processor.on_app_role_deleted.side_effect = lambda *a, **k: order.append("role") or True
    gp = _graph(_plan(2, 100, **{RECORD_GROUPS: ["rg1"], GROUPS: ["g1"], ROLES: ["ro1"]}), keep={"r1"})
    assert await _run(connector, gp)
    assert order == ["records", "record_groups", "group", "role"]
    assert processor.on_records_deleted_cascade.await_args.args[0] == ["r0"]
    args = processor.delete_unseen_record_groups.await_args.args
    assert args[1] == {"rg1": "ext-rg1"} and args[3] == frozenset({"r1"})
    processor.on_user_group_deleted.assert_awaited_once_with("ext-g1", "c1")
    processor.on_app_role_deleted.assert_awaited_once_with("ext-ro1", "c1")


@pytest.mark.asyncio
async def test_record_group_with_failed_delete_owes_another_full_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    connector = _connector()
    connector.data_entities_processor.delete_unseen_record_groups.return_value = False
    gp = _graph(_plan(0, 100, **{RECORD_GROUPS: ["rg1"]}))
    assert not await _run(connector, gp)
    gp.update_node.assert_not_awaited()


@pytest.mark.asyncio
async def test_stamps_last_full_sync_delete_at_last(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    connector = _connector()
    order: list[str] = []
    connector.data_entities_processor.on_app_role_deleted.side_effect = lambda *a, **k: order.append("role") or True
    gp = _graph(_plan(1, 100, **{ROLES: ["ro1"]}))
    gp.update_node.side_effect = lambda *a, **k: order.append("stamp") or True
    assert await _run(connector, gp)
    assert order == ["role", "stamp"]
    assert ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT in gp.update_node.await_args.args[2]


@pytest.mark.asyncio
async def test_scope_change_relaxes_the_valve_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    connector = _connector()
    plan = _plan(85, 100)
    gp = _graph(plan, app={ConnectorStateKeys.SCOPE_CHANGED_AT: 200, ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT: 100})
    assert await _run(connector, gp)
    assert connector.data_entities_processor.on_records_deleted_cascade.await_count == 1
    connector = _connector()
    gp = _graph(plan, app={ConnectorStateKeys.SCOPE_CHANGED_AT: 100, ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT: 200})
    assert await _run(connector, gp)
    connector.data_entities_processor.on_records_deleted_cascade.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("records", "dry_run"), [(3, True), (0, False)], ids=["dry_run", "nothing"])
async def test_a_decided_run_uses_up_the_scope_change(monkeypatch: pytest.MonkeyPatch, records: int, dry_run: bool) -> None:
    _settings(monkeypatch, dryRun=dry_run)
    gp = _graph(_plan(records, 100), app={ConnectorStateKeys.SCOPE_CHANGED_AT: 200, ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT: 100})
    assert await _run(_connector(), gp)
    stamp = gp.update_node.await_args.args[2][ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT]
    assert stamp > 200


@pytest.mark.asyncio
async def test_a_valve_run_keeps_the_scope_change(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    gp = _graph(_plan(95, 100), app={ConnectorStateKeys.SCOPE_CHANGED_AT: 200, ConnectorStateKeys.LAST_FULL_SYNC_DELETE_AT: 100})
    assert await _run(_connector(), gp)
    gp.update_node.assert_not_awaited()


# ---- the sync runner calls it only after every other guard passed -------------------------------------------------


def _runner_connector(coverage: FullSyncCoverage, *, writes: bool = True) -> MagicMock:
    connector = MagicMock()
    connector.data_entities_processor = DataSourceEntitiesProcessor(_LOG, MagicMock(), MagicMock())
    connector.full_sync_coverage = MagicMock(return_value=coverage)

    async def run_sync() -> None:
        if writes:
            connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")

    connector.run_sync = run_sync
    return connector


def _runner_graph() -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"id": "c1", "status": "FULL_SYNCING"})
    gp.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(0, True))
    return gp


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("coverage", "writes"),
    [
        (FullSyncCoverage(complete=False), True),
        (FullSyncCoverage(lists_everything=False), True),
        (FullSyncCoverage(), False),
    ],
    ids=["incomplete", "lists_part", "empty_seen"],
)
async def test_runner_never_calls_delete_without_every_guard(
    coverage: FullSyncCoverage, writes: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(sync_runner, "delete_what_full_sync_missed", delete)
    await run_sync_task(_runner_connector(coverage, writes=writes), "c1", _runner_graph(), _LOG,
                        start_status=AppStatus.FULL_SYNCING.value)
    delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_runner_deletes_before_the_unlink_and_a_failed_delete_owes_a_full_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    delete = AsyncMock(return_value=False)
    monkeypatch.setattr(sync_runner, "delete_what_full_sync_missed", delete)
    gp = _runner_graph()
    await run_sync_task(_runner_connector(FullSyncCoverage()), "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)
    delete.assert_awaited_once()
    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert any(c.args[2].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in gp.update_node.await_args_list)


@pytest.mark.asyncio
async def test_a_record_written_since_the_plan_is_not_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, minDeletesForValve=1000)
    monkeypatch.setattr(full_sync_delete, "get_epoch_timestamp_in_ms", lambda: 1_000)
    connector = _connector()
    gp = _graph(_plan(3, 300))
    plan_records = gp.plan_nodes_missed_by_full_sync.return_value.unlink[RECORDS]
    fresh, gone = plan_records[0], plan_records[1]

    async def nodes(collection: str, field: str, ids: list[str], return_fields: list[str] | None = None, **_: object) -> list[dict]:
        if collection == RECORDS:
            return [{"id": i, "updatedAtTimestamp": 2_000 if i == fresh else 500} for i in ids if i != gone]
        return [{"id": i, "externalGroupId": f"ext-{i}"} for i in ids]

    gp.get_nodes_by_field_in = AsyncMock(side_effect=nodes)
    assert await _run(connector, gp)
    [call] = connector.data_entities_processor.on_records_deleted_cascade.await_args_list
    assert call.args[0] == [r for r in plan_records if r not in (fresh, gone)]

"""A Linear team's cycles become ITERATION records in the team, from one listing per team."""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.registry.filters import IndexingFilterKey
from app.connectors.core.work_periods import remembered_work_period_ids
from app.connectors.sources.linear.api_gateway import LinearAuthError
from app.connectors.sources.linear.cycles import cycle_status, cycles_sync_point_key
from app.models.entities import ProjectRecord, Record, RecordType
from app.models.work_state import StateCategory
from app.sources.client.graphql.response import GraphQLResponse
from tests.unit.connectors.sources.linear.test_linear_connector_behaviour import (
    CONNECTOR_ID,
    NOW,
    _make_connector,
    _ok,
    _page,
    _team_rg,
    _use_datasource,
)

# As Linear's cycles query answers (2024-01-16 is NOW).
CLOSED_CYCLE = {
    "id": "c-past", "number": 11, "name": None, "startsAt": "2023-12-25T00:00:00.000Z",
    "endsAt": "2024-01-08T00:00:00.000Z", "completedAt": "2024-01-08T00:05:00.000Z",
    "createdAt": "2023-12-01T09:00:00.000Z", "updatedAt": "2024-01-08T00:05:00.000Z",
    "isActive": False, "isFuture": False, "isPast": True,
}
ACTIVE_CYCLE = {
    "id": "c-now", "number": 12, "name": "Launch prep", "startsAt": "2024-01-08T00:00:00.000Z",
    "endsAt": "2024-01-22T00:00:00.000Z", "completedAt": None,
    "createdAt": "2023-12-01T09:00:00.000Z", "updatedAt": "2024-01-08T00:00:00.000Z",
    "isActive": True, "isFuture": False, "isPast": False,
}
FUTURE_CYCLE = {
    "id": "c-next", "number": 13, "name": "", "startsAt": "2024-01-22T00:00:00.000Z",
    "endsAt": "2024-02-05T00:00:00.000Z", "completedAt": None,
    "createdAt": "2023-12-01T09:00:00.000Z", "updatedAt": "2023-12-01T09:00:00.000Z",
    "isActive": False, "isFuture": True, "isPast": False,
}


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def _datasource(*pages: dict) -> MagicMock:
    datasource = MagicMock()
    datasource.execute_operation = AsyncMock(side_effect=[_ok({"cycles": p}) for p in pages])
    return datasource


def _stored_processor(connector) -> dict[str, Record]:
    """Make the processor remember what it is handed, as the graph would."""
    stored: dict[str, Record] = {}
    processor = connector.data_entities_processor

    async def new_records(batch) -> None:
        for record, _ in batch:
            stored[record.external_record_id] = record

    async def content_update(record, *_args, **_kwargs) -> None:
        stored[record.external_record_id] = record

    async def by_external_id(_connector_id, external_id, **_kw) -> Record | None:
        return stored.get(external_id)

    async def deleted(record_id) -> bool:
        for key, record in list(stored.items()):
            if record.id == record_id:
                del stored[key]
        return False

    processor.on_new_records = AsyncMock(side_effect=new_records)
    processor.on_record_content_update = AsyncMock(side_effect=content_update)
    processor.get_record_by_external_id = AsyncMock(side_effect=by_external_id)
    processor.get_records_by_external_ids = AsyncMock(
        side_effect=lambda _c, ids: {ext: stored[ext] for ext in ids if ext in stored},
    )
    processor.on_record_deleted = AsyncMock(side_effect=deleted)
    processor.note_kept_records = MagicMock()
    processor.full_sync_running = MagicMock(return_value=False)
    memo: dict = {}
    processor.full_sync_memo = MagicMock(side_effect=lambda _c: memo if processor.full_sync_running(_c) else None)
    processor.get_records_by_record_type = AsyncMock(
        side_effect=lambda _c, record_type: [r for r in stored.values() if r.record_type == record_type],
    )
    return stored


@pytest.mark.asyncio
async def test_each_cycle_is_one_iteration_record_in_its_team_inheriting_it() -> None:
    connector = _make_connector()
    datasource = _use_datasource(connector, _datasource(
        _page([CLOSED_CYCLE, ACTIVE_CYCLE], has_next=True, end_cursor="p2"), _page([FUTURE_CYCLE]),
    ))
    stored = _stored_processor(connector)

    await connector._sync_cycles_for_teams([(_team_rg(), [])])

    operation, variables = datasource.execute_operation.await_args_list[0].args
    assert operation == "teamCycles"
    assert variables["filter"] == {"team": {"id": {"eq": "team-1"}}}
    assert datasource.execute_operation.await_args_list[1].args[1]["after"] == "p2"
    assert sorted(stored) == ["linear-cycle-c-next", "linear-cycle-c-now", "linear-cycle-c-past"]
    [(batch,)] = [call.args for call in connector.data_entities_processor.on_new_records.await_args_list]
    assert all(grants == [] for _, grants in batch)
    for record in stored.values():
        assert isinstance(record, ProjectRecord)
        assert record.record_type is RecordType.ITERATION
        assert (record.external_record_group_id, record.inherit_permissions) == ("team-1", True)
        assert record.parent_external_record_id is None
        assert record.connector_name is Connectors.LINEAR
        assert record.origin == OriginTypes.CONNECTOR
        assert record.mime_type == MimeTypes.BLOCKS.value

    past, now, future = (stored[f"linear-cycle-{k}"] for k in ("c-past", "c-now", "c-next"))
    assert (past.record_name, past.status, past.state_category) == ("Cycle 11", "closed", StateCategory.DONE)
    assert past.completed_at == _ms(CLOSED_CYCLE["completedAt"])
    assert (now.record_name, now.status, now.state_category) == ("Launch prep", "active", StateCategory.IN_PROGRESS)
    assert (now.start_date, now.target_date, now.completed_at) == (
        _ms(ACTIVE_CYCLE["startsAt"]), _ms(ACTIVE_CYCLE["endsAt"]), None,
    )
    assert (future.record_name, future.status, future.state_category) == (
        "Cycle 13", "future", StateCategory.NOT_STARTED,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("issues_indexed", [True, False])
async def test_cycles_follow_the_issues_indexing_filter(issues_indexed: bool) -> None:
    """With the issues left out (manual indexing), the cycles are too: indexing marks one COMPLETED
    (fields only), which would make it searchable while its issues are not."""
    connector = _make_connector()
    _use_datasource(connector, _datasource(_page([CLOSED_CYCLE, ACTIVE_CYCLE])))
    stored = _stored_processor(connector)
    connector.indexing_filters = MagicMock()
    connector.indexing_filters.is_enabled = MagicMock(return_value=issues_indexed)

    await connector._sync_cycles_for_teams([(_team_rg(), [])])

    assert len(stored) == 2
    connector.indexing_filters.is_enabled.assert_called_with(IndexingFilterKey.ISSUES)
    statuses = {r.indexing_status for r in stored.values()}
    if issues_indexed:
        assert ProgressStatus.AUTO_INDEX_OFF.value not in statuses
    else:
        assert statuses == {ProgressStatus.AUTO_INDEX_OFF.value}


@pytest.mark.asyncio
async def test_an_unchanged_listing_writes_nothing_and_a_changed_cycle_is_rewritten() -> None:
    connector = _make_connector()
    stored = _stored_processor(connector)
    _use_datasource(connector, _datasource(_page([ACTIVE_CYCLE]), _page([ACTIVE_CYCLE]),
                                           _page([{**ACTIVE_CYCLE, "name": "Launch"}])))
    processor = connector.data_entities_processor

    await connector._sync_cycles_for_teams([(_team_rg(), [])])
    processor.on_new_records.reset_mock()
    await connector._sync_cycles_for_teams([(_team_rg(), [])])

    processor.on_new_records.assert_not_awaited()
    processor.on_record_content_update.assert_not_awaited()

    await connector._sync_cycles_for_teams([(_team_rg(), [])])
    record = processor.on_record_content_update.await_args.args[0]
    assert (record.record_name, record.version) == ("Launch", 1)
    assert stored["linear-cycle-c-now"].record_name == "Launch"


@pytest.mark.asyncio
async def test_a_cycle_gone_from_the_listing_is_withdrawn() -> None:
    connector = _make_connector()
    stored = _stored_processor(connector)
    _use_datasource(connector, _datasource(_page([CLOSED_CYCLE, ACTIVE_CYCLE]), _page([ACTIVE_CYCLE])))

    await connector._sync_cycles_for_teams([(_team_rg(), [])])
    await connector._sync_cycles_for_teams([(_team_rg(), [])])

    assert sorted(stored) == ["linear-cycle-c-now"]
    remembered = connector.issues_sync_point.store[cycles_sync_point_key("team-1")]
    assert remembered_work_period_ids(remembered) == {"linear-cycle-c-now"}


@pytest.mark.asyncio
async def test_a_failed_listing_keeps_the_cycles_and_the_other_teams_still_sync() -> None:
    connector = _make_connector()
    stored = _stored_processor(connector)
    datasource = MagicMock()
    failure = GraphQLResponse(success=False, message="boom")
    failure.status_code = 400
    datasource.execute_operation = AsyncMock(side_effect=[
        _ok({"cycles": _page([ACTIVE_CYCLE])}), failure, _ok({"cycles": _page([FUTURE_CYCLE])}),
    ])
    _use_datasource(connector, datasource)
    await connector._sync_cycles_for_teams([(_team_rg(), [])])

    with pytest.raises(RuntimeError, match="ENG"):
        await connector._sync_cycles_for_teams([(_team_rg(), []), (_team_rg("team-2", "OPS", "Ops"), [])])

    assert "linear-cycle-c-now" in stored, "a failed listing withdraws nothing"
    assert stored["linear-cycle-c-next"].external_record_group_id == "team-2"
    connector.data_entities_processor.on_record_deleted.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_listing_during_a_full_sync_keeps_the_stored_cycles_linked() -> None:
    connector = _make_connector()
    stored = _stored_processor(connector)
    failure = GraphQLResponse(success=False, message="boom")
    failure.status_code = 400
    datasource = MagicMock()
    datasource.execute_operation = AsyncMock(side_effect=[_ok({"cycles": _page([ACTIVE_CYCLE, FUTURE_CYCLE])}), failure])
    _use_datasource(connector, datasource)
    processor = connector.data_entities_processor
    processor.full_sync_running = MagicMock(return_value=False)
    await connector._sync_cycles_for_teams([(_team_rg(), [])])
    processor.note_kept_records.reset_mock()
    processor.full_sync_running.return_value = True
    connector.issues_sync_point.store.clear()  # a full sync starts with the sync points deleted

    with pytest.raises(RuntimeError):
        await connector._sync_cycles_for_teams([(_team_rg(), [])])

    kept = {record_id for call in processor.note_kept_records.call_args_list for record_id in call.args[1]}
    assert kept == {stored["linear-cycle-c-now"].id, stored["linear-cycle-c-next"].id}


@pytest.mark.asyncio
async def test_a_dead_token_stops_the_sync() -> None:
    connector = _make_connector()
    _stored_processor(connector)
    connector._api.all_nodes = AsyncMock(side_effect=LinearAuthError("expired", 401))

    with pytest.raises(LinearAuthError):
        await connector._sync_cycles_for_teams([(_team_rg(), [])])


@pytest.mark.asyncio
async def test_run_sync_reports_a_failed_cycle_step_and_goes_on() -> None:
    connector = _make_connector()
    connector._sync_cycles_for_teams = AsyncMock(side_effect=RuntimeError("Could not read the cycles of team(s) ENG"))
    for step in ("_fetch_users", "_withdraw_absent_app_users", "_sync_attachments", "_sync_documents",
                 "_sync_projects_for_teams", "_sync_comment_activity", "_sync_deleted_issues",
                 "_sync_deleted_projects", "_reconcile", "_remove_stale_teams", "_register_authenticated_identity",
                 "_forget_checkpoints_of_rekeyed_teams"):
        setattr(connector, step, AsyncMock(return_value=[]))
    connector._fetch_teams = AsyncMock(return_value=([], [(_team_rg(), [])]))
    connector._sync_issues_for_teams = AsyncMock(return_value=(set(), []))
    connector._sweep_placeholder_records = AsyncMock(return_value=0)
    connector.data_source = MagicMock()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.connectors.sources.linear.connector.load_connector_filters",
                      AsyncMock(return_value=(None, None)))
        await connector.run_sync()

    connector._sync_cycles_for_teams.assert_awaited_once()
    connector._sync_projects_for_teams.assert_awaited_once()
    assert connector.full_sync_coverage().complete is False


@pytest.mark.asyncio
async def test_the_date_filters_leave_out_a_cycle_as_they_would_an_issue() -> None:
    connector = _make_connector()
    stored = _stored_processor(connector)
    _use_datasource(connector, _datasource(_page([CLOSED_CYCLE, ACTIVE_CYCLE])))
    modified = MagicMock()
    modified.get_value.return_value = (_ms("2024-01-01T00:00:00.000Z"), None)
    connector.sync_filters = MagicMock()
    connector.sync_filters.get.side_effect = lambda key: modified if getattr(key, "value", key) == "modified" else None

    await connector._sync_cycles_for_teams([(_team_rg(), [])])

    assert sorted(stored) == ["linear-cycle-c-now", "linear-cycle-c-past"]
    modified.get_value.return_value = (_ms("2024-01-08T00:01:00.000Z"), None)
    stored.clear()
    _use_datasource(connector, _datasource(_page([CLOSED_CYCLE, ACTIVE_CYCLE])))
    await connector._sync_cycles_for_teams([(_team_rg(), [])])
    assert sorted(stored) == ["linear-cycle-c-past"]



@pytest.mark.asyncio
async def test_a_cycle_on_a_date_bound_is_kept_since_the_cycle_listing_sends_no_date_filter() -> None:
    """Linear lists every cycle of the team; the date filters judge cycles only in process, with both bounds
    inclusive. Issues and projects follow what their own listings send instead (updatedAt strictly after)."""
    connector = _make_connector()
    stored = _stored_processor(connector)
    datasource = _use_datasource(connector, _datasource(_page([ACTIVE_CYCLE])))
    for key, on_bound in (("modified", ACTIVE_CYCLE["updatedAt"]), ("created", ACTIVE_CYCLE["createdAt"])):
        for bounds in ((_ms(on_bound), None), (None, _ms(on_bound))):
            date_filter = MagicMock()
            date_filter.get_value.return_value = bounds
            connector.sync_filters = MagicMock()
            connector.sync_filters.get.side_effect = (
                lambda k, key=key, f=date_filter: f if getattr(k, "value", k) == key else None)
            stored.clear()
            datasource.execute_operation = AsyncMock(side_effect=[_ok({"cycles": _page([ACTIVE_CYCLE])})])

            await connector._sync_cycles_for_teams([(_team_rg(), [])])

            assert sorted(stored) == ["linear-cycle-c-now"], (key, bounds)
            [(operation, variables)] = [c.args for c in datasource.execute_operation.await_args_list]
            assert (operation, variables["filter"]) == ("teamCycles", {"team": {"id": {"eq": "team-1"}}})

@pytest.mark.parametrize(("flags", "expected"), [
    ({"completedAt": "2024-01-08T00:00:00.000Z"}, "closed"),
    ({"isActive": True}, "active"),
    ({"isFuture": True}, "future"),
    ({"startsAt": "2024-01-01T00:00:00.000Z", "endsAt": "2024-01-10T00:00:00.000Z"}, "closed"),
    ({"startsAt": "2024-01-10T00:00:00.000Z", "endsAt": "2024-01-20T00:00:00.000Z"}, "active"),
    ({"startsAt": "2024-02-01T00:00:00.000Z", "endsAt": "2024-02-10T00:00:00.000Z"}, "future"),
])
def test_cycle_status(flags, expected) -> None:
    assert cycle_status(flags, NOW) == expected


@pytest.mark.asyncio
async def test_a_cycle_streams_its_stored_fields_without_calling_linear() -> None:
    connector = _make_connector()
    datasource = _use_datasource(connector, MagicMock())
    stored = ProjectRecord(
        id="node-c", org_id="org-1", record_name="Launch prep", record_type=RecordType.ITERATION,
        external_record_id="linear-cycle-c-now", version=0, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.LINEAR, connector_id=CONNECTOR_ID, status="active",
        start_date=_ms(ACTIVE_CYCLE["startsAt"]), target_date=_ms(ACTIVE_CYCLE["endsAt"]),
    )
    connector.data_entities_processor.get_typed_record_by_external_id = AsyncMock(return_value=stored)
    base = Record(
        id="node-c", org_id="org-1", record_name="Launch prep", record_type=RecordType.ITERATION,
        external_record_id="linear-cycle-c-now", version=0, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.LINEAR, connector_id=CONNECTOR_ID,
    )

    response = await connector.stream_record(base)

    body = b"".join([chunk async for chunk in response.body_iterator])
    [group] = json.loads(body)["block_groups"]
    assert group["data"].startswith("# Iteration: Launch prep")
    assert "Status: active" in group["data"]
    assert not datasource.mock_calls


@pytest.mark.asyncio
async def test_a_reindexed_cycle_calls_no_issue_or_project_api() -> None:
    connector = _make_connector()
    connector._check_and_fetch_updated_issue = AsyncMock()
    connector._check_and_fetch_updated_project = AsyncMock()
    record = Record(
        id="node-c", org_id="org-1", record_name="Cycle 12", record_type=RecordType.ITERATION,
        external_record_id="linear-cycle-c-now", version=0, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.LINEAR, connector_id=CONNECTOR_ID,
    )

    assert await connector._check_and_fetch_updated_record(record) is None
    connector._check_and_fetch_updated_issue.assert_not_awaited()
    connector._check_and_fetch_updated_project.assert_not_awaited()

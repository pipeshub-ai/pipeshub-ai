"""A Drive Workspace connector that synced with an earlier version owes one full sync, which reads where every file is."""

from types import SimpleNamespace

import pytest
from google_behaviour_fakes import FakeSyncPointStore
from test_drive_workspace_sync_behaviour import (  # noqa: F401
    ALICE,
    BOB,
    CONNECTOR_ID,
    Workspace,
    no_pacing_delays,
    ws,
)

from app.connectors.sources.google.drive.team import connector as drive_connector
from app.connectors.sources.google.drive.team.connector import (
    FILES_READ_AGAIN_ASKED_EVERY_MS,
    FILES_READ_AGAIN_SYNC_POINT_KEY,
)


def _done(ws: Workspace) -> bool:  # noqa: F811
    return bool((ws.sync_points.value(FILES_READ_AGAIN_SYNC_POINT_KEY) or {}).get("done"))


async def _synced_by_an_earlier_version(ws: Workspace) -> None:  # noqa: F811
    ws.world.add_item("mine", "mine.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    ws.sync_points.sync_points = {
        k: v for k, v in ws.sync_points.sync_points.items() if not k.endswith(FILES_READ_AGAIN_SYNC_POINT_KEY)}
    assert ws.records.records and not _done(ws)


async def _full_sync(ws: Workspace) -> None:  # noqa: F811
    ws.sync_points.prepare_full_sync()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    try:
        await ws.sync()
    finally:
        ws.records.full_sync_seen = None


async def _down(*_a: object) -> None:
    raise RuntimeError("store down")


async def test_a_new_connector_owes_none(ws: Workspace) -> None:  # noqa: F811
    ws.world.add_item("mine", "mine.txt", parent="root-alice", owner=ALICE)
    for _ in range(2):
        await ws.sync()
    assert _done(ws) and ws.records.full_syncs_owed == 0


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    now = SimpleNamespace(ms=1_800_000_000_000)
    monkeypatch.setattr(drive_connector, "get_epoch_timestamp_in_ms", lambda: now.ms)
    return now


async def test_a_connector_that_synced_before_asks_once_a_day_until_a_full_sync_read_every_file(
    ws: Workspace, clock: SimpleNamespace, caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer"})
    ws.world.add_item("there", "there.txt", parent="sd-1", drive_id="sd-1")
    await _synced_by_an_earlier_version(ws)
    await ws.sync()
    assert ws.records.full_syncs_owed == 1 and not _done(ws)

    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: r.query.get("driveId") == "sd-1")
    clock.ms += FILES_READ_AGAIN_ASKED_EVERY_MS  # that full sync ran for long, or was started late
    await _full_sync(ws)
    assert ws.incomplete and not _done(ws)
    ws.http.clear_faults()

    clock.ms += FILES_READ_AGAIN_ASKED_EVERY_MS - 1
    await ws.sync()
    assert ws.records.full_syncs_owed == 1, "counted from the end of the last full sync"
    assert "another one is asked for" not in caplog.text
    clock.ms += 1
    await ws.sync()
    assert ws.records.full_syncs_owed == 2
    assert "another one is asked for" in caplog.text

    clock.ms += 1
    await _full_sync(ws)
    assert _done(ws), "one that read every file settles it, whenever it runs"
    clock.ms += 2 * FILES_READ_AGAIN_ASKED_EVERY_MS
    for run in (ws.sync, lambda: _full_sync(ws), ws.sync):
        await run()
    assert ws.records.full_syncs_owed == 2 and _done(ws)


async def test_a_full_sync_that_fails_as_a_whole_is_not_the_one(
    ws: Workspace, clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    await _synced_by_an_earlier_version(ws)
    connector = await ws.connector_()
    with monkeypatch.context() as m:
        m.setattr(connector, "_run_sync_steps", _down)
        with pytest.raises(RuntimeError, match="store down"):
            await _full_sync(ws)
    assert not _done(ws)
    await ws.sync()
    assert ws.records.full_syncs_owed == 0
    clock.ms += FILES_READ_AGAIN_ASKED_EVERY_MS
    await ws.sync()
    assert ws.records.full_syncs_owed == 1


async def test_a_file_that_fails_needs_no_other_full_sync(ws: Workspace) -> None:  # noqa: F811
    """It is kept to be read again, so the next runs reach it without one."""
    await _synced_by_an_earlier_version(ws)
    ws.world.add_item("fails", "fails.txt", parent="root-alice", owner=ALICE)
    ws.http.fail("GET", "/drive/v3/files/fails/permissions", 500, "backendError")
    await _full_sync(ws)
    assert ws.incomplete and _done(ws)
    for _ in range(6):  # past the runs a listing is held for
        await ws.sync()
        assert ws.incomplete, "it is read again in every run"
    assert ws.records.full_syncs_owed == 0


async def test_a_folder_above_a_selected_one_that_fails_needs_another_full_sync(ws: Workspace) -> None:  # noqa: F811
    """No listing of the connector has it, so nothing would read it again."""
    ws.world.folder("parent", "Projects", parent="root-bob", owner=BOB)
    ws.world.folder("pick", "Picked", parent="parent", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await _synced_by_an_earlier_version(ws)
    ws.http.fail("GET", "/drive/v3/files/parent/permissions", 500, "backendError")
    await _full_sync(ws)
    assert ws.incomplete and not _done(ws)
    ws.http.clear_faults()
    await _full_sync(ws)
    assert _done(ws)


async def test_a_request_whose_time_was_not_noted_is_made_again(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    await _synced_by_an_earlier_version(ws)
    with monkeypatch.context() as m, pytest.raises(RuntimeError, match="store down"):
        _the_mark_is_not_written(m)
        await ws.sync()
    assert ws.records.full_syncs_owed == 1
    await ws.sync()
    assert ws.records.full_syncs_owed == 2


async def test_a_full_sync_that_runs_already_is_the_one(ws: Workspace) -> None:  # noqa: F811
    await _synced_by_an_earlier_version(ws)
    await _full_sync(ws)
    assert _done(ws) and ws.records.full_syncs_owed == 0


async def test_a_connector_that_copies_no_access_owes_none(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    await _synced_by_an_earlier_version(ws)

    async def skips(_connector_id: str | None) -> bool:
        return True

    monkeypatch.setattr(ws.records, "skips_permission_writes", skips)
    await ws.sync()
    assert ws.records.full_syncs_owed == 0 and not _done(ws)


def _the_mark_is_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    write = FakeSyncPointStore.update_sync_point

    async def write_all_but_the_mark(store: FakeSyncPointStore, key: str, data: dict) -> None:
        await (_down() if key.endswith(FILES_READ_AGAIN_SYNC_POINT_KEY) else write(store, key, data))

    monkeypatch.setattr(FakeSyncPointStore, "update_sync_point", write_all_but_the_mark)


@pytest.mark.parametrize("fails", ["the request", "the mark"])
async def test_a_failed_write_fails_the_run(ws: Workspace, monkeypatch: pytest.MonkeyPatch, fails: str) -> None:  # noqa: F811
    await _synced_by_an_earlier_version(ws)
    if fails == "the request":
        monkeypatch.setattr(ws.records, "owe_full_sync", _down)
        with pytest.raises(RuntimeError, match="store down"):
            await ws.sync()
    else:
        _the_mark_is_not_written(monkeypatch)
        with pytest.raises(RuntimeError, match="store down"):
            await _full_sync(ws)
    assert not _done(ws)

"""How a Box run ends when part of Box could not be read: ``partial`` in the stored outcome, runs that read only the changes
included, and a success again once the next run reads what was left. ``full_sync_coverage`` cannot say so for those runs: the
platform asks it only after its own full syncs."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    ROOT_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    FakeConfigService,
    ccg_config,
    ready_connector,
)
from box_expiry_worlds import failing
from box_walk_worlds import platform_full_sync, runner_graph, stored_outcome

from app.config.constants.arangodb import AppStatus
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.box.governor import SERVER_BACKOFF

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

    World = tuple[BoxConnector, FakeConfigService]

ALICE, BOB, CAROL = "u-alice", "u-bob", "u-carol"
MAIL = {ALICE: "alice@acme.test", BOB: "bob@acme.test", CAROL: "carol@acme.test"}
SUCCESS_LINE = "Box sync completed successfully"


async def run(connector: BoxConnector, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture) -> str:
    """One regular run as the platform makes it. The outcome it stores; the connector's last line must agree."""
    graph = runner_graph(db)
    caplog.clear()
    try:
        await run_sync_task(
            connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"), start_status=AppStatus.SYNCING.value,
        )
    except RuntimeError:
        assert SUCCESS_LINE not in caplog.messages
    key = ConnectorStateKeys.LAST_SYNC_OUTCOME
    (outcome,) = [c.args[2][key] for c in graph.update_node.await_args_list if key in c.args[2]]
    assert (SUCCESS_LINE in caplog.messages) is (outcome == "succeeded")
    assert outcome != "partial" or connector.last_sync_summary["skipped"], "the card does not say what is missing"
    return outcome


@pytest.fixture
async def world(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, caplog: pytest.LogCaptureFixture,
) -> World:
    """Alice's Box read once in full, then a file she adds, which only the event stream names."""
    caplog.set_level(logging.INFO)
    for box_id in (ALICE, BOB):
        box_api.add_user(box_id, MAIL[box_id], box_id)
        db.active_emails.add(MAIL[box_id])
    config = FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv)
    connector = await ready_connector(db, checkpoints, config_service=config)
    assert await run(connector, db, caplog) == "succeeded"
    box_api.add_file("file-1", "new.pdf", ALICE)
    box_api.add_event("UPLOAD", {"item_type": "file", "item_id": "file-1", "item_name": "file-1", "owned_by": {"type": "user", "id": ALICE}})
    return connector, config


async def test_a_run_that_reads_every_change_is_a_success(
    db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture, world: World,
) -> None:
    assert await run(world[0], db, caplog) == "succeeded"
    assert "file-1" in db.records


@pytest.mark.parametrize("path", ["/2.0/users", "/2.0/groups", "/2.0/events"])
async def test_a_changes_only_run_box_did_not_let_read_a_whole_list_is_partial(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture, world: World, path: str,
) -> None:
    connector, _ = world
    box_api.fail("GET", path, 503, times=100)

    assert await run(connector, db, caplog) == "partial"
    assert "file-1" not in db.records

    box_api.faults.clear()

    # What was left is read by the next run, and that one is a success again.
    assert await run(connector, db, caplog) == "succeeded"
    assert "file-1" in db.records


async def test_a_run_that_cannot_load_the_changes_kept_for_it_is_partial(
    db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture, world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector, config = world
    read = config.get_config

    async def refuse(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if key.endswith("/box/marks"):
            raise ConnectionError("store unavailable")
        return await read(key, *args, **kwargs)

    monkeypatch.setattr(config, "get_config", refuse)
    assert await run(connector, db, caplog) == "partial"
    assert "file-1" not in db.records

    monkeypatch.undo()
    assert await run(connector, db, caplog) == "succeeded"
    assert "file-1" in db.records


@pytest.mark.parametrize("who", ["new account", "newly in PipesHub"])
async def test_an_account_whose_own_files_could_not_be_read_makes_the_run_partial(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture, world: World, who: str,
) -> None:
    connector, _ = world
    box_api.add_user(CAROL, MAIL[CAROL], "Carol")
    box_api.add_file("file-c", "carol.txt", CAROL)
    if who == "newly in PipesHub":
        # Linked while she is no PipesHub user, so her root is owed a read once she is one.
        assert await run(connector, db, caplog) == "succeeded"
    db.active_emails.add(MAIL[CAROL])
    box_api.fail("GET", f"/2.0/folders/{ROOT_ID}/items", 503, times=100, as_user=CAROL)

    assert await run(connector, db, caplog) == "partial"
    # The rest of the run goes on.
    assert "file-1" in db.records and "file-c" not in db.records

    box_api.faults.clear()
    assert await run(connector, db, caplog) == "succeeded"
    assert "file-c" in db.records


async def test_an_account_read_at_the_second_try_of_the_same_run_leaves_it_a_success(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture, world: World,
) -> None:
    """Something was shared with her meanwhile, so the run reads her files once more after the changes: nothing is left out."""
    connector, _ = world
    box_api.add_user(CAROL, MAIL[CAROL], "Carol")
    box_api.add_file("file-c", "carol.txt", CAROL)
    assert await run(connector, db, caplog) == "succeeded"
    db.active_emails.add(MAIL[CAROL])
    box_api.collaborate("file-1", CAROL)
    box_api.add_event("COLLABORATION_ACCEPT", {
        "file_id": "file-1", "file_name": "new.pdf", "user_id": CAROL, "user_name": "Carol", "owned_by": {"type": "user", "id": ALICE},
    }, additional_details={"role": "Viewer"})
    box_api.fail("GET", f"/2.0/folders/{ROOT_ID}/items", 503, times=len(SERVER_BACKOFF) + 1, as_user=CAROL)

    assert await run(connector, db, caplog) == "succeeded"
    assert not box_api.faults or not box_api.faults[0].remaining, "Box answered at once"
    assert "file-c" in db.records


async def test_an_account_outside_pipeshub_whose_restore_was_cut_short_makes_the_whole_read_partial(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, caplog: pytest.LogCaptureFixture, world: World,
) -> None:
    """A whole read keeps what it holds of that account from the unlink, so only the account itself is still owed."""
    connector, _ = world
    box_api.add_user(CAROL, MAIL[CAROL], "Carol")
    box_api.add_file("file-c", "carol.txt", CAROL)
    box_api.collaborate("file-c", ALICE)
    assert await run(connector, db, caplog) == "succeeded"
    box_api.set_status(CAROL, "inactive")
    assert await run(connector, db, caplog) == "succeeded"
    box_api.set_status(CAROL, "active")
    checkpoints.sync_points.clear()
    original = db.on_new_record_groups

    async def refuse_her_grant(groups: list[tuple[Any, list[Any] | None]]) -> None:
        if any(perms and group.external_group_id == CAROL for group, perms in groups):
            raise RuntimeError("database unavailable")
        await original(groups)

    db.on_new_record_groups = refuse_her_grant
    assert await run(connector, db, caplog) == "partial"

    db.on_new_record_groups = original
    assert await run(connector, db, caplog) == "succeeded"


async def test_a_run_that_cannot_tell_whose_root_is_owed_a_read_is_partial(
    db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture, world: World,
) -> None:
    connector, _ = world
    db.fail_active_users = True

    assert await run(connector, db, caplog) == "partial"

    db.fail_active_users = False
    assert await run(connector, db, caplog) == "succeeded"


async def test_more_changes_than_one_run_reads_make_it_partial(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture, world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector, _ = world
    monkeypatch.setattr(connector, "MAX_EVENT_PAGES", 1)

    assert await run(connector, db, caplog) == "partial"
    # The next run starts at the stream's end.
    assert await run(connector, db, caplog) == "succeeded"
    assert "file-1" in db.records


async def test_one_changed_file_box_would_not_return_does_not_make_the_run_partial(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture, world: World,
) -> None:
    """Its mark is kept and read again: an item, not a part of Box left out."""
    connector, _ = world
    box_api.fail("GET", "/2.0/files/file-1", 503, times=100)

    assert await run(connector, db, caplog) == "succeeded"
    assert "file-1" not in db.records

    box_api.faults.clear()
    assert await run(connector, db, caplog) == "succeeded"
    assert "file-1" in db.records


async def test_a_refused_stream_position_followed_by_a_whole_read_is_a_success(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture, world: World,
) -> None:
    """The run that finds the gap reads Box in full itself, so nothing it could not read from the stream is left."""
    connector, _ = world
    box_api.fail("GET", "/2.0/events", 400, times=1, code="invalid_stream_position", query={"stream_type": "admin_logs_streaming"})

    assert await run(connector, db, caplog) == "succeeded"
    assert "file-1" in db.records


async def test_a_regular_run_that_walks_and_misses_a_folder_is_partial(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, caplog: pytest.LogCaptureFixture,
) -> None:
    """The first run of a connector walks Box without being the platform's full sync."""
    caplog.set_level(logging.INFO)
    box_api.add_user(ALICE, MAIL[ALICE], "Alice")
    db.active_emails.add(MAIL[ALICE])
    box_api.add_folder("fold-a", "Plans", ALICE)
    box_api.add_file("file-a", "plan.pdf", ALICE, "fold-a")
    box_api.fail("GET", "/2.0/folders/fold-a/items", 503, times=100)
    connector = await ready_connector(db, checkpoints)

    assert await run(connector, db, caplog) == "partial"
    assert "file-a" not in db.records

    box_api.faults.clear()
    assert await run(connector, db, caplog) == "succeeded"
    assert "file-a" in db.records


async def test_a_run_that_cannot_start_is_failed_not_partial(
    db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, caplog: pytest.LogCaptureFixture, world: World,
) -> None:
    checkpoints.fail_reads = True

    assert await run(world[0], db, caplog) == "failed"


async def test_a_share_history_page_box_refuses_leaves_the_run_partial_until_it_is_read(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, caplog: pytest.LogCaptureFixture, world: World,
) -> None:
    """A 403 is Box's settled answer, so the read counts as complete, but the shares on that page are not applied."""
    connector, _ = world
    await connector.box_cursor_sync_point.update_sync_point(connector.SHARE_HISTORY_KEY, {"position": "0", "pending": True})
    box_api.fail("GET", "/2.0/events", 403, times=1, query={"stream_type": "admin_logs"})

    assert await run(connector, db, caplog) == "partial"
    assert await run(connector, db, caplog) == "succeeded"


async def test_share_history_left_for_the_next_run_leaves_this_one_partial(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, caplog: pytest.LogCaptureFixture, world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector, _ = world
    await connector.box_cursor_sync_point.update_sync_point(connector.SHARE_HISTORY_KEY, {"position": "0", "pending": True})
    box_api.add_event("COLLABORATION_ACCEPT", {"item_type": "file", "item_id": "file-1", "owned_by": {"type": "user", "id": ALICE}})
    monkeypatch.setattr(type(connector), "SHARE_HISTORY_PAGES", 1)

    assert await run(connector, db, caplog) == "partial"
    assert await run(connector, db, caplog) == "succeeded"


@pytest.mark.parametrize("end_date_kept", [True, False])
async def test_an_access_limit_is_lifted_only_by_a_full_sync_that_kept_all_it_needs(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, world: World, monkeypatch: pytest.MonkeyPatch,
    end_date_kept: bool,
) -> None:
    """The limit set while there was no licence. The store refuses a share's end date, so the share would outlive it: Box was
    read whole, and yet the limit stays."""
    connector, config = world
    box_api.collaborate("file-1", BOB, expires_at=datetime.now(timezone.utc) + timedelta(days=2))
    if not end_date_kept:
        failing(config, "update_config", lambda key: "/box/expiries/" in key, RuntimeError("store unavailable"))
    gate = AsyncMock(**{"apply_licence_gate.return_value": True})
    monkeypatch.setattr(sync_runner, "_access_gate", lambda _connector: gate)
    # The platform's own look at what was kept unread, where it has one, finds nothing: the connector alone decides.
    monkeypatch.setattr(sync_runner, "access_kept_unread", AsyncMock(return_value={}), raising=False)

    graph = await platform_full_sync(connector, checkpoints, db)

    assert connector.full_sync_coverage().complete
    assert stored_outcome(graph) == ("succeeded" if end_date_kept else "partial")
    assert gate.lift_access_limit.await_count == end_date_kept

"""Box keeps its change log for two weeks. A connector that did not sync for longer, or whose stored position Box refuses,
lost the changes in between. The run that finds out reads all of Box once more, but a plain 404 proves nothing: what was
deleted for good meanwhile, or moved where the app reads nothing, would keep its readers. Only a platform full sync's
unlink takes that away, so the connector asks for one, once for a lost log, and it starts when that run ends."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)
from box_walk_worlds import WALK_KEY, add, differences, mail, platform_full_sync

from app.connectors.core.sync import sync_runner
from app.connectors.sources.box.connector import BoxConnector

if TYPE_CHECKING:
    from collections.abc import Callable

PEOPLE = ["u-ann", "u-bob", "u-cat", "u-dee"]
REFUSALS = f"/services/connectors/{CONNECTOR_ID}/box_poll_refusals"
FIFTEEN_DAYS_MS = 15 * 24 * 3600 * 1000


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


@pytest.fixture(autouse=True)
def started(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The syncs the connector asks the platform to start: while one runs, the platform starts it when that one ends."""
    asked: list[str] = []

    async def request(connector: BoxConnector) -> None:
        asked.append(connector.connector_id)

    monkeypatch.setattr(BoxConnector, "_request_sync", request)
    return asked


def company(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """ann's Team (with doc.txt) and plan.txt are shared with bob, dee's Desk (with memo.txt) with cat; a partner outside
    the company owns Shed, which nobody of the company sees."""
    for user_id in PEOPLE:
        add(api, db, user_id)
    api.add_user("u-out", "out@partner.test")
    api.external_users.add("u-out")
    api.add_folder("fold-t", "Team", "u-ann")
    api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
    api.add_file("plan", "plan.txt", "u-ann")
    api.add_folder("fold-d", "Desk", "u-dee")
    api.add_file("memo", "memo.txt", "u-dee", parent="fold-d")
    api.add_folder("fold-x", "Shed", "u-out")
    for item_id, reader in (("fold-t", "u-bob"), ("plan", "u-bob"), ("fold-d", "u-cat")):
        api.collaborate(item_id, reader)


async def synced(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    company(api, db)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    assert differences(api, db, PEOPLE) == {} and db.full_syncs_owed == []
    return connector


def refused(api: FakeBoxApi, checkpoints: FakeCheckpointStore) -> None:
    """Box no longer knows the stored position; the stream has moved on since."""
    api.rejected_positions.add(checkpoints.cursor()["cursor"])
    api.add_event("LOGIN", {"type": "user", "id": "u-ann"})


def too_old(api: FakeBoxApi, checkpoints: FakeCheckpointStore) -> None:
    """The last sync is fifteen days ago, so the connector does not even ask."""
    checkpoints.cursor()["cursor_updated_at"] -= FIFTEEN_DAYS_MS


def purge(api: FakeBoxApi, *item_ids: str) -> None:
    """Deleted for good: Box answers a plain 404 to everybody, and lists none of it in the trash."""
    for item_id in item_ids:
        api.items.pop(item_id)
        api.collaborations.pop(item_id, None)


def move(api: FakeBoxApi, item_id: str, folder: str, *inside: str) -> None:
    """Into somebody else's folder: the item, and what is ``inside`` it, is theirs from then on."""
    api.items[item_id]["parent"] = folder
    for moved in (item_id, *inside):
        api.items[moved]["owner"] = api.items[folder]["owner"]


def a_colleague_goes(api: FakeBoxApi) -> None:
    purge(api, "memo", "fold-d")
    api.delete_user("u-dee")


def into_a_blocked_owners_folder(api: FakeBoxApi) -> None:
    api.set_status("u-dee", "inactive")
    move(api, "doc", "fold-d")


CHANGES: dict[str, Callable[[FakeBoxApi], None]] = {
    "a file is deleted for good": lambda api: purge(api, "plan"),
    "a folder is deleted for good": lambda api: purge(api, "doc", "fold-t"),
    "a colleague and all their content are deleted": a_colleague_goes,
    "a file moves into a blocked owner's folder": into_a_blocked_owners_folder,
    "a folder moves into a partner's folder": lambda api: move(api, "fold-t", "fold-x", "doc"),
}


@pytest.mark.parametrize("lose", [refused, too_old])
@pytest.mark.parametrize("change", CHANGES)
async def test_what_only_a_full_sync_takes_away_goes_with_the_one_asked_for(
    box_api, db, checkpoints, started, change, lose,
) -> None:
    connector = await synced(box_api, db, checkpoints)
    CHANGES[change](box_api)
    lose(box_api, checkpoints)

    await connector.run_sync()

    assert db.full_syncs_owed == [CONNECTOR_ID] == started

    await platform_full_sync(connector, checkpoints, db)
    assert differences(box_api, db, PEOPLE) == {}

    await connector.run_sync()
    assert db.full_syncs_owed == [CONNECTOR_ID] == started, "asked for once"


async def test_a_box_that_refuses_every_position_is_not_read_in_full_over_and_over(
    box_api, db, checkpoints, started,
) -> None:
    connector = await synced(box_api, db, checkpoints)
    for full in (False, True, False, False):
        refused(box_api, checkpoints)
        if full:
            await platform_full_sync(connector, checkpoints, db)
        else:
            await connector.run_sync()
    refused(box_api, checkpoints)
    await (await ready_connector(db, checkpoints)).run_sync()        # after a restart, too

    assert db.full_syncs_owed == [CONNECTOR_ID] == started


@pytest.mark.parametrize("since", ["Box answered", "two weeks went by"])
async def test_the_next_lost_log_asks_again(box_api, db, checkpoints, started, since) -> None:
    connector = await synced(box_api, db, checkpoints)
    refused(box_api, checkpoints)
    await connector.run_sync()
    if since == "Box answered":
        await connector.run_sync()
        assert REFUSALS not in checkpoints.kv
        refused(box_api, checkpoints)
    else:
        checkpoints.kv[REFUSALS]["asked"] -= FIFTEEN_DAYS_MS
        too_old(box_api, checkpoints)

    await connector.run_sync()

    assert db.full_syncs_owed == [CONNECTOR_ID] * 2 == started


@pytest.mark.parametrize("then", ["goes on", "starts over", "starts over from no anchor"])
async def test_an_unfinished_read_asks_once_it_is_finished(box_api, db, checkpoints, started, then) -> None:
    """Asked for earlier, the full sync would meet the same unread part of Box, and take nothing away."""
    connector = await synced(box_api, db, checkpoints)
    purge(box_api, "plan")
    refused(box_api, checkpoints)
    if then == "starts over from no anchor":
        box_api.fail("GET", "/2.0/events", 503, times=20, query={"stream_type": "admin_logs_streaming", "stream_position": "now"})
        await connector.run_sync()
        assert WALK_KEY not in checkpoints.kv
        box_api.faults.clear()
    else:
        connector._walk_budget = lambda: False
        await connector.run_sync()
        connector._walk_budget = None
        if then == "starts over":
            checkpoints.kv.pop(WALK_KEY)
    assert db.full_syncs_owed == [] == started

    await connector.run_sync()

    assert db.full_syncs_owed == [CONNECTOR_ID] == started


async def test_no_other_read_of_all_of_box_asks(box_api, db, checkpoints, started) -> None:
    connector = await synced(box_api, db, checkpoints)
    await platform_full_sync(connector, checkpoints, db)
    checkpoints.cursor()["scope_key"] = "another filter"
    before = len(box_api.calls("GET", "/2.0/folders/0/items"))
    await connector.run_sync()

    assert len(box_api.calls("GET", "/2.0/folders/0/items")) > before, "a filter changed: all of Box is read"
    assert db.full_syncs_owed == [] == started


async def test_a_full_sync_that_reads_all_of_it_itself_needs_no_other(box_api, db, checkpoints, started) -> None:
    connector = await synced(box_api, db, checkpoints)
    purge(box_api, "plan")
    refused(box_api, checkpoints)
    connector._walk_budget = lambda: False
    await connector.run_sync()
    connector._walk_budget = None
    assert WALK_KEY in checkpoints.kv, "begun, and nothing read"

    await platform_full_sync(connector, checkpoints, db)

    assert "plan" not in db.readable(mail("u-bob")) and db.full_syncs_owed == [] == started


async def test_a_full_sync_that_only_finishes_the_read_asks_for_a_whole_one(box_api, db, checkpoints, started) -> None:
    """It goes on where the unfinished read stopped, so it did not see all of Box itself and unlinks nothing."""
    connector = await synced(box_api, db, checkpoints)
    purge(box_api, "plan")
    refused(box_api, checkpoints)
    listings = len(box_api.calls("GET", "/2.0/folders/fold-d/items"))
    connector._walk_budget = lambda: len(box_api.calls("GET", "/2.0/folders/fold-d/items")) == listings
    await connector.run_sync()
    connector._walk_budget = None
    assert checkpoints.kv[WALK_KEY]["completed_roots"] and db.full_syncs_owed == []

    graph = await platform_full_sync(connector, checkpoints, db)
    graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert db.full_syncs_owed == [CONNECTOR_ID] == started

    await platform_full_sync(connector, checkpoints, db)
    assert "plan" not in db.readable(mail("u-bob")) and db.full_syncs_owed == [CONNECTOR_ID] == started


async def test_a_request_that_cannot_be_written_is_made_by_the_next_run(box_api, db, checkpoints, started) -> None:
    connector = await synced(box_api, db, checkpoints)
    refused(box_api, checkpoints)
    db.failing.add("owe_full_sync")
    with pytest.raises(Exception, match="."):
        await connector.run_sync()
    assert started == [] and REFUSALS not in checkpoints.kv
    db.failing.clear()

    await connector.run_sync()

    assert db.full_syncs_owed == [CONNECTOR_ID] == started


async def test_without_its_note_no_full_sync_starts_by_itself(box_api, db, checkpoints, started, monkeypatch) -> None:
    """A store that keeps no note would let every full sync ask for the next: this one waits for the next sync."""
    connector = await synced(box_api, db, checkpoints)
    refused(box_api, checkpoints)
    update = connector.config_service.update_config

    async def refuses_the_note(path: str, *args: object, **kwargs: object) -> bool:
        if path == REFUSALS:
            raise ConnectionError("the store is away")
        return await update(path, *args, **kwargs)

    monkeypatch.setattr(connector.config_service, "update_config", refuses_the_note)
    with pytest.raises(ConnectionError):
        await connector.run_sync()

    assert db.full_syncs_owed == [CONNECTOR_ID] and started == []

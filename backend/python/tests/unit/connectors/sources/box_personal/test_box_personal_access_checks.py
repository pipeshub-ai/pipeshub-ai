"""Box Personal: access Box takes away is applied even when no event the connector acts on says so (a collaboration
event lists the folder again, and a walk is due a week after the last complete one), a burst of 403s does not remove
records in bulk (All Files is read first, and removals past a cap wait for the next run), a reindex does not change
what a sync running beside it reads, and a failed delete of an earlier account's drive is tried again."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from box_personal_fakes import LOGIN, USER_ID, FakeBox, World, filters, folder_filter

from app.connectors.core.base.connector.failure_notices import SyncIncompleteError
from app.connectors.sources.box_personal.connector import (
    FULL_WALK_EVERY_MS,
    HELD_KEY,
    MAX_REFUSED_REMOVALS,
    OWED_GROUPS_KEY,
    PENDING_KEY,
    POSITION_KEY,
    WALK_KEY,
)
from app.sources.client.box.box import BoxResponse
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Callable

CONNECTOR = "app.connectors.sources.box_personal.connector"
DAY_MS = 24 * 3600 * 1000
REFUSED = "access_denied_insufficient_permissions"


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(monkeypatch)
    await w.sign_in()
    return w


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The connector's clock, moved on by the test."""
    now = {"ms": get_epoch_timestamp_in_ms()}
    monkeypatch.setattr(f"{CONNECTOR}.get_epoch_timestamp_in_ms", lambda: now["ms"])
    return now


def _account(world: World) -> None:
    """Projects/plan.pdf and Projects/Old/old.txt, notes.txt at the top, and Shared (another user's folder shared with
    this one) holding team.docx."""
    box = world.box
    box.add("11", "folder", "Projects")
    box.add("f1", "file", "plan.pdf", parent="11")
    box.add("12", "folder", "Old", parent="11")
    box.add("f2", "file", "old.txt", parent="12")
    box.add("f3", "file", "notes.txt")
    box.add("21", "folder", "Shared", owned_by={"type": "user", "id": "u-9", "name": "Other", "login": "o@example.com"})
    box.add("f4", "file", "team.docx", parent="21")


async def _synced_once(world: World) -> None:
    _account(world)
    await world.sync()
    world.box.calls.clear()


async def _incomplete(world: World) -> bool:
    """One sync; True when it ended as incomplete."""
    try:
        await world.sync()
    except SyncIncompleteError:
        return True
    return False


def _walks(world: World) -> int:
    return sum(1 for args, _ in world.box.called("folders_get_folder_items") if args == ("0",))


def _position(world: World) -> str:
    return world.points.points[POSITION_KEY]["position"]


def _point(world: World, key: str, field: str) -> list[str]:
    return list((world.points.points.get(key) or {}).get(field) or [])


# ---- access lost without an event that names it ----


async def test_a_role_that_may_no_longer_list_a_shared_folder_drops_what_was_stored_in_it(world: World) -> None:
    """Uploader on the shared folder: Box still shows the folder, but refuses its listing and each file in it. The role
    change event lists the folder again in the same run, with no walk."""
    await _synced_once(world)
    world.box.unlistable["21"] = REFUSED
    world.box.forbidden["f4"] = REFUSED
    world.box.collab_event("COLLAB_ROLE_CHANGE", "21")

    assert not await _incomplete(world)

    assert "21" in world.store.records
    assert "f4" not in world.store.records
    assert _walks(world) == 0
    assert _position(world) == world.box.head


async def test_an_access_loss_with_no_event_is_applied_by_the_walk_due_a_week_after_the_last(
    world: World, clock: dict[str, int],
) -> None:
    """No event reaches the stream (a collaboration that expired). Daily runs read the stream and save its position,
    which does not put the walk off: on the seventh day one walks, and its sweep applies the loss."""
    await _synced_once(world)
    walked_at = world.points.points[WALK_KEY]["walked_at"]
    world.box.forbidden["21"] = REFUSED
    world.box.forbidden["f4"] = REFUSED

    for _ in range(FULL_WALK_EVERY_MS // DAY_MS - 1):
        clock["ms"] += DAY_MS
        await world.sync()
    assert _walks(world) == 0
    assert {"21", "f4"} <= set(world.store.records)
    assert world.points.points[POSITION_KEY]["read_at"] == clock["ms"]

    clock["ms"] += DAY_MS
    await world.sync()

    assert _walks(world) == 1
    assert {"21", "f4"}.isdisjoint(world.store.records)
    assert world.points.points[WALK_KEY]["walked_at"] == clock["ms"] != walked_at


async def test_an_access_loss_under_a_folder_the_due_walk_could_not_list_goes_once_the_folder_lists(
    world: World, clock: dict[str, int],
) -> None:
    """The walk due cannot list Projects/Old, from which a file has gone with no event. The folder is owed a listing, so
    the file goes when it lists, not a week later."""
    await _synced_once(world)
    clock["ms"] += FULL_WALK_EVERY_MS
    world.box.failing_listings["12"] = 503
    del world.box.items["f2"]

    assert await _incomplete(world)
    assert "f2" in world.store.records

    del world.box.failing_listings["12"]
    clock["ms"] += 3600 * 1000
    await world.sync()

    assert "f2" not in world.store.records
    assert _walks(world) == 1


# ---- a burst of 403s ----


async def test_403s_while_all_files_is_refused_too_remove_nothing(world: World) -> None:
    """Box refuses every read with the item-level code, All Files included: the 403s are about the caller. Nothing is
    removed, the position is held, and once Box answers again nothing was lost."""
    _account(world)
    for i in range(20):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="11")
    await world.sync()
    start = _position(world)
    for i in range(20):
        world.box.event("ITEM_MODIFY", f"d{i}")
    world.box.event("ITEM_RENAME", "11")
    for item_id in ["0", "11", *(f"d{i}" for i in range(20))]:
        world.box.forbidden[item_id] = REFUSED
    stored = set(world.store.records)

    assert await _incomplete(world)

    assert set(world.store.records) == stored
    assert _position(world) == start
    assert [args for args, _ in world.box.called("folders_get_folder_by_id")].count(("0",)) == 1
    world.box.forbidden.clear()
    assert not await _incomplete(world)
    assert set(world.store.records) == stored


async def test_a_folder_refused_with_more_than_the_cap_below_it_waits_for_the_next_run(world: World) -> None:
    """The user is taken off a folder holding more records than one run may remove on 403s. This run keeps them; the
    next, finding Box still refuses the folder, removes it with what it holds."""
    _account(world)
    for i in range(MAX_REFUSED_REMOVALS):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="11")
    await world.sync()
    world.box.forbidden["11"] = REFUSED
    world.box.collab_event("COLLAB_REMOVE_COLLABORATOR", "11")

    assert await _incomplete(world)

    assert {"11", "f1", "d0"} <= set(world.store.records)
    assert _point(world, PENDING_KEY, "folders") == ["11"]
    assert _point(world, HELD_KEY, "items") == ["11"]

    assert not await _incomplete(world)

    assert {"11", "f1", "12", "f2", "d0"}.isdisjoint(world.store.records)
    assert _position(world) == world.box.head
    assert _point(world, HELD_KEY, "items") == []


async def test_held_removals_are_dropped_when_box_answers_again_by_the_next_run(world: World) -> None:
    _account(world)
    for i in range(MAX_REFUSED_REMOVALS):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="11")
    await world.sync()
    world.box.forbidden["11"] = REFUSED
    world.box.event("ITEM_RENAME", "11")
    assert await _incomplete(world)
    stored = set(world.store.records)

    world.box.forbidden.clear()
    assert not await _incomplete(world)

    assert set(world.store.records) == stored
    assert _point(world, HELD_KEY, "items") == []


async def test_a_walk_past_the_403_cap_keeps_the_rest_and_does_not_report_full_coverage(world: World) -> None:
    """A walk lists All Files, then Box refuses one folder's listing and every file in it. The sweep removes up to the
    cap and keeps the rest; coverage is not complete, so the platform removes nothing unseen either."""
    _account(world)
    count = MAX_REFUSED_REMOVALS + 10
    for i in range(count):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="11")
    await world.sync()
    world.points.points.clear()  # a full sync
    world.box.unlistable["11"] = "forbidden"
    for i in range(count):
        world.box.forbidden[f"d{i}"] = "forbidden"

    assert await _incomplete(world)

    kept = {f"d{i}" for i in range(count)} & set(world.store.records)
    assert len(kept) == count - MAX_REFUSED_REMOVALS
    assert world.connector.full_sync_coverage().complete is False

    # What was kept is owed another read, not another walk: the next run removes what Box still refuses.
    assert not await _incomplete(world)
    assert not {f"d{i}" for i in range(count)} & set(world.store.records)
    assert _walks(world) == 2


async def test_reindex_removes_at_most_the_cap_on_403s(world: World) -> None:
    _account(world)
    count = MAX_REFUSED_REMOVALS + 10
    for i in range(count):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="11")
    await world.sync()
    records = [world.store.records[f"d{i}"] for i in range(count)]
    for i in range(count):
        world.box.forbidden[f"d{i}"] = REFUSED

    await world.connector.reindex_records(records)

    assert len([r for r in records if r.external_record_id in world.store.records]) == count - MAX_REFUSED_REMOVALS


async def test_reindex_removes_nothing_on_403s_while_all_files_is_refused(world: World) -> None:
    _account(world)
    await world.sync()
    world.box.forbidden.update({"0": REFUSED, "f1": REFUSED, "f3": REFUSED})

    await world.connector.reindex_records([world.store.records["f1"], world.store.records["f3"]])

    assert {"f1", "f3"} <= set(world.store.records)


async def test_reindex_in_batches_shares_one_cap_until_the_next_sync(world: World) -> None:
    """The platform reindexes in batches of 100, one call each: together they remove no more than the cap."""
    _account(world)
    count, batch = 400, 100
    for i in range(count):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="11")
    await world.sync()
    records = [world.store.records[f"d{i}"] for i in range(count)]
    for i in range(count):
        world.box.forbidden[f"d{i}"] = REFUSED

    for start in range(0, count, batch):
        await world.connector.reindex_records(records[start:start + batch])

    removed = [r for r in records if r.external_record_id not in world.store.records]
    assert len(removed) == MAX_REFUSED_REMOVALS


async def test_a_sync_gives_reindexing_a_fresh_cap(world: World) -> None:
    """What one reindex held back past the cap is removed by a reindex after the next sync, if Box still refuses it."""
    _account(world)
    count = MAX_REFUSED_REMOVALS + 10
    for i in range(count):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="11")
    await world.sync()
    records = [world.store.records[f"d{i}"] for i in range(count)]
    for i in range(count):
        world.box.forbidden[f"d{i}"] = REFUSED
    await world.connector.reindex_records(records)
    kept = [r for r in records if r.external_record_id in world.store.records]
    assert len(kept) == 10

    await world.sync()
    await world.connector.reindex_records(kept)

    assert not [r for r in records if r.external_record_id in world.store.records]


async def test_a_reindex_copy_writes_no_sync_point_and_leaves_the_instance_state_alone(world: World) -> None:
    _account(world)
    for i in range(60):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="11")
    await world.sync()
    points = {k: dict(v) for k, v in world.points.points.items()}
    c = world.connector
    before = (c._scope, c._file_filters, c.run_state, c._unlisted, c._pending, c._refusals, c.sync_filters)
    world.box.items["f3"]["name"] = "notes 2.txt"
    world.box.failing_reads["f1"] = 503
    for i in range(60):
        world.box.forbidden[f"d{i}"] = REFUSED

    await c.reindex_records([world.store.records["f3"], world.store.records["f1"], *(world.store.records[f"d{i}"] for i in range(60))])

    assert world.points.points == points
    after = (c._scope, c._file_filters, c.run_state, c._unlisted, c._pending, c._refusals, c.sync_filters)
    assert all(a is b for a, b in zip(before, after))
    assert c._unlisted == set()
    assert c._refusals.held == set()
    assert c.run_state.problems == []
    assert c._incomplete is False
    # The reindex did act: the cap removed, the rest held, the rename written.
    assert len([i for i in range(60) if f"d{i}" in world.store.records]) == 60 - MAX_REFUSED_REMOVALS
    assert world.store.records["f3"].record_name == "notes 2.txt"


async def test_a_refused_all_files_keeps_the_held_list_as_it_was(world: World) -> None:
    _account(world)
    for i in range(60):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="11")
    await world.sync()
    for i in range(60):
        world.box.event("ITEM_MODIFY", f"d{i}")
        world.box.forbidden[f"d{i}"] = REFUSED
    assert await _incomplete(world)
    held = _point(world, HELD_KEY, "items")
    assert held
    world.box.forbidden["0"] = REFUSED

    assert await _incomplete(world)

    assert _point(world, HELD_KEY, "items") == held
    assert set(held) <= set(world.store.records)


# ---- a reindex beside a sync ----


async def test_a_reindex_during_a_sync_does_not_make_the_sync_skip_a_change(world: World) -> None:
    """Folders filter In [12], and 11 (above 12) is renamed. A reindex starts while the sync settles 11 and is held
    while it locates the chosen folder: the sync still reads its own located filter and writes the rename."""
    world.sync_filters = filters(folder_filter(["12"]))
    _account(world)
    await world.sync()
    world.box.items["11"]["name"] = "Projects 2026"
    world.box.event("ITEM_RENAME", "11")
    original = world.box.folders_get_folder_by_id
    gate, reindex_waits = asyncio.Event(), asyncio.Event()
    reindex: list[asyncio.Task[None]] = []

    async def by_id(folder_id: str, **kwargs: object) -> BoxResponse:
        if folder_id == "12" and reindex and not reindex_waits.is_set():
            reindex_waits.set()
            await gate.wait()
        response = await original(folder_id, **kwargs)
        if folder_id == "11" and not reindex:
            reindex.append(asyncio.ensure_future(world.connector.reindex_records([world.store.records["f2"]])))
            await reindex_waits.wait()
        return response

    world.box.folders_get_folder_by_id = by_id  # type: ignore[method-assign]
    await settle(world.sync())
    gate.set()
    await settle(reindex[0])

    assert world.store.records["11"].record_name == "Projects 2026"
    assert _position(world) == world.box.head


async def test_reindex_on_a_fresh_instance_writes_into_the_signed_in_users_drive(world: World) -> None:
    _account(world)
    await world.sync()
    fresh = world._connector()
    world.box.items["f1"]["sha1"] = "changed"

    await fresh.reindex_records([world.store.records["f1"]])

    assert world.store.records["f1"].external_record_group_id == USER_ID
    assert fresh.box_user_id == USER_ID


# ---- an earlier account's drive ----


def _another_account(world: World) -> None:
    other = FakeBox()
    other.accepted_tokens, other.token = set(world.box.accepted_tokens), world.box.token
    other.add("g1", "file", "theirs.txt")

    async def me(**_: object) -> BoxResponse:
        return BoxResponse(success=True, data={"type": "user", "id": "u-2", "name": "Two", "login": LOGIN})

    other.users_get_user_me = me  # type: ignore[method-assign]
    world.box = other
    world.connector.data_source = other
    world.connector.box_client._box = other


def _failing_once(world: World) -> Callable[..., object]:
    real = world.store.on_record_group_deleted
    failures = {"left": 1}

    async def flaky(group: str, connector_id: str, **kw: object) -> bool:
        if failures["left"]:
            failures["left"] -= 1
            return False
        return await real(group, connector_id, **kw)

    return flaky


async def test_a_failed_delete_of_the_earlier_accounts_drive_is_tried_again_by_the_next_run(world: World) -> None:
    _account(world)
    await world.sync()
    _another_account(world)
    world.store.on_record_group_deleted = _failing_once(world)  # type: ignore[method-assign]

    assert await _incomplete(world)
    assert _point(world, OWED_GROUPS_KEY, "groups") == [USER_ID]
    assert world.points.points[POSITION_KEY]["user_id"] == "u-2"

    assert not await _incomplete(world)
    assert world.store.groups_deleted == [USER_ID]
    assert _point(world, OWED_GROUPS_KEY, "groups") == []
    assert _walks(world) == 1


def _as_account(world: World, user_id: str) -> FakeBox:
    other = FakeBox()
    other.accepted_tokens, other.token = set(world.box.accepted_tokens), world.box.token

    async def me(**_: object) -> BoxResponse:
        return BoxResponse(success=True, data={"type": "user", "id": user_id, "name": user_id, "login": LOGIN})

    other.users_get_user_me = me  # type: ignore[method-assign]
    world.box = other
    world.connector.data_source = other
    world.connector.box_client._box = other
    return other


async def test_signing_back_in_as_an_owed_account_never_deletes_its_drive(world: World) -> None:
    _account(world)
    await world.sync()
    _as_account(world, "u-2")
    real = world.store.on_record_group_deleted
    world.store.on_record_group_deleted = lambda *a, **k: asyncio.sleep(0, result=False)  # type: ignore[method-assign]
    assert await _incomplete(world)
    assert _point(world, OWED_GROUPS_KEY, "groups") == [USER_ID]
    world.store.on_record_group_deleted = real  # type: ignore[method-assign]
    _as_account(world, USER_ID)
    _account(world)
    world.box.add("f9", "file", "back.txt")

    await world.sync()

    assert USER_ID not in world.store.groups_deleted
    assert _point(world, OWED_GROUPS_KEY, "groups") == []
    assert world.store.records["f9"].external_record_group_id == USER_ID


async def test_an_earlier_accounts_drive_held_by_a_partial_walk_is_removed_once_its_folder_lists(
    world: World, clock: dict[str, int],
) -> None:
    """Signed in again as u-2, who also sees u-1's shared folder 21. The walk cannot list 21, so u-1's drive still
    holds f4 and stays; it is owed, and goes once 21 lists and f4 has moved into u-2's drive."""
    _account(world)
    await world.sync()
    shared = {k: dict(world.box.items[k]) for k in ("21", "f4")}
    other = _as_account(world, "u-2")
    other.items.update(shared)
    other.failing_listings["21"] = 503

    assert await _incomplete(world)
    assert USER_ID not in world.store.groups_deleted
    assert _point(world, OWED_GROUPS_KEY, "groups") == [USER_ID]

    del other.failing_listings["21"]
    clock["ms"] += 3600 * 1000
    await world.sync()

    assert world.store.records["f4"].external_record_group_id == "u-2"
    assert world.store.groups_deleted == [USER_ID]
    assert _point(world, OWED_GROUPS_KEY, "groups") == []


async def test_an_owed_drive_still_holding_records_under_a_pending_folder_is_not_deleted(world: World) -> None:
    """While 21 still fails, the change-stream runs keep u-1's drive: deleting it would take f4 with it."""
    _account(world)
    await world.sync()
    shared = {k: dict(world.box.items[k]) for k in ("21", "f4")}
    other = _as_account(world, "u-2")
    other.items.update(shared)
    other.failing_listings["21"] = 503
    assert await _incomplete(world)

    assert await _incomplete(world)

    assert USER_ID not in world.store.groups_deleted
    assert "f4" in world.store.records
    assert _point(world, OWED_GROUPS_KEY, "groups") == [USER_ID]


# ---- what earlier fixes rely on ----


async def test_a_folder_walked_for_an_event_whose_listing_is_refused_drops_what_was_stored_in_it(world: World) -> None:
    """A renamed folder is walked; Box shows the folder but refuses its listing (403). That is Box's answer about what
    it holds, not a failure: the stored file goes and nothing is owed."""
    await _synced_once(world)
    world.box.items["21"]["name"] = "Shared 2"
    world.box.event("ITEM_RENAME", "21")
    world.box.unlistable["21"] = REFUSED
    world.box.forbidden["f4"] = REFUSED

    assert not await _incomplete(world)

    assert world.store.records["21"].record_name == "Shared 2"
    assert "f4" not in world.store.records
    assert _point(world, PENDING_KEY, "folders") == []


async def test_a_subfolder_that_fails_in_an_event_walk_is_owed_with_no_earlier_pending(world: World) -> None:
    await _synced_once(world)
    world.box.items["11"]["name"] = "Projects 2"
    world.box.event("ITEM_RENAME", "11")
    world.box.failing_listings["12"] = 503

    assert await _incomplete(world)

    assert _point(world, PENDING_KEY, "folders") == ["12"]
    assert _position(world) == world.box.head


async def test_a_walk_clears_the_folders_earlier_runs_still_owed(world: World) -> None:
    _account(world)
    world.box.failing_listings["12"] = 503
    assert await _incomplete(world)
    assert _point(world, PENDING_KEY, "folders") == ["12"]
    del world.box.failing_listings["12"]
    del world.points.points[POSITION_KEY]  # walks again; what is owed stays

    await world.sync()

    assert _walks(world) == 2
    assert _point(world, PENDING_KEY, "folders") == []


async def test_a_folder_that_already_failed_this_run_is_not_read_item_by_item(world: World) -> None:
    await _synced_once(world)
    world.box.failing_listings["12"] = 503
    world.connector._unlisted = {"12"}

    assert await world.connector._walk_subtree("12", ("12", "11")) is True

    assert world.box.called("files_get_file_by_id") == []

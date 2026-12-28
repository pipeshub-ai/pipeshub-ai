"""Box Personal, the cases between the ordinary ones: a folder deleted and brought back, a run stopped half way, one item
Box cannot serve, a chosen folder that comes and goes, an earlier account's drive, and a manual index."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from box_personal_fakes import (
    LOGIN,
    USER_ID,
    FakeBox,
    World,
    extension_filter,
    filters,
    folder_filter,
    modified_after,
)

from app.config.constants.arangodb import DeleteSource, ProgressStatus
from app.connectors.core.base.connector.failure_notices import (
    RenewalUnavailableError,
    SyncIncompleteError,
)
from app.connectors.core.registry.filters import (
    Filter,
    FilterCollection,
    FilterType,
    IndexingFilterKey,
    SyncFilterKey,
)
from app.connectors.sources.box.governor import CallClass, current_call_class
from app.connectors.sources.box_personal.connector import (
    FULL_WALK_EVERY_MS,
    MAX_REFUSED_REMOVALS,
    OWED_GROUPS_KEY,
    PENDING_KEY,
    POSITION_KEY,
)
from app.sources.client.box.box import BoxResponse
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Callable

CONNECTOR = "app.connectors.sources.box_personal.connector"
HOUR_MS = 3600 * 1000
EVERYTHING = {"11", "f1", "12", "f2", "f3", "21", "f4"}


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(monkeypatch)
    await w.sign_in()
    return w


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    now = {"ms": get_epoch_timestamp_in_ms()}
    monkeypatch.setattr(f"{CONNECTOR}.get_epoch_timestamp_in_ms", lambda: now["ms"])
    return now


def _account(box: FakeBox) -> None:
    """Projects/plan.pdf and Projects/Old/old.txt, notes.txt at the top, and Shared (another user's) with team.docx."""
    box.add("11", "folder", "Projects")
    box.add("f1", "file", "plan.pdf", parent="11")
    box.add("12", "folder", "Old", parent="11")
    box.add("f2", "file", "old.txt", parent="12")
    box.add("f3", "file", "notes.txt")
    box.add("21", "folder", "Shared", owned_by={"type": "user", "id": "u-9", "name": "Other", "login": "o@example.com"})
    box.add("f4", "file", "team.docx", parent="21")


async def _synced_once(world: World) -> None:
    _account(world.box)
    await world.sync()
    assert set(world.store.records) == EVERYTHING
    world.box.calls.clear()


async def _incomplete(world: World) -> bool:
    """One sync; True when it ended as incomplete."""
    try:
        await world.sync()
    except SyncIncompleteError:
        return True
    return False


def _walks(world: World) -> int:
    return [args for args, _ in world.box.called("folders_get_folder_items")].count(("0",))


def _point(world: World, key: str, field: str) -> list[str]:
    return list((world.points.points.get(key) or {}).get(field) or [])


def _position(world: World) -> str:
    return world.points.points[POSITION_KEY]["position"]


def _restarted(world: World) -> None:
    """The service restarts: a new instance, with only what was saved."""
    world.connector = world._connector()
    world.connector.tokens.access_token = world.box.token


def _signed_in_as(world: World, user_id: str) -> FakeBox:
    other = FakeBox()
    other.accepted_tokens, other.token = set(world.box.accepted_tokens), world.box.token

    async def me(**_: object) -> BoxResponse:
        return BoxResponse(success=True, data={"type": "user", "id": user_id, "name": user_id, "login": LOGIN})

    other.users_get_user_me = me  # type: ignore[method-assign]
    world.box = other
    world.connector.data_source = other
    world.connector.box_client._box = other
    return other


def _manual_indexing(world: World) -> None:
    world.indexing_filters = FilterCollection(filters=[
        Filter(key=IndexingFilterKey.FILES.value, type=FilterType.BOOLEAN, operator="is", value=False),
    ])


# ---- deleted, then back ----


async def test_a_folder_moved_out_of_the_chosen_ones_and_back_returns_with_what_it_holds(world: World) -> None:
    world.sync_filters = filters(folder_filter(["11"]))
    _account(world.box)
    await world.sync()
    assert set(world.store.records) == {"11", "f1", "12", "f2"}
    world.box.items["12"]["parent"] = "21"
    world.box.event("ITEM_MOVE", "12")
    await world.sync()
    assert set(world.store.records) == {"11", "f1"}

    world.box.items["12"]["parent"] = "11"
    world.box.event("ITEM_MOVE", "12")
    await world.sync()

    assert set(world.store.records) == {"11", "f1", "12", "f2"}


async def test_a_file_trashed_and_restored_in_box_keeps_its_record(world: World) -> None:
    await _synced_once(world)
    record_id = world.store.records["f1"].id
    world.box.items["f1"]["item_status"] = "trashed"
    world.box.event("ITEM_TRASH", "f1")
    await world.sync()
    assert "f1" not in world.store.records

    world.box.items["f1"]["item_status"] = "active"
    world.box.event("ITEM_UNDELETE_VIA_TRASH", "f1")
    await world.sync()

    assert world.store.records["f1"].id == record_id


async def test_what_the_user_deleted_in_pipeshub_does_not_come_back(world: World, clock: dict[str, int]) -> None:
    await _synced_once(world)
    world.store.user_deletes("11")
    world.box.items["11"]["name"] = "Projects 2"
    world.box.event("ITEM_RENAME", "11")
    world.box.event("ITEM_UPLOAD", "f1")

    await world.sync()
    clock["ms"] += FULL_WALK_EVERY_MS
    await world.sync()

    assert _walks(world) == 1
    assert set(world.store.records) == EVERYTHING - {"11", "f1", "12", "f2"}
    assert world.store.trash["f1"].delete_source == DeleteSource.USER


async def test_403s_for_items_already_gone_do_not_use_up_the_cap(world: World) -> None:
    """Items already removed are refused again, more of them than the cap, along with one still stored."""
    _account(world.box)
    gone = [f"d{i}" for i in range(MAX_REFUSED_REMOVALS)]
    for item_id in gone:
        world.box.add(item_id, "file", f"{item_id}.txt")
    await world.sync()
    for item_id in gone:
        world.store._to_trash(item_id)
        world.box.forbidden[item_id] = "access_denied_insufficient_permissions"
        world.box.event("ITEM_MODIFY", item_id)
    world.box.forbidden["f3"] = "access_denied_insufficient_permissions"
    world.box.event("ITEM_MODIFY", "f3")

    assert not await _incomplete(world)

    assert "f3" not in world.store.records


# ---- a run stopped half way ----


@pytest.mark.parametrize("event_type", ["ITEM_CREATE", "ITEM_UPLOAD", "ITEM_COPY"])
async def test_a_new_folder_whose_walk_was_cut_short_is_read_again_by_the_next_run(world: World, event_type: str) -> None:
    await _synced_once(world)
    world.box.add("31", "folder", "New")
    world.box.add("32", "folder", "Inner", parent="31")
    world.box.add("f9", "file", "inner.txt", parent="32")
    world.box.event(event_type, "31")
    listing = world.box.folders_get_folder_items

    async def stopped(folder_id: str, **kwargs: object) -> BoxResponse:
        if folder_id == "32":
            raise RenewalUnavailableError("stopped")
        return await listing(folder_id, **kwargs)

    world.box.folders_get_folder_items = stopped  # type: ignore[method-assign]
    with pytest.raises(RenewalUnavailableError):
        await world.sync()
    assert "31" in world.store.records
    assert "f9" not in world.store.records
    world.box.folders_get_folder_items = listing  # type: ignore[method-assign]
    _restarted(world)

    await world.sync()

    assert "f9" in world.store.records
    assert _walks(world) == 0


async def test_a_renewal_that_fails_stops_the_run_instead_of_failing_item_by_item(world: World) -> None:
    await _synced_once(world)
    for item_id in ("f1", "f2", "f3", "f4"):
        world.box.event("ITEM_MODIFY", item_id)
    reads = {"left": 1}
    read = world.box._read

    async def expires(item_id: str, kind: str) -> BoxResponse:
        if reads["left"] == 0:
            world.box.accepted_tokens = set()
        reads["left"] -= 1
        return await read(item_id, kind)

    attempts: list[str] = []

    async def down(_c: str, _t: str, refresh_token: str) -> object:
        attempts.append(refresh_token)
        raise TimeoutError("token endpoint")

    world.box._read = expires  # type: ignore[method-assign]
    world.refresher.refresh_now = down  # type: ignore[method-assign]

    with pytest.raises(RenewalUnavailableError):
        await world.sync()

    assert len(attempts) == 1
    assert _position(world) == "0"


# ---- one item Box cannot serve ----


async def test_an_item_box_cannot_serve_does_not_hold_back_the_changes_after_it(world: World) -> None:
    await _synced_once(world)
    world.box.failing_reads["f1"] = 500
    world.box.items["f1"]["sha1"] = "changed"
    for run in range(3):
        world.box.event("ITEM_UPLOAD", "f1") if run == 0 else None
        world.box.add(f"n{run}", "file", f"n{run}.txt")
        world.box.event("ITEM_UPLOAD", f"n{run}")

        assert await _incomplete(world)

        assert f"n{run}" in world.store.records
        assert _position(world) == world.box.head
        assert _point(world, PENDING_KEY, "files") == ["f1"]

    del world.box.failing_reads["f1"]
    _restarted(world)
    assert not await _incomplete(world)

    assert world.store.records["f1"].sha1_hash == "changed"
    assert _point(world, PENDING_KEY, "files") == []
    assert _walks(world) == 0


async def test_when_too_many_items_fail_at_once_the_position_stays(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(f"{CONNECTOR}.MAX_OWED_ITEMS", 2)
    await _synced_once(world)
    for item_id in ("f1", "f2", "f3"):
        world.box.failing_reads[item_id] = 503
        world.box.items[item_id]["sha1"] = "changed"
        world.box.event("ITEM_UPLOAD", item_id)

    assert await _incomplete(world)
    assert _position(world) == "0"

    world.box.failing_reads.clear()
    assert not await _incomplete(world)
    assert {world.store.records[i].sha1_hash for i in ("f1", "f2", "f3")} == {"changed"}


async def test_a_walk_with_one_unreadable_leftover_is_not_repeated_every_run(world: World) -> None:
    """A stored item All Files no longer lists, and whose read fails: kept, owed, and the walk still counts."""
    await _synced_once(world)
    world.points.points.clear()
    world.box.items["f3"]["item_status"] = "trashed"
    world.box.failing_reads["f3"] = 500

    assert await _incomplete(world)
    assert "f3" in world.store.records
    assert world.connector.full_sync_coverage().complete is False
    assert await _incomplete(world)
    assert _walks(world) == 1

    del world.box.failing_reads["f3"]
    assert not await _incomplete(world)
    assert "f3" not in world.store.records
    assert _walks(world) == 1


async def test_a_folder_failing_for_weeks_costs_one_walk_a_week(world: World, clock: dict[str, int]) -> None:
    _account(world.box)
    world.box.failing_listings["12"] = 503
    assert await _incomplete(world)
    clock["ms"] += FULL_WALK_EVERY_MS
    world.box.calls.clear()

    for _ in range(5):
        assert await _incomplete(world)
        clock["ms"] += HOUR_MS

    assert _walks(world) == 1


# ---- a chosen folder that is not there ----


async def test_changes_made_while_a_chosen_folder_is_missing_are_applied_once_it_is_back(world: World) -> None:
    """Shared (21) is chosen and stops being shared for a while. The user is told, what was in it goes, and once it is
    shared again it comes back with what was added meanwhile, although no event says so."""
    world.sync_filters = filters(folder_filter(["11", "21"]))
    _account(world.box)
    await world.sync()
    world.box.calls.clear()
    world.box.items["21"]["item_status"] = "trashed"

    assert await _incomplete(world)
    assert set(world.store.records) == {"11", "f1", "12", "f2"}
    world.box.add("f9", "file", "while-away.txt", parent="21")
    world.box.event("ITEM_UPLOAD", "f9")
    assert not await _incomplete(world)
    assert "f9" not in world.store.records
    walks = _walks(world)

    world.box.items["21"]["item_status"] = "active"
    for _ in range(2):
        assert not await _incomplete(world)
        assert set(world.store.records) == {"11", "f1", "12", "f2", "21", "f4", "f9"}
        assert _walks(world) == walks + 1


async def test_one_chosen_folder_gone_for_good_does_not_hold_back_the_others(world: World) -> None:
    """Shared (21) never comes back. Projects (11) goes to the trash and is restored, while its restore event is lost."""
    world.sync_filters = filters(folder_filter(["11", "21"]))
    _account(world.box)
    world.box.items["21"]["item_status"] = "trashed"
    assert await _incomplete(world)
    world.box.items["11"]["item_status"] = "trashed"
    world.box.event("ITEM_TRASH", "11")
    assert await _incomplete(world)
    assert not world.store.records

    world.box.items["11"]["item_status"] = "active"
    await _incomplete(world)

    assert set(world.store.records) == {"11", "f1", "12", "f2"}


async def test_a_chosen_folder_box_could_not_answer_for_stays_where_it_was(world: World) -> None:
    """Box fails to read a chosen folder for one run. That is no reason to pass over its changes or to walk again."""
    world.sync_filters = filters(folder_filter(["12", "21"]))
    _account(world.box)
    await world.sync()
    world.box.calls.clear()
    world.box.failing_reads["12"] = 503
    world.box.add("f9", "file", "new.txt", parent="12")
    world.box.event("ITEM_UPLOAD", "f9")

    assert await _incomplete(world)
    assert "f9" in world.store.records

    world.box.failing_reads.clear()
    assert not await _incomplete(world)
    assert _walks(world) == 0


async def test_a_first_sync_box_could_not_answer_for_does_not_blame_the_filter(world: World) -> None:
    """Old (12) in Projects is chosen. Its first read fails, so nothing can be synced yet; it is not said to be gone."""
    world.sync_filters = filters(folder_filter(["12"]))
    _account(world.box)
    world.box.failing_reads["12"] = 503

    assert await _incomplete(world)
    assert not any("remove it from the filter" in str(call) for call in world.notices.await_args_list)

    world.box.failing_reads.clear()
    assert not await _incomplete(world)
    assert set(world.store.records) == {"11", "12", "f2"}

    world.box.items["12"]["item_status"] = "trashed"
    assert await _incomplete(world)
    assert any("remove it from the filter" in str(call) for call in world.notices.await_args_list)


async def test_a_moved_chosen_folder_takes_the_folders_that_lead_to_it_along(world: World) -> None:
    """Old (12) is chosen, in Projects. Moved into New home (31), which raised no event of its own that the filter kept,
    it sits under that folder's name, and Projects, which leads to nothing chosen any more, goes."""
    world.sync_filters = filters(folder_filter(["12"]))
    _account(world.box)
    world.box.add("31", "folder", "New home")
    await world.sync()
    assert world.store.names() == {"11": "Projects", "12": "Old", "f2": "old.txt"}

    world.box.items["12"]["parent"] = "31"
    world.box.event("ITEM_MOVE", "12")
    assert not await _incomplete(world)

    assert world.store.names() == {"31": "New home", "12": "Old", "f2": "old.txt"}
    assert world.store.records["12"].parent_external_record_id == "31"


# ---- a folder that is not stored as itself ----


async def test_a_file_in_a_folder_no_event_names_is_stored_under_that_folder(world: World) -> None:
    """The processor makes a stand-in, named by its id, for a parent it does not know. The folder itself, with what
    else it holds, must be there instead."""
    await _synced_once(world)
    world.box.add("31", "folder", "Handbook")
    world.box.add("32", "folder", "Chapters", parent="31")
    world.box.add("f8", "file", "one.txt", parent="32")
    world.box.add("f9", "file", "two.txt", parent="31")
    world.box.event("ITEM_UPLOAD", "f8")

    assert not await _incomplete(world)

    names = world.store.names()
    assert {i: names.get(i) for i in ("31", "32", "f8", "f9")} == {
        "31": "Handbook", "32": "Chapters", "f8": "one.txt", "f9": "two.txt",
    }
    assert not any(r.is_placeholder for r in world.store.records.values())


async def test_a_file_waits_for_a_folder_box_cannot_serve(world: World) -> None:
    """No stand-in for the folder, one read of it for all its files, and everything there once it can be read."""
    await _synced_once(world)
    world.box.add("31", "folder", "Handbook")
    for n in range(5):
        world.box.add(f"f3{n}", "file", f"{n}.txt", parent="31")
        world.box.event("ITEM_UPLOAD", f"f3{n}")
    world.box.failing_reads["31"] = 503
    world.box.calls.clear()

    assert await _incomplete(world)
    assert set(world.store.records) == EVERYTHING
    assert [args for args, _ in world.box.called("folders_get_folder_by_id")].count(("31",)) == 1

    world.box.failing_reads.clear()
    assert not await _incomplete(world)
    assert set(world.store.records) == EVERYTHING | {"31", *(f"f3{n}" for n in range(5))}
    assert _point(world, PENDING_KEY, "files") == _point(world, PENDING_KEY, "folders") == []


async def test_a_file_added_to_a_restored_folder_goes_with_the_folder_above_it(world: World) -> None:
    """Projects (11) with Old (12) in it is trashed and restored, but cannot be read at first. A file added to Old
    then must not be left behind when Projects is deleted."""
    await _synced_once(world)
    world.box.items["11"]["item_status"] = "trashed"
    world.box.event("ITEM_TRASH", "11")
    await world.sync()
    world.box.items["11"]["item_status"] = "active"
    world.box.failing_reads["11"] = 503
    world.box.event("ITEM_UNDELETE_VIA_TRASH", "11")
    world.box.add("f9", "file", "late.txt", parent="12")
    world.box.event("ITEM_UPLOAD", "f9")
    assert await _incomplete(world)

    world.box.failing_reads.clear()
    world.box.items["11"]["item_status"] = "trashed"
    world.box.event("ITEM_TRASH", "11")
    assert not await _incomplete(world)

    assert set(world.store.records) == {"f3", "21", "f4"}


async def test_a_folder_the_user_deleted_in_pipeshub_is_not_read_again_for_each_file_added(world: World) -> None:
    await _synced_once(world)
    world.store.user_deletes("11")
    world.box.calls.clear()
    world.box.add("f9", "file", "late.txt", parent="11")
    world.box.event("ITEM_UPLOAD", "f9")

    assert not await _incomplete(world)

    assert "11" in world.store.trash
    assert not world.box.called("folders_get_folder_items")


async def test_a_chosen_folder_that_stays_away_is_not_a_walk_or_a_notice_every_run(world: World) -> None:
    world.sync_filters = filters(folder_filter(["11", "404404"]))
    _account(world.box)

    assert await _incomplete(world)
    assert set(world.store.records) == {"11", "f1", "12", "f2"}
    world.notices.reset_mock()
    for run in range(3):
        world.box.add(f"n{run}", "file", f"n{run}.txt", parent="11")
        world.box.event("ITEM_UPLOAD", f"n{run}")
        assert not await _incomplete(world)
        assert f"n{run}" in world.store.records

    assert _walks(world) == 1
    world.notices.assert_not_awaited()


async def test_a_folder_that_led_to_a_chosen_one_during_a_stopped_walk_does_not_stay(world: World) -> None:
    """Shared (21) moves into New home (31), the walk that follows stops after writing 31, and 21 moves back out before
    the next run. It is then where the last whole walk found it, and no event names 31."""
    world.sync_filters = filters(folder_filter(["21"]))
    _account(world.box)
    world.box.add("31", "folder", "New home")
    await world.sync()
    world.box.items["21"]["parent"] = "31"
    world.box.event("ITEM_MOVE", "21")
    listing = world.box.folders_get_folder_items

    async def stopped(folder_id: str, **kwargs: object) -> BoxResponse:
        if folder_id == "31":
            raise RenewalUnavailableError("stopped")
        return await listing(folder_id, **kwargs)

    world.box.folders_get_folder_items = stopped
    with pytest.raises(RenewalUnavailableError):
        await world.sync()
    assert "31" in world.store.records
    world.box.folders_get_folder_items = listing
    world.box.items["21"]["parent"] = "0"
    world.box.event("ITEM_MOVE", "21")

    await world.sync()

    assert set(world.store.records) == {"21", "f4"}


async def test_the_run_fails_with_the_reason_the_notice_gives(world: World) -> None:
    world.sync_filters = filters(folder_filter(["11", "404404"]))
    _account(world.box)

    with pytest.raises(SyncIncompleteError, match="chosen in the Folders filter was not found in Box") as failed:
        await world.sync()

    assert "could not be read" not in str(failed.value)


async def _filter_with_a_missing_folder(world: World) -> None:
    """Everything is stored; then Shared (21) and a folder that does not exist are chosen, so nothing may be removed."""
    await _synced_once(world)
    world.sync_filters = filters(folder_filter(["21", "404404"]))
    world.points.points.clear()
    world.box.calls.clear()


async def test_what_the_filter_leaves_out_is_listed_not_read_one_by_one_while_a_chosen_folder_is_missing(world: World) -> None:
    await _filter_with_a_missing_folder(world)

    assert await _incomplete(world)

    assert set(world.store.records) == EVERYTHING
    assert not world.box.called("files_get_file_by_id")
    assert {args[0] for args, _ in world.box.called("folders_get_folder_by_id")} == {"21", "404404"}


async def test_what_box_no_longer_shows_goes_while_a_chosen_folder_is_missing(world: World) -> None:
    await _filter_with_a_missing_folder(world)
    world.box.items["f2"]["item_status"] = "trashed"

    assert await _incomplete(world)

    assert set(world.store.records) == EVERYTHING - {"f2"}


async def test_a_left_out_folder_that_does_not_list_is_read_item_by_item(world: World) -> None:
    await _filter_with_a_missing_folder(world)
    world.box.add("f8", "file", "kept.txt", parent="12")
    world.box.failing_listings["12"] = 503
    world.box.items["f2"]["item_status"] = "trashed"

    assert await _incomplete(world)

    assert set(world.store.records) == EVERYTHING - {"f2"}
    assert {args[0] for args, _ in world.box.called("files_get_file_by_id")} == {"f2"}


async def test_folders_that_were_never_stored_are_not_listed_for_a_missing_one(world: World) -> None:
    await _filter_with_a_missing_folder(world)
    world.box.add("90", "folder", "Never synced")
    world.box.add("91", "folder", "Below it", parent="90")

    assert await _incomplete(world)

    assert not {args[0] for args, _ in world.box.called("folders_get_folder_items")} & {"90", "91"}
    assert set(world.store.records) == EVERYTHING


async def test_a_chosen_folder_moved_into_a_left_out_one_during_the_run_is_synced(world: World) -> None:
    """Shared (21) is looked up, then moved into Projects (11) before the walk takes its position in the change stream,
    so no later run hears of the move."""
    await _filter_with_a_missing_folder(world)
    world.box.add("f9", "file", "new.txt", parent="21")
    events = world.box.events_get_events

    async def moved_first(**kwargs: object) -> object:
        world.box.items["21"]["parent"] = "11"
        return await events(**kwargs)

    world.box.events_get_events = moved_first

    assert await _incomplete(world)

    assert world.store.records["21"].parent_external_record_id == "11"
    assert "f9" in world.store.records


# ---- an earlier account's drive ----


async def test_a_drive_that_still_holds_records_is_never_deleted_while_a_chosen_folder_is_missing(world: World) -> None:
    """Deep (22) inside Shared (21) is the chosen folder. Signed in again as u-2, who sees it too, Shared does not list,
    so deep.txt is still in u-1's drive. Then Deep itself cannot be read for some runs, and nothing says where deep.txt
    belongs: the drive stays for as long as that lasts, and goes once the file has moved."""
    world.sync_filters = filters(folder_filter(["22"]))
    _account(world.box)
    world.box.add("22", "folder", "Deep", parent="21")
    world.box.add("f5", "file", "deep.txt", parent="22")
    await world.sync()
    assert world.store.records["f5"].external_record_group_id == USER_ID
    shared = {k: dict(world.box.items[k]) for k in ("21", "f4", "22", "f5")}
    other = _signed_in_as(world, "u-2")
    other.items.update(shared)
    other.failing_listings["21"] = 503
    assert await _incomplete(world)
    assert _point(world, OWED_GROUPS_KEY, "groups") == [USER_ID]

    other.failing_reads["22"] = 503
    for _ in range(3):
        assert await _incomplete(world)
        assert "f5" in world.store.records
        assert USER_ID not in world.store.groups_deleted

    other.failing_reads.clear()
    other.failing_listings.clear()
    assert not await _incomplete(world)
    assert world.store.records["f5"].external_record_group_id == "u-2"
    assert world.store.groups_deleted == [USER_ID]
    assert _point(world, OWED_GROUPS_KEY, "groups") == []


async def test_an_owed_drive_that_is_already_gone_is_not_owed_for_ever(world: World) -> None:
    await _synced_once(world)
    world.points.points[OWED_GROUPS_KEY] = {"groups": ["u-0"]}

    assert not await _incomplete(world)

    assert _point(world, OWED_GROUPS_KEY, "groups") == []


async def test_signing_in_as_another_account_reads_a_removed_folder_once_not_file_by_file(world: World) -> None:
    _account(world.box)
    for i in range(30):
        world.box.add(f"d{i}", "file", f"d{i}.txt", parent="12")
    await world.sync()
    other = _signed_in_as(world, "u-2")
    other.add("x1", "file", "mine.txt")

    await world.sync()

    assert set(world.store.records) == {"x1"}
    read = {args[0] for name in ("files_get_file_by_id", "folders_get_folder_by_id") for args, _ in other.called(name)}
    assert read == {"11", "21", "f3"}


# ---- a manual index ----


async def test_a_manual_index_of_a_changed_file_indexes_it(world: World) -> None:
    """With file indexing set to manual, a file is indexed when the user asks for it, changed since the last sync or
    not. A sync still leaves a new one alone."""
    _manual_indexing(world)
    await _synced_once(world)
    assert world.store.published == []
    record = world.store.records["f1"]
    record.indexing_status = ProgressStatus.NOT_STARTED.value  # as the platform sets it before it asks
    world.box.items["f1"].update(sha1="changed", etag="1")

    await world.connector.reindex_records([record])

    assert world.store.published == ["f1"]
    world.box.add("f9", "file", "new.txt")
    world.box.event("ITEM_UPLOAD", "f9")
    await world.sync()
    assert world.store.records["f9"].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


async def test_a_reindex_leaves_a_changed_folder_to_the_sync(world: World) -> None:
    """A folder has nothing to index. Walked by a reindex, a listing that failed would be owed to nobody."""
    await _synced_once(world)
    world.box.items["12"]["name"] = "Old 2"
    world.box.add("f9", "file", "new.txt", parent="12")

    await world.connector.reindex_records([world.store.records["12"]])

    assert world.box.called("folders_get_folder_items") == []
    world.box.event("ITEM_RENAME", "12")
    await world.sync()
    assert world.store.records["12"].record_name == "Old 2"
    assert "f9" in world.store.records


# ---- filters ----


async def test_a_stored_file_box_gives_no_date_for_is_kept_under_a_date_filter(world: World) -> None:
    await _synced_once(world)
    world.sync_filters = filters(modified_after(1))
    world.box.items["f3"].update(modified_at=None, sha1="changed")
    world.box.add("f9", "file", "undated.txt", modified_at=None)
    world.box.event("ITEM_UPLOAD", "f3")
    world.box.event("ITEM_UPLOAD", "f9")

    await world.sync()

    assert "f3" in world.store.records
    assert "f9" not in world.store.records


async def test_a_filter_widened_by_a_full_sync_brings_back_what_it_had_removed(world: World) -> None:
    await _synced_once(world)
    ids = {k: r.id for k, r in world.store.records.items()}
    world.sync_filters = filters(extension_filter(["txt"]))
    world.points.points.clear()  # saving new sync filters asks for a full sync, which clears these
    await world.sync()
    assert set(world.store.records) == {"11", "12", "21", "f2", "f3"}

    world.sync_filters = FilterCollection()
    world.points.points.clear()
    await world.sync()

    assert {k: r.id for k, r in world.store.records.items()} == ids


# ---- the folder picker and the sign-in ----


async def test_the_picker_stops_paging_once_the_folders_are_listed(world: World) -> None:
    """Box lists folders before files, so a page that reached a file has shown every folder."""
    for i in range(3):
        world.box.add(str(100 + i), "folder", f"A{i}")
    for i in range(10):
        world.box.add(f"b{i}", "file", f"b{i}.txt")

    first = await world.connector.get_filter_options(SyncFilterKey.FOLDER_IDS.value, page=1, limit=2)
    second = await world.connector.get_filter_options(SyncFilterKey.FOLDER_IDS.value, page=2, limit=2)

    assert (len(first.options), first.has_more) == (2, True)
    assert (len(second.options), second.has_more) == (1, False)


async def test_a_person_waiting_is_not_queued_behind_the_sync(world: World) -> None:
    """The pickers and the connection test go to Box as interactive calls: a pause that a sync waits out for minutes is
    handed back to a person instead."""
    seen: list[CallClass] = []

    def noting(call: Callable[..., object]) -> Callable[..., object]:
        async def noted(*args: object, **kwargs: object) -> object:
            seen.append(current_call_class(CallClass.INCREMENTAL))
            return await call(*args, **kwargs)
        return noted

    world.box.add("11", "folder", "Projects")
    for name in ("folders_get_folder_items", "folders_get_folder_by_id", "search_search_for_content", "users_get_user_me"):
        setattr(world.box, name, noting(getattr(world.box, name)))
    key = SyncFilterKey.FOLDER_IDS.value

    await world.connector.get_filter_options(key)
    await world.connector.get_filter_options(key, search="Proj")
    await world.connector.get_filter_options(key, search="11")
    await world.connector.get_filter_option_labels(key, ["11"])
    await world.connector.test_connection_and_access()

    assert seen == [CallClass.INTERACTIVE] * 5

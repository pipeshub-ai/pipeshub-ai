"""Box Personal: Box's settled answers (403 and 404) remove what the user can no longer read, a folder that cannot be
listed holds back only what is under it, a stream position Box refuses falls back to a walk, a sign-in as another Box
account removes the earlier account's records, and a 401 is matched against the token the client sent."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from box_personal_fakes import (
    CONFIG_PATH,
    LOGIN,
    USER_ID,
    FakeBox,
    World,
    extension_filter,
    filters,
)

from app.connectors.core.base.connector.failure_notices import SyncIncompleteError
from app.connectors.core.registry.filters import (
    FilterSettingsUnavailableError,
    load_connector_filters,
)
from app.connectors.sources.box_personal.connector import (
    OWED_GROUPS_KEY,
    PENDING_KEY,
    POSITION_KEY,
    AccountChangedError,
)
from app.models.entities import AppUser
from app.sources.client.box.box import BoxResponse
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.log_capture import logged_line

CONNECTOR = "app.connectors.sources.box_personal.connector"


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(monkeypatch)
    await w.sign_in()
    return w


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


async def _sync_noting_incomplete(world: World) -> bool:
    """One sync; True when it ended as incomplete."""
    try:
        await world.sync()
    except SyncIncompleteError:
        return True
    return False


def _position(world: World) -> str:
    return world.points.points[POSITION_KEY]["position"]


def _pending(world: World) -> list[str]:
    return list((world.points.points.get(PENDING_KEY) or {}).get("folders") or [])


# ---- a 403 is Box's settled answer, as a 404 is ----


async def test_an_item_box_now_refuses_with_403_is_removed_and_the_stream_moves_on(world: World) -> None:
    await _synced_once(world)
    start = _position(world)
    world.box.forbidden["f4"] = "access_denied_insufficient_permissions"
    world.box.event("COLLAB_REMOVE_COLLABORATOR", "f4", "file")
    world.box.items["f3"]["name"] = "renamed.txt"
    world.box.event("ITEM_RENAME", "f3")

    incomplete = [await _sync_noting_incomplete(world) for _ in range(2)]

    assert "f4" not in world.store.records
    assert world.store.records["f3"].record_name == "renamed.txt"
    assert _position(world) == world.box.head != start
    assert incomplete == [False, False]


async def test_a_403_item_does_not_hide_later_pages_of_changes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(f"{CONNECTOR}.EVENTS_PAGE", 2)
    await _synced_once(world)
    world.box.forbidden["f4"] = "access_denied_insufficient_permissions"
    world.box.event("COLLAB_REMOVE_COLLABORATOR", "f4", "file")
    world.box.event("ITEM_MODIFY", "f3")
    # On the next page: the user is removed from folder 11, which Box shows them no more.
    for item_id in ("11", "f1", "12", "f2"):
        world.box.items[item_id]["item_status"] = "deleted"
    world.box.collab_event("COLLAB_REMOVE_COLLABORATOR", "11")

    await world.sync()

    assert {"f4", "11", "f1", "12", "f2"}.isdisjoint(world.store.records)
    assert _position(world) == world.box.head


async def test_a_folder_box_refuses_with_403_is_swept_with_what_it_holds_and_the_walk_completes(world: World) -> None:
    _account(world)
    world.box.add("31", "folder", "Team", owned_by={"type": "user", "id": "u-8", "name": "Lead", "login": "l@example.com"})
    world.box.add("f5", "file", "salaries.xlsx", parent="31")
    world.box.forbidden["21"] = "access_denied_insufficient_permissions"

    await world.sync()

    assert {"21", "f4"}.isdisjoint(world.store.records)
    assert {"f3", "31", "f5"} <= set(world.store.records)
    assert world.connector.full_sync_coverage().complete
    assert POSITION_KEY in world.points.points

    # Later: f3 is trashed, and the user is removed from "Team".
    world.box.items["f3"]["item_status"] = "trashed"
    world.box.event("ITEM_TRASH", "f3")
    for item_id in ("31", "f5"):
        world.box.items[item_id]["item_status"] = "deleted"
    world.box.collab_event("COLLAB_REMOVE_COLLABORATOR", "31")
    await world.sync()

    assert {"f3", "31", "f5"}.isdisjoint(world.store.records)


async def test_a_folder_the_user_may_see_but_not_list_keeps_the_folder_and_drops_what_was_stored_in_it(
    world: World,
) -> None:
    """An Uploader sees the folder but not what is in it: Box answers 403 to its listing."""
    await _synced_once(world)
    world.points.points.clear()  # a full sync
    world.box.unlistable["21"] = "access_denied_insufficient_permissions"
    world.box.forbidden["f4"] = "access_denied_insufficient_permissions"

    await world.sync()

    assert "21" in world.store.records
    assert "f4" not in world.store.records
    assert world.connector.full_sync_coverage().complete


async def test_a_403_about_the_caller_is_not_taken_as_a_removal(world: World) -> None:
    """A 403 whose code is about where the call came from says nothing about the item: it is kept, and the next run
    reads it again."""
    await _synced_once(world)
    world.box.forbidden["f1"] = "access_from_location_blocked"
    world.box.event("ITEM_MODIFY", "f1")

    with pytest.raises(SyncIncompleteError):
        await world.sync()

    assert "f1" in world.store.records
    assert world.points.points[PENDING_KEY]["files"] == ["f1"]


# ---- one folder that cannot be listed holds back only what is under it ----


async def test_a_folder_that_cannot_be_listed_does_not_hold_back_the_rest_of_the_walk(world: World) -> None:
    _account(world)
    world.box.failing_listings["12"] = 503

    with pytest.raises(SyncIncompleteError):
        await world.sync()

    assert {"11", "f1", "12", "f3", "21", "f4"} <= set(world.store.records)
    assert "f2" not in world.store.records
    assert POSITION_KEY in world.points.points
    assert _pending(world) == ["12"]
    assert world.connector.full_sync_coverage().complete is False

    del world.box.failing_listings["12"]
    world.box.calls.clear()
    await world.sync()

    assert "f2" in world.store.records
    assert _pending(world) == []
    assert not any(args == ("0",) for args, _ in world.box.called("folders_get_folder_items"))


async def test_what_is_under_a_folder_that_failed_is_removed_only_once_it_lists(world: World) -> None:
    await _synced_once(world)
    world.points.points.clear()  # a full sync
    world.box.failing_listings["12"] = 503
    del world.box.items["f3"]
    del world.box.items["f2"]  # under 12

    with pytest.raises(SyncIncompleteError):
        await world.sync()

    assert "f3" not in world.store.records
    assert "f2" in world.store.records

    del world.box.failing_listings["12"]
    await world.sync()

    assert "f2" not in world.store.records
    assert "12" in world.store.records


async def test_a_folder_failing_every_run_does_not_hold_the_change_stream(world: World) -> None:
    _account(world)
    world.box.failing_listings["12"] = 503
    for run in range(3):
        world.box.add(f"n{run}", "file", f"n{run}.txt")
        world.box.event("ITEM_UPLOAD", f"n{run}")

        assert await _sync_noting_incomplete(world)

        assert f"n{run}" in world.store.records
        assert _position(world) == world.box.head
        assert _pending(world) == ["12"]


async def test_a_different_folder_failing_each_run_still_applies_deletes(world: World) -> None:
    _account(world)
    for run, folder_id in enumerate(("12", "21", "11")):
        world.box.failing_listings = {folder_id: 503}
        if run == 1:
            world.box.items["f3"]["item_status"] = "trashed"
            world.box.event("ITEM_TRASH", "f3")
        await _sync_noting_incomplete(world)

    assert "f3" not in world.store.records
    assert POSITION_KEY in world.points.points


# ---- a stream position Box refuses ----


async def test_a_stored_position_box_refuses_without_naming_it_falls_back_to_a_walk(world: World) -> None:
    await _synced_once(world)
    original = world.box.events_get_events

    async def plain_refusal(**kwargs: object) -> BoxResponse:
        if str(kwargs.get("stream_position")) == "x!corrupt":
            return BoxResponse(success=False, error="Bad Request", message="Bad Request", status=400, code="bad_request")
        return await original(**kwargs)

    world.box.events_get_events = plain_refusal  # type: ignore[method-assign]
    world.points.points[POSITION_KEY] = {
        "position": "x!corrupt", "read_at": get_epoch_timestamp_in_ms(), "user_id": USER_ID,
    }
    world.box.add("f9", "file", "new.txt")

    await world.sync()

    assert "f9" in world.store.records
    assert _position(world) == world.box.head


# ---- a sign-in as another Box account ----


def _another_account(world: World) -> None:
    """The connector signed in again, as Box user u-2, whose All Files holds only g1."""
    other = FakeBox()
    other.accepted_tokens, other.token = set(world.box.accepted_tokens), world.box.token
    other.add("g1", "file", "theirs.txt")

    async def me(**_: object) -> BoxResponse:
        return BoxResponse(success=True, data={"type": "user", "id": "u-2", "name": "Two", "login": LOGIN})

    other.users_get_user_me = me  # type: ignore[method-assign]
    world.box = other
    world.connector.data_source = other
    world.connector.box_client._box = other


@pytest.mark.parametrize("points_kept", [True, False])
async def test_signing_in_as_another_box_account_removes_the_earlier_accounts_records(
    world: World, points_kept: bool,
) -> None:
    _account(world)
    await world.sync()
    assert "f1" in world.store.records
    _another_account(world)
    if not points_kept:
        world.points.points.clear()

    await world.sync()

    assert set(world.store.records) == {"g1"}
    assert {r.external_record_group_id for r in world.store.records.values()} == {"u-2"}
    assert world.store.groups_deleted == [USER_ID]
    assert world.points.points[POSITION_KEY]["user_id"] == "u-2"


async def test_a_first_sync_cut_off_leaves_no_drive_once_another_account_syncs(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It wrote the drive, and stopped before a record or a position could name the account."""
    _account(world)
    monkeypatch.setattr(world.box, "events_get_events", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await world.sync()
    assert [g.external_group_id for g in world.store.groups] == [USER_ID]
    assert world.store.records == {}
    _another_account(world)

    await world.sync()

    assert world.store.groups_deleted == [USER_ID]
    assert world.points.points[OWED_GROUPS_KEY] == {"groups": []}


async def test_a_reindex_leaves_the_earlier_accounts_records_to_the_next_sync(world: World) -> None:
    """Signed in as another Box account, before its first sync: what that account does not see is not gone."""
    _account(world)
    await world.sync()
    before = dict(world.store.records)
    _another_account(world)
    world.connector.box_user_id = None  # as a new process builds it
    world.box.calls.clear()

    await world.connector.reindex_records([before["f1"]])

    assert world.store.records == before
    assert world.store.reindexed == []
    assert world.box.called("files_get_file_by_id") == []


# ---- 401s are matched against the token the client sent ----


async def test_a_401_is_matched_against_the_token_the_client_sent(world: World) -> None:
    """An instance whose keeper holds no token (built without ``init``) still renews the token Box refused, and does
    not adopt it back from the store."""
    world.connector.tokens.access_token = None
    world.box.accepted_tokens = set()

    response = await world.connector._call("users_get_user_me")

    assert response.success
    assert world.refresher.calls == ["refresh-1"]
    assert world.box.token == "access-2"


# ---- paging, and users linked earlier ----


async def test_a_large_folder_is_read_to_the_end_by_marker(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(f"{CONNECTOR}.WALK_PAGE", 7)
    world.box.add("big", "folder", "Big")
    for i in range(50):
        world.box.add(f"b{i}", "file", f"b{i}.txt", parent="big")

    await world.sync()

    assert {f"b{i}" for i in range(50)} <= set(world.store.records)
    listings = [kwargs for args, kwargs in world.box.called("folders_get_folder_items") if args == ("big",)]
    assert len(listings) == 8
    assert all(kwargs["usemarker"] for kwargs in listings)
    assert world.connector.full_sync_coverage().complete


async def test_a_user_linked_earlier_who_is_not_the_creator_is_withdrawn(world: World) -> None:
    """Someone else linked before (say the Box login was once a colleague's address) is withdrawn on the next run."""
    def linked(user_id: str, email: str) -> AppUser:
        return AppUser(app_name=world.connector.connector_name, connector_id=world.connector.connector_id,
                       source_user_id=user_id, full_name=email, email=email, is_active=True)

    world.store.app_users = [linked(USER_ID, LOGIN), linked("u-7", "colleague@example.com")]
    _account(world)

    await world.sync()

    withdrawn = [u.email for call in world.store.withdraw_app_user_access.await_args_list for u in call.args[1]]
    assert withdrawn == ["colleague@example.com"]


# ---- reindex follows the sync's rules ----


async def test_reindex_removes_a_file_the_filters_now_leave_out(world: World) -> None:
    _account(world)
    await world.sync()
    world.sync_filters = filters(extension_filter(["txt"]))

    await world.connector.reindex_records([world.store.records["f1"], world.store.records["f3"]])

    assert "f1" not in world.store.records
    assert world.store.reindexed == ["f3"]


async def test_reindex_removes_a_file_box_refuses_with_403(world: World) -> None:
    _account(world)
    await world.sync()
    world.box.forbidden["f4"] = "access_denied_insufficient_permissions"

    await world.connector.reindex_records([world.store.records["f4"]])

    assert "f4" not in world.store.records
    assert world.store.reindexed == []


async def test_reindex_logs_a_read_that_failed_and_keeps_the_record(
    world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    _account(world)
    await world.sync()
    world.box.failing_reads["f1"] = 503
    caplog.set_level(logging.WARNING)

    await world.connector.reindex_records([world.store.records["f1"]])

    assert "f1" in world.store.records
    assert world.store.reindexed == []
    logged_line(caplog.records, logging.WARNING, "box_personal.reindex.read_failed", "503")


# ---- filters that cannot be read ----


@pytest.fixture
def unreadable_filters(world: World, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """The connector's own filter loader, over a settings store that has started to fail."""
    monkeypatch.setattr(f"{CONNECTOR}.load_connector_filters", load_connector_filters)
    monkeypatch.setattr(world.config, "get_config", AsyncMock(side_effect=ConnectionError("the store is down")))
    return monkeypatch


async def test_a_sync_whose_filters_cannot_be_read_stops_before_it_reads_box(
    world: World, unreadable_filters: pytest.MonkeyPatch,
) -> None:
    """Read as "no filters", it would bring in everything they leave out."""
    _account(world)

    with pytest.raises(FilterSettingsUnavailableError):
        await world.sync()

    assert world.box.calls == []
    assert world.store.records == {}


async def test_a_reindex_whose_filters_cannot_be_read_changes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> None:
    _account(world)
    world.sync_filters = filters(extension_filter(["pdf"]))
    await world.sync()
    before, record = dict(world.store.records), world.store.records["f1"]
    world.box.items["f1"]["name"] = "now left out.docx"
    request.getfixturevalue("unreadable_filters")
    world.box.calls.clear()

    with pytest.raises(FilterSettingsUnavailableError):
        await world.connector.reindex_records([record])

    assert world.box.calls == []
    assert world.store.records == before
    assert world.store.reindexed == []


# ---- signed in as another Box account while a sync runs ----


def _switch_account_on(
    world: World, name: str, monkeypatch: pytest.MonkeyPatch, *, before_it_leaves: bool = False,
) -> None:
    """At the next call of ``name`` Box stops taking the token, and the stored sign-in is another account's, whose Box
    holds one file. With ``before_it_leaves`` a download running beside it has already put the new token in the client
    they share, so Box answers the call as the other account and refuses nothing."""
    answer = getattr(world.box, name)

    async def switched(*args: object, **kwargs: object) -> BoxResponse:
        monkeypatch.setattr(world.box, name, answer)
        config = await world.config.get_config(CONFIG_PATH)
        config["credentials"].update(access_token="other-1", refresh_token="other-refresh-1")
        await world.config.set_config(CONFIG_PATH, config)
        world.box.accepted_tokens = {"other-1"}
        world.box.other_accounts["other-1"] = ("u-other", "other@example.com")
        for item_id in [i for i in world.box.items if i != "0"]:
            del world.box.items[item_id]
        world.box.add("other-file", "file", "other.pdf")
        if before_it_leaves:
            await world.connector.tokens.renew(world.box.token)
            assert world.box.token == "other-1"
        return await answer(*args, **kwargs)

    monkeypatch.setattr(world.box, name, switched)


@pytest.mark.parametrize(
    ("synced_before", "call", "before_it_leaves"),
    [
        pytest.param(True, "events_get_events", False, id="a-later-sync"),
        pytest.param(False, "events_get_events", False, id="the-first-sync"),
        pytest.param(False, "folders_get_folder_items", True, id="as-the-first-walk-asks-for-a-folder"),
    ],
)
async def test_a_sync_stops_when_the_sign_in_becomes_another_box_account(
    world: World, monkeypatch: pytest.MonkeyPatch, synced_before: bool, call: str, before_it_leaves: bool,
) -> None:
    _account(world)
    if synced_before:
        await world.sync()
    _switch_account_on(world, call, monkeypatch, before_it_leaves=before_it_leaves)
    before = dict(world.store.records)

    with pytest.raises(AccountChangedError, match="another Box account"):
        await world.sync()

    # Nothing of the first account went as if deleted, and nothing of the second was written in its drive.
    assert world.store.records == before

    await world.sync()

    assert set(world.store.records) == {"other-file"}
    assert world.store.records["other-file"].external_record_group_id == "u-other"
    assert [g.external_group_id for g in world.store.groups] == ["u-other"]


@pytest.mark.parametrize("before_it_leaves", [False, True], ids=["refused-first", "as-it-asks-for-the-file"])
async def test_a_reindex_stops_when_the_sign_in_is_now_another_box_account(
    world: World, monkeypatch: pytest.MonkeyPatch, before_it_leaves: bool,
) -> None:
    _account(world)
    await world.sync()
    before = dict(world.store.records)
    _switch_account_on(world, "files_get_file_by_id", monkeypatch, before_it_leaves=before_it_leaves)

    with pytest.raises(AccountChangedError):
        await world.connector.reindex_records([before["f1"]])

    assert world.store.records == before


async def test_a_token_renewed_for_the_same_account_goes_on(world: World) -> None:
    """The control: an ordinary renewal in the middle of a sync asks once who is signed in, and finishes."""
    _account(world)
    await world.sync()
    listing = world.box.events_get_events
    refused = False

    async def expires_once(**kwargs: object) -> BoxResponse:
        nonlocal refused
        if not refused:
            refused, world.box.accepted_tokens = True, set()
        return await listing(**kwargs)

    world.box.events_get_events = expires_once
    world.box.calls.clear()

    await world.sync()

    assert world.refresher.calls == ["refresh-1"]
    assert len(world.box.called("users_get_user_me")) == 2

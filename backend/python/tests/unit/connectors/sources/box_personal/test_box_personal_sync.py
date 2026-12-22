"""Box Personal sync: the first run walks All Files, later runs read the change stream, a position Box refuses
falls back to a walk, removals follow what the user can no longer see, and the sync filters decide what is kept."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import pytest
from box_personal_fakes import (
    LOGIN,
    USER_ID,
    World,
    extension_filter,
    filters,
    folder_filter,
    modified_after,
)

from app.config.constants.arangodb import MimeTypes, ProgressStatus
from app.connectors.core.base.connector.failure_notices import SyncIncompleteError
from app.connectors.core.registry.filters import (
    Filter,
    FilterCollection,
    FilterType,
    IndexingFilterKey,
)
from app.connectors.sources.box_personal.connector import (
    POSITION_KEY,
    STREAM_MAX_AGE_MS,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.log_capture import assert_not_logged


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(monkeypatch)
    await w.sign_in()
    return w


def _account(world: World) -> None:
    """Projects/plan.pdf and Projects/Old/old.txt, notes.txt at the top, and Shared (a folder another user owns and
    shared with this one) holding team.docx."""
    box = world.box
    box.add("11", "folder", "Projects")
    box.add("f1", "file", "plan.pdf", parent="11", sha1="s1")
    box.add("12", "folder", "Old", parent="11")
    box.add("f2", "file", "old.txt", parent="12")
    box.add("f3", "file", "notes.txt")
    box.add("21", "folder", "Shared", owned_by={"type": "user", "id": "u-9", "name": "Other", "login": "o@example.com"})
    box.add("f4", "file", "team.docx", parent="21")


def _walked_root(world: World) -> bool:
    return any(args == ("0",) for args, _ in world.box.called("folders_get_folder_items"))


async def _synced_once(world: World) -> None:
    _account(world)
    await world.sync()
    world.box.calls.clear()
    world.store.writes.clear()


# ---- the first sync: a walk of All Files ----


async def test_the_first_sync_walks_all_files_as_the_user(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    _account(world)

    await world.sync()

    assert set(world.store.records) == {"11", "f1", "12", "f2", "f3", "21", "f4"}
    plan = world.store.records["f1"]
    assert plan.parent_external_record_id == "11"
    assert plan.external_record_group_id == USER_ID
    assert plan.path == "/Projects/plan.pdf"
    assert plan.mime_type == MimeTypes.PDF.value
    assert plan.weburl == "https://app.box.com/file/f1"
    assert plan.is_file and plan.extension == "pdf"
    assert plan.inherit_permissions is True
    assert world.store.records["f3"].parent_external_record_id is None
    assert world.store.records["12"].mime_type == MimeTypes.FOLDER.value
    # A folder shared with the user is synced with what it holds.
    assert world.store.records["f4"].parent_external_record_id == "21"
    assert [g.external_group_id for g in world.store.groups] == [USER_ID]
    # The position was taken before the walk, so a change during it comes next run.
    assert world.points.points[POSITION_KEY]["position"] == "0"
    assert world.connector.full_sync_coverage().complete is True
    assert_not_logged(caplog.records, LOGIN, "access-1", "refresh-1")


async def test_the_creator_is_linked_as_the_account_user(world: World) -> None:
    _account(world)

    await world.sync()

    world.store.on_new_app_users.assert_awaited_once()
    [user] = world.store.on_new_app_users.await_args.args[0]
    assert (user.source_user_id, user.email) == (USER_ID, LOGIN)


async def test_a_login_that_is_not_the_creators_syncs_in_full_and_is_not_linked(world: World) -> None:
    _account(world)
    world.connector.creator_email = "someone.else@example.com"

    await world.sync()

    world.store.on_new_app_users.assert_not_awaited()
    world.connector.ensure_creator_user_app_relation.assert_awaited_once()
    # Registering the login as the source account would relate whoever has that address in PipesHub to the app.
    world.connector.register_authenticated_source_user.assert_not_awaited()
    assert set(world.store.records) == {"11", "f1", "12", "f2", "f3", "21", "f4"}


# ---- later syncs: the change stream ----


async def test_a_later_sync_reads_the_change_stream_not_a_walk(world: World) -> None:
    await _synced_once(world)
    world.box.add("f5", "file", "new.pdf", parent="11")
    world.box.event("ITEM_UPLOAD", "f5")

    await world.sync()

    assert world.store.writes == ["f5"]
    assert world.store.records["f5"].parent_external_record_id == "11"
    assert not _walked_root(world)
    assert world.points.points[POSITION_KEY]["position"] == world.box.head
    # It wrote only what changed, so it can never count as a full read.
    assert world.connector.full_sync_coverage().complete is False


async def test_an_edit_writes_the_new_content_revision(world: World) -> None:
    await _synced_once(world)
    before = world.store.records["f1"].external_revision_id
    world.box.items["f1"].update(sha1="s2", modified_at="2025-02-01T00:00:00Z")
    world.box.event("ITEM_MODIFY", "f1")

    await world.sync()

    assert world.store.writes == ["f1"]
    assert world.store.records["f1"].external_revision_id != before


async def test_a_new_version_made_current_is_written(world: World) -> None:
    await _synced_once(world)
    world.box.items["f1"].update(sha1="s0")
    world.box.event("ITEM_MAKE_CURRENT_VERSION", "f1")

    await world.sync()

    assert world.store.writes == ["f1"]
    assert world.store.records["f1"].sha1_hash == "s0"


async def test_a_renamed_folder_rewrites_what_it_holds(world: World) -> None:
    await _synced_once(world)
    world.box.items["11"]["name"] = "Work"
    world.box.event("ITEM_RENAME", "11")

    await world.sync()

    assert world.store.records["11"].record_name == "Work"
    assert world.store.records["f1"].path == "/Work/plan.pdf"
    assert world.store.records["f2"].path == "/Work/Old/old.txt"
    assert not _walked_root(world)


async def test_a_moved_file_is_written_under_its_new_folder(world: World) -> None:
    await _synced_once(world)
    world.box.items["f3"]["parent"] = "12"
    world.box.event("ITEM_MOVE", "f3")

    await world.sync()

    assert world.store.records["f3"].parent_external_record_id == "12"
    assert world.store.records["f3"].path == "/Projects/Old/notes.txt"


async def test_a_copy_is_written(world: World) -> None:
    await _synced_once(world)
    world.box.add("f6", "file", "plan copy.pdf", parent="11")
    world.box.event("ITEM_COPY", "f6")

    await world.sync()

    assert world.store.writes == ["f6"]


async def test_a_trashed_file_is_removed(world: World) -> None:
    await _synced_once(world)
    world.box.items["f3"]["item_status"] = "trashed"
    world.box.event("ITEM_TRASH", "f3")

    await world.sync()

    assert "f3" not in world.store.records
    assert world.store.deleted == ["f3"]


async def test_a_trashed_folder_is_removed_with_what_it_holds(world: World) -> None:
    await _synced_once(world)
    world.box.items["11"]["item_status"] = "trashed"
    world.box.event("ITEM_TRASH", "11")

    await world.sync()

    assert {"11", "f1", "12", "f2"}.isdisjoint(world.store.records)
    assert set(world.store.records) == {"f3", "21", "f4"}


async def test_a_permanently_deleted_item_is_removed(world: World) -> None:
    await _synced_once(world)
    del world.box.items["f1"]
    world.box.event("ITEM_TRASH", "f1", "file")

    await world.sync()

    assert "f1" not in world.store.records


async def test_a_folder_restored_from_the_trash_is_written_with_what_it_holds(world: World) -> None:
    await _synced_once(world)
    world.box.items["11"]["item_status"] = "trashed"
    world.box.event("ITEM_TRASH", "11")
    await world.sync()
    world.box.items["11"]["item_status"] = "active"
    world.box.event("ITEM_UNDELETE_VIA_TRASH", "11")
    world.store.writes.clear()

    await world.sync()

    assert {"11", "f1", "12", "f2"} <= set(world.store.records)
    assert {"11", "f1", "12", "f2"} <= set(world.store.writes)


async def test_a_folder_newly_shared_with_the_user_is_written_with_what_it_holds(world: World) -> None:
    await _synced_once(world)
    world.box.add("22", "folder", "Budget", owned_by={"type": "user", "id": "u-8"})
    world.box.add("f7", "file", "q1.xlsx", parent="22")
    world.box.collab_event("COLLAB_ADD_COLLABORATOR", "22")

    await world.sync()

    assert world.store.records["f7"].parent_external_record_id == "22"
    assert "22" in world.store.records
    assert not _walked_root(world)


async def test_an_accepted_invite_is_written(world: World) -> None:
    await _synced_once(world)
    world.box.add("23", "folder", "Invite")
    world.box.collab_event("COLLAB_INVITE_COLLABORATOR", "23")

    await world.sync()

    assert "23" in world.store.records


async def test_a_folder_no_longer_shared_with_the_user_is_removed(world: World) -> None:
    await _synced_once(world)
    # Box answers a folder the user lost access to with a 404.
    del world.box.items["f4"], world.box.items["21"]
    world.box.collab_event("COLLAB_REMOVE_COLLABORATOR", "21")

    await world.sync()

    assert {"21", "f4"}.isdisjoint(world.store.records)
    assert world.store.deleted == ["21", "f4"]


async def test_a_role_change_reads_the_folder_again(world: World) -> None:
    await _synced_once(world)
    world.box.collab_event("COLLAB_ROLE_CHANGE", "21")

    await world.sync()

    assert world.box.called("folders_get_folder_by_id") == [(("21",), {"fields": world.box.called(
        "folders_get_folder_by_id")[0][1]["fields"]})]
    assert "21" in world.store.records


async def test_events_the_connector_does_not_act_on_move_the_position_only(world: World) -> None:
    await _synced_once(world)
    world.box.events.append({"type": "event", "event_type": "ITEM_PREVIEW", "source": {"type": "file", "id": "f1"}})
    world.box.events.append({"type": "event", "event_type": "COMMENT_CREATE", "source": {"type": "comment", "id": "c"}})

    await world.sync()

    assert world.store.writes == []
    assert world.box.called("files_get_file_by_id") == []
    assert world.points.points[POSITION_KEY]["position"] == world.box.head


async def test_an_item_named_twice_on_a_page_is_read_once(world: World) -> None:
    await _synced_once(world)
    world.box.event("ITEM_MODIFY", "f1")
    world.box.event("ITEM_RENAME", "f1")

    await world.sync()

    assert len(world.box.called("files_get_file_by_id")) == 1


# ---- a position Box refuses, or one too old, falls back to a walk ----


async def test_a_refused_position_falls_back_to_a_full_walk(world: World) -> None:
    await _synced_once(world)
    world.box.refused_positions.add("0")
    # Changed while the stream could not be read: only the walk finds these.
    world.box.add("f8", "file", "while-away.pdf", parent="12")
    world.box.items["f3"]["name"] = "renamed.txt"
    del world.box.items["f2"]

    await world.sync()

    assert _walked_root(world)
    assert "f8" in world.store.records
    assert world.store.records["f3"].record_name == "renamed.txt"
    assert "f2" not in world.store.records
    assert world.points.points[POSITION_KEY]["position"] == world.box.head
    assert world.connector.full_sync_coverage().complete is True


async def test_a_position_older_than_box_keeps_events_falls_back_to_a_walk(world: World) -> None:
    await _synced_once(world)
    stale = get_epoch_timestamp_in_ms() - STREAM_MAX_AGE_MS - 1
    world.points.points[POSITION_KEY] = {"position": "0", "read_at": stale}
    world.box.add("f8", "file", "late.pdf")

    await world.sync()

    assert _walked_root(world)
    assert world.box.called("events_get_events")[0][1]["stream_position"] == "now"
    assert "f8" in world.store.records


async def test_joining_a_group_walks_everything(world: World) -> None:
    """A group's shares reach the user with no event per item: only a walk finds them."""
    await _synced_once(world)
    world.box.add("31", "folder", "Group folder")
    world.box.add("f9", "file", "group.pdf", parent="31")
    world.box.events.append({"type": "event", "event_type": "GROUP_ADD_USER", "source": {"type": "group", "id": "g"}})

    await world.sync()

    assert _walked_root(world)
    assert {"31", "f9"} <= set(world.store.records)


async def test_a_stream_that_cannot_be_read_holds_the_position_and_fails_the_run(world: World) -> None:
    await _synced_once(world)
    world.box.add("f5", "file", "new.pdf")
    world.box.event("ITEM_UPLOAD", "f5")

    async def unavailable(**_: object) -> object:
        from app.sources.client.box.box import BoxResponse

        return BoxResponse(success=False, error="down", status=503)

    world.box.events_get_events = unavailable

    with pytest.raises(SyncIncompleteError):
        await world.sync()

    assert not _walked_root(world)
    assert world.points.points[POSITION_KEY]["position"] == "0"


# ---- deletes ----


async def test_a_walk_removes_what_box_no_longer_shows(world: World) -> None:
    await _synced_once(world)
    world.points.points.clear()  # a full sync was asked for
    del world.box.items["f3"]
    world.box.items["12"]["item_status"] = "trashed"

    await world.sync()

    assert {"f3", "12", "f2"}.isdisjoint(world.store.records)
    assert {"11", "f1", "21", "f4"} <= set(world.store.records)


async def test_an_item_whose_read_fails_is_kept_and_read_again_by_the_next_run(world: World) -> None:
    await _synced_once(world)
    world.box.event("ITEM_TRASH", "f1")
    world.box.failing_reads["f1"] = 500

    with pytest.raises(SyncIncompleteError):
        await world.sync()

    assert "f1" in world.store.records

    del world.box.failing_reads["f1"]
    world.box.items["f1"]["item_status"] = "trashed"
    await world.sync()

    assert "f1" not in world.store.records


async def test_a_walk_that_could_not_list_a_folder_removes_nothing_under_it(world: World) -> None:
    await _synced_once(world)
    world.points.points.clear()
    world.box.failing_listings["11"] = 500
    del world.box.items["f3"]
    del world.box.items["f2"]  # under 11, which cannot be listed

    with pytest.raises(SyncIncompleteError):
        await world.sync()

    assert "f3" not in world.store.records  # outside the folder that failed: swept
    assert {"11", "f1", "12", "f2"} <= set(world.store.records)  # under it: kept until it is listed
    assert world.connector.full_sync_coverage().complete is False
    assert POSITION_KEY in world.points.points


async def test_a_folder_gone_while_it_was_walked_is_swept(world: World) -> None:
    await _synced_once(world)
    world.points.points.clear()
    original = world.box.folders_get_folder_items

    async def gone_mid_walk(folder_id: str, **kwargs: object) -> object:
        if folder_id == "12":
            world.box.items["12"]["item_status"] = "deleted"
        return await original(folder_id, **kwargs)

    world.box.folders_get_folder_items = gone_mid_walk

    await world.sync()

    assert {"12", "f2"}.isdisjoint(world.store.records)


# ---- filters ----


async def test_the_extension_filter_keeps_only_those_files(world: World) -> None:
    world.sync_filters = filters(extension_filter(["pdf"]))
    _account(world)

    await world.sync()

    assert {ext for ext, r in world.store.records.items() if r.is_file} == {"f1"}
    assert world.store.folders() == {"11", "12", "21"}


async def test_the_extension_filter_can_leave_types_out(world: World) -> None:
    world.sync_filters = filters(extension_filter(["pdf"], exclude=True))
    _account(world)

    await world.sync()

    assert {ext for ext, r in world.store.records.items() if r.is_file} == {"f2", "f3", "f4"}


async def test_a_file_renamed_out_of_the_extension_filter_is_removed(world: World) -> None:
    world.sync_filters = filters(extension_filter(["pdf"]))
    await _synced_once(world)
    world.box.items["f1"]["name"] = "plan.txt"
    world.box.event("ITEM_RENAME", "f1")

    await world.sync()

    assert "f1" not in world.store.records


async def test_the_modified_date_filter_leaves_older_files_out(world: World) -> None:
    cutoff = int(datetime(2025, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
    world.sync_filters = filters(modified_after(cutoff))
    _account(world)
    world.box.items["f3"]["modified_at"] = "2025-07-01T00:00:00Z"

    await world.sync()

    assert {ext for ext, r in world.store.records.items() if r.is_file} == {"f3"}


async def test_the_created_date_filter_leaves_older_files_out(world: World) -> None:
    cutoff = int(datetime(2025, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
    world.sync_filters = filters(Filter(key="created", type=FilterType.DATETIME, operator="is_after",
                                        value={"start": cutoff, "end": None}))
    _account(world)
    world.box.items["f4"]["created_at"] = "2025-08-01T00:00:00Z"

    await world.sync()

    assert {ext for ext, r in world.store.records.items() if r.is_file} == {"f4"}


async def test_the_folder_filter_syncs_only_the_chosen_folders(world: World) -> None:
    world.sync_filters = filters(folder_filter(["12"]))
    _account(world)

    await world.sync()

    # F1 leads to the chosen folder: kept so the tree holds, but not its other files.
    assert set(world.store.records) == {"11", "12", "f2"}


async def test_the_folder_filter_can_leave_folders_out(world: World) -> None:
    world.sync_filters = filters(folder_filter(["11"], exclude=True))
    _account(world)

    await world.sync()

    assert set(world.store.records) == {"f3", "21", "f4"}
    assert not any(args == ("11",) for args, _ in world.box.called("folders_get_folder_items"))


async def test_a_folder_link_counts_as_its_id(world: World) -> None:
    world.sync_filters = filters(folder_filter(["https://app.box.com/folder/21"]))
    _account(world)

    await world.sync()

    assert set(world.store.records) == {"21", "f4"}


async def test_a_file_moved_into_a_left_out_folder_is_removed(world: World) -> None:
    world.sync_filters = filters(folder_filter(["12"], exclude=True))
    await _synced_once(world)
    world.box.items["f3"]["parent"] = "12"
    world.box.event("ITEM_MOVE", "f3")

    await world.sync()

    assert "f3" not in world.store.records


async def test_narrowing_the_folder_filter_removes_what_it_leaves_out(world: World) -> None:
    await _synced_once(world)
    world.sync_filters = filters(folder_filter(["21"]))

    await world.sync()

    assert set(world.store.records) == {"21", "f4"}


async def test_a_chosen_folder_box_does_not_show_removes_nothing(world: World) -> None:
    """A mistyped ID must not take every record outside it away."""
    await _synced_once(world)
    world.sync_filters = filters(folder_filter(["404404"]))
    world.points.points.clear()

    with pytest.raises(SyncIncompleteError):
        await world.sync()

    assert set(world.store.records) == {"11", "f1", "12", "f2", "f3", "21", "f4"}
    assert world.connector.full_sync_coverage().complete is False


async def test_files_are_not_indexed_when_file_indexing_is_off(world: World) -> None:
    world.indexing_filters = FilterCollection(filters=[
        Filter(key=IndexingFilterKey.FILES.value, type=FilterType.BOOLEAN, operator="is", value=False),
    ])
    _account(world)

    await world.sync()

    assert world.store.records["f1"].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


async def test_the_folder_filter_reports_bad_values() -> None:
    from app.connectors.sources.box_personal.connector import BoxPersonalConnector

    assert BoxPersonalConnector.sync_filter_problems({"folder_ids": {"value": ["not a folder"]}}) == [
        "Folders: entry 1 is not a Box folder ID or a folder link (app.box.com/folder/<ID>).",
    ]
    assert BoxPersonalConnector.sync_filter_problems(
        {"folder_ids": {"value": ["123", "https://app.box.com/folder/9"]}},
    ) == []

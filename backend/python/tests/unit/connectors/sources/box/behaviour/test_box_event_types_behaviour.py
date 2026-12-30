"""Which Box enterprise events an incremental sync acts on, against a fake Box API with the real SDK.

Box logs reads as well as changes, and PipesHub's own reads among them: every fetch of a file's content for indexing is
a DOWNLOAD event. A sync reads an item again only for an event that changed its content, place, sharing or access, so
indexing a file never makes the next sync read and fetch it again.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest
from box_behaviour_fakes import (
    SERVICE_ACCOUNT_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
    run_may_fail,
)
from box_sdk_gen.managers.events import GetEventsEventType
from box_walk_worlds import differences

from app.connectors.sources.box import connector as box

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

ALICE, BOB = "u-alice", "u-bob"
ALICE_EMAIL, BOB_EMAIL = "alice@acme.test", "bob@acme.test"


def enterprise(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """Alice's image (which indexing never finishes when no image model is set) and a document; Bob in a group."""
    api.add_user(ALICE, ALICE_EMAIL, "Alice")
    api.add_user(BOB, BOB_EMAIL, "Bob")
    db.active_emails.update({ALICE_EMAIL, BOB_EMAIL})
    api.add_group("g-eng", "Engineering", (BOB,))
    api.add_file("img-1", "diagram.png", ALICE)
    api.add_file("doc-1", "plan.txt", ALICE)


def mini(api: FakeBoxApi, user_id: str) -> dict[str, Any]:
    return {"type": "user", "id": user_id, "login": api.users[user_id]["login"], "name": api.users[user_id]["name"]}


def item_source(api: FakeBoxApi, item_id: str) -> dict[str, Any]:
    """An item event's source as the enterprise stream sends it."""
    item = api.items[item_id]
    return {"item_type": item["type"], "item_id": item_id, "item_name": item["name"],
            "parent": {"type": "folder", "id": item["parent"]}, "owned_by": mini(api, item["owner"])}


def arrives(api: FakeBoxApi, came: str = "a copy", parent: str = "0") -> None:
    """Whole, with in-1.txt, in-2.txt and Inner, which holds deep.txt, comes to alice. bob has a share on Inner and one on in-2.txt."""
    api.add_folder("whole", "Whole", ALICE, parent=parent)
    api.add_folder("inner", "Inner", ALICE, parent="whole")
    for file, folder in (("in-1", "whole"), ("in-2", "whole"), ("deep", "inner")):
        api.add_file(file, f"{file}.txt", ALICE, parent=folder)
    api.collaborate("inner", BOB)
    api.collaborate("in-2", BOB)
    kind, by = ("COPY", mini(api, ALICE)) if came == "a copy" else ("UPLOAD", {"type": "user", "id": SERVICE_ACCOUNT_ID})
    api.add_event(kind, item_source(api, "whole"), created_by=by)


def shaped_source(api: FakeBoxApi, event_type: str) -> dict[str, Any]:
    """A source of the shape Box sends for ``event_type``: a user for account and membership events, a group for other
    group events, an item for the rest (recorded on a live enterprise)."""
    if event_type.endswith("_USER"):
        return mini(api, BOB)
    if event_type.startswith("GROUP_") or event_type == "CHANGE_FOLDER_PERMISSION":
        return {"group_id": "g-eng", "group_name": "Engineering"}
    return item_source(api, "doc-1")


def file_requests(api: FakeBoxApi, since: int) -> list[str]:
    """Every request after the first ``since`` that read a file: its details, collaborators or content."""
    return [f"{r.method} {r.path}" for r in api.requests[since:] if r.path.startswith("/2.0/files/")]


async def sync_and_index(connector: BoxConnector, db: FakeBoxRecordsDb) -> list[str]:
    """One sync, then what indexing does with it. The platform sends a saved file to indexing unless it is indexed
    already, and a file whose indexing never finishes (an image when no image model is set) is sent each time it is
    saved; indexing then fetches its content. Every file the sync saved is fetched here. Returns their ids."""
    batches = len(db.record_batches)
    await connector.run_sync()
    fetched = []
    for batch in db.record_batches[batches:]:
        for record in batch:
            if record.is_file:
                await connector.get_signed_url(db.records[record.external_record_id])
                fetched.append(record.external_record_id)
    return fetched


async def synced(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    enterprise(api, db)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    return connector


class TestEventsThatChangeNothing:
    async def test_a_file_indexing_never_finishes_is_not_read_or_fetched_again_when_nothing_changed(
        self, box_api, db, checkpoints,
    ) -> None:
        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert sorted(await sync_and_index(connector, db)) == ["doc-1", "img-1"]
        assert [e["event_type"] for e in box_api.events] == ["DOWNLOAD", "DOWNLOAD"]
        since, batches = len(box_api.requests), len(db.record_batches)

        fetched = [await sync_and_index(connector, db) for _ in range(3)]

        assert fetched == [[], [], []]
        assert file_requests(box_api, since) == []
        assert db.record_batches[batches:] == []
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    @pytest.mark.parametrize("box_filters", [True, False], ids=["box-applies-the-filter", "box-sends-every-type"])
    async def test_three_runs_with_only_download_events_read_and_fetch_nothing(
        self, box_api, db, checkpoints, box_filters,
    ) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.filters_event_types = box_filters
        since, batches = len(box_api.requests), len(db.record_batches)

        for _ in range(3):
            for item_id in ("img-1", "doc-1"):
                box_api.add_event("DOWNLOAD", item_source(box_api, item_id), created_by=mini(box_api, BOB))
            assert await sync_and_index(connector, db) == []

        assert file_requests(box_api, since) == []
        assert db.record_batches[batches:] == []
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_type_box_sends_anyway_is_skipped_unread_and_counted_at_debug(
        self, box_api, db, checkpoints, caplog,
    ) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.filters_event_types = False
        for event_type in ("DOWNLOAD", "PREVIEW", "ITEM_OPEN", "DOWNLOAD", "COMMENT_CREATE"):
            box_api.add_event(event_type, item_source(box_api, "doc-1"), created_by=mini(box_api, BOB))
        box_api.add_event("LOGIN", mini(box_api, BOB), created_by=mini(box_api, BOB))
        since = len(box_api.requests)
        caplog.set_level(logging.DEBUG, logger="test.box")

        await connector.run_sync()

        assert file_requests(box_api, since) == []
        skipped = [r for r in caplog.records if hasattr(r, "events_skipped")]
        assert {r.event_type: r.events_skipped for r in skipped} == {
            "COMMENT_CREATE": 1, "DOWNLOAD": 2, "ITEM_OPEN": 1, "LOGIN": 1, "PREVIEW": 1,
        }
        assert {r.levelno for r in skipped} == {logging.DEBUG}
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_type_no_list_names_and_an_event_with_no_type_are_skipped_unread_and_counted(
        self, box_api, db, checkpoints, caplog,
    ) -> None:
        """Box's own list of enterprise events "is not exhaustive": CONTENT_ACCESS is in Box's table and not in the SDK's,
        and a newer Box may send a type neither has. An empty or a missing type is skipped as well, and the run ends."""
        connector = await synced(box_api, db, checkpoints)
        box_api.filters_event_types = False
        for event_type in ("BOX_TYPE_FROM_THE_FUTURE", "CONTENT_ACCESS", "", ""):
            box_api.add_event(event_type, item_source(box_api, "doc-1"), created_by=mini(box_api, BOB))
        box_api.events[-1].pop("event_type")
        since = len(box_api.requests)
        caplog.set_level(logging.DEBUG, logger="test.box")

        await connector.run_sync()

        assert file_requests(box_api, since) == []
        skipped = {r.event_type: r.events_skipped for r in caplog.records if hasattr(r, "events_skipped")}
        assert skipped == {"BOX_TYPE_FROM_THE_FUTURE": 1, "CONTENT_ACCESS": 1, "": 1, "None": 1}
        assert checkpoints.cursor()["cursor"] == box_api.stream_head
        # An incremental run never reads as a complete full sync; what it read is still complete.
        assert connector._read_complete is True

    async def test_of_every_documented_type_exactly_those_outside_the_list_are_counted_as_skipped(
        self, box_api, db, checkpoints, caplog,
    ) -> None:
        """The batch's filter is the list the poll asks for: no listed type is dropped there, and no other one passes."""
        connector = await synced(box_api, db, checkpoints)
        box_api.filters_event_types = False
        documented = sorted({event_type.value for event_type in GetEventsEventType})
        for event_type in documented:
            box_api.add_event(event_type, shaped_source(box_api, event_type), created_by=mini(box_api, ALICE))
        since = len(box_api.requests)
        caplog.set_level(logging.DEBUG, logger="test.box")

        await connector.run_sync()

        skipped = {r.event_type for r in caplog.records if hasattr(r, "events_skipped")}
        assert skipped == set(documented) - box.BOX_EVENTS_ACTED_ON
        assert len(skipped) == len(documented) - len(box.BOX_EVENTS_ACTED_ON)
        assert set(file_requests(box_api, since)) <= {"GET /2.0/files/doc-1", "GET /2.0/files/doc-1/collaborations"}

    async def test_the_stream_is_asked_only_for_the_types_the_sync_acts_on(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)

        await connector.run_sync()

        polls = [r for r in box_api.calls("GET", "/2.0/events")
                 if r.query.get("stream_type") == "admin_logs_streaming" and r.query.get("stream_position") != "now"]
        assert polls
        assert [r.query.get("stream_position") for r in polls if not r.query.get("event_type")] == []
        assert {r.query["event_type"] for r in polls} == {",".join(sorted(box.BOX_EVENTS_ACTED_ON))}


class TestEventsThatChangeSomething:
    @pytest.mark.parametrize("event_type", ["UPLOAD", "EDIT", "ITEM_MODIFY", "FILE_VERSION_RESTORE", "MOVE", "RENAME", "COPY", "UNDELETE", "SHARE",
                                            "UNSHARE", "ITEM_SHARED_UPDATE"])
    async def test_an_item_event_reads_the_item_again(self, box_api, db, checkpoints, event_type) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.items["doc-1"].update(modified_at="2024-04-01T00:00:00Z", etag="1")
        box_api.add_event(event_type, item_source(box_api, "doc-1"), created_by=mini(box_api, ALICE))
        since = len(box_api.requests)

        await connector.run_sync()

        assert file_requests(box_api, since).count("GET /2.0/files/doc-1") == 1
        assert db.records["doc-1"].etag == "1"

    async def test_a_delete_event_removes_the_item(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        source = item_source(box_api, "doc-1")
        box_api.items.pop("doc-1")
        box_api.add_event("DELETE", source, created_by=mini(box_api, ALICE))

        await connector.run_sync()

        assert "doc-1" not in db.records
        assert "img-1" in db.records

    @pytest.mark.parametrize("event_type", ["COLLABORATION_ROLE_CHANGE", "COLLABORATION_EXPIRATION",
                                            "UPDATE_COLLABORATION_EXPIRATION"])
    async def test_a_collaboration_change_on_a_file_reads_the_file_again(self, box_api, db, checkpoints, event_type) -> None:
        connector = await synced(box_api, db, checkpoints)
        collab_id = box_api.collaborate("doc-1", BOB)
        source = {"file_id": "doc-1", "file_name": "plan.txt", "user_id": BOB, "user_name": "Bob",
                  "parent": {"type": "folder", "id": "0"}, "owned_by": mini(box_api, ALICE)}
        box_api.add_event(event_type, source, created_by=mini(box_api, ALICE),
                          additional_details={"collab_id": collab_id, "role": "Viewer"})
        since = len(box_api.requests)

        await connector.run_sync()

        assert file_requests(box_api, since).count("GET /2.0/files/doc-1") == 1
        assert BOB_EMAIL in db.access("doc-1")


class TestDirectoryEvents:
    @pytest.mark.parametrize("event_type", ["NEW_USER", "EDIT_USER", "DELETE_USER", "GROUP_ADD_USER", "GROUP_REMOVE_USER"])
    @pytest.mark.parametrize("changed_by", [SERVICE_ACCOUNT_ID, ALICE], ids=["through-the-app", "by-an-admin"])
    async def test_a_user_event_makes_no_item_read(self, box_api, db, checkpoints, event_type, changed_by) -> None:
        connector = await synced(box_api, db, checkpoints)
        details = {"group_id": "g-eng", "group_name": "Engineering"} if event_type.startswith("GROUP_") else {}
        # The source is the user, as Box sends it; a change made through the app is logged as the app's account.
        box_api.add_event(event_type, mini(box_api, BOB), created_by={"type": "user", "id": changed_by},
                          additional_details=details)
        since = len(box_api.requests)

        await connector.run_sync()

        reads = [(r.path, r.as_user) for r in box_api.requests[since:] if r.path.startswith(("/2.0/files/", "/2.0/folders/"))]
        # A user added to a group, or removed from one, has their root read as themselves in the same run (the walk's
        # discovery of a user's root; a removal's also says what leaves their "Shared with Me"); no item is ever read
        # by a user's id.
        expected = [("/2.0/folders/0/items", BOB)] if event_type in ("GROUP_ADD_USER", "GROUP_REMOVE_USER") else []
        assert [r for r in reads if r[0] != "/2.0/folders/0"] == expected
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    @pytest.mark.parametrize("event_type", ["GROUP_CREATION", "GROUP_EDITED", "GROUP_DELETION"])
    async def test_a_group_event_reads_no_item(self, box_api, db, checkpoints, event_type) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.add_event(event_type, {"group_id": "g-eng", "group_name": "Engineering"},
                          created_by={"type": "user", "id": SERVICE_ACCOUNT_ID})
        since = len(box_api.requests)

        await connector.run_sync()

        assert file_requests(box_api, since) == []
        assert [r.path for r in box_api.requests[since:] if r.path.startswith("/2.0/folders/")] == []

    async def test_a_member_added_to_a_group_is_applied_by_the_runs_group_refresh(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        assert db.group_members["g-eng"] == [BOB_EMAIL]
        box_api.memberships["g-eng"].append(ALICE)
        box_api.add_event("GROUP_ADD_USER", mini(box_api, ALICE), created_by={"type": "user", "id": SERVICE_ACCOUNT_ID},
                          additional_details={"group_id": "g-eng", "group_name": "Engineering"})

        await connector.run_sync()

        assert db.group_members["g-eng"] == [ALICE_EMAIL, BOB_EMAIL]
        assert box_api.calls("GET", f"/2.0/files/{ALICE}") == []



class TestEventOrder:
    async def test_a_trash_and_a_restore_after_99_other_events_keep_the_file(self, box_api, db, checkpoints) -> None:
        """A batch is applied in the order its events happened, however many came before: the 100th event's time must
        sort after the 99th's, or this restore would be read before its trash and the file deleted."""
        connector = await synced(box_api, db, checkpoints)
        for _ in range(99):
            box_api.add_event("DOWNLOAD", item_source(box_api, "img-1"), created_by=mini(box_api, BOB))
        box_api.add_event("DELETE", item_source(box_api, "doc-1"), created_by=mini(box_api, ALICE))
        box_api.add_event("UNDELETE", item_source(box_api, "doc-1"), created_by=mini(box_api, ALICE))

        await connector.run_sync()

        assert "doc-1" in db.records
        assert [e["created_at"] for e in box_api.events] == sorted(e["created_at"] for e in box_api.events)

    @pytest.mark.parametrize("then", ["a file is added to the copy", "a copied file is edited"])
    async def test_a_copied_folder_arrives_whole_though_a_file_in_it_changed_in_the_same_hour(
        self, box_api, db, checkpoints, then,
    ) -> None:
        """Alice copies a folder. Box logs one COPY, for that folder, and nothing for what is in it, and a file's id sorts
        before a folder's. Read first, the file would store the folder alone, which then counts as known."""
        connector = await synced(box_api, db, checkpoints)
        copy, inner, a_file, deep, added = "9000000001", "9000000002", "1000000001", "1000000002", "1000000003"
        box_api.add_folder(copy, "Plans (copy)", ALICE)
        box_api.add_folder(inner, "Inner", ALICE, parent=copy)
        box_api.add_file(a_file, "a.txt", ALICE, parent=copy)
        box_api.add_file(deep, "deep.txt", ALICE, parent=inner)
        box_api.add_event("COPY", item_source(box_api, copy), created_by=mini(box_api, ALICE))
        if then.startswith("a file is added"):
            box_api.add_file(added, "new.txt", ALICE, parent=copy)
        else:
            added = a_file
            box_api.items[a_file].update(version=2, sha1="sha-2")
        box_api.add_event("UPLOAD", item_source(box_api, added), created_by=mini(box_api, ALICE))

        await connector.run_sync()

        assert {copy, inner, a_file, deep, added} <= set(db.records)

    @pytest.mark.parametrize("then", ["a file is moved into it", "a folder is moved into it", "a share in it is taken away"])
    @pytest.mark.parametrize("came", ["a copy", "handed over by an admin"])
    async def test_a_folder_that_comes_with_all_that_is_in_it_arrives_whole_whatever_is_read_first(
        self, box_api, db, checkpoints, came, then,
    ) -> None:
        """Box logs one event for such a folder, and nothing for what is in it. What may take access away, a move too, is read before that:
        it stores the folder alone, which then counts as known."""
        box_api.add_folder("y", "Y", ALICE)
        connector = await synced(box_api, db, checkpoints)
        arrives(box_api, came)
        if then == "a share in it is taken away":
            source = {"file_id": "in-1", "file_name": "in-1.txt", "owned_by": mini(box_api, ALICE), "parent": {"type": "folder", "id": "whole"}}
            box_api.add_event("COLLABORATION_REMOVE", source | {"user_id": BOB, "user_name": "Bob"}, created_by=mini(box_api, ALICE))
        else:
            moved = "doc-1" if then == "a file is moved into it" else "y"
            box_api.items[moved]["parent"] = "whole"
            box_api.add_event("MOVE", item_source(box_api, moved), created_by=mini(box_api, ALICE))

        await connector.run_sync()

        assert differences(box_api, db, [ALICE, BOB]) == {}

    async def test_a_folder_made_inside_another_is_not_walked_for_its_event(self, box_api, db, checkpoints) -> None:
        """Only at the top of somebody's files may an UPLOAD stand for content. One made further down is empty, and what comes into it, a file
        that is moved there in the same hour, say, has an event of its own."""
        box_api.add_folder("team", "Team", ALICE)
        connector = await synced(box_api, db, checkpoints)
        box_api.add_folder("new", "New", ALICE, parent="team")
        box_api.add_event("UPLOAD", item_source(box_api, "new"), created_by=mini(box_api, ALICE))
        box_api.items["doc-1"]["parent"] = "new"
        box_api.add_event("MOVE", item_source(box_api, "doc-1"), created_by=mini(box_api, ALICE))
        since = len(box_api.requests)

        await connector.run_sync()

        assert [r for r in box_api.requests[since:] if r.path == "/2.0/folders/new/items"] == []
        assert differences(box_api, db, [ALICE, BOB]) == {}


class TestAFolderThatComesWhileAWalkIsOwed:
    @pytest.mark.parametrize("then", ["nothing else happens", "a file is moved into it"])
    async def test_it_is_walked_when_the_walk_is_through_and_not_in_every_run(self, box_api, db, checkpoints, then) -> None:
        """Slow keeps a full walk open for hours, and each of its runs reads the events since it began. Team is walked already when Whole is copied
        into it. With doc-1 moved into Whole first, that alone is stored, until the stream goes on from where the walk began."""
        connector = await synced(box_api, db, checkpoints)
        for folder in ("team", "slow"):
            box_api.add_folder(folder, folder.title(), ALICE)
        box_api.fail("GET", "/2.0/folders/slow/items", 503, times=10**6)
        checkpoints.sync_points.clear()
        await run_may_fail(connector.run_sync())
        arrives(box_api, parent="team")
        if then == "a file is moved into it":
            box_api.items["doc-1"]["parent"] = "whole"
            box_api.add_event("MOVE", item_source(box_api, "doc-1"), created_by=mini(box_api, ALICE))
        await run_may_fail(connector.run_sync())

        async def listed(runs: int) -> list[int]:
            """How often each of the next runs lists Whole."""
            times = []
            for _ in range(runs):
                since = len(box_api.requests)
                await run_may_fail(connector.run_sync())
                times.append(sum(r.path == "/2.0/folders/whole/items" for r in box_api.requests[since:]))
            return times

        assert await listed(3) == [0, 0, 0]
        box_api.faults.clear()
        assert await listed(4) == [0, 1, 0, 0]
        assert differences(box_api, db, [ALICE, BOB]) == {}

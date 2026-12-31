"""The owner-first walk: each item read once, by an identity that can read it, and placed where Box keeps it.

Driven over the fake Box API with the real Box SDK underneath, like the other behaviour tests. What a PipesHub user
reads is the fake database's model of the graph's access query (``FakeBoxRecordsDb.readable``), which writes grants as
the processor does: a complete collaborator list replaces the stored grants, and so does a full sync's first write,
unless the write only adds. What Box lets each account read is worked out here from the fake's items and
collaborations (``box_reads``), independently of the connector.
"""

from __future__ import annotations

from typing import Any

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    ROOT_ID,
    SERVICE_ACCOUNT_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    FakeConfigService,
    ccg_config,
    ready_connector,
)
from box_walk_worlds import (
    MARKS_KEY,
    V2_KEY,
    WALK_KEY,
    add,
    differences,
    mail,
    platform_full_sync,
)

from app.connectors.core.sync import sync_runner


def owed(checkpoints: FakeCheckpointStore) -> dict[str, Any] | None:
    return next((v for k, v in checkpoints.sync_points.items() if k.endswith(V2_KEY)), None)


def listed_as(api: FakeBoxApi, folder_id: str) -> list[str | None]:
    return [r.as_user for r in api.calls("GET", f"/2.0/folders/{folder_id}/items")]


def acl_reads(api: FakeBoxApi, item_id: str) -> list[str | None]:
    kind = "folders" if api.items[item_id]["type"] == "folder" else "files"
    return [r.as_user for r in api.calls("GET", f"/2.0/{kind}/{item_id}/collaborations")]


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform's one retry of an incomplete full sync is module state: each test starts owing none."""
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


@pytest.fixture
def live_fields(box_api: FakeBoxApi) -> FakeBoxApi:
    """Items carry ``has_collaborations``, as a live Box answers when asked."""
    box_api.reports_has_collaborations = True
    return box_api


def nested_shares(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """``zed`` (a Box account, not a PipesHub user) owns Projects, shared with ``u2``; Projects/Team, shared with ``u1``
    (who comes first); Projects/Team/plan.pdf, shared with ``u3``."""
    for user_id in ("u-1", "u-2", "u-3"):
        add(api, db, user_id)
    add(api, db, "u-zed", pipeshub=False)
    api.add_folder("fold-p", "Projects", "u-zed")
    api.add_folder("fold-t", "Team", "u-zed", parent="fold-p")
    api.add_file("file-1", "plan.pdf", "u-zed", parent="fold-t")
    api.collaborate("fold-p", "u-2")
    api.collaborate("fold-t", "u-1")
    api.collaborate("file-1", "u-3")


class TestParentsFromTheListing:
    async def test_parent_from_listing_context(self, box_api, db, checkpoints) -> None:
        """A share nested in a folder another user sees keeps its real parent, though the user it is
        shared with sees it at the top of their tree with a path that stops there."""
        nested_shares(box_api, db)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.records["fold-t"].parent_external_record_id == "fold-p"
        assert db.records["file-1"].parent_external_record_id == "fold-t"
        assert differences(box_api, db, ["u-1", "u-2", "u-3"]) == {}
        # One read as the owner places each share; nothing of the owner's is listed as the owner.
        assert listed_as(box_api, "fold-p") == ["u-2"] and listed_as(box_api, "fold-t") == ["u-2"]

    async def test_a_listers_own_share_of_a_nested_folder_does_not_move_it(self, box_api, db, checkpoints) -> None:
        """The first to list a shared folder also has its own share of a folder inside it; its path to that folder
        stops there. The folder still hangs under the one it was listed in, so whoever reads the outer folder reads it."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-2")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-a", "Outer", "u-zed")
        box_api.add_folder("fold-b", "Inner", "u-zed", parent="fold-a")
        box_api.add_file("file-1", "plan.pdf", "u-zed", parent="fold-b")
        box_api.collaborate("fold-a", "u-1")
        box_api.collaborate("fold-b", "u-1")
        box_api.collaborate("fold-a", "u-2")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.records["fold-b"].parent_external_record_id == "fold-a"
        assert db.readable(mail("u-2")) == {"fold-a", "fold-b", "file-1"}
        assert differences(box_api, db, ["u-1", "u-2"]) == {}

    async def test_a_shared_folder_is_placed_by_its_owners_read_and_its_children_by_the_listing(self, box_api, db, checkpoints) -> None:
        """u-1 sees Team at the top of its tree, though Team sits in zed's Projects: one read as zed, the owner, places
        Team under Projects, and Specs and plan.pdf hang under the folders they were listed in. (The listing-parent
        rule against a path that disagrees is ``test_a_listers_own_share_of_a_nested_folder_does_not_move_it``.)"""
        add(box_api, db, "u-1")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-p", "Projects", "u-zed")
        box_api.add_folder("fold-t", "Team", "u-zed", parent="fold-p")
        box_api.add_folder("fold-s", "Specs", "u-zed", parent="fold-t")
        box_api.add_file("file-1", "plan.pdf", "u-zed", parent="fold-s")
        box_api.collaborate("fold-t", "u-1")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert [db.records[i].parent_external_record_id for i in ("fold-t", "fold-s", "file-1")] == ["fold-p", "fold-t", "fold-s"]
        assert db.readable(mail("u-1")) == {"fold-t", "fold-s", "file-1"}


class TestOwnersFirst:
    async def test_owner_first_order_and_links(self, box_api, db, checkpoints) -> None:
        """A PipesHub owner walks its own tree, before anyone it shares with; "Shared with Me"
        links go on the items each user sees at their root only, one per user."""
        for user_id in ("u-1", "u-2", "u-ann"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_folder("fold-s", "Specs", "u-ann", parent="fold-t")
        box_api.add_file("file-1", "plan.pdf", "u-ann", parent="fold-s")
        box_api.collaborate("fold-t", "u-1")
        box_api.collaborate("fold-t", "u-2")
        box_api.collaborate("fold-s", "u-2")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        for folder in ("fold-t", "fold-s"):
            assert listed_as(box_api, folder) == ["u-ann"]
        for item in ("fold-t", "fold-s", "file-1"):
            assert set(acl_reads(box_api, item)) == {"u-ann"}
        assert db.shared_links["fold-t"] == {f"0S:{mail('u-1')}", f"0S:{mail('u-2')}"}
        # u-2's own collaboration on Specs puts it at u-2's root too; plan.pdf is at nobody's.
        assert db.shared_links["fold-s"] == {f"0S:{mail('u-2')}"} and db.shared_links["file-1"] == set()
        assert differences(box_api, db, ["u-1", "u-2", "u-ann"]) == {}

    async def test_an_owner_outside_pipeshub_is_listed_by_who_sees_it_and_read_as_the_owner(self, box_api, db, checkpoints) -> None:
        """Owner content no PipesHub user reaches is never listed: a seer lists the shared folder; its collaborators
        and its place are read as the owner."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-t", "Team", "u-zed")
        box_api.add_file("file-1", "plan.pdf", "u-zed", parent="fold-t")
        box_api.add_file("file-p", "private.txt", "u-zed")
        box_api.collaborate("fold-t", "u-1")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert listed_as(box_api, "fold-t") == ["u-1"]
        assert not [r for r in box_api.requests if r.as_user == "u-zed" and r.path.endswith("/items")]
        assert set(acl_reads(box_api, "fold-t")) == {"u-zed"} and set(acl_reads(box_api, "file-1")) == {"u-zed"}
        assert [r.path for r in box_api.calls("GET", "/2.0/folders/fold-t") if r.as_user == "u-zed"] == ["/2.0/folders/fold-t"]
        assert "file-p" not in db.records
        assert differences(box_api, db, ["u-1"]) == {}


class TestRefusedReads:
    async def test_refused_acl_never_writes_empty(self, box_api, db, checkpoints) -> None:
        """A collaborator list every identity is refused keeps the stored grants, even through a
        platform full sync, whose first write of a record replaces its grants. The admin is told."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-dee")
        box_api.add_file("doc", "doc.txt", "u-ann")
        box_api.collaborate("doc", "u-dee")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "doc" in db.readable(mail("u-dee"))
        box_api.fail("GET", "/2.0/files/doc/collaborations", 403, times=100)

        await platform_full_sync(connector, checkpoints, db)

        assert "doc" in db.readable(mail("u-dee"))
        assert [item.code for item in connector.last_action_items or []] == ["box_acl_unread"]

    async def test_a_cut_collaborator_list_keeps_the_grants_and_the_run_incomplete(self, box_api, db, checkpoints) -> None:
        """A second page that fails (PARTIAL) says nothing about who may read the item: grants kept, no cursor, and the
        platform unlinks nothing."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-dee")
        box_api.max_page = 1
        box_api.add_file("doc", "doc.txt", "u-ann")
        box_api.collaborate("doc", "u-dee")
        box_api.collaborate("doc", "u-ann", role="co-owner")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/files/doc/collaborations", 503, times=100, query={"marker": "1"})

        graph = await platform_full_sync(connector, checkpoints, db)

        assert "doc" in db.readable(mail("u-dee"))
        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert checkpoints.cursor() is None

    async def test_an_uploader_refused_its_collaborator_list_leaves_it_to_the_owner(self, box_api, db, checkpoints) -> None:
        """The first to see a folder is an uploader, whom a restricted enterprise refuses the collaborator list;
        the owner reads it."""
        add(box_api, db, "u-0")
        add(box_api, db, "u-dee")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-d", "Drop", "u-zed")
        box_api.add_file("doc", "doc.txt", "u-zed", parent="fold-d")
        box_api.collaborate("fold-d", "u-0", role="uploader")
        box_api.collaborate("fold-d", "u-dee")
        for path in ("/2.0/folders/fold-d/collaborations", "/2.0/files/doc/collaborations"):
            box_api.fail("GET", path, 403, times=100, as_user="u-0")
        connector = await ready_connector(db, checkpoints)

        await platform_full_sync(connector, checkpoints, db)

        assert differences(box_api, db, ["u-0", "u-dee"]) == {}
        assert connector.full_sync_coverage().complete is True


class TestCompanyLinks:
    async def test_company_link_without_acl_read_grants_no_one(self, live_fields, db, checkpoints) -> None:
        """An item Box shows unshared is written with no collaborator read, and its company link opens it to no one: in
        Box the link works only for company members who hold it, and Box does not list the item for them."""
        box_api = live_fields
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        box_api.add_file("doc", "handbook.pdf", "u-ann", shared_link_access="company")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert acl_reads(box_api, "doc") == []
        assert db.access("doc") == set()
        assert "doc" not in db.readable(mail("u-bob"))


class TestPaging:
    async def test_marker_paging_to_end(self, box_api, db, checkpoints) -> None:
        """A folder is read page by page by marker, to the last page, then its sub-folders. (Box's own
        markers under change are checked live, not here.)"""
        add(box_api, db, "u-ann")
        box_api.max_page = 3
        box_api.add_folder("fold-a", "Archive", "u-ann")
        for n in range(10):
            box_api.add_file(f"file-{n}", f"doc-{n}.txt", "u-ann", parent="fold-a")
        box_api.add_folder("fold-s", "Sub", "u-ann", parent="fold-a")
        box_api.add_file("file-s", "deep.txt", "u-ann", parent="fold-s")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        pages = box_api.calls("GET", "/2.0/folders/fold-a/items")
        assert [r.query.get("marker") for r in pages] == [None, "3", "6", "9"]
        assert {r.query.get("usemarker") for r in pages} == {"True"} and not any("offset" in r.query for r in pages)
        assert {f"file-{n}" for n in range(10)} | {"fold-s", "file-s"} <= set(db.records)
        sub = box_api.requests.index(box_api.calls("GET", "/2.0/folders/fold-s/items")[0])
        assert sub > box_api.requests.index(pages[-1])

    @pytest.mark.timeout(180)
    async def test_a_folder_of_twelve_thousand_items_is_listed_in_full(self, box_api, db, checkpoints) -> None:
        """Past Box's 9,999 offset limit, every item is still listed."""
        add(box_api, db, "u-ann")
        box_api.add_folder("fold-big", "Big", "u-ann")
        for n in range(12_000):
            box_api.add_file(f"f-{n}", f"f-{n}.txt", "u-ann", parent="fold-big")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert len(box_api.calls("GET", "/2.0/folders/fold-big/items")) == 12
        assert sum(1 for k in db.records if k.startswith("f-")) == 12_000


class TestContentChanges:
    async def test_rename_does_not_reindex(self, box_api, db, checkpoints) -> None:
        """The revision the processor indexes by is the content's: a rename keeps it, an edit moves it."""
        add(box_api, db, "u-ann")
        box_api.add_file("doc", "doc.txt", "u-ann")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        first = db.records["doc"].external_revision_id

        box_api.items["doc"].update(name="renamed.txt", etag="1", modified_at="2024-03-01T00:00:00Z")
        checkpoints.sync_points.clear()
        await connector.run_sync()
        assert db.records["doc"].record_name == "renamed.txt"
        assert db.records["doc"].external_revision_id == first

        box_api.items["doc"].update(sha1="sha-doc-2", etag="2")
        checkpoints.sync_points.clear()
        await connector.run_sync()
        assert db.records["doc"].external_revision_id != first


class TestAclReadRule:
    async def test_reads_every_item_with_collaborations(self, live_fields, db, checkpoints) -> None:
        """Every item whose ``has_collaborations`` is not false is read, so a direct file share inside a
        shared folder is found at the first walk, also when its grantee only uploads to the folder (seed 31149)."""
        box_api = live_fields
        add(box_api, db, "u-ann")
        add(box_api, db, "u-5")
        box_api.add_folder("fold-106", "Inbox", "u-ann")
        box_api.add_file("file-107", "brief.pdf", "u-ann", parent="fold-106")
        box_api.add_file("file-own", "own.txt", "u-ann")
        box_api.collaborate("fold-106", "u-5", role="uploader")
        box_api.collaborate("file-107", "u-5")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "file-107" in db.readable(mail("u-5")) and "fold-106" not in db.readable(mail("u-5"))
        assert acl_reads(box_api, "file-107") and acl_reads(box_api, "fold-106")
        assert acl_reads(box_api, "file-own") == []
        assert differences(box_api, db, ["u-ann", "u-5"]) == {}

    @pytest.mark.parametrize("owner_in_pipeshub", [True, False], ids=["owner walks", "owner outside pipeshub"])
    async def test_no_collaborations_rewrites_acl_empty(self, live_fields, db, checkpoints, owner_in_pipeshub) -> None:
        """``has_collaborations`` false is a complete, empty list. A tree's last share removed with
        no event: the next walk leaves nobody it was shared with reading it, whether the owner's walk reaches it or
        only the read of what no walk reached does."""
        box_api = live_fields
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=owner_in_pipeshub)
        box_api.add_folder("fold-t", "Team", "u-zed")
        box_api.add_file("file-1", "plan.pdf", "u-zed", parent="fold-t")
        box_api.collaborate("fold-t", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(mail("u-bob")) == {"fold-t", "file-1"}
        box_api.collaborations["fold-t"] = []                            # no event: Box logs none for this here

        checkpoints.sync_points.clear()                                  # an ordinary run's walk (no unlink after it)
        await connector.run_sync()

        assert differences(box_api, db, ["u-bob"]) == {}
        assert db.readable(mail("u-bob")) == set()


class TestReparenting:
    async def test_w7b_listing_parents(self, box_api, db, checkpoints) -> None:
        """An external owner Box will not let the app act as. ``zed`` sees the nested folder F first,
        with no way to know its place; ``yan`` sees F's parent A. When A's listing shows F, F moves under A."""
        add(box_api, db, "u-zed")
        add(box_api, db, "u-yan")
        box_api.add_folder("fold-2", "A", "u-ext")
        box_api.add_folder("fold-1", "F", "u-ext", parent="fold-2")
        box_api.add_file("doc", "doc.txt", "u-ext", parent="fold-1")
        box_api.collaborate("fold-1", "u-zed")
        box_api.collaborate("fold-2", "u-yan")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.records["fold-1"].parent_external_record_id == "fold-2"
        assert {"fold-1", "doc"} <= db.readable(mail("u-yan"))
        assert differences(box_api, db, ["u-zed", "u-yan"]) == {}


class TestMovedOut:
    async def test_an_item_moved_out_of_a_folder_listed_in_full_leaves_it(self, box_api, db, checkpoints) -> None:
        """An external owner's folder moves out of its parent with no event. The walk lists the parent in full and does
        not find it, so the folder no longer inherits the parent's grants (seed 62178)."""
        add(box_api, db, "u-4")
        add(box_api, db, "u-5")
        box_api.add_folder("fold-3", "Shared", "u-ext")
        box_api.add_folder("fold-4", "Nested", "u-ext", parent="fold-3")
        box_api.collaborate("fold-3", "u-5", role="editor")
        box_api.collaborate("fold-4", "u-4")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "fold-4" in db.readable(mail("u-5"))
        box_api.items["fold-4"]["parent"] = ROOT_ID

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.records["fold-4"].parent_external_record_id is None
        assert differences(box_api, db, ["u-4", "u-5"]) == {}

    async def test_a_record_moved_where_no_pipeshub_user_reads_it_leaves_its_old_folder(self, box_api, db, checkpoints) -> None:
        """A Box account outside PipesHub moves a file out of a folder it shared, to its own root, with no event. No
        root shows the file any more; read again as its owner, it moves out of the folder too, so the folder's readers
        no longer inherit it, and it is not written for anyone to read."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-p", "Shared", "u-zed")
        box_api.add_file("file-x", "x.txt", "u-zed", parent="fold-p")
        box_api.collaborate("fold-p", "u-1")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(mail("u-1")) == {"fold-p", "file-x"}
        box_api.items["file-x"]["parent"] = ROOT_ID

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.records["file-x"].parent_external_record_id is None
        assert differences(box_api, db, ["u-1"]) == {}


class TestAccessLostMidWalk:
    async def test_access_lost_between_discovery_and_the_walk(self, box_api, db, checkpoints) -> None:
        """The first seer of a folder loses it between discovery and the walk. Its 404 marks nothing;
        the next identity walks it, and a platform full sync unlinks nothing anyone may still read."""
        for user_id in ("u-1", "u-2"):
            add(box_api, db, user_id)
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-t", "Team", "u-zed")
        box_api.add_file("file-1", "plan.pdf", "u-zed", parent="fold-t")
        box_api.collaborate("fold-t", "u-1")
        box_api.collaborate("fold-t", "u-2")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/folders/fold-t/items", 404, times=100, as_user="u-1")

        graph = await platform_full_sync(connector, checkpoints, db)

        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert listed_as(box_api, "fold-t")[-1] == "u-2"
        assert db.readable(mail("u-2")) == {"fold-t", "file-1"}
        assert differences(box_api, db, ["u-2"]) == {}


class TestTheCursor:
    async def test_v1_cursor_only_when_no_walk_owed(self, box_api, db, checkpoints) -> None:
        """While a walk is owed, the v1 position is gone (any build that finds none walks) and the v2 key
        holds why and the anchor taken when the walk started; a walk that ends settles the anchor as the position."""
        for user_id in ("u-1", "u-2"):
            add(box_api, db, user_id)
            box_api.add_folder(f"fold-{user_id}", "Mine", user_id)
            box_api.add_file(f"file-{user_id}", "mine.txt", user_id, parent=f"fold-{user_id}")
        connector = await ready_connector(db, checkpoints)
        listings = iter(range(3))
        connector._walk_budget = lambda: next(listings, None) is not None

        await connector.run_sync()                                        # the budget ends during the walk

        assert checkpoints.cursor() is None
        v2 = owed(checkpoints)
        assert v2["reasons"] == ["walk-incomplete"] and v2["version"] == 1 and v2["anchor_cursor"] == box_api.stream_head
        assert connector.full_sync_coverage().complete is False
        box_api.add_event("UPLOAD", {"type": "file", "id": "file-u-1", "name": "mine.txt",
                                          "owned_by": {"type": "user", "id": "u-1", "login": mail("u-1")}})
        connector._walk_budget = None

        await connector.run_sync()                                        # resumed: the walk ends

        assert owed(checkpoints) is None
        assert checkpoints.cursor()["cursor"] == v2["anchor_cursor"]       # the events since the walk started are replayed
        assert checkpoints.kv.get(WALK_KEY) is None
        assert differences(box_api, db, ["u-1", "u-2"]) == {}

    async def test_unknown_reason_walks_once(self, box_api, db, checkpoints) -> None:
        """A reason this build does not know (a newer build's) is a walk reason: it walks once, then drops it."""
        add(box_api, db, "u-1")
        box_api.add_file("file-1", "a.txt", "u-1")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        key = next(k for k in checkpoints.sync_points if k.endswith("/records/event_stream_cursor"))
        checkpoints.sync_points[key.replace("event_stream_cursor", "event_stream_cursor_v2")] = {
            "version": 9, "reasons": ["a-later-builds-reason"], "generation": "", "anchor_cursor": "", "anchor_taken_at": 0,
        }
        walks = len(box_api.calls("GET", f"/2.0/folders/{ROOT_ID}/items"))

        await connector.run_sync()

        assert len(box_api.calls("GET", f"/2.0/folders/{ROOT_ID}/items")) == walks + 1
        assert owed(checkpoints) is None and checkpoints.cursor() is not None
        await connector.run_sync()
        assert len(box_api.calls("GET", f"/2.0/folders/{ROOT_ID}/items")) == walks + 1   # incremental from here on

    async def test_a_rollback_while_a_walk_is_owed_walks(self, box_api, db, checkpoints) -> None:
        """The build before this one decides by the v1 position alone; it finds none while a walk is owed, even when
        the walk started from a fresh position (a reason a newer build left) and was cut short."""
        three_users(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert checkpoints.cursor()["cursor"]
        key = next(k for k in checkpoints.sync_points if k.endswith("/records/event_stream_cursor"))
        checkpoints.sync_points[key + "_v2"] = {"version": 2, "reasons": ["a-later-builds-reason"], "generation": "",
                                                "anchor_cursor": "", "anchor_taken_at": 0}
        connector._walk_budget = calls_allowed(4)

        await connector.run_sync()

        v1 = checkpoints.cursor()
        assert not (v1 and v1.get("cursor"))                              # v1 would run a full sync
        assert owed(checkpoints)["reasons"] == ["walk-incomplete"]


def three_users(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    for user_id in ("u-1", "u-2", "u-3"):
        add(api, db, user_id)
        api.add_folder(f"fold-{user_id}", "Mine", user_id)
        api.add_file(f"file-{user_id}", "mine.txt", user_id, parent=f"fold-{user_id}")


def calls_allowed(n: int) -> Any:  # noqa: ANN401
    """A budget that lets the walk make ``n`` more bulk calls."""
    left = iter(range(n))
    return lambda: next(left, None) is not None


def listed_folders(api: FakeBoxApi, since: int = 0) -> list[str]:
    return [r.path.split("/")[3] for r in api.requests[since:] if r.path.endswith("/items") and r.path != f"/2.0/folders/{ROOT_ID}/items"]


class TestCheckpoint:
    async def test_checkpoint_survives_platform_full_run(self, box_api, db, checkpoints) -> None:
        """A platform full sync stopped by the budget, or resumed past roots an earlier run walked, reports
        itself incomplete and unlinks nothing; the next one starts a new walk that walks every root itself, and only
        after that does the platform unlink."""
        three_users(box_api, db)
        connector = await ready_connector(db, checkpoints)
        connector._walk_budget = calls_allowed(6)                          # discovery, then the first root only

        graph = await platform_full_sync(connector, checkpoints, db)       # stopped by the budget
        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert checkpoints.kv[WALK_KEY]["completed_roots"] == ["fold-u-1"]

        connector._walk_budget = None
        before = len(box_api.requests)
        graph = await platform_full_sync(connector, checkpoints, db)       # resumes the walk, skipping what it walked
        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert sorted(listed_folders(box_api, since=before)) == ["fold-u-2", "fold-u-3"]

        graph = await platform_full_sync(connector, checkpoints, db)       # a new walk: every root, then the unlink
        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert checkpoints.kv.get(WALK_KEY) is None
        assert differences(box_api, db, ["u-1", "u-2", "u-3"]) == {}

    async def test_a_gap_starts_a_new_walk(self, box_api, db, checkpoints) -> None:
        """Only an unfinished walk resumes: a gap in the event stream starts a new walk, which walks every root."""
        three_users(box_api, db)
        connector = await ready_connector(db, checkpoints)
        connector._walk_budget = calls_allowed(6)
        await connector.run_sync()
        assert checkpoints.kv[WALK_KEY]["completed_roots"] == ["fold-u-1"]
        owed(checkpoints)["reasons"] = ["walk-incomplete", "gap"]
        connector._walk_budget = None
        before = len(box_api.requests)

        await connector.run_sync()

        assert "fold-u-1" in listed_folders(box_api, since=before)           # walked again, by the new walk
        assert owed(checkpoints) is None and checkpoints.cursor() is not None
        assert WALK_KEY not in checkpoints.kv


class TestSeerDiscovery:
    async def test_seer_discovery_mark_for_a_new_pipeshub_user(self, box_api, db, checkpoints) -> None:
        """A Box user who becomes a PipesHub user has their root read in the next run; what it shows
        that the graph does not hold is walked, owner first; what it holds is not read again."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob", pipeshub=False)
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.collaborate("fold-t", "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-z", "Zed's", "u-zed")
        box_api.add_file("file-z", "z.txt", "u-zed", parent="fold-z")
        box_api.collaborate("fold-z", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "fold-z" not in db.records                                   # nobody in PipesHub saw it
        db.active_emails.add(mail("u-bob"))
        before = len(box_api.requests)

        await connector.run_sync()

        this_run = box_api.requests[before:]
        assert [r.path for r in this_run if r.path == f"/2.0/folders/{ROOT_ID}/items"] == [f"/2.0/folders/{ROOT_ID}/items"]
        assert not [r for r in this_run if r.path == "/2.0/folders/fold-t/items"]
        assert db.readable(mail("u-bob")) == {"fold-t", "fold-z", "file-z"}
        assert MARKS_KEY not in checkpoints.kv

    async def test_group_add_user_mark_costs_two_calls(self, box_api, db, checkpoints) -> None:
        """A user added to a group that holds a 2,000-item company tree the graph already holds costs one read
        of their root, not a walk of the tree."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        box_api.add_group("g-all", "Everyone", ("u-ann",))
        box_api.add_folder("fold-co", "Company", "u-ann")
        for n in range(2_000):
            box_api.add_file(f"co-{n}", f"policy-{n}.pdf", "u-ann", parent="fold-co")
        box_api.collaborate("fold-co", "g-all", kind="group")
        box_api.collaborate("fold-co", "u-bob")                             # what bob's root shows once he is a member
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await connector.raise_seer_marks(["u-bob"], "group_add_user")
        before = len(box_api.requests)

        await connector.run_sync()

        walk_calls = [r for r in box_api.requests[before:] if r.path.startswith(("/2.0/folders", "/2.0/files"))]
        assert len(walk_calls) <= 2
        assert MARKS_KEY not in checkpoints.kv


class TestNestedShares:
    @pytest.mark.parametrize("order", ["outer first", "inner first"])
    @pytest.mark.parametrize("owner_kind", ["linked", "external"])
    async def test_three_nested_shares_keep_their_real_parents(self, box_api, db, checkpoints, order, owner_kind) -> None:
        """A > B > C > doc, owned by an account outside PipesHub (linked: the app can act as it; external: it cannot),
        one seer per level. In either Box-id order of the folders, every level keeps its real parent and each seer
        reads its subtree, after the first walk and after the next."""
        for user_id in ("u-1", "u-2", "u-3"):
            add(box_api, db, user_id)
        owner = "u-zed" if owner_kind == "linked" else "u-ext"
        if owner_kind == "linked":
            add(box_api, db, "u-zed", pipeshub=False)
        a, b, c = ("fold-1", "fold-2", "fold-3") if order == "outer first" else ("fold-3", "fold-2", "fold-1")
        box_api.add_folder(a, "A", owner)
        box_api.add_folder(b, "B", owner, parent=a)
        box_api.add_folder(c, "C", owner, parent=b)
        box_api.add_file("doc", "doc.txt", owner, parent=c)
        box_api.collaborate(a, "u-1")
        box_api.collaborate(b, "u-2")
        box_api.collaborate(c, "u-3")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert [db.records[i].parent_external_record_id for i in (b, c, "doc")] == [a, b, c]
        assert differences(box_api, db, ["u-1", "u-2", "u-3"]) == {}
        checkpoints.sync_points.clear()
        await connector.run_sync()
        assert [db.records[i].parent_external_record_id for i in (b, c, "doc")] == [a, b, c]
        assert differences(box_api, db, ["u-1", "u-2", "u-3"]) == {}

    async def test_a_nested_share_whose_outer_share_goes_silently(self, box_api, db, checkpoints) -> None:
        """A > B, owner outside PipesHub: u-2 shares A, u-1 shares B. A's share is removed with no event: after the
        next walk u-2 reads nothing, and u-1 still reads B."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-2")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.reports_has_collaborations = True
        box_api.add_folder("fold-a", "A", "u-zed")
        box_api.add_folder("fold-b", "B", "u-zed", parent="fold-a")
        box_api.add_file("doc", "doc.txt", "u-zed", parent="fold-b")
        box_api.collaborate("fold-a", "u-2")
        box_api.collaborate("fold-b", "u-1")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.collaborations["fold-a"] = []

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert differences(box_api, db, ["u-1", "u-2"]) == {}


class TestOwnerSettledMidWalk:
    @pytest.mark.parametrize("keep_available", [True, False], ids=["kept available", "hidden"])
    async def test_an_owner_found_unable_to_sign_in_mid_walk_leaves_its_root_to_its_collaborators(
        self, box_api, db, checkpoints, keep_available,
    ) -> None:
        """ann is deactivated after the user list and discovery, at the first listing of her shared Team. Box
        keeps her content available to collaborators when asked to: then bob lists Team, and the platform full sync
        unlinks nothing he reads. Hidden, nobody reads it."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("file-1", "plan.pdf", "u-ann", parent="fold-t")
        box_api.collaborate("fold-t", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(mail("u-bob")) == {"fold-t", "file-1"}

        def deactivate() -> None:
            box_api.users["u-ann"]["status"] = "inactive"
            box_api.users["u-ann"]["is_collaborated_content_available_when_owner_inactive"] = keep_available

        box_api.flip("/2.0/folders/fold-t/items", "u-ann", deactivate)
        await platform_full_sync(connector, checkpoints, db)

        assert db.readable(mail("u-bob")) == ({"fold-t", "file-1"} if keep_available else set())
        if keep_available:
            assert listed_as(box_api, "fold-t")[-1] == "u-bob"

    async def test_a_lister_found_unable_to_sign_in_is_not_asked_again(self, box_api, db, checkpoints) -> None:
        """ann is deactivated (kept available) at the listing of the first folder inside her Team. bob lists the rest of
        Team, and nothing more is sent As-User ann in that run."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_folder("fold-1", "One", "u-ann", parent="fold-t")
        box_api.add_folder("fold-2", "Two", "u-ann", parent="fold-t")
        box_api.add_file("doc-1", "one.txt", "u-ann", parent="fold-1")
        box_api.add_file("doc-2", "two.txt", "u-ann", parent="fold-2")
        box_api.collaborate("fold-t", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        flipped: list[int] = []

        def deactivate() -> None:
            flipped.append(len(box_api.requests))
            box_api.set_status("u-ann", "inactive", keep_available=True)

        box_api.flip("/2.0/folders/fold-1/items", "u-ann", deactivate)
        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert flipped and not [r for r in box_api.requests[flipped[0] + 1:] if r.as_user == "u-ann"]
        assert db.readable(mail("u-bob")) == {"fold-t", "fold-1", "fold-2", "doc-1", "doc-2"}


class TestCollaboratorReads:
    async def test_every_identity_refused_on_a_new_item_fails_closed(self, box_api, db, checkpoints) -> None:
        """A new item whose collaborator list every identity is refused is written with no grant, the run complete
        (Box's settled answer), and the admin told. Nobody but its owner reads it."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-dee")
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.collaborate("doc", "u-dee")
        box_api.fail("GET", "/2.0/files/doc/collaborations", 403, times=100)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "doc" in db.records and db.access("doc") == set()
        assert "doc" not in db.readable(mail("u-dee"))
        assert [i.code for i in connector.last_action_items or []] == ["box_acl_unread"]

    async def test_a_5xx_on_the_owners_first_page_is_partial_not_refused(self, box_api, db, checkpoints) -> None:
        """A 503 on the owner's first collaborator page is a failure, not a refusal: stored grants kept, the run
        incomplete, nothing unlinked, no v1 cursor."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-dee")
        box_api.add_file("doc", "doc.txt", "u-ann")
        box_api.collaborate("doc", "u-dee")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/files/doc/collaborations", 503, times=100)

        graph = await platform_full_sync(connector, checkpoints, db)

        assert "doc" in db.readable(mail("u-dee"))
        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert checkpoints.cursor() is None

    async def test_a_refused_owner_and_a_seer_that_reads_in_full(self, box_api, db, checkpoints) -> None:
        """The owner (outside PipesHub) is refused its item's collaborators; the seer who listed it reads them in full,
        which replaces the stored grants, so a share removed since goes."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-2")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-t", "Team", "u-zed")
        box_api.add_file("doc", "doc.txt", "u-zed", parent="fold-t")
        box_api.collaborate("fold-t", "u-1")
        c2 = box_api.collaborate("doc", "u-2")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "doc" in db.readable(mail("u-2"))
        box_api.collaborations["doc"] = [c for c in box_api.collaborations["doc"] if c["id"] != c2]
        box_api.fail("GET", "/2.0/files/doc/collaborations", 403, times=100, as_user="u-zed")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert differences(box_api, db, ["u-1", "u-2"]) == {}

    async def test_the_items_own_seer_reads_what_its_owner_is_refused(self, box_api, db, checkpoints) -> None:
        """doc sits in ann's Team and is also shared with dee, at her root. Box refuses ann, the owner, doc's
        collaborators: dee, who sees doc itself, reads them."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-dee")
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.collaborate("doc", "u-dee")
        box_api.fail("GET", "/2.0/files/doc/collaborations", 403, times=100, as_user="u-ann")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert acl_reads(box_api, "doc") == ["u-ann", "u-dee"]
        assert "doc" in db.readable(mail("u-dee"))
        assert differences(box_api, db, ["u-ann", "u-dee"]) == {}

    async def test_no_collaborations_replaces_grants_an_earlier_read_added(self, box_api, db, checkpoints) -> None:
        """A folder's grants were stored by an earlier read; Box now says it has no collaboration (all removed, no
        event): the walk replaces them with none, even in an ordinary run; a company link on a file under it adds no
        grant."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        box_api.reports_has_collaborations = True
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t", shared_link_access="company")
        box_api.collaborate("fold-t", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "fold-t" in db.readable(mail("u-bob"))
        box_api.collaborations["fold-t"] = []

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.access("fold-t") == set()
        assert db.access("doc") == set()                                 # the company link grants no one
        assert db.readable(mail("u-bob")) == set()


class TestVisited:
    async def test_a_partial_read_is_not_visited(self, box_api, db, checkpoints) -> None:
        """An external owner's folder seen by two users. The first lister's read of doc's collaborators fails (503), so
        doc keeps its stored grants and is not visited; that lister then loses the folder on its second page, and the
        other seer lists it again and reads doc's collaborators in full: the share removed since goes."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-2")
        box_api.max_page = 1
        box_api.add_folder("fold-t", "Team", "u-ext")
        box_api.add_file("doc", "doc.txt", "u-ext", parent="fold-t")
        box_api.add_file("doc2", "doc2.txt", "u-ext", parent="fold-t")
        box_api.collaborate("fold-t", "u-1")
        box_api.collaborate("fold-t", "u-2")
        c = box_api.collaborate("doc", "u-2", role="editor")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {p.external_id for p in db.permissions["doc"].values()} == {"u-2"}
        box_api.collaborations["doc"] = [x for x in box_api.collaborations["doc"] if x["id"] != c]
        box_api.fail("GET", "/2.0/files/doc/collaborations", 503, times=100, as_user="u-1")
        box_api.fail("GET", "/2.0/folders/fold-t/items", 404, times=100, as_user="u-1", query={"marker": "1"})
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert acl_reads(box_api, "doc")[-1] == "u-2"
        assert db.access("doc") == set()
        assert differences(box_api, db, ["u-1", "u-2"]) == {}

    @pytest.mark.parametrize("status", [403, 404])
    async def test_an_unread_all_files_root_takes_nothing_from_its_account(self, box_api, db, checkpoints, status) -> None:
        """u-1's root listing is refused, and only u-1 reaches its Team. A 403 there says that Box refuses the account: its
        content is left alone, and the unlink still takes what left Box elsewhere. A 404 says nothing certain, so the run
        is incomplete and unlinks nothing."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-2")
        box_api.add_folder("fold-t", "Team", "u-1")
        box_api.add_file("doc", "doc.txt", "u-1", parent="fold-t")
        box_api.add_file("gone", "gone.txt", "u-2")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/folders/0/items", status, times=100, as_user="u-1")
        box_api.items.pop("gone")

        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is (status == 403)
        assert graph.unlink_nodes_missed_by_full_sync.await_count == (status == 403)
        assert db.live("doc") and "doc" in db.readable(mail("u-1"))
        assert db.live("gone") is (status == 404)

    async def test_a_sub_folder_one_lister_loses_is_listed_by_another(self, box_api, db, checkpoints) -> None:
        """R1-1c below the top: an external owner's Team (u-1 and u-2) holds Specs, whose listing answers u-1 404. The
        root's other lister lists Specs, so the platform full sync is complete and unlinks nothing anyone reads."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-2")
        box_api.add_folder("fold-t", "Team", "u-ext")
        box_api.add_folder("fold-s", "Specs", "u-ext", parent="fold-t")
        box_api.add_file("doc", "doc.txt", "u-ext", parent="fold-s")
        box_api.collaborate("fold-t", "u-1")
        box_api.collaborate("fold-t", "u-2")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/folders/fold-s/items", 404, times=100, as_user="u-1")

        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert "u-2" in listed_as(box_api, "fold-s")
        assert differences(box_api, db, ["u-1", "u-2"]) == {}


class CheckpointKvDown(FakeConfigService):
    """KV refuses the walk checkpoint's reads and writes (every other key works)."""

    async def get_config(self, path: str, default: object = None, **kw: object) -> object:
        if path.endswith("/box/walk"):
            raise RuntimeError("kv store unavailable")
        return await super().get_config(path, default, **kw)

    async def set_config(self, path: str, value: object, **kw: object) -> bool:
        if path.endswith("/box/walk"):
            return False
        return await super().set_config(path, value, **kw)


class MarksKvDown(FakeConfigService):
    """While ``down``, KV refuses writes of the seer marks (every other key works)."""

    down = False

    async def set_config(self, path: str, value: object, **kw: object) -> bool:
        if self.down and path == MARKS_KEY:
            return False
        return await super().set_config(path, value, **kw)


class TestWalkGenerations:
    async def test_an_anchor_older_than_retention_starts_a_new_generation(self, box_api, db, checkpoints) -> None:
        """A walk resumed after Box's 14-day retention: its anchor no longer holds the events since, so it owes a gap
        walk and drops the checkpoint; the next run walks every root of a new generation and settles."""
        three_users(box_api, db)
        connector = await ready_connector(db, checkpoints)
        connector._walk_budget = calls_allowed(6)
        await connector.run_sync()
        checkpoint = checkpoints.kv[WALK_KEY]
        assert checkpoint["completed_roots"] == ["fold-u-1"]
        checkpoint["anchor"]["taken_at"] -= 15 * 24 * 3600 * 1000
        connector._walk_budget = None

        await connector.run_sync()
        assert WALK_KEY not in checkpoints.kv and owed(checkpoints)["reasons"] == ["gap"]
        assert checkpoints.cursor() is None
        before = len(box_api.requests)
        await connector.run_sync()

        assert {"fold-u-1", "fold-u-2", "fold-u-3"} <= set(listed_folders(box_api, since=before))
        assert owed(checkpoints) is None and checkpoints.cursor() is not None

    async def test_a_stale_checkpoint_never_lets_a_platform_full_sync_skip_roots_and_report_complete(self, box_api, db, checkpoints) -> None:
        """The walk settled but its checkpoint could not be deleted. A later platform full sync does not report itself
        complete while it skipped roots, so its unlink does not run, and the next one walks every root. Nobody the
        sweep asks sees the file deleted with no event, so that complete full sync unlinks it (its node stays)."""
        three_users(box_api, db)
        connector = await ready_connector(db, checkpoints)
        connector._walk_budget = calls_allowed(6)
        await connector.run_sync()
        stale = dict(checkpoints.kv[WALK_KEY])
        connector._walk_budget = None
        await connector.run_sync()
        assert WALK_KEY not in checkpoints.kv
        checkpoints.kv[WALK_KEY] = stale                                   # the delete failed
        box_api.add_file("file-new", "new.txt", "u-1", parent="fold-u-1")
        box_api.items.pop("file-u-1")                                      # deleted with no event

        graph = await platform_full_sync(connector, checkpoints, db)
        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert db.live("file-u-1")
        graph = await platform_full_sync(connector, checkpoints, db)
        assert connector.full_sync_coverage().complete is True
        assert graph.unlink_nodes_missed_by_full_sync.await_count == 1
        assert "file-u-1" in db.records and not db.live("file-u-1") and db.live("file-new")
        assert differences(box_api, db, ["u-1", "u-2", "u-3"]) == {}

    async def test_checkpoint_writes_failing_never_skip_unwalked_roots(self, box_api, db, checkpoints) -> None:
        """KV refuses the checkpoint: a cut walk keeps no roots, and the next run walks every root."""
        three_users(box_api, db)
        config = CheckpointKvDown(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        connector = await ready_connector(db, checkpoints, config_service=config)
        connector._walk_budget = calls_allowed(6)
        await connector.run_sync()
        connector._walk_budget = None
        before = len(box_api.requests)

        await connector.run_sync()

        assert {"fold-u-1", "fold-u-2", "fold-u-3"} <= set(listed_folders(box_api, since=before))
        assert differences(box_api, db, ["u-1", "u-2", "u-3"]) == {}

    async def test_a_resumed_sweep_reads_the_graph_once_per_folder_and_box_not_at_all(self, box_api, db, checkpoints) -> None:
        """A resumed walk finds the records under the roots it skips in the graph, one children read per
        stored folder, and does not read them again in Box."""
        box_api.reports_has_collaborations = True
        three_users(box_api, db)
        for n in range(20):
            box_api.add_file(f"f1-{n}", f"f{n}.txt", "u-1", parent="fold-u-1")
        connector = await ready_connector(db, checkpoints)
        connector._walk_budget = calls_allowed(4)                          # discovery (3), then the first root's listing
        await connector.run_sync()
        assert checkpoints.kv[WALK_KEY]["completed_roots"] == ["fold-u-1"]
        connector._walk_budget = None
        reads: list[str] = []
        real = db.get_records_by_parent

        async def counting(connector_id: str, parent: str) -> list[Any]:
            reads.append(parent)
            return await real(connector_id, parent)

        db.get_records_by_parent = counting
        before = len(box_api.requests)
        await connector.run_sync()                                         # resumed: fold-u-1 skipped, then the sweep

        assert reads == ["fold-u-1"]
        assert not [r for r in box_api.requests[before:] if r.path.startswith("/2.0/files/f1-")]
        assert owed(checkpoints) is None

    @pytest.mark.parametrize("run", ["connector full", "platform full"])
    async def test_an_account_back_while_a_walk_generation_spans_runs_is_walked_by_its_owner(
        self, box_api, db, checkpoints, run,
    ) -> None:
        """ann owns New, shared with eve, holding new.txt. ann is deactivated (her content kept
        available) and withdrawn. A walk while she is away finishes New through eve's root, but not the walk: the
        listing of Dan's fails. While ann is away, with no event, eve's share is removed; then ann comes back. The next
        run resumes that walk, which skips New as finished: ann, linked anew, is restored by her own root's walk, so eve
        loses New and ann reads it, in that run."""
        for user_id in ("u-ann", "u-dan", "u-eve"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-new", "New", "u-ann")
        box_api.add_file("file-new", "new.txt", "u-ann", parent="fold-new")
        box_api.collaborate("fold-new", "u-eve")
        box_api.add_folder("fold-dan", "Dan's", "u-dan")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status("u-ann", "inactive", keep_available=True)
        await connector.run_sync()                                    # ann withdrawn
        box_api.fail("GET", "/2.0/folders/fold-dan/items", 503, times=100_000)
        if run == "connector full":
            checkpoints.sync_points.clear()
            await connector.run_sync()
        else:
            await platform_full_sync(connector, checkpoints, db)
        assert "fold-new" in db.readable(mail("u-eve"))              # the walk read New while ann was away
        box_api.faults.clear()
        box_api.collaborations["fold-new"] = []
        box_api.set_status("u-ann", "active")

        if run == "connector full":
            await connector.run_sync()                                # resumes the walk
        else:
            await platform_full_sync(connector, checkpoints, db)

        assert not {"fold-new", "file-new"} & db.readable(mail("u-eve")), sorted(db.readable(mail("u-eve")))
        assert {"fold-new", "file-new"} <= db.readable(mail("u-ann")), sorted(db.readable(mail("u-ann")))
        assert db.records["fold-new"].external_record_group_id == "u-ann"

    async def test_b3s_account_world_at_seed_36320(self, box_api, db, checkpoints, monkeypatch) -> None:
        """The same case at the seed that found it, through the group generator (the seed is pinned here)."""
        import test_box_account_worlds as account_worlds

        await account_worlds.test_a_generated_world_never_lets_anyone_read_what_box_does_not(
            36320, box_api, db, checkpoints, monkeypatch,
        )


class TestSeerMarks:
    async def test_a_new_pipeshub_user_reads_a_stored_file_shared_with_them(self, box_api, db, checkpoints) -> None:
        """A Box user becomes a PipesHub user. A file shared with them was stored already (another seer saw it): the
        mark does not walk it again, and the user reads it through the stored grant."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob", pipeshub=False)
        add(box_api, db, "u-cy")
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.collaborate("fold-t", "u-cy")
        box_api.collaborate("doc", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.add(mail("u-bob"))

        await connector.run_sync()

        assert differences(box_api, db, ["u-ann", "u-bob", "u-cy"]) == {}
        assert MARKS_KEY not in checkpoints.kv

    async def test_a_new_pipeshub_user_whose_grant_was_withdrawn_reads_the_stored_folder_again(self, box_api, db, checkpoints) -> None:
        """Seed 64759: bob, a Box account outside PipesHub, co-owns ann's Team. Deactivated, he is withdrawn with his
        grants; reactivated, his restore reads only what he owns, so Team stays stored without his grant. When he then
        becomes a PipesHub user, the graph gives him no grant on Team, so his mark walks it though it is stored, and he
        reads Team and its file without waiting for the next walk."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob", pipeshub=False)
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.collaborate("fold-t", "u-bob", role="co-owner")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status("u-bob", "inactive")
        await connector.run_sync()
        box_api.set_status("u-bob", "active")
        await connector.run_sync()
        assert mail("u-bob") not in db.access("fold-t")
        db.active_emails.add(mail("u-bob"))

        await connector.run_sync()

        assert {"fold-t", "doc"} <= db.readable(mail("u-bob"))
        assert differences(box_api, db, ["u-ann", "u-bob"]) == {}
        assert MARKS_KEY not in checkpoints.kv

    async def test_a_group_add_user_mark_for_an_unstored_group_share(self, box_api, db, checkpoints) -> None:
        """GROUP_ADD_USER (``raise_seer_marks``): bob joins a group that holds a share of a folder no PipesHub user saw.
        The next run reads bob's root and walks that folder, owner first; the mark goes once its walk completes."""
        box_api.resolves_groups = True
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-ann", pipeshub=False)
        add(box_api, db, "u-bob")
        box_api.add_group("g-1", "Ops", ())
        box_api.add_folder("fold-g", "Ops docs", "u-ann")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-g")
        box_api.collaborate("fold-g", "g-1", kind="group")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "fold-g" not in db.records
        box_api.memberships["g-1"].append("u-bob")
        await connector.raise_seer_marks(["u-bob"], "group_add_user")

        await connector.run_sync()

        assert db.readable(mail("u-bob")) == {"fold-g", "doc"}
        assert MARKS_KEY not in checkpoints.kv

    async def test_a_mark_cut_by_the_budget_is_kept(self, box_api, db, checkpoints) -> None:
        """A mark whose walk the budget cuts stays in KV, and the next run completes it."""
        add(box_api, db, "u-ann", pipeshub=False)
        add(box_api, db, "u-bob")
        box_api.add_folder("fold-z", "Zed's", "u-ann")
        for n in range(4):
            box_api.add_file(f"z-{n}", f"z-{n}.txt", "u-ann", parent="fold-z")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.collaborate("fold-z", "u-bob")
        await connector.raise_seer_marks(["u-bob"], "group_add_user")
        connector._walk_budget = calls_allowed(1)

        await connector.run_sync()
        assert checkpoints.kv.get(MARKS_KEY) == {"u-bob": "group_add_user"}
        connector._walk_budget = None
        await connector.run_sync()

        assert MARKS_KEY not in checkpoints.kv
        assert db.readable(mail("u-bob")) == {"fold-z", *(f"z-{n}" for n in range(4))}

    async def test_a_new_reader_whose_mark_could_not_be_saved_is_owed_again(self, box_api, db, checkpoints) -> None:
        """bob becomes a PipesHub user; the budget cuts his mark's walk and KV refuses the mark. The saved scope stays
        the old one, so the next run owes him the read again and he gets the folder shared with him."""
        add(box_api, db, "u-ann", pipeshub=False)
        add(box_api, db, "u-bob", pipeshub=False)
        box_api.add_folder("fold-z", "Zed's", "u-ann")
        box_api.add_file("z-0", "z-0.txt", "u-ann", parent="fold-z")
        box_api.collaborate("fold-z", "u-bob")
        config = MarksKvDown(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        connector = await ready_connector(db, checkpoints, config_service=config)
        await connector.run_sync()
        db.active_emails.add(mail("u-bob"))
        config.down = True
        connector._walk_budget = calls_allowed(1)
        await connector.run_sync()
        assert MARKS_KEY not in checkpoints.kv
        config.down = False
        connector._walk_budget = None

        await connector.run_sync()

        assert db.readable(mail("u-bob")) == {"fold-z", "z-0"}
        assert MARKS_KEY not in checkpoints.kv

    async def test_a_returning_account_with_a_nested_share_it_alone_sees(self, box_api, db, checkpoints) -> None:
        """A restore: an account linked anew, in scope, whose root shows a nested share only it sees; the share keeps
        its stored place under its parent, and the account reads it again."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        add(box_api, db, "u-dee")
        box_api.add_folder("fold-p", "Projects", "u-ann")
        box_api.add_folder("fold-t", "Team", "u-ann", parent="fold-p")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.collaborate("fold-p", "u-bob")
        box_api.collaborate("fold-t", "u-dee")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status("u-dee", "inactive")
        await connector.run_sync()
        assert db.readable(mail("u-dee")) == set()
        box_api.set_status("u-dee", "active")

        await connector.run_sync()

        assert db.records["fold-t"].parent_external_record_id == "fold-p"
        assert differences(box_api, db, ["u-ann", "u-bob", "u-dee"]) == {}

    @pytest.mark.parametrize("how", ["a new PipesHub user, an uploader at her root", "a group joined, an uploader through it"])
    async def test_a_seer_mark_walk_keeps_an_outside_owners_stored_file_in_its_folder(self, box_api, db, checkpoints, how) -> None:
        """Seed 32205. u-ext, outside the enterprise, owns Team (shared with bob), holding z.txt. dee
        is an uploader on z.txt (directly, or through group Ops), so z.txt is at her root though she cannot read it. dee
        becomes a PipesHub user, or joins Ops. The seer mark's walk lists her root only, like a restore: z.txt keeps its
        stored folder, which the run did not reach, so bob keeps it."""
        box_api.reports_has_collaborations = True
        box_api.resolves_groups = True
        group = how.startswith("a group")
        add(box_api, db, "u-bob")
        add(box_api, db, "u-dee", pipeshub=group)
        box_api.add_folder("fold-t", "Team", "u-ext")
        box_api.add_file("file-z", "z.txt", "u-ext", parent="fold-t")
        box_api.collaborate("fold-t", "u-bob")
        if group:
            box_api.add_group("g-ops", "Ops", ())
            box_api.collaborate("file-z", "g-ops", role="uploader", kind="group")
        else:
            box_api.collaborate("file-z", "u-dee", role="uploader")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-z" in db.readable(mail("u-bob")) and db.records["file-z"].parent_external_record_id == "fold-t"
        if group:
            box_api.memberships["g-ops"].append("u-dee")
            await connector.raise_seer_marks(["u-dee"], "group_add_user")
        else:
            db.active_emails.add(mail("u-dee"))

        for _ in range(2):
            await connector.run_sync()
            assert "file-z" in db.readable(mail("u-bob")) and db.records["file-z"].parent_external_record_id == "fold-t"


class TestUpgrade:
    async def test_the_first_walk_after_an_upgrade_reindexes_each_file_once(self, box_api, db, checkpoints) -> None:
        """Measured here: records the build before this one wrote carry the etag as
        their revision; this build's is the SHA-1, so its first walk changes every stored file's revision once (the
        processor indexes a file again when its revision changes), no folder's, and the walk after it none."""
        add(box_api, db, "u-ann")
        box_api.add_folder("fold-a", "A", "u-ann")
        for n in range(25):
            box_api.add_file(f"f-{n}", f"f-{n}.txt", "u-ann", parent="fold-a", etag=f"e{n}")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        for record in db.records.values():                                # as the build before stored them
            record.external_revision_id = "e" + record.external_record_id.removeprefix("f-") if record.is_file else "0"

        checkpoints.sync_points.clear()
        await connector.run_sync()
        first = {k for k, r in db.records.items() if r.is_file and r.external_revision_id == f"sha-{k}"}
        folders_moved = {k for k, r in db.records.items() if not r.is_file and r.external_revision_id != "0"}
        before = {k: r.external_revision_id for k, r in db.records.items()}
        checkpoints.sync_points.clear()
        await connector.run_sync()
        second = {k for k, r in db.records.items() if r.external_revision_id != before[k]}

        assert len(first) == 25 and folders_moved == set() and second == set()


class TestAccountsTheAppCannotActAs:
    async def test_the_apps_own_content_is_listed_by_a_seer_and_read_with_no_as_user(self, box_api, db, checkpoints) -> None:
        """Content the app's own service account owns, shared with two PipesHub users: listed once, by a seer, and its
        collaborators read as the app with no As-User header (Box refuses As-User of the app's own id)."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-2")
        box_api.add_folder("fold-s", "App's", SERVICE_ACCOUNT_ID)
        box_api.add_file("doc", "doc.txt", SERVICE_ACCOUNT_ID, parent="fold-s")
        box_api.collaborate("fold-s", "u-1")
        box_api.collaborate("fold-s", "u-2")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert not [r for r in box_api.requests if r.as_user == SERVICE_ACCOUNT_ID]
        assert len(box_api.calls("GET", "/2.0/folders/fold-s/items")) == 1
        assert differences(box_api, db, ["u-1", "u-2"]) == {}

    async def test_never_as_user_for_an_account_that_cannot_sign_in(self, box_api, db, checkpoints) -> None:
        """The inactive-account rule in the walk, the sweep and the marks: an inactive owner kept available, whose content a PipesHub
        user reads, is never sent As-User; its content is listed by the seer, and none of it is lost by a platform
        full sync."""
        add(box_api, db, "u-1")
        box_api.add_user("u-old", "old@acme.test", "Old", status="inactive", keep_available=True)
        box_api.add_folder("fold-o", "Old's", "u-old")
        box_api.add_file("doc", "doc.txt", "u-old", parent="fold-o")
        box_api.collaborate("fold-o", "u-1")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()

        await platform_full_sync(connector, checkpoints, db)

        assert not [r for r in box_api.requests if r.as_user == "u-old"]
        assert differences(box_api, db, ["u-1"]) == {}


def by(api: FakeBoxApi, user_id: str) -> dict[str, Any]:
    return {"type": "user", "id": user_id, "login": api.users[user_id]["login"]}


class TestEventPaths:
    async def test_a_folder_an_event_names_is_listed_by_marker_to_its_last_page(self, box_api, db, checkpoints) -> None:
        """On the event paths: a new folder named by an event is listed page by page by marker, to its end."""
        add(box_api, db, "u-ann")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.max_page = 2
        box_api.add_folder("fold-new", "New", "u-ann")
        for n in range(5):
            box_api.add_file(f"f-{n}", f"{n}.txt", "u-ann", parent="fold-new")
        box_api.add_event("UPLOAD", {"item_type": "folder", "item_id": "fold-new", "item_name": "New",
                                          "owned_by": {"type": "user", "id": "u-ann"}}, created_by=by(box_api, "u-ann"))

        await connector.run_sync()

        pages = box_api.calls("GET", "/2.0/folders/fold-new/items")
        assert [r.query.get("marker") for r in pages] == [None, "2", "4"]
        assert {f"f-{n}" for n in range(5)} <= set(db.records)

    async def test_a_folder_shared_by_an_event_gives_its_children_the_folder_they_were_listed_in(self, box_api, db, checkpoints) -> None:
        """On the event paths: Outer, owned by zed (outside PipesHub), is shared with u-1, who also has a share of
        Inner inside it; u-1's path to Inner stops at Inner. Box refuses As-User for zed, so the share's event is
        synced as u-1 alone: Inner still hangs under Outer, the folder it was listed in."""
        add(box_api, db, "u-1")
        add(box_api, db, "u-zed", pipeshub=False)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_folder("fold-o", "Outer", "u-zed")
        box_api.add_folder("fold-i", "Inner", "u-zed", parent="fold-o")
        box_api.add_file("doc", "doc.txt", "u-zed", parent="fold-i")
        box_api.collaborate("fold-i", "u-1")
        collab_id = box_api.collaborate("fold-o", "u-1")
        box_api.add_event(
            "COLLABORATION_INVITE",
            {"type": "collaboration", "id": collab_id, "item": {"type": "folder", "id": "fold-o"},
             "accessible_by": {"type": "user", "id": "u-1", "login": mail("u-1")}},
            created_by=by(box_api, "u-zed"),
        )
        box_api.refuse_as_user.add("u-zed")

        await connector.run_sync()

        assert db.records["fold-i"].parent_external_record_id == "fold-o"
        assert db.records["doc"].parent_external_record_id == "fold-i"
        assert {"fold-o", "fold-i", "doc"} <= db.readable(mail("u-1"))

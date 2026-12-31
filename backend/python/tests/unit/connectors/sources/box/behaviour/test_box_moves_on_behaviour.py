"""Items that go on moving where the app cannot follow, and owners who come back to what moved on without them.

In Box, a folder's owner owns whatever is moved into it, and the app can only read an item as someone who can open it. When
that owner cannot be acted as, nobody reports the change. Three rules cover what must not stay behind:

- the folder and drive an item left give nobody it, whoever could be asked;
- it is stored where its move put it, whoever reads it: a reader says who may read an item, never whose it is;
- a grant of its own goes only when everyone who holds one was asked, and Box shows it to none of them.

The world is ``TestMovesIntoAnInactiveOwnersFolder``'s: alice's Q4 (bob reads it) holds report.pdf; dillon's Board (carol edits
it) holds Contracts. Each test asserts what Box shows, after every run.
"""

from __future__ import annotations

import logging
from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxRecordsDb,
    ready_connector,
    run_incomplete,
)
from box_walk_worlds import platform_full_sync_ends as platform_full_sync
from test_box_departed_accounts_behaviour import (
    ALICE,
    BOB,
    CAROL,
    DILLON,
    EMAIL,
    TestMovesIntoAnInactiveOwnersFolder,
    add,
    box_reads,
    deactivated,
    mail,
    move_into,
    moved,
    over_shares,
    under_shares,
)
from test_box_reconciler_behaviour import collab_event

from app.connectors.core.sync import sync_runner
from app.connectors.sources.box import connector as box_connector
from app.connectors.sources.box import events
from app.connectors.sources.box.connector import SWEEP_GRANTEES
from app.connectors.sources.box.events import EventReconciler, Mark

if TYPE_CHECKING:
    from box_behaviour_fakes import FakeBoxApi, FakeCheckpointStore

    from app.connectors.sources.box.connector import BoxConnector

world, reactivated = TestMovesIntoAnInactiveOwnersFolder.world, TestMovesIntoAnInactiveOwnersFolder.reactivated
del TestMovesIntoAnInactiveOwnersFolder                              # its tests are not this module's
ERIN, FRANK, GIL, HAL, ZED = "u-erin", "u-frank", "u-gil", "u-hal", "u-zed"
FOLDER_FIRST = pytest.mark.parametrize("ids", [("100", "200"), ("200", "100")], ids=["the folder's id first", "the item's id first"])
# How the owner of the new place comes to be one the app cannot act as.
KEPT, LEFT, REFUSED = "kept from the start", "left after the sync, kept", "refused As-User"


@pytest.fixture(autouse=True)
def no_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


@pytest.fixture(params=[False, True], ids=["read-time", "write-time"])
def graph(request: pytest.FixtureRequest) -> FakeBoxRecordsDb:
    """What a record inherits, read from what is stored now, or fixed when it is written, as the graph's edges are."""
    return FakeBoxRecordsDb(inherit_at_write=request.param)


def marks(checkpoints: FakeCheckpointStore) -> dict[str, dict[str, Any]]:
    stored = checkpoints.kv.get(f"/services/connectors/{CONNECTOR_ID}/box/marks") or {}
    return {m["id"]: m for m in stored.get("marks") or []}


async def extra_after(connector: BoxConnector, api: FakeBoxApi, db: FakeBoxRecordsDb, everyone: list[str], runs: int = 3) -> list[dict]:
    """Who reads what Box does not show them, after each of these hourly runs."""
    out = []
    for _ in range(runs):
        await connector.run_sync()
        out.append(over_shares(api, db, everyone))
    return out


async def synced(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, dillon: str) -> BoxConnector:
    """The first sync, then dillon in the state named, if he was not from the start."""
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    if dillon == LEFT:
        deactivated(api, DILLON, keep=True)
        await connector.run_sync()
    elif dillon == REFUSED:
        api.refuse_as_user.add(DILLON)
    return connector


def renamed(api: FakeBoxApi, item_id: str, name: str, by: str | None = None) -> None:
    """Its owner, or somebody else, renames an item, and Box logs RENAME."""
    item = api.items[item_id]
    item["name"], owner = name, {"type": "user", "id": item["owner"], "login": mail(item["owner"])}
    api.add_event("RENAME", {"item_type": item["type"], "item_id": item_id, "item_name": name, "owned_by": owner,
                             "parent": {"type": "folder", "id": item["parent"] or "0"}},
                  created_by={"type": "user", "id": by, "login": mail(by)} if by else owner)


def dillons_state(dillon: str) -> dict[str, Any]:
    return {"dillon": "inactive", "keep": True} if dillon == KEPT else {"dillon": "active"}


class TestOutOfAFolderItsOwnerCannotBeAskedAbout:
    @pytest.mark.parametrize("dillon", [LEFT, REFUSED])
    @pytest.mark.parametrize("target", ["the top of his files", "a new folder of his", "a stored folder of his"])
    @pytest.mark.parametrize("what", ["file-p", "fold-plans"], ids=["a file", "a folder with a file in it"])
    async def test_what_leaves_a_shared_folder_leaves_its_readers(self, box_api, graph, checkpoints, what, target, dillon) -> None:
        """An admin takes plan.txt, or the folder it is in, out of Board, inside dillon's own files. carol reads Board, and
        plan.txt no more."""
        everyone = world(box_api, graph, dillon="active")
        if what == "fold-plans":
            box_api.add_folder("fold-plans", "Plans", DILLON, parent="fold-board")
        box_api.add_file("file-p", "plan.txt", DILLON, parent="fold-plans" if what == "fold-plans" else "fold-board")
        box_api.add_folder("fold-private", "Private", DILLON)
        connector = await synced(box_api, graph, checkpoints, dillon)
        assert {what, "file-p"} <= graph.readable(EMAIL[CAROL])
        if target == "the top of his files":
            box_api.items[what]["parent"] = "0"
        elif target == "a new folder of his":
            box_api.add_folder("fold-new", "New", DILLON)
            move_into(box_api, what, "fold-new")
        else:
            move_into(box_api, what, "fold-private")
        moved(box_api, what, ALICE)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    async def test_a_partners_file_that_leaves_the_folder_they_share_leaves_its_readers(self, box_api, graph, checkpoints) -> None:
        """A partner shares Deal with carol, and then moves terms.txt out of it, to the top of their own files."""
        everyone = world(box_api, graph)
        box_api.add_user("x-pat", "pat@partner.test", "Pat")
        box_api.external_users.add("x-pat")
        box_api.refuse_as_user.add("x-pat")
        box_api.add_folder("fold-deal", "Deal", "x-pat")
        box_api.add_file("file-t", "terms.txt", "x-pat", parent="fold-deal")
        box_api.collaborate("fold-deal", CAROL)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        assert "file-t" in graph.readable(EMAIL[CAROL])
        box_api.items["file-t"]["parent"] = "0"
        moved(box_api, "file-t", CAROL)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    @FOLDER_FIRST
    @pytest.mark.parametrize("dillon", [KEPT, LEFT, REFUSED])
    @pytest.mark.parametrize("target", ["the top of dillon's files", "a new folder of dillon's"])
    async def test_a_file_that_left_a_moved_folder_is_not_shown_to_the_folders_new_readers(
        self, box_api, graph, checkpoints, ids, dillon, target,
    ) -> None:
        """alice's Drafts, which nobody else reads, moves into Board, which carol reads; then a.txt leaves Drafts. carol may
        read Drafts, and never a.txt."""
        drafts, afile = ids
        everyone = world(box_api, graph, **dillons_state(dillon))
        box_api.add_folder(drafts, "Drafts", ALICE)
        box_api.add_file(afile, "a.txt", ALICE, parent=drafts)
        connector = await synced(box_api, graph, checkpoints, dillon)
        move_into(box_api, drafts, "fold-board")
        moved(box_api, drafts, ALICE)
        if target.startswith("the top"):
            box_api.items[afile]["parent"] = "0"
        else:
            box_api.add_folder("300", "Archive", DILLON)
            move_into(box_api, afile, "300")
        moved(box_api, afile, ALICE)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    @pytest.mark.parametrize("ids", [("fold-1", "fold-2"), ("fold-2", "fold-1")], ids=["outer first", "inner first"])
    @pytest.mark.parametrize("dillon", [KEPT, LEFT])
    async def test_a_folder_and_the_one_it_was_in_change_places(self, box_api, graph, checkpoints, ids, dillon) -> None:
        """dillon's Outer (carol reads it) holds Inner, with x.txt. Inner goes to the top, and Outer into it. carol reads
        Outer alone, and neither is stored under the other twice over."""
        outer, inner = ids
        everyone = world(box_api, graph, **dillons_state(dillon))
        box_api.add_folder(outer, "Outer", DILLON)
        box_api.add_folder(inner, "Inner", DILLON, parent=outer)
        box_api.add_file("file-x", "x.txt", DILLON, parent=inner)
        box_api.collaborate(outer, CAROL)
        connector = await synced(box_api, graph, checkpoints, dillon)
        box_api.items[inner]["parent"] = "0"
        moved(box_api, inner, ALICE)
        move_into(box_api, outer, inner)
        moved(box_api, outer, ALICE)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert (graph.records[inner].parent_external_record_id, graph.records[outer].parent_external_record_id) == (None, inner)

class TestWhoReadsAnItemDoesNotSayWhereItIs:
    @pytest.mark.parametrize("dillon", [REFUSED, LEFT, KEPT])
    @pytest.mark.parametrize("reader", [FRANK, CAROL, None], ids=["frank reads Drafts", "carol reads Drafts and Board", "nobody of its own"])
    async def test_what_is_under_a_moved_folder_leaves_the_old_drive_with_it(self, box_api, graph, checkpoints, dillon, reader) -> None:
        """alice's Drafts (a.txt, and Old with b.txt) moves into Board. alice and bob read nothing of it any more."""
        everyone = [*world(box_api, graph, **dillons_state(dillon)), FRANK]
        add(box_api, graph, FRANK)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.add_folder("fold-old", "Old", ALICE, parent="fold-sub")
        box_api.add_file("file-b", "b.txt", ALICE, parent="fold-old")
        if reader:
            box_api.collaborate("fold-sub", reader)
        connector = await synced(box_api, graph, checkpoints, dillon)
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", ALICE)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert under_shares(box_api, graph, [ALICE, BOB, CAROL, FRANK]) == {}

    @FOLDER_FIRST
    @pytest.mark.parametrize("dillon", [KEPT, LEFT, REFUSED])
    @pytest.mark.parametrize("between", ["a run between", "one run"])
    async def test_a_file_its_own_collaborator_reads_goes_on_with_its_new_folder(
        self, box_api, graph, checkpoints, between, ids, dillon,
    ) -> None:
        """plan.txt, in Q4 and shared with frank himself, moves into dillon's Shelf (carol reads it), and Shelf into hidden
        gil's folder. After the first move carol and frank read it; after the second, nobody does."""
        shelf, plan = ids
        everyone = [*world(box_api, graph, **dillons_state(dillon)), FRANK, GIL]
        add(box_api, graph, FRANK)
        add(box_api, graph, GIL, status="inactive")
        box_api.add_folder(shelf, "Shelf", DILLON)
        box_api.collaborate(shelf, CAROL)
        box_api.add_file(plan, "plan.txt", ALICE, parent="fold-q")
        box_api.collaborate(plan, FRANK)
        box_api.add_folder("fold-gil", "Gil's", GIL)
        connector = await synced(box_api, graph, checkpoints, dillon)
        move_into(box_api, plan, shelf)
        moved(box_api, plan, ALICE)
        if between == "a run between":
            await connector.run_sync()
            assert over_shares(box_api, graph, everyone) == {}
            assert {CAROL, FRANK} <= {u for u in everyone if plan in graph.readable(mail(u))}
        move_into(box_api, shelf, "fold-gil")
        moved(box_api, shelf, ALICE)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    @pytest.mark.parametrize("dillon", [KEPT, LEFT, REFUSED])
    @pytest.mark.parametrize("through", ["herself", "a group"])
    @pytest.mark.parametrize("own", [FRANK, BOB], ids=["its own collaborator is asked last", "its own collaborator is asked first"])
    async def test_who_reads_both_folders_keeps_a_file_shared_with_someone_else_too(
        self, box_api, graph, checkpoints, through, dillon, own,
    ) -> None:
        """carol reads Q4 and Shelf. plan.txt, shared with someone else himself, moves from one to the other: she reads it
        before and after, whoever is asked first."""
        shelf, plan = "100", "200"
        world(box_api, graph, **dillons_state(dillon))
        add(box_api, graph, FRANK)
        box_api.add_folder(shelf, "Shelf", DILLON)
        if through == "a group":
            box_api.resolves_groups = True
            box_api.add_group("g-1", "Team", (CAROL,))
        for folder in ("fold-q", shelf):
            box_api.collaborate(folder, "g-1", kind="group") if through == "a group" else box_api.collaborate(folder, CAROL)
        box_api.add_file(plan, "plan.txt", ALICE, parent="fold-q")
        box_api.collaborate(plan, own)
        connector = await synced(box_api, graph, checkpoints, dillon)
        move_into(box_api, plan, shelf)
        moved(box_api, plan, ALICE)
        assert plan in box_reads(box_api, CAROL)

        for _ in range(3):
            await connector.run_sync()
            assert plan in graph.readable(EMAIL[CAROL])

    @pytest.mark.parametrize("dillon", [KEPT, LEFT, REFUSED])
    @pytest.mark.parametrize("own", [FRANK, BOB, None], ids=["its own collaborator is asked last", "its own collaborator is asked first", "none of its own"])
    async def test_a_file_in_a_folder_not_stored_goes_where_someone_sees_it(self, box_api, graph, checkpoints, own, dillon) -> None:
        """carol reads Q4 and Board. plan.txt moves from Q4 into New, a folder made in Board since the last sync. carol sees it
        there through Board; someone it is shared with himself sees no folder. She keeps it, whoever is asked first."""
        everyone = [*world(box_api, graph, **dillons_state(dillon)), FRANK]
        add(box_api, graph, FRANK)
        box_api.collaborate("fold-q", CAROL)
        box_api.add_file("file-p", "plan.txt", ALICE, parent="fold-q")
        if own:
            box_api.collaborate("file-p", own)
        connector = await synced(box_api, graph, checkpoints, dillon)
        box_api.add_folder("fold-new", "New", DILLON, parent="fold-board")
        move_into(box_api, "file-p", "fold-new")
        moved(box_api, "file-p", ALICE)

        for _ in range(3):
            await connector.run_sync()
            assert over_shares(box_api, graph, everyone) == {}
            assert "file-p" in graph.readable(EMAIL[CAROL]) and (own is None or "file-p" in graph.readable(mail(own)))


    @pytest.mark.parametrize("met", ["its event", "a run that walks", "a full sync"])
    @pytest.mark.parametrize("what", ["file-top", "fold-top"], ids=["a file", "a folder with a file in it"])
    async def test_what_leaves_the_top_of_someones_files_leaves_them_though_its_new_owner_was_never_synced(
        self, box_api, graph, checkpoints, what, met,
    ) -> None:
        """carol, who edits Board, moves top.pdf, or Top with t.txt in it, there from alice's files. dillon had left before the
        first sync, so no drive of his is stored, and what is written of it names none."""
        everyone = world(box_api, graph, keep=True)
        box_api.add_file("file-top", "top.pdf", ALICE)
        box_api.add_folder("fold-top", "Top", ALICE)
        box_api.add_file("file-t", "t.txt", ALICE, parent="fold-top")
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, what, "fold-board")
        if met == "its event":
            moved(box_api, what, CAROL)
            await connector.run_sync()
        elif met == "a run that walks":
            checkpoints.sync_points.clear()
            await connector.run_sync()
        else:
            await platform_full_sync(connector, checkpoints, graph)

        assert over_shares(box_api, graph, everyone) == {} and under_shares(box_api, graph, everyone) == {}

    @pytest.mark.parametrize("dillon", [KEPT, LEFT])
    async def test_a_file_renamed_right_after_its_move_is_still_where_the_move_put_it(self, box_api, graph, checkpoints, dillon) -> None:
        everyone = world(box_api, graph, **dillons_state(dillon))
        connector = await synced(box_api, graph, checkpoints, dillon)
        move_into(box_api, "file-r", "fold-board")
        moved(box_api, "file-r", ALICE)
        renamed(box_api, "file-r", "report-v2.pdf")

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        assert under_shares(box_api, graph, everyone) == {}

    @pytest.mark.parametrize("dillon", [KEPT, LEFT])
    async def test_what_an_admin_moves_goes_where_the_move_put_it(self, box_api, graph, checkpoints, dillon) -> None:
        """frank, an admin with a share of his own on Drafts, moves it from Q4 into Board in the admin console. He cannot open
        Board, so where he reads it says nothing; carol, who reads Board, reads it there."""
        everyone = [*world(box_api, graph, **dillons_state(dillon)), FRANK]
        add(box_api, graph, FRANK)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.collaborate("fold-sub", FRANK)
        connector = await synced(box_api, graph, checkpoints, dillon)
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", FRANK)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert under_shares(box_api, graph, everyone) == {}

    async def test_a_move_the_graph_cut_short_is_finished_by_the_next_run(self, box_api, graph, checkpoints, monkeypatch) -> None:
        """Drafts moves into Board, which carol edits, of dillon, who has left. The graph fails once Drafts is written there,
        before a.txt in it is written again."""
        everyone = world(box_api, graph, dillon="active")
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        connector = await synced(box_api, graph, checkpoints, LEFT)
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", ALICE)
        write, written = graph.on_new_records, []

        async def cut_short(records: list) -> None:
            written.extend(record.external_record_id for record, _ in records)
            if written.count("file-a") == 2:
                raise RuntimeError("the graph is gone")
            await write(records)

        monkeypatch.setattr(graph, "on_new_records", cut_short)

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        assert under_shares(box_api, graph, everyone) == {} and written.count("file-a") == 4


    async def test_nothing_is_settled_while_box_refuses_the_app(self, box_api, graph, checkpoints) -> None:
        """plan.txt moves from Q4 into New, a folder made in Board since the last sync. carol reads both. Box begins to refuse the
        app when it is asked as her: she keeps the file, and is asked again once Box answers."""
        everyone = world(box_api, graph, keep=True)
        box_api.collaborate("fold-q", CAROL)
        box_api.add_file("file-p", "plan.txt", ALICE, parent="fold-q")
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-new", "New", DILLON, parent="fold-board")
        move_into(box_api, "file-p", "fold-new")
        moved(box_api, "file-p", ALICE)
        box_api.refuse_content("insufficient_scope", as_user=CAROL)
        with suppress(Exception):
            await connector.run_sync()
        assert connector._app_refused and "file-p" in graph.readable(EMAIL[CAROL])
        box_api.allow_content()

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        assert "file-p" in graph.readable(EMAIL[CAROL])


    @pytest.mark.parametrize("run", ["a run that lists again", "a full sync"])
    async def test_what_goes_into_a_new_folder_there_is_read_through_it(self, box_api, graph, checkpoints, run) -> None:
        """alice's Drafts, which carol reads, goes into a folder of kept dillon's that nobody sees. It names his drive from then on, and so
        does a.txt in it. Then a.txt goes into a new folder in Drafts, and only a run that lists everything meets that."""
        everyone = world(box_api, graph, keep=True)
        box_api.add_folder("fold-sub", "Drafts", ALICE)
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.collaborate("fold-sub", CAROL)
        box_api.add_folder("fold-private", "Private", DILLON)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, "fold-sub", "fold-private")
        moved(box_api, "fold-sub", ALICE)
        await connector.run_sync()
        assert graph.records["file-a"].external_record_group_id == DILLON
        box_api.add_folder("fold-in", "New", DILLON, parent="fold-sub")
        box_api.items["file-a"]["parent"] = "fold-in"

        if run == "a full sync":
            await platform_full_sync(connector, checkpoints, graph)
        else:
            checkpoints.sync_points.clear()
            await connector.run_sync()

        assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone)
        assert "file-a" in graph.readable(EMAIL[CAROL])


class TestAChangeBySomebodyWhoSeesNoFolder:
    """The app cannot act as the owner of Deal, which bob and carol read. terms.txt and Annex, in it, are shared with frank too, one by one:
    he sees no folder above them, so where he sees them says nothing. bob and gil read Other, of the same owner, and nobody Private."""

    @staticmethod
    async def deal(
        api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, owner: str = LEFT,
    ) -> tuple[BoxConnector, list[str]]:
        everyone = [*world(api, db, dillon="active"), FRANK, GIL]
        for user in (FRANK, GIL):
            add(api, db, user)
        who = DILLON
        if owner == "a partner":
            who = "x-pat"
            api.add_user(who, "pat@partner.test", "Pat")
            api.external_users.add(who)
            api.refuse_as_user.add(who)
        for folder, name, parent in (
            ("fold-deal", "Deal", "0"), ("fold-annex", "Annex", "fold-deal"), ("fold-other", "Other", "0"), ("fold-private", "Private", "0"),
        ):
            api.add_folder(folder, name, who, parent=parent)
        api.add_file("file-t", "terms.txt", who, parent="fold-deal")
        api.add_file("file-a", "a.txt", who, parent="fold-annex")
        for item, reader in (("fold-deal", BOB), ("fold-deal", CAROL), ("fold-other", BOB), ("fold-other", GIL), ("file-t", FRANK), ("fold-annex", FRANK)):
            api.collaborate(item, reader, role="editor")
        return await synced(api, db, checkpoints, owner), everyone

    @pytest.mark.parametrize("item", ["file-t", "fold-annex"], ids=["a file", "a folder with a file in it"])
    @pytest.mark.parametrize("change", ["frank renames it", "gil accepts a share of it"])
    @pytest.mark.parametrize("owner", ["a partner", LEFT])
    async def test_it_stays_for_who_reads_its_folder(self, box_api, graph, checkpoints, owner, change, item) -> None:
        connector, everyone = await self.deal(box_api, graph, checkpoints, owner)
        stored, before = graph.records["file-a"].path, len(box_api.requests)
        if change == "frank renames it":
            renamed(box_api, item, "new.txt", by=FRANK)
        else:
            box_api.collaborate(item, GIL)
            collab_event(box_api, "COLLABORATION_ACCEPT", item, user=GIL)
            box_api.events[-1]["created_by"] = {"type": "user", "id": GIL, "login": mail(GIL)}

        for _ in range(2):
            await connector.run_sync()
            assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone)
        assert marks(checkpoints) == {}
        # One who reads Deal is asked, and nothing in Annex is written anew.
        path = f"/2.0/{'files' if item == 'file-t' else 'folders'}/{item}"
        asked = [r.as_user for r in box_api.requests[before:] if r.path == path and r.as_user != "x-pat"]
        assert asked == [FRANK if change == "frank renames it" else GIL, BOB]
        assert change == "frank renames it" or graph.records["file-a"].path == stored

    @pytest.mark.parametrize("to", ["fold-private", "fold-other"], ids=["where nobody else sees it", "into a folder one of them reads too"])
    @pytest.mark.parametrize("item", ["file-t", "fold-annex"], ids=["a file", "a folder with a file in it"])
    @pytest.mark.parametrize("owner", ["a partner", LEFT])
    async def test_it_leaves_them_with_the_next_change_when_its_owner_moved_it_and_box_logged_nothing(
        self, box_api, graph, checkpoints, owner, item, to,
    ) -> None:
        connector, everyone = await self.deal(box_api, graph, checkpoints, owner)
        move_into(box_api, item, to)
        renamed(box_api, item, "new.txt", by=FRANK)

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        assert under_shares(box_api, graph, everyone) == {}

    @pytest.mark.parametrize("new", [GIL, FRANK], ids=["who has left too", "who is there"])
    async def test_what_an_admin_makes_somebody_elses_keeps_its_content(self, box_api, graph, checkpoints, new) -> None:
        """dillon has left. An admin makes his Deal, with all in it, gil's or frank's. Staged here as a change of role without a move."""
        connector, everyone = await self.deal(box_api, graph, checkpoints)
        if new == GIL:
            deactivated(box_api, GIL, keep=True)
            await connector.run_sync()
        for item in ("fold-deal", "fold-annex", "file-t", "file-a"):
            box_api.items[item]["owner"] = new
        collab_event(box_api, "COLLABORATION_ROLE_CHANGE", "fold-deal", user=new, role="Owner")

        for _ in range(2):
            await connector.run_sync()
            assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone)

    async def test_who_has_a_share_many_folders_above_it_is_asked_too(self, box_api, graph, checkpoints) -> None:
        """deep.txt lies twelve folders down in Deal, until its owner takes it out, and Box logs nothing."""
        connector, everyone = await self.deal(box_api, graph, checkpoints)
        parent = "fold-deal"
        for n in range(12):
            box_api.add_folder(f"fold-{n}", f"Level {n}", DILLON, parent=parent)
            parent = f"fold-{n}"
        box_api.add_file("file-deep", "deep.txt", DILLON, parent=parent)
        box_api.collaborate("file-deep", FRANK, role="editor")
        checkpoints.sync_points.clear()                                                     # a run that walks, and stores that
        await connector.run_sync()
        assert "file-deep" in graph.readable(EMAIL[BOB]) & graph.readable(EMAIL[CAROL])
        move_into(box_api, "file-deep", "fold-private")
        renamed(box_api, "file-deep", "new.txt", by=FRANK)

        assert await extra_after(connector, box_api, graph, everyone, 1) == [{}]
        assert under_shares(box_api, graph, everyone) == {}

    async def test_somebody_who_lost_the_folder_does_not_speak_for_the_others(self, box_api, graph, checkpoints) -> None:
        """The partner takes bob, who is asked first, off Deal, which Box's log does not say either."""
        connector, everyone = await self.deal(box_api, graph, checkpoints, "a partner")
        box_api.collaborations["fold-deal"] = [c for c in box_api.collaborations["fold-deal"] if c["accessible_by"]["id"] != BOB]
        renamed(box_api, "file-t", "new.txt", by=FRANK)

        await connector.run_sync()

        assert "file-t" in graph.readable(EMAIL[CAROL]) and under_shares(box_api, graph, everyone) == {}

    @pytest.mark.parametrize("fails", ["Box", "the graph"])
    async def test_while_nobody_can_say_it_stays_and_is_asked_about_again(self, box_api, graph, checkpoints, monkeypatch, fails) -> None:
        """Its owner took terms.txt out of Deal, and Box logged nothing. frank's new name for it is stored all the same."""
        connector, everyone = await self.deal(box_api, graph, checkpoints)
        move_into(box_api, "file-t", "fold-private")
        renamed(box_api, "file-t", "new.txt", by=FRANK)
        readers = graph.get_users_with_permission_to_node
        if fails == "Box":
            box_api.fail("GET", "/2.0/files/file-t", 503, times=10**6, as_user=CAROL)
        else:
            monkeypatch.setattr(graph, "get_users_with_permission_to_node", AsyncMock(side_effect=RuntimeError("the graph is away")))

        await connector.run_sync()

        assert set(marks(checkpoints)) == {"file-t"} and graph.records["file-t"].record_name == "new.txt"
        assert "file-t" in graph.readable(EMAIL[CAROL])
        box_api.faults.clear()
        monkeypatch.setattr(graph, "get_users_with_permission_to_node", readers)
        await connector.run_sync()
        assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone) and marks(checkpoints) == {}

    @pytest.mark.parametrize("refused", ["both who read it", "both, and frank was a third", "the app, as the second is asked"])
    async def test_it_stays_when_box_lets_the_app_ask_nobody(self, box_api, graph, checkpoints, refused) -> None:
        """frank, who has lost Deal without Box logging it, does not speak for bob and carol either."""
        connector, everyone = await self.deal(box_api, graph, checkpoints, "a partner")
        if refused == "both, and frank was a third":
            box_api.collaborate("fold-deal", FRANK)
            checkpoints.sync_points.clear()                                                 # a run that walks, and stores that
            await connector.run_sync()
            box_api.collaborations["fold-deal"].pop()
        if refused.startswith("both"):
            box_api.refuse_as_user.update({BOB, CAROL})
        else:
            box_api.collaborations["fold-deal"] = [c for c in box_api.collaborations["fold-deal"] if c["accessible_by"]["id"] != BOB]
            box_api.flip("/2.0/files/file-t", CAROL, lambda: box_api.refuse_content("insufficient_scope"))
        renamed(box_api, "file-t", "new.txt", by=FRANK)

        with suppress(Exception):
            await connector.run_sync()

        box_api.allow_content()
        box_api.refuse_as_user.difference_update({BOB, CAROL})
        for _ in range(2):
            await connector.run_sync()
            assert under_shares(box_api, graph, everyone) == {}

    async def test_nobody_else_is_asked_about_what_an_active_colleague_owns(self, box_api, graph, checkpoints) -> None:
        """Box refuses to let the app act as dillon, who is active: every move of his is in Box's log, so what is stored holds."""
        connector, everyone = await self.deal(box_api, graph, checkpoints, REFUSED)
        renamed(box_api, "file-t", "new.txt", by=FRANK)
        before = len(box_api.requests)

        await connector.run_sync()

        assert [r for r in box_api.requests[before:] if r.path == "/2.0/files/file-t" and r.as_user in (BOB, CAROL)] == []
        assert under_shares(box_api, graph, everyone) == {}

    async def test_a_folder_box_did_not_list_is_read_where_it_is_once_it_does(self, box_api, graph, checkpoints) -> None:
        """A policy keeps Annex from the app for some hours, and frank renames it meanwhile. It is read again as him when it opens."""
        connector, everyone = await self.deal(box_api, graph, checkpoints)
        box_api.fail("GET", "/2.0/folders/fold-annex/items", 403, times=10**6, code="forbidden_by_policy")
        checkpoints.sync_points.clear()                                                     # a run that walks, and notes that
        await connector.run_sync()
        renamed(box_api, "fold-annex", "Annex, 2", by=FRANK)
        await connector.run_sync()
        assert marks(checkpoints)
        box_api.faults.clear()
        box_api.add_file("file-b", "b.txt", box_api.items["fold-annex"]["owner"], parent="fold-annex")

        for _ in range(4):
            await connector.run_sync()

        assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone) and marks(checkpoints) == {}

    @pytest.mark.parametrize("owner", ["a partner", LEFT])
    async def test_a_change_that_waited_leaves_it_where_a_full_sync_found_it(self, box_api, graph, checkpoints, owner) -> None:
        """Its owner took terms.txt into Other, and Box logged nothing. Box fails as frank renames it, and an admin's full sync runs next."""
        connector, everyone = await self.deal(box_api, graph, checkpoints, owner)
        move_into(box_api, "file-t", "fold-other")
        renamed(box_api, "file-t", "new.txt", by=FRANK)
        box_api.fail("GET", "/2.0/files/file-t/collaborations", 503, times=10**6)
        await connector.run_sync()
        assert set(marks(checkpoints)) == {"file-t"}
        box_api.faults.clear()

        await platform_full_sync(connector, checkpoints, graph)

        assert connector.full_sync_coverage().complete
        assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone)


class TestAGrantGoesOnlyWhenEveryoneWasAsked:
    async def test_a_file_already_gone_from_the_folder_its_move_names_is_not_shown_to_that_folders_readers(
        self, box_api, graph, checkpoints,
    ) -> None:
        """report.pdf moves from Q4 into erin's folder, which carol reads, and on into hidden dillon's Board, of which nothing is
        read yet. erin does not find it any more, so carol, who never had it, is not given it."""
        everyone = [*world(box_api, graph), ERIN]
        add(box_api, graph, ERIN)
        box_api.add_folder("fold-erin", "Erin's", ERIN)
        box_api.collaborate("fold-erin", CAROL)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, "file-r", "fold-erin")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "file-r", "fold-board")

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]

    @pytest.mark.parametrize("dillon", [KEPT, LEFT])
    async def test_what_moved_into_his_folder_is_hidden_with_the_rest_of_it(self, box_api, graph, checkpoints, dillon) -> None:
        """Drafts moves into Board while dillon's content is kept available, so frank still reads a.txt in it, which is shared with
        him. Then Box hides dillon's content, with no event."""
        everyone = [*world(box_api, graph, **dillons_state(dillon)), FRANK]
        add(box_api, graph, FRANK)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.collaborate("file-a", FRANK)
        connector = await synced(box_api, graph, checkpoints, dillon)
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", ALICE)
        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}] and "file-a" in graph.readable(mail(FRANK))
        box_api.set_status(DILLON, "inactive", keep_available=False)

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]

    @pytest.mark.parametrize("ids", [("fold-1", "fold-2"), ("fold-2", "fold-1")], ids=["the moved folder first", "its new folder first"])
    @pytest.mark.parametrize("last", ["gil, active", "dillon, kept", "erin and gil outside PipesHub"])
    async def test_what_is_in_a_folder_moved_twice_keeps_its_own_collaborator(self, box_api, graph, checkpoints, ids, last) -> None:
        """frank collaborates on a.txt in Drafts. Drafts moves into erin's In, and In on into gil's folder or kept dillon's
        Board, before one run. He still reads a.txt, and gil all of it."""
        drafts, inner = ids
        everyone = [*world(box_api, graph, keep=True), FRANK, ERIN, GIL]
        add(box_api, graph, FRANK)
        for user in (ERIN, GIL):
            add(box_api, graph, user, pipeshub="outside" not in last)
        box_api.add_folder(drafts, "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent=drafts)
        box_api.collaborate("file-a", FRANK)
        box_api.add_folder(inner, "In", ERIN)
        box_api.add_folder("fold-gil", "Gil's", GIL)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, drafts, inner)
        moved(box_api, drafts, ALICE)
        move_into(box_api, inner, "fold-board" if last.startswith("dillon") else "fold-gil")
        moved(box_api, inner, ERIN)

        for _ in range(3):
            await connector.run_sync()
            assert over_shares(box_api, graph, everyone) == {} and "file-a" in graph.readable(mail(FRANK))
        assert under_shares(box_api, graph, [u for u in everyone if mail(u) in graph.active_emails]) == {}

    @pytest.mark.parametrize("fault", [False, True], ids=["", "Box fails once to say who works on a.txt"])
    async def test_what_leaves_a_hidden_owners_folder_again_is_given_back_to_its_own_collaborator(
        self, box_api, graph, checkpoints, fault,
    ) -> None:
        """Drafts moves into hidden dillon's Board, where Box shows it to nobody, and after a run on into erin's folder. frank
        collaborates on a.txt in it, and Box shows it to him again."""
        everyone = [*world(box_api, graph), FRANK, ERIN]
        for user in (FRANK, ERIN):
            add(box_api, graph, user)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.collaborate("file-a", FRANK)
        box_api.add_folder("fold-erin", "Erin's", ERIN)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", ALICE)
        assert await extra_after(connector, box_api, graph, everyone, 1) == [{}] and "file-a" not in graph.readable(mail(FRANK))
        move_into(box_api, "fold-sub", "fold-erin")
        moved(box_api, "fold-sub", ERIN)
        if fault:
            box_api.fail("GET", "/2.0/files/file-a/collaborations", 503, times=1000)
            assert await extra_after(connector, box_api, graph, everyone, 1) == [{}]
            box_api.faults.clear()

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        assert under_shares(box_api, graph, everyone) == {} and "file-a" in graph.readable(mail(FRANK))

    @pytest.mark.parametrize("out_of", ["hidden dillon's Board", "alice's Q4"])
    async def test_what_box_never_answers_for_does_not_have_the_whole_folder_read_again_in_every_run(
        self, box_api, graph, checkpoints, out_of,
    ) -> None:
        """Drafts, with ten files in it that frank works on, goes to erin, out of a folder Box shows to nobody or one of an active
        colleague. Box never says who works on one of them. He has the others at once, and this one once Box says so."""
        everyone = [*world(box_api, graph), FRANK, ERIN]
        for user in (FRANK, ERIN):
            add(box_api, graph, user)
        files = {f"file-{n}" for n in range(10)}
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        for name in sorted(files):
            box_api.add_file(name, f"{name}.txt", ALICE, parent="fold-sub")
            box_api.collaborate(name, FRANK)
        box_api.add_folder("fold-erin", "Erin's", ERIN)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        hidden = out_of.startswith("hidden")
        if hidden:
            move_into(box_api, "fold-sub", "fold-board")
            moved(box_api, "fold-sub", ALICE)
            await connector.run_sync()
            assert not files & graph.readable(mail(FRANK))
        move_into(box_api, "fold-sub", "fold-erin")
        moved(box_api, "fold-sub", ALICE)
        box_api.fail("GET", "/2.0/files/file-7/collaborations", 503, times=10**6)

        asked, before = [], len(box_api.requests)
        for _ in range(48):
            await connector.run_sync()
            asked.append(len({r.path for r in box_api.requests[before:] if r.path.endswith("/collaborations") and "/files/" in r.path}))
            before = len(box_api.requests)
            assert over_shares(box_api, graph, everyone) == {}
        assert files & graph.readable(mail(FRANK)) == files - ({"file-7"} if hidden else set())
        assert asked[0] == (10 if hidden else 0) and sum(asked[1:]) <= (10 if hidden else 0), "that one, and less and less often"
        box_api.faults.clear()
        for _ in range(33):
            await connector.run_sync()
        assert under_shares(box_api, graph, everyone) == {} and marks(checkpoints) == {}

    @staticmethod
    async def on_its_way_out_of_the_board(
        box_api: FakeBoxApi, graph: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
    ) -> tuple[BoxConnector, list[str], set[str]]:
        """Drafts, with four files in it that frank works on, went into hidden dillon's Board, and goes on to erin."""
        everyone = [*world(box_api, graph), FRANK, ERIN]
        for user in (FRANK, ERIN):
            add(box_api, graph, user)
        files = {f"file-{n}" for n in range(4)}
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        for name in sorted(files):
            box_api.add_file(name, f"{name}.txt", ALICE, parent="fold-sub")
            box_api.collaborate(name, FRANK)
        box_api.add_folder("fold-erin", "Erin's", ERIN)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        for folder in ("fold-board", "fold-erin"):
            move_into(box_api, "fold-sub", folder)
            moved(box_api, "fold-sub", ALICE)
            if folder == "fold-board":
                await connector.run_sync()
        return connector, everyone, files

    async def test_a_file_whose_shares_box_will_not_show_is_asked_about_once(self, box_api, graph, checkpoints) -> None:
        """Box refuses for good to say who works on one of the files."""
        connector, everyone, files = await self.on_its_way_out_of_the_board(box_api, graph, checkpoints)
        box_api.fail("GET", "/2.0/files/file-2/collaborations", 403, times=10**6, code="forbidden_by_policy")
        before = len(box_api.requests)

        for _ in range(3):
            await connector.run_sync()

        asked = [r.path for r in box_api.requests[before:] if r.path.endswith("/collaborations") and "/files/" in r.path]
        assert sorted(asked) == [f"/2.0/files/{name}/collaborations" for name in sorted(files)]
        assert files & graph.readable(mail(FRANK)) == files - {"file-2"} and marks(checkpoints) == {}
        assert over_shares(box_api, graph, everyone) == {}

    async def test_a_file_the_graph_left_out_of_a_hand_over_is_read_by_the_next_run(self, box_api, graph, checkpoints, monkeypatch) -> None:
        """The graph fails once, over one of the files. Drafts goes to erin without it. The next run reads who works on that one, and on no
        other."""
        connector, everyone, files = await self.on_its_way_out_of_the_board(box_api, graph, checkpoints)
        look, fails = graph.get_record_by_external_id, [True]

        async def away_once(connector_id: str, external_id: str, **asked: Any) -> Any:  # noqa: ANN401
            if external_id == "file-2" and not asked.get("raise_on_error") and fails:
                fails.clear()
                raise RuntimeError("the graph is away")
            return await look(connector_id, external_id, **asked)

        monkeypatch.setattr(graph, "get_record_by_external_id", away_once)
        await connector.run_sync()
        assert files & graph.readable(mail(FRANK)) == files - {"file-2"} and not fails
        before = len(box_api.requests)

        await connector.run_sync()

        assert {r.path for r in box_api.requests[before:] if r.path.endswith("/collaborations") and "/files/" in r.path} == {"/2.0/files/file-2/collaborations"}
        assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone)

    async def test_what_came_in_after_its_owner_left_is_given_back_with_the_rest(self, box_api, graph, checkpoints) -> None:
        """frank works on a.txt in dillon's Drafts, and on b.txt, which carol puts there once dillon is away: it names no drive. Box hides
        dillon's content, and an admin gives Drafts to erin."""
        everyone = [*world(box_api, graph, dillon="active"), FRANK, ERIN]
        for user in (FRANK, ERIN):
            add(box_api, graph, user)
        box_api.add_folder("fold-sub", "Drafts", DILLON, parent="fold-board")
        box_api.add_file("file-a", "a.txt", DILLON, parent="fold-sub")
        box_api.collaborate("file-a", FRANK)
        box_api.add_folder("fold-erin", "Erin's", ERIN)
        connector = await synced(box_api, graph, checkpoints, LEFT)
        box_api.add_file("file-b", "b.txt", DILLON, parent="fold-sub")
        box_api.collaborate("file-b", FRANK)
        box_api.add_event("UPLOAD", {"item_type": "file", "item_id": "file-b", "item_name": "b.txt", "parent": {"id": "fold-sub"},
                                     "owned_by": {"type": "user", "id": DILLON}}, created_by={"type": "user", "id": CAROL})
        await connector.run_sync()
        assert {"file-a", "file-b"} <= graph.readable(mail(FRANK)) and graph.records["file-b"].external_record_group_id is None
        deactivated(box_api, DILLON, keep=False)
        await connector.run_sync()
        assert over_shares(box_api, graph, everyone) == {} and not {"file-a", "file-b"} & graph.readable(mail(FRANK))
        move_into(box_api, "fold-sub", "fold-erin")
        moved(box_api, "fold-sub", ALICE)

        await connector.run_sync()

        assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone)

    @pytest.mark.parametrize("last", ["dillon, kept", "dillon, kept, and frank cannot be asked", "dillon, hidden"])
    async def test_what_is_in_a_folder_moved_on_through_a_new_one_is_asked_about(self, box_api, graph, checkpoints, last) -> None:
        """Drafts moves into a folder erin made since the last sync, and that one into Board, so nothing stored says where
        Drafts is. frank reads a.txt in it while dillon's content is kept, and nobody while it is hidden."""
        kept = "kept" in last
        everyone = [*world(box_api, graph, keep=kept), FRANK, ERIN]
        add(box_api, graph, FRANK)
        add(box_api, graph, ERIN)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.collaborate("file-a", FRANK)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-new", "New", ERIN)
        move_into(box_api, "fold-sub", "fold-new")
        moved(box_api, "fold-sub", ALICE)
        move_into(box_api, "fold-new", "fold-board")
        moved(box_api, "fold-new", ERIN)
        if last.endswith("asked"):
            box_api.refuse_content("terms_of_service_required", 400, as_user=FRANK)

        for _ in range(3):
            await connector.run_sync()
            assert over_shares(box_api, graph, everyone) == {}
            assert ("file-a" in graph.readable(mail(FRANK))) is kept

    async def test_the_readers_of_the_old_folder_are_not_asked_about_each_file_in_one_that_moved_on(
        self, box_api, graph, checkpoints,
    ) -> None:
        """Drafts, with 12 files, moves from Q4, which 12 people read, into erin's new folder, and that one into hidden dillon's
        Board. Each of them is asked about Drafts, and only frank, who holds one of the files himself, about a file."""
        crowd = [f"u-{n}" for n in range(12)]
        everyone = [*world(box_api, graph), ERIN, FRANK, *crowd]
        for user in (ERIN, FRANK, *crowd):
            add(box_api, graph, user)
        for user in crowd:
            box_api.collaborate("fold-q", user)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        for n in range(12):
            box_api.add_file(f"file-{n}", f"{n}.txt", ALICE, parent="fold-sub")
        box_api.collaborate("file-0", FRANK)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-new", "New", ERIN)
        move_into(box_api, "fold-sub", "fold-new")
        moved(box_api, "fold-sub", ALICE)
        move_into(box_api, "fold-new", "fold-board")
        moved(box_api, "fold-new", ERIN)
        before = len(box_api.requests)

        assert await extra_after(connector, box_api, graph, everyone, 1) == [{}]

        asked = [r for r in box_api.requests[before:] if r.path.startswith("/2.0/files/")]
        assert [(r.path, r.as_user) for r in asked] == [("/2.0/files/file-0", FRANK)]

    async def test_no_more_are_asked_about_a_move_into_a_stored_folder_than_in_a_clean_up(self, box_api, graph, checkpoints) -> None:
        """report.pdf moves from Q4, which 14 people read, into kept dillon's Board. No grant is taken for what they answer."""
        crowd = [f"u-{n}" for n in range(14)]
        everyone = [*world(box_api, graph, keep=True), *crowd]
        for user in crowd:
            add(box_api, graph, user)
            box_api.collaborate("fold-q", user)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, "file-r", "fold-board")
        moved(box_api, "file-r", ALICE)
        before = len(box_api.requests)

        assert await extra_after(connector, box_api, graph, everyone, 1) == [{}]

        assert len({r.as_user for r in box_api.requests[before:] if r.path == "/2.0/files/file-r"}) <= SWEEP_GRANTEES + 1

    async def test_the_eleventh_collaborator_of_a_file_that_moved_on_is_asked_too(self, box_api, graph, checkpoints) -> None:
        crowd = [f"u-{n}" for n in range(10)]
        everyone = [*world(box_api, graph, keep=True), *crowd, ZED, ERIN]
        for user in (*crowd, ZED, ERIN):
            add(box_api, graph, user)
        for user in crowd:
            box_api.collaborate("fold-q", user)
            box_api.collaborate("file-r", user)
        box_api.collaborate("file-r", ZED)
        box_api.add_folder("fold-erin", "Erin's", ERIN)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.collaborations["file-r"] = [c for c in box_api.collaborations["file-r"] if c["accessible_by"]["id"] == ZED]
        move_into(box_api, "file-r", "fold-erin")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "fold-erin", "fold-contracts")
        moved(box_api, "fold-erin", ERIN)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert "file-r" in graph.readable(mail(ZED))

    @pytest.mark.parametrize("alice_after", ["kept", "active"])
    async def test_a_file_that_comes_back_through_a_new_folder_keeps_the_old_folders_readers(
        self, box_api, graph, checkpoints, alice_after,
    ) -> None:
        """report.pdf leaves Q4 for erin's new folder X, and X moves into Q4; alice may leave too, all before one run. bob
        reads it through Q4 before and after."""
        everyone = [*world(box_api, graph), ERIN]
        add(box_api, graph, ERIN)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-x", "X", ERIN)
        move_into(box_api, "file-r", "fold-x")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "fold-x", "fold-q")
        moved(box_api, "fold-x", ERIN)
        if alice_after == "kept":
            deactivated(box_api, ALICE, keep=True)

        for _ in range(3):
            await connector.run_sync()
            assert over_shares(box_api, graph, everyone) == {} and "file-r" in graph.readable(EMAIL[BOB])

    @pytest.mark.parametrize("fault", [503, 429, "Box refuses frank", "a hundred others are asked first"])
    async def test_a_collaborator_who_could_not_be_asked_keeps_it_until_he_is(
        self, box_api, graph, checkpoints, monkeypatch, fault,
    ) -> None:
        """report.pdf, shared with frank, moves into carol's folder, and that one into hidden dillon's Board. frank cannot be
        asked in that run: alice and bob lose it in it, and frank in the next, when he can."""
        everyone = [*world(box_api, graph), FRANK]
        add(box_api, graph, FRANK)
        box_api.collaborate("file-r", FRANK)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-carol", "Carol's", CAROL)
        move_into(box_api, "file-r", "fold-carol")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "fold-carol", "fold-board")
        moved(box_api, "fold-carol", CAROL)
        limit = "app.connectors.sources.box.connector.MOVED_GRANTEES"
        if fault == "Box refuses frank":
            box_api.refuse_content("terms_of_service_required", 400, as_user=FRANK)
        elif fault == "a hundred others are asked first":
            monkeypatch.setattr(limit, 0)
        else:
            box_api.fail("GET", "/2.0/files/file-r", fault, times=1000, as_user=FRANK, headers={"Retry-After": "1"})

        await connector.run_sync()

        assert over_shares(box_api, graph, everyone) == {FRANK: {"file-r"}} and "file-r" in marks(checkpoints)
        box_api.faults.clear()
        box_api.allow_content()
        monkeypatch.setattr(limit, 100)
        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]

    async def test_who_reads_it_keeps_it_though_box_does_not_list_its_collaborators_to_him(self, box_api, graph, checkpoints) -> None:
        """report.pdf, shared with frank, moves into a new folder of dillon's. frank opens it there; its collaborators are closed."""
        everyone = [*world(box_api, graph, keep=True), FRANK]
        add(box_api, graph, FRANK)
        box_api.collaborate("file-r", FRANK)
        box_api.add_folder("fold-erin", "Erin's", ALICE)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-new", "New", ALICE)
        move_into(box_api, "file-r", "fold-new")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "fold-new", "fold-contracts")
        moved(box_api, "fold-new", ALICE)
        box_api.fail("GET", "/2.0/files/file-r/collaborations", 403, times=1000, as_user=FRANK, code="forbidden_by_policy")

        for _ in range(3):
            await connector.run_sync()
            assert set(over_shares(box_api, graph, everyone)) == set() and "file-r" in graph.readable(mail(FRANK))

    @pytest.mark.parametrize("hours", [1, 7])
    async def test_who_reads_it_through_a_folder_is_asked_again_however_long_box_fails(self, box_api, graph, checkpoints, hours) -> None:
        """report.pdf moves from Q4 into erin's new folder, and that one into Board. carol reads Q4 and Board, so she reads it
        before and after. Box fails for some hours when asked as her."""
        everyone = [*world(box_api, graph, keep=True), ERIN]
        add(box_api, graph, ERIN)
        box_api.collaborate("fold-q", CAROL)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-new", "New", ERIN)
        move_into(box_api, "file-r", "fold-new")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "fold-new", "fold-board")
        moved(box_api, "fold-new", ERIN)
        box_api.fail("GET", "/2.0/files/file-r", 503, times=1000, as_user=CAROL)
        for _ in range(hours):
            await connector.run_sync()
        box_api.faults.clear()

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        assert "file-r" in graph.readable(EMAIL[CAROL])


    async def test_so_does_the_run_in_which_an_owner_comes_back(self, box_api, graph, checkpoints, monkeypatch) -> None:
        """Five files of dillon's, each shared with frank and hal, went into hidden gil's folder unseen while dillon was away."""
        for module in (box_connector, events):
            monkeypatch.setattr(module, "MOVED_ASKS_PER_RUN", 4)
        everyone = [*world(box_api, graph, dillon="active"), FRANK, GIL, HAL]
        for user in (FRANK, HAL):
            add(box_api, graph, user)
        add(box_api, graph, GIL, status="inactive")
        box_api.add_folder("fold-gil", "Gil's", GIL)
        files = [f"file-{n}" for n in range(5)]
        for name in files:
            box_api.add_file(name, f"{name}.txt", DILLON, parent="fold-board")
            for user in (FRANK, HAL):
                box_api.collaborate(name, user)
        connector = await synced(box_api, graph, checkpoints, LEFT)
        for name in files:
            move_into(box_api, name, "fold-gil")
        reactivated(box_api, DILLON)
        left = []

        for _ in range(12):
            before = len(box_api.requests)
            await connector.run_sync()
            asked = [r for r in box_api.requests[before:] if r.path.startswith("/2.0/files/file-") and r.as_user != DILLON]
            over = over_shares(box_api, graph, everyone)
            assert len(asked) <= 4 and set(over) <= {FRANK, HAL}
            left.append(len(over.get(FRANK, ())))

        assert 0 < left[0] < 5 and left == sorted(left, reverse=True) and left[-1] == 0 and marks(checkpoints) == {}

    async def test_a_run_asks_so_many_and_the_next_ones_go_on(self, box_api, graph, checkpoints, monkeypatch) -> None:
        """Eight files, each shared with frank too, move one by one out of Q4, which 4 people read, into erin's new folder, and that one
        into hidden dillon's Board. A run asks 5 times, enough for one of them. Everyone loses all of them in the first run, but frank,
        who keeps each until its turn. No card says that the changes could not be applied, however long one waits."""
        for module in (box_connector, events):
            monkeypatch.setattr(module, "MOVED_ASKS_PER_RUN", 5)
        crowd = [f"u-{n}" for n in range(3)]
        everyone = [*world(box_api, graph), ERIN, FRANK, *crowd]
        for user in (ERIN, FRANK, *crowd):
            add(box_api, graph, user)
        for user in crowd:
            box_api.collaborate("fold-q", user)
        files = [f"file-{n}" for n in range(8)]
        for name in files:
            box_api.add_file(name, f"{name}.txt", ALICE, parent="fold-q")
            box_api.collaborate(name, FRANK)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-new", "New", ERIN)
        for name in files:
            move_into(box_api, name, "fold-new")
            moved(box_api, name, ALICE)
        move_into(box_api, "fold-new", "fold-board")
        moved(box_api, "fold-new", ERIN)
        kept = []

        for _ in range(9):
            before = len(box_api.requests)
            await connector.run_sync()
            asked = [r for r in box_api.requests[before:] if r.path.startswith("/2.0/files/") and r.as_user not in (ALICE, ERIN)]
            assert len(asked) <= 5 and set(over_shares(box_api, graph, everyone)) <= {FRANK}
            assert [i.code for i in connector.last_action_items or []] == []
            kept.append(len(over_shares(box_api, graph, everyone).get(FRANK, ())))

        assert kept == [7, 6, 5, 4, 3, 2, 1, 0, 0]

    async def test_who_read_it_in_the_folder_it_left_is_still_asked_in_its_turn(self, box_api, graph, checkpoints, monkeypatch) -> None:
        """Four files go from Q4 into erin's new folder, and that one into kept dillon's Board, where bob, who read them in Q4, sees them.
        A run asks at most 2. He has two after the first run, and the others after the next."""
        for module in (box_connector, events):
            monkeypatch.setattr(module, "MOVED_ASKS_PER_RUN", 2)
        everyone = [*world(box_api, graph, keep=True), ERIN]
        add(box_api, graph, ERIN)
        box_api.collaborate("fold-board", BOB)
        files = {f"file-{n}" for n in range(4)}
        for name in sorted(files):
            box_api.add_file(name, f"{name}.txt", ALICE, parent="fold-q")
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-new", "New", ERIN)
        for name in sorted(files):
            move_into(box_api, name, "fold-new")
            moved(box_api, name, ALICE)
        move_into(box_api, "fold-new", "fold-board")
        moved(box_api, "fold-new", ERIN)

        for has in (2, 4, 4):
            await connector.run_sync()
            assert over_shares(box_api, graph, everyone) == {} and len(files & graph.readable(EMAIL[BOB])) == has


class TestAFullSyncWhileAChangeWaits:
    """A change waits for someone Box refuses, and an admin runs a full sync. It reads Box as everyone else: what it does not see is
    gone, and no change read before it brings that back."""

    @pytest.mark.parametrize("shared", [False, True], ids=["read through its folder", "and shared on its own"])
    @pytest.mark.parametrize("hours", [1, 3])
    async def test_a_file_deleted_since_stays_gone(self, box_api, graph, checkpoints, hours, shared) -> None:
        """Box refuses erin. report.pdf moves into erin's folder, which carol reads, and is deleted there; the full sync starts before
        that is read. For erin alone it is kept, until a full sync that Box lets read as erin. A full sync reads the history of shares
        again: one of the file itself does not make its move any younger."""
        everyone = [*world(box_api, graph), ERIN]
        add(box_api, graph, ERIN)
        box_api.add_folder("fold-erin", "Erin's", ERIN)
        box_api.collaborate("fold-erin", CAROL)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.refuse_as_user.add(ERIN)
        move_into(box_api, "file-r", "fold-erin")
        moved(box_api, "file-r", ALICE)
        if shared:
            box_api.collaborate("file-r", DILLON)
            collab_event(box_api, "COLLABORATION_ACCEPT", "file-r", user=DILLON)
        for _ in range(hours):
            await connector.run_sync()
        assert "file-r" in graph.readable(mail(CAROL)) and "file-r" in marks(checkpoints)
        box_api.trash("file-r")

        await platform_full_sync(connector, checkpoints, graph)

        assert connector.full_sync_coverage().complete and marks(checkpoints).get("file-r", {"moved": False})["moved"] is False
        for _ in range(3):
            await connector.run_sync()
            assert set(over_shares(box_api, graph, everyone)) <= {ERIN}
        box_api.refuse_as_user.clear()
        await platform_full_sync(connector, checkpoints, graph)
        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]

    async def test_a_process_killed_before_it_settles_does_so_in_the_full_sync_it_is_owed(self, box_api, graph, checkpoints) -> None:
        """The same file, and the process is killed right after the unlink. The platform then starts that full sync again, before any
        other run of the connector."""
        everyone = [*world(box_api, graph), ERIN]
        add(box_api, graph, ERIN)
        box_api.add_folder("fold-erin", "Erin's", ERIN)
        box_api.collaborate("fold-erin", CAROL)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.refuse_as_user.add(ERIN)
        move_into(box_api, "file-r", "fold-erin")
        moved(box_api, "file-r", ALICE)
        await connector.run_sync()
        box_api.trash("file-r")
        connector.full_sync_unlinked = AsyncMock()                       # nothing of it is stored
        await platform_full_sync(connector, checkpoints, graph)
        assert marks(checkpoints)["file-r"]["moved"] is True and set(over_shares(box_api, graph, everyone)) == {ERIN}
        connector = await ready_connector(graph, checkpoints)

        await platform_full_sync(connector, checkpoints, graph)

        assert "file-r" not in marks(checkpoints)
        for over in [over_shares(box_api, graph, everyone), *await extra_after(connector, box_api, graph, everyone)]:
            assert set(over) == {ERIN}

    @pytest.mark.parametrize("hours", [1, 3])
    async def test_a_file_that_moved_on_is_taken_from_all_who_were_asked_and_all_who_were_not(
        self, box_api, graph, checkpoints, hours,
    ) -> None:
        """report.pdf, shared with frank and hal, moves into carol's new folder, and that one into hidden dillon's Board. Box shows it
        to nobody, and refuses hal: neither loses it, as hal cannot be asked, until the full sync."""
        everyone = [*world(box_api, graph), FRANK, HAL]
        for user in (FRANK, HAL):
            add(box_api, graph, user)
            box_api.collaborate("file-r", user)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_folder("fold-new", "New", CAROL)
        move_into(box_api, "file-r", "fold-new")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "fold-new", "fold-board")
        moved(box_api, "fold-new", CAROL)
        box_api.refuse_as_user.add(HAL)
        for _ in range(hours):
            await connector.run_sync()
        assert over_shares(box_api, graph, everyone) == {FRANK: {"file-r"}, HAL: {"file-r"}}

        await platform_full_sync(connector, checkpoints, graph)

        assert connector.full_sync_coverage().complete and over_shares(box_api, graph, everyone) == {}
        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    @pytest.mark.parametrize("licensed", [True, False], ids=["", "no licence, so nobody knows whom a group brings"])
    async def test_what_the_full_sync_could_not_ask_about_still_waits(self, box_api, graph, checkpoints, licensed) -> None:
        """report.pdf goes into hidden dillon's Board. Box fails to answer for it, in the full sync too, which keeps it as it is stored.
        The first run that Box answers takes it from alice and bob."""
        everyone = world(box_api, graph)
        box_api.resolves_groups = True
        add(box_api, graph, FRANK)
        box_api.add_group("g-team", "Team", (FRANK,))
        box_api.collaborate("fold-q", "g-team", kind="group")
        connector = await synced(box_api, graph, checkpoints, KEPT)
        graph.skips_permission_writes = AsyncMock(return_value=not licensed)
        move_into(box_api, "file-r", "fold-board")
        moved(box_api, "file-r", ALICE)
        box_api.fail("GET", "/2.0/files/file-r", 503, times=1000)
        await connector.run_sync()

        await platform_full_sync(connector, checkpoints, graph)

        assert connector.full_sync_coverage().complete and over_shares(box_api, graph, everyone) == {ALICE: {"file-r"}, BOB: {"file-r"}}
        box_api.faults.clear()
        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    async def test_a_folder_that_moved_keeps_its_content_for_who_alone_reads_it(self, box_api, graph, checkpoints) -> None:
        """alice moves Drafts, with a.txt in it, into a folder of dillon's, who has left, that nobody else sees. frank still reads it, by a share
        no list shows. Box fails for him in the hour of the move, and an admin's full sync runs next."""
        everyone = [*world(box_api, graph, dillon="active"), FRANK]
        add(box_api, graph, FRANK)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.add_folder("fold-private", "Private", DILLON)
        box_api.collaborate("fold-sub", FRANK, access_only=True)
        connector = await synced(box_api, graph, checkpoints, LEFT)
        assert "file-a" in graph.readable(mail(FRANK))
        move_into(box_api, "fold-sub", "fold-private")
        moved(box_api, "fold-sub", ALICE)
        box_api.fail("GET", "/2.0/folders/fold-sub", 503, times=10**6, as_user=FRANK)
        await connector.run_sync()
        assert set(marks(checkpoints)) == {"fold-sub"}
        box_api.faults.clear()

        await platform_full_sync(connector, checkpoints, graph)

        assert connector.full_sync_coverage().complete
        assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone)

    async def test_one_that_fails_settles_nothing(self, box_api, graph, checkpoints) -> None:
        """report.pdf goes into hidden dillon's Board, and Box answers for it again only as a full sync starts, which then cannot list Q4.
        The next hourly run takes it from alice and bob."""
        everyone = world(box_api, graph)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, "file-r", "fold-board")
        moved(box_api, "file-r", ALICE)
        box_api.fail("GET", "/2.0/files/file-r", 503, times=1000)
        await connector.run_sync()
        box_api.faults.clear()
        box_api.fail("GET", "/2.0/folders/fold-q/items", 503, times=1000)

        await platform_full_sync(connector, checkpoints, graph, partial=True)

        box_api.faults.clear()
        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    REMOVAL = [["USER", BOB]]

    @pytest.mark.parametrize("mark,stays", [
        (Mark("item", "1", event_type="MOVE", moved=True, narrowing=True, moved_to="2", waits_for={ERIN}), False),
        (Mark("item", "1", event_type="UPLOAD"), False),
        (Mark("item", "1", event_type=events.LEFT_BEHIND, moved=True, narrowing=True), False),
        (Mark("delete", "1", event_type="DELETE", narrowing=True, revocations=REMOVAL), False),
        (Mark("group", "1", event_type="GROUP_REMOVE_USER", narrowing=True), False),
        (Mark("user", "1", event_type="EDIT_USER", narrowing=True), False),
        (Mark("item", "1", event_type="COLLABORATION_REMOVE", moved=True, narrowing=True, revocations=REMOVAL), True),
        (Mark("item", "1", "folder", event_type=events.LISTING_REFUSED, restore=True), True),
        (Mark(events.OWNER_WALK, "1", event_type=events.ACCOUNT_REFUSED), True),
    ], ids=["a move", "an upload", "left behind", "a delete", "a group", "a user", "a removal the graph refused",
            "a closed folder's listing", "an account's walk"])
    async def test_a_complete_full_sync_settles_what_was_read_before_it(self, graph, checkpoints, monkeypatch, mark, stays) -> None:
        """And no more: what only owes content stays, as does a removal the graph has not applied, and any change read later."""
        now = [1000]
        monkeypatch.setattr(events, "get_epoch_timestamp_in_ms", lambda: now[0])
        connector = await ready_connector(graph, checkpoints)
        before = EventReconciler(connector)
        assert await before.load()
        before._add(replace(mark, owed_at=0))
        assert await before.save()

        for started, left in ((999, True), (1000, stays)):
            connector._full_walk_started_at = started
            await connector.full_sync_unlinked()
            after = EventReconciler(connector)
            assert await after.load()
            assert [(k, m.moved) for k, m in after.marks.items()] == ([(mark.key, mark.moved and started == 999)] if left else [])

    @pytest.mark.parametrize("since", ["RENAME", "COLLABORATION_ACCEPT", "MOVE"])
    async def test_what_the_same_item_owes_since_stays_and_an_older_move_does_not(self, graph, checkpoints, monkeypatch, since) -> None:
        now = [1000]
        monkeypatch.setattr(events, "get_epoch_timestamp_in_ms", lambda: now[0])
        connector = await ready_connector(graph, checkpoints)
        reconciler = EventReconciler(connector)
        reconciler._add(Mark("item", "1", event_type="MOVE", moved=True, moved_to="8", narrowing=True))
        now[0] = 3000
        young = Mark("item", "1", event_type=since, moved=since == "MOVE", moved_to="9" if since == "MOVE" else None)
        reconciler._add(young)

        reconciler.settle_older(2000, kept={"2"})

        assert [(m.moved, m.moved_to) for m in reconciler.marks.values()] == [(young.moved, young.moved_to)]


class TestWhatAFullSyncUnlinked:
    """It keeps its node and the id of its folder. It is not taken along when that folder is written again."""

    @pytest.mark.parametrize("then", ["is renamed", "moves within alice's files", "goes to kept dillon", "goes to carol", "is closed, and goes to carol"])
    async def test_it_does_not_come_back_with_its_folder(self, box_api, graph, checkpoints, then) -> None:
        """gone.txt, in Drafts, is deleted in the hour before a full sync, which drops that event. Then Drafts changes."""
        everyone = world(box_api, graph, dillon="active")
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.add_file("file-gone", "gone.txt", ALICE, parent="fold-sub")
        box_api.add_folder("fold-carol", "Carol's", CAROL)
        connector = await synced(box_api, graph, checkpoints, LEFT)
        box_api.trash("file-gone")
        await platform_full_sync(connector, checkpoints, graph)
        assert "file-gone" in graph.records and not graph.live("file-gone")
        if then == "is renamed":
            renamed(box_api, "fold-sub", "Drafts, old")
        else:
            if "closed" in then:
                box_api.fail("GET", "/2.0/folders/fold-sub/items", 403, times=1000, code="forbidden_by_policy")
            if then.startswith("moves"):
                box_api.items["fold-sub"]["parent"] = "0"
            else:
                move_into(box_api, "fold-sub", "fold-board" if "dillon" in then else "fold-carol")
            moved(box_api, "fold-sub", ALICE)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert not graph.live("file-gone") and graph.live("file-a")
        assert ("file-a" in graph.readable(EMAIL[BOB])) is (then == "is renamed")

    async def test_a_change_of_its_own_does_not_bring_it_back_where_it_was(self, box_api, graph, checkpoints) -> None:
        """report.pdf went where nobody in PipesHub sees it, unseen, before the full sync. Later its owner there moves it on."""
        everyone = [*world(box_api, graph), ERIN]
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.add_user(ERIN, mail(ERIN), "Erin", status="inactive", keep_available=True)
        for folder in ("fold-one", "fold-two"):
            box_api.add_folder(folder, folder, ERIN)
        move_into(box_api, "file-r", "fold-one")
        await platform_full_sync(connector, checkpoints, graph)
        assert not graph.live("file-r")
        move_into(box_api, "file-r", "fold-two")
        moved(box_api, "file-r", ERIN)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert not graph.live("file-r")

    async def test_what_moves_into_such_a_folder_goes_where_its_move_says(self, box_api, graph, checkpoints) -> None:
        """carol's New went into hidden dillon's Board, and only a full sync has met that. Then an admin moves Drafts, with a.txt in it,
        which frank reads, into New: the store still has New in carol's drive, and Box shows none of it to anyone."""
        everyone = [*world(box_api, graph), FRANK]
        add(box_api, graph, FRANK)
        box_api.add_folder("fold-new", "New", CAROL)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.collaborate("file-a", FRANK)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, "fold-new", "fold-board")
        await platform_full_sync(connector, checkpoints, graph)
        assert not graph.live("fold-new")
        move_into(box_api, "fold-sub", "fold-new")
        moved(box_api, "fold-sub", ALICE)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    async def test_a_folder_asks_the_graph_once_about_all_it_holds(self, box_api, graph, checkpoints) -> None:
        world(box_api, graph)
        for n in range(30):
            box_api.add_file(f"file-{n}", f"{n}.txt", ALICE, parent="fold-q")
        connector = await synced(box_api, graph, checkpoints, KEPT)
        checkpoints.graph_provider.asked_links.clear()
        renamed(box_api, "fold-q", "Q4, old")

        await connector.run_sync()

        assert sorted(checkpoints.graph_provider.asked_links) == [1, 31]


class TestWhatAnEarlierVersionLeft:
    @pytest.mark.parametrize("run", ["a run that lists again", "a full sync"])
    @pytest.mark.parametrize("now", ["in away dillon's Board", "in carol's folder"])
    async def test_a_record_leaves_a_drive_its_node_names_no_more(self, box_api, graph, checkpoints, monkeypatch, now, run) -> None:
        """plan.txt, and Plans with t.txt in it, went from the top of alice's files into Board. An earlier version wrote them as in no
        drive, with no word of whom they are shared with, so their links to alice's drive stayed, and she reads them, also once they have
        moved on to carol. No write on the way gives anybody more."""
        everyone = world(box_api, graph, keep=True)
        box_api.add_file("file-p", "plan.txt", ALICE)
        box_api.add_folder("fold-plans", "Plans", ALICE)
        box_api.add_file("file-t", "t.txt", ALICE, parent="fold-plans")
        box_api.add_folder("fold-carol", "Carol's", CAROL)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        for folder, drive in (("fold-board", None), ("fold-carol", CAROL))[:1 if "Board" in now else 2]:
            for item in ("fold-plans", "file-p"):
                move_into(box_api, item, folder)
            for item in ("fold-plans", "file-p", "file-t"):
                await graph.on_new_records([(graph.records[item].model_copy(update={
                    "external_record_group_id": drive, "parent_external_record_id": box_api.items[item]["parent"],
                    "shared_with_me_record_group_ids": []}), [])])
        before, most = over_shares(box_api, graph, everyone), set()
        assert set(before) == {ALICE} and {"file-p", "fold-plans"} <= before[ALICE]
        write = graph.on_new_records

        async def watched(records: Any) -> None:  # noqa: ANN401
            await write(records)
            most.update((user, item) for user, items in over_shares(box_api, graph, everyone).items() for item in items)

        monkeypatch.setattr(graph, "on_new_records", watched)

        if run == "a full sync":
            await platform_full_sync(connector, checkpoints, graph)
        else:
            checkpoints.sync_points.clear()
            await connector.run_sync()

        assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone)
        assert {"file-p", "file-t"} <= graph.readable(EMAIL[CAROL]) and graph.stays_in == {}
        assert {graph.records[i].external_record_group_id for i in ("file-p", "fold-plans", "file-t")} == {CAROL if "carol" in now else None}
        assert most <= {(ALICE, item) for item in before[ALICE]}

    async def test_and_the_drive_of_someone_who_is_back_in_box_and_not_yet_in_pipeshub(self, box_api, graph, checkpoints) -> None:
        everyone = world(box_api, graph, keep=True)
        box_api.add_file("file-p", "plan.txt", ALICE)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, "file-p", "fold-board")
        await graph.on_new_records([(graph.records["file-p"].model_copy(update={
            "external_record_group_id": None, "parent_external_record_id": "fold-board", "shared_with_me_record_group_ids": []}), [])])
        deactivated(box_api, ALICE)
        await connector.run_sync()
        graph.active_emails.discard(mail(ALICE))
        box_api.set_status(ALICE, "active")

        await platform_full_sync(connector, checkpoints, graph)

        graph.active_emails.add(mail(ALICE))
        assert await extra_after(connector, box_api, graph, everyone, 1) == [{}] and graph.stays_in == {}


class TestAFolderBoxKeepsFromTheApp:
    """A policy closes Drafts to the app altogether: Box answers 403 for it, for what it holds and for who works in it. People still
    open it. Its owner gets a 403 too, where someone with no access gets a 404: it is where its move put it."""

    @pytest.mark.parametrize("goes", ["to B", "to B and back", "to the top", "to a new folder", "to carol"])
    async def test_it_goes_where_its_move_put_it_and_nobody_loses_it(self, box_api, graph, checkpoints, goes) -> None:
        """Drafts, with a.txt in it and shared with frank, is in alice's Q4, which bob reads. bob reads B too."""
        everyone = [*world(box_api, graph), FRANK]
        add(box_api, graph, FRANK)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-sub")
        box_api.collaborate("fold-sub", FRANK, role="editor")
        box_api.add_folder("fold-b", "B", ALICE)
        box_api.collaborate("fold-b", BOB)
        box_api.add_folder("fold-carol", "Carol's", CAROL)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        for tail in ("", "/items", "/collaborations"):
            box_api.fail("GET", f"/2.0/folders/fold-sub{tail}", 403, times=100_000, code="forbidden_by_policy")
        if goes == "to the top":
            box_api.items["fold-sub"]["parent"] = "0"
        elif goes == "to a new folder":
            box_api.add_folder("fold-new", "New", ALICE)
            box_api.add_event("UPLOAD", {"item_type": "folder", "item_id": "fold-new", "item_name": "New", "parent": {"id": "0"},
                                         "owned_by": {"type": "user", "id": ALICE}}, created_by={"type": "user", "id": ALICE})
            move_into(box_api, "fold-sub", "fold-new")
        else:
            move_into(box_api, "fold-sub", "fold-carol" if goes == "to carol" else "fold-b")
        moved(box_api, "fold-sub", ALICE)
        if goes == "to B and back":
            move_into(box_api, "fold-sub", "fold-q")
            moved(box_api, "fold-sub", ALICE)

        for run in ("hour", "hour", "hour", "full sync", "hour"):
            if run == "hour":
                await connector.run_sync()
            else:
                await platform_full_sync(connector, checkpoints, graph)
            assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone), run

    async def test_somebody_elses_403_does_not_say_that_it_is_there(self, box_api, graph, checkpoints) -> None:
        """report.pdf goes into carol's folder, which bob reads, and on into one of kept dillon's before the run reads either. alice, who
        moved it, sees it there still, and gets a 403. carol gets a 404."""
        everyone = world(box_api, graph, keep=True)
        box_api.add_folder("fold-carol", "Carol's", CAROL)
        box_api.collaborate("fold-carol", BOB)
        box_api.add_folder("fold-private", "Private", DILLON)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        box_api.collaborate("fold-private", ALICE, role="editor")
        move_into(box_api, "file-r", "fold-carol")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "file-r", "fold-private")
        box_api.fail("GET", "/2.0/files/file-r", 403, times=100_000, code="forbidden_by_policy", as_user=ALICE)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    async def test_its_owner_comes_back_to_it(self, box_api, graph, checkpoints) -> None:
        """dillon's Contracts, in Board, which carol reads, is closed to the app while dillon is away."""
        everyone = world(box_api, graph, dillon="active")
        box_api.add_file("file-c", "c.txt", DILLON, parent="fold-contracts")
        connector = await synced(box_api, graph, checkpoints, LEFT)
        for tail in ("", "/items", "/collaborations"):
            box_api.fail("GET", f"/2.0/folders/fold-contracts{tail}", 403, times=100_000, code="forbidden_by_policy")
        reactivated(box_api, DILLON)

        for run in ("hour", "hour", "full sync", "hour"):
            if run == "hour":
                await connector.run_sync()
            else:
                await platform_full_sync(connector, checkpoints, graph)
            assert over_shares(box_api, graph, everyone) == {} == under_shares(box_api, graph, everyone), run


class TestNobodyIsUserZero:
    async def test_a_record_left_between_two_writes_is_not_read_as_the_drive_of_nobody(self, box_api, graph, checkpoints) -> None:
        """A process that stops while it takes an item out of its drive leaves it naming one that is not stored, "0". That is nobody to
        ask when its owner, dillon, cannot be acted as: bob is, who has a share of his own."""
        world(box_api, graph, keep=True)
        box_api.add_file("file-p", "plan.txt", DILLON, parent="fold-board")
        box_api.collaborate("file-p", BOB)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        await connector._cut_from_their_place([graph.records["file-p"]], drive=events.NO_DRIVE)
        renamed(box_api, "file-p", "plan, v2.txt")

        await connector.run_sync()

        assert "0" not in {r.as_user for r in box_api.requests} and graph.records["file-p"].record_name == "plan, v2.txt"


class TestTheMarkOfAnItemWithNoPlace:
    """report.pdf moves into a folder carol made since the last sync, and that one into hidden dillon's Board: nobody can
    read it, and nothing stored says where it is. Its readers lose it at once."""

    @staticmethod
    async def moved_on(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> tuple[BoxConnector, list[str]]:
        everyone = world(api, db)
        api.add_file("file-old", "old.txt", ALICE, parent="fold-q")
        connector = await synced(api, db, checkpoints, KEPT)
        api.add_folder("fold-new", "New", CAROL)
        move_into(api, "file-r", "fold-new")
        moved(api, "file-r", ALICE)
        move_into(api, "fold-new", "fold-board")
        moved(api, "fold-new", CAROL)
        await connector.run_sync()
        assert over_shares(api, db, everyone) == {} and "file-r" in marks(checkpoints)
        return connector, everyone

    async def test_it_ends_after_a_few_runs_and_tells_the_admin_nothing(self, box_api, graph, checkpoints, caplog) -> None:
        connector, everyone = await self.moved_on(box_api, graph, checkpoints)
        for _ in range(8):
            with caplog.at_level(logging.WARNING):
                caplog.clear()
                await connector.run_sync()
            assert [r.getMessage() for r in caplog.records if r.name.startswith("test.box")] == []
            assert [i.code for i in connector.last_action_items or []] == []
        assert marks(checkpoints) == {} and over_shares(box_api, graph, everyone) == {}
        before = len(box_api.calls("GET", "/2.0/files/file-r"))
        await connector.run_sync()
        assert len(box_api.calls("GET", "/2.0/files/file-r")) == before

    async def test_one_whose_place_is_known_is_logged_as_any_other(self, box_api, graph, checkpoints, caplog) -> None:
        """report.pdf moves into kept dillon's Board itself, which is stored: its mark is read once more, and the log says so."""
        everyone = world(box_api, graph, keep=True)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, "file-r", "fold-board")
        moved(box_api, "file-r", ALICE)
        said = []
        for _ in range(3):
            with caplog.at_level(logging.WARNING):
                caplog.clear()
                assert await extra_after(connector, box_api, graph, everyone, 1) == [{}]
            said.append([(r.getMessage(), r.item_id) for r in caplog.records if r.name.startswith("test.box")])

        assert said == [[("box.events.mark_kept", "file-r")], [], []] and marks(checkpoints) == {}

    @pytest.mark.parametrize("runs_before", [0, 8], ids=["at once", "long after"])
    @pytest.mark.parametrize("then", ["is renamed", "moves"])
    async def test_its_old_folder_does_not_give_it_back_when_that(self, box_api, graph, checkpoints, then, runs_before) -> None:
        """Q4 is written again with all that is stored in it. bob still reads old.txt there, and report.pdf no more."""
        connector, everyone = await self.moved_on(box_api, graph, checkpoints)
        for _ in range(runs_before):
            await connector.run_sync()
        if then == "is renamed":
            renamed(box_api, "fold-q", "Q4, old")
        else:
            box_api.add_folder("fold-archive", "Archive", ALICE)
            move_into(box_api, "fold-q", "fold-archive")
            moved(box_api, "fold-q", ALICE)

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        assert {"fold-q", "file-old"} <= graph.readable(EMAIL[BOB])

    async def test_it_does_not_stop_a_full_syncs_clean_up(self, box_api, graph, checkpoints) -> None:
        connector, _ = await self.moved_on(box_api, graph, checkpoints)
        box_api.items.pop("file-old")                                # deleted, its event not read

        for _ in range(2):
            await platform_full_sync(connector, checkpoints, graph)

        assert connector.full_sync_coverage().complete and not graph.live("file-old")

    @pytest.mark.parametrize("runs_before", [0, 8], ids=["at once", "long after"])
    @pytest.mark.parametrize("then", ["dillon returns", "New goes back to carol", "New is trashed", "report.pdf is trashed"])
    async def test_it_ends_when_box_shows_the_item_again_or_trashes_it(self, box_api, graph, checkpoints, then, runs_before) -> None:
        connector, everyone = await self.moved_on(box_api, graph, checkpoints)
        for _ in range(runs_before):
            await connector.run_sync()
        if then == "dillon returns":
            reactivated(box_api, DILLON)
        elif then == "New goes back to carol":
            for item in ("fold-new", "file-r"):
                box_api.items[item]["owner"] = CAROL
            box_api.items["fold-new"]["parent"] = "0"
            moved(box_api, "fold-new", CAROL)
        else:
            gone = "fold-new" if then.startswith("New") else "file-r"
            item = box_api.items[gone]
            source = {"type": item["type"], "id": gone, "item_type": item["type"], "item_id": gone, "item_name": item["name"],
                      "parent": {"type": "folder", "id": item["parent"]}, "owned_by": {"type": "user", "id": DILLON, "login": mail(DILLON)}}
            box_api.trash(gone)
            box_api.add_event("DELETE", source, created_by={"type": "user", "id": ALICE, "login": EMAIL[ALICE]})

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert under_shares(box_api, graph, everyone) == {} and "file-r" not in marks(checkpoints)


class TestAnOwnerWhoComesBack:
    """What is stored as an owner's while he is away may have moved on: nothing of it is given back before Box was asked
    again, to him or to the readers of his folders."""

    @staticmethod
    def plans(api: FakeBoxApi, db: FakeBoxRecordsDb, *, group: bool = False) -> list[str]:
        """dillon's Board holds Plans, with plan.txt in it, which frank, or a group he is in, reads by himself; gil is away
        and hidden."""
        everyone = [*world(api, db, dillon="active"), FRANK, GIL]
        add(api, db, FRANK)
        add(api, db, GIL, status="inactive")
        api.add_folder("fold-gil", "Gil's", GIL)
        api.add_folder("fold-plans", "Plans", DILLON, parent="fold-board")
        api.add_file("file-p", "plan.txt", DILLON, parent="fold-plans")
        api.add_file("file-n", "notes.txt", DILLON, parent="fold-board")
        if group:
            api.resolves_groups = True
            api.add_group("g-1", "Team", (FRANK,))
            api.collaborate("file-p", "g-1", kind="group")
        else:
            api.collaborate("file-p", FRANK)
        return everyone

    @pytest.mark.parametrize("pipeshub", ["active", "inactive", "not a user"])
    @pytest.mark.parametrize("keep", [False, True], ids=["hidden", "kept"])
    @pytest.mark.parametrize("run", ["an hourly run", "a run that walks", "a full sync"])
    async def test_what_moved_on_unseen_is_given_back_to_nobody(self, box_api, graph, checkpoints, run, keep, pipeshub) -> None:
        """notes.txt (carol reads it through Board) moves into hidden gil's folder while dillon is away, its event lost."""
        everyone = self.plans(box_api, graph)
        if pipeshub == "not a user":
            graph.active_emails.discard(mail(DILLON))
        connector = await synced(box_api, graph, checkpoints, KEPT)
        assert "file-n" in graph.readable(EMAIL[CAROL])
        graph.active_emails.discard(mail(DILLON)) if pipeshub == "inactive" else None
        deactivated(box_api, DILLON, keep=keep)
        await connector.run_sync()
        move_into(box_api, "file-n", "fold-gil")                     # no event is read for it
        reactivated(box_api, DILLON)
        if run == "a run that walks":
            checkpoints.sync_points.clear()
        elif run == "a full sync":
            await platform_full_sync(connector, checkpoints, graph)
            assert over_shares(box_api, graph, everyone) == {}

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert under_shares(box_api, graph, everyone) == {}

    @pytest.mark.parametrize("named", ["a stored folder", "a new folder"])
    @pytest.mark.parametrize("pipeshub", ["active", "not a user"])
    async def test_nor_what_moved_on_with_every_event_read(self, box_api, graph, checkpoints, pipeshub, named) -> None:
        """notes.txt moves out of Board into New, a folder of dillon's, and New into hidden gil's, while he is away, hidden."""
        everyone = self.plans(box_api, graph)
        if named == "a stored folder":
            box_api.add_folder("fold-new", "New", DILLON)
            box_api.collaborate("fold-new", BOB)                     # so it is stored whoever dillon is
        if pipeshub == "not a user":
            graph.active_emails.discard(mail(DILLON))
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON)
        await connector.run_sync()
        if named == "a new folder":
            box_api.add_folder("fold-new", "New", DILLON)
        move_into(box_api, "file-n", "fold-new")
        moved(box_api, "file-n", ALICE)
        move_into(box_api, "fold-new", "fold-gil")
        moved(box_api, "fold-new", ALICE)
        assert await extra_after(connector, box_api, graph, everyone, 1) == [{}]
        reactivated(box_api, DILLON)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    @pytest.mark.parametrize("pipeshub", ["active", "not a user"])
    @pytest.mark.parametrize("what", ["file-n", "fold-plans"], ids=["a file", "a folder with a file in it"])
    async def test_what_moved_on_stays_out_when_its_old_folder_is_renamed_and_returns_whole(
        self, box_api, graph, checkpoints, what, pipeshub,
    ) -> None:
        """notes.txt, or Plans with plan.txt (frank's too) in it, moves on unseen while dillon is away. He returns, and renames
        Board. Later it is moved back into Board: all of it is read again by whoever read it before."""
        everyone = self.plans(box_api, graph)
        if pipeshub == "not a user":
            graph.active_emails.discard(mail(DILLON))
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON, keep=True)
        await connector.run_sync()
        move_into(box_api, what, "fold-gil")
        reactivated(box_api, DILLON)
        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        renamed(box_api, "fold-board", "Board, old")
        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        move_into(box_api, what, "fold-board")
        moved(box_api, what, DILLON)

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        assert under_shares(box_api, graph, everyone) == {}

    @pytest.mark.parametrize("missed", ["the event is not read", "the position is lost, and a run walks"])
    @pytest.mark.parametrize("fault", ["503", "429", "a dropped connection", "a 404", "frank is refused", None])
    async def test_a_reader_box_does_not_answer_for_is_asked_again_by_the_next_run(
        self, box_api, graph, checkpoints, fault, missed,
    ) -> None:
        """plan.txt, frank's too, moves into hidden gil's folder while dillon is away, kept, with no event. He returns in a
        run in which Box fails the ask as frank. In that run dillon and carol lose it already; frank, when Box answers."""
        everyone = self.plans(box_api, graph)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON, keep=True)
        await connector.run_sync()
        move_into(box_api, "file-p", "fold-gil")
        if missed.startswith("the position"):
            checkpoints.sync_points.clear()
            await connector.run_sync()
        reactivated(box_api, DILLON)
        if fault in ("503", "429"):
            box_api.fail("GET", "/2.0/files/file-p", int(fault), times=200, as_user=FRANK, headers={"Retry-After": "1"})
        elif fault == "a dropped connection":
            box_api.drop("/2.0/files/file-p", 200)
        elif fault == "a 404":
            box_api.fail("GET", "/2.0/files/file-p", 404, times=1, as_user=FRANK, code="not_found")
        elif fault == "frank is refused":
            box_api.refuse_content("terms_of_service_required", 400, as_user=FRANK)

        await connector.run_sync()

        assert set(over_shares(box_api, graph, everyone)) <= {FRANK}
        assert ("file-p" in graph.readable(mail(FRANK))) or fault not in ("503", "frank is refused")
        box_api.allow_content()
        box_api.faults.clear()
        box_api._drops.clear()
        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    async def test_a_reader_box_refuses_keeps_all_he_holds_until_he_can_be_asked(self, box_api, graph, checkpoints) -> None:
        """plan.txt and notes.txt, both frank's too, move into kept gil's folder while dillon is away, with no event. He
        returns in a run in which Box refuses frank: asked about one, he is not asked about the other. Box shows him both."""
        everyone = self.plans(box_api, graph)
        box_api.collaborate("file-n", FRANK)
        box_api.set_status(GIL, "inactive", keep_available=True)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON, keep=True)
        await connector.run_sync()
        for item in ("file-p", "file-n"):
            move_into(box_api, item, "fold-gil")
        reactivated(box_api, DILLON)
        box_api.refuse_content("terms_of_service_required", 400, as_user=FRANK)

        for _ in range(3):
            await connector.run_sync()
            assert over_shares(box_api, graph, everyone) == {} and {"file-p", "file-n"} <= graph.readable(mail(FRANK))
            box_api.allow_content()

    @pytest.mark.parametrize("missed", ["the event is not read", "the position is lost, and a run walks"])
    async def test_a_group_whose_members_are_not_read_is_asked_about_by_the_next_run(self, box_api, graph, checkpoints, missed) -> None:
        everyone = self.plans(box_api, graph, group=True)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        assert "file-p" in graph.readable(mail(FRANK))
        deactivated(box_api, DILLON, keep=True)
        await connector.run_sync()
        move_into(box_api, "file-p", "fold-gil")
        if missed.startswith("the position"):
            checkpoints.sync_points.clear()
            await connector.run_sync()
        reactivated(box_api, DILLON)
        box_api.fail("GET", "/2.0/groups/g-1/memberships", 503, times=200)
        await run_incomplete(connector)
        box_api.faults.clear()

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    @pytest.mark.parametrize("pipeshub", ["active", "not a user"])
    async def test_what_box_does_not_answer_for_as_the_owner_is_not_given_back_unasked(self, box_api, graph, checkpoints, pipeshub) -> None:
        """notes.txt moves on unseen while dillon is away, hidden. When he returns, Box fails the read of it as him: carol
        gets Board back, and notes.txt is given to nobody until Box answers for it. What did not move comes back too."""
        everyone = self.plans(box_api, graph)
        if pipeshub == "not a user":
            graph.active_emails.discard(mail(DILLON))
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON)
        await connector.run_sync()
        move_into(box_api, "file-n", "fold-gil")
        reactivated(box_api, DILLON)
        box_api.fail("GET", "/2.0/files/file-n", 503, times=200, as_user=DILLON)

        await connector.run_sync()

        assert over_shares(box_api, graph, everyone) == {} and {"fold-board", "file-p"} <= graph.readable(EMAIL[CAROL])
        box_api.faults.clear()
        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert under_shares(box_api, graph, everyone) == {}

    @pytest.mark.parametrize("pipeshub", ["active", "not a user"])
    async def test_an_unmoved_file_box_does_not_answer_for_keeps_the_readers_it_has(self, box_api, graph, checkpoints, pipeshub) -> None:
        """dillon was away with his content kept, so carol read Board all along. One failed read of notes.txt takes nothing."""
        everyone = self.plans(box_api, graph)
        if pipeshub == "not a user":
            graph.active_emails.discard(mail(DILLON))
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON, keep=True)
        await connector.run_sync()
        reactivated(box_api, DILLON)
        box_api.fail("GET", "/2.0/files/file-n", 503, times=200, as_user=DILLON)

        for _ in range(2):
            await connector.run_sync()
            assert "file-n" in graph.readable(EMAIL[CAROL]) and over_shares(box_api, graph, everyone) == {}
            box_api.faults.clear()
        assert under_shares(box_api, graph, everyone) == {}

    async def test_a_read_owed_in_a_run_that_walks_is_kept_through_the_rest_of_it(self, box_api, graph, checkpoints) -> None:
        """The run read its marks before it restored dillon, and saves them again after, with the share history's."""
        everyone = self.plans(box_api, graph)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON, keep=True)
        # A mark of another item that stays pending, so the run that restores dillon has marks of its own.
        box_api.add_folder("fold-new", "New", CAROL)
        move_into(box_api, "file-r", "fold-new")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "fold-new", "fold-gil")
        moved(box_api, "fold-new", CAROL)
        await connector.run_sync()
        assert set(marks(checkpoints)) == {"file-r"}
        move_into(box_api, "file-p", "fold-gil")
        reactivated(box_api, DILLON)
        box_api.fail("GET", "/2.0/files/file-p", 503, times=200, as_user=FRANK)
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert {"file-p", "file-r"} <= set(marks(checkpoints))
        box_api.faults.clear()
        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]

    async def test_many_that_cannot_be_asked_about_are_restored_again_not_listed(
        self, box_api, graph, checkpoints, monkeypatch,
    ) -> None:
        monkeypatch.setattr("app.connectors.sources.box.connector.LEFT_BEHIND_READS", 2)
        everyone = self.plans(box_api, graph)
        files = [f"file-m{n}" for n in range(4)]
        for item in files:
            box_api.add_file(item, f"{item}.txt", DILLON, parent="fold-plans")
            box_api.collaborate(item, FRANK)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON, keep=True)
        await connector.run_sync()
        for item in files:
            move_into(box_api, item, "fold-gil")
            box_api.fail("GET", f"/2.0/files/{item}", 503, times=200, as_user=FRANK)
        reactivated(box_api, DILLON)

        await connector.run_sync()

        assert set(over_shares(box_api, graph, everyone)) <= {FRANK} and marks(checkpoints) == {}
        box_api.faults.clear()
        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]
        assert under_shares(box_api, graph, everyone) == {}

    async def test_more_than_can_be_listed_is_given_back_to_nobody_either(self, box_api, graph, checkpoints, monkeypatch) -> None:
        monkeypatch.setattr("app.connectors.sources.box.connector.LEFT_BEHIND_READS", 1)
        everyone = self.plans(box_api, graph)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON, keep=True)
        await connector.run_sync()
        for item in ("file-n", "file-p"):
            move_into(box_api, item, "fold-gil")
        reactivated(box_api, DILLON)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}] and marks(checkpoints) == {}

    async def test_a_full_sync_reads_what_is_his_once(self, box_api, graph, checkpoints) -> None:
        everyone = self.plans(box_api, graph)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON, keep=True)
        await connector.run_sync()
        reactivated(box_api, DILLON)
        before = len(box_api.calls("GET", "/2.0/folders/fold-board/items"))

        await platform_full_sync(connector, checkpoints, graph)

        assert len(box_api.calls("GET", "/2.0/folders/fold-board/items")) == before + 1
        assert over_shares(box_api, graph, everyone) == {} and under_shares(box_api, graph, everyone) == {}

    async def test_more_holders_than_are_asked_do_not_restore_him_in_every_run(self, box_api, graph, checkpoints, monkeypatch) -> None:
        """More files moved on than reads can be owed for, each held by more people than are asked. That stays so in every run: the
        files keep their own grants until a full sync, his folders and his drive are given back, and later runs cost nothing."""
        monkeypatch.setattr("app.connectors.sources.box.connector.LEFT_BEHIND_READS", 2)
        monkeypatch.setattr("app.connectors.sources.box.connector.MOVED_GRANTEES", 1)
        everyone = self.plans(box_api, graph)
        files = [f"file-m{n}" for n in range(4)]
        for item in files:
            box_api.add_file(item, f"{item}.txt", DILLON, parent="fold-plans")
            for user in (FRANK, BOB):
                box_api.collaborate(item, user)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        await connector.run_sync()
        before = len(box_api.requests)
        await connector.run_sync()
        idle = len(box_api.requests) - before
        deactivated(box_api, DILLON, keep=True)
        await connector.run_sync()
        for item in files:
            move_into(box_api, item, "fold-gil")
        reactivated(box_api, DILLON)
        for _ in range(3):
            before = len(box_api.requests)
            await connector.run_sync()

        assert len(box_api.requests) - before == idle
        assert "file-n" in graph.readable(mail(DILLON)) and set(over_shares(box_api, graph, everyone)) <= {FRANK, BOB}
        await platform_full_sync(connector, checkpoints, graph)
        assert over_shares(box_api, graph, everyone) == {}

    async def test_nor_what_a_run_walked_past_while_he_was_away(self, box_api, graph, checkpoints) -> None:
        """notes.txt, at the top of dillon's files and shared with carol, is met by a walk while he is away, kept, and moves on
        unseen after it. It is still stored as his, so his drive must not give it back to him."""
        everyone = self.plans(box_api, graph)
        box_api.items["file-n"]["parent"] = "0"
        box_api.collaborate("file-n", CAROL)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        deactivated(box_api, DILLON, keep=True)
        checkpoints.sync_points.clear()
        graph.record_batches.clear()
        await connector.run_sync()
        assert [r.external_record_id for batch in graph.record_batches for r in batch].count("file-n") == 1    # it has not moved
        move_into(box_api, "file-n", "fold-gil")
        box_api.collaborations["file-n"].clear()
        reactivated(box_api, DILLON)

        assert await extra_after(connector, box_api, graph, everyone) == [{}, {}, {}]

    @pytest.mark.parametrize("what", ["a file", "a folder"])
    async def test_what_moved_into_his_hidden_folder_comes_back_with_him(self, box_api, graph, checkpoints, what) -> None:
        """plan.txt, or Plans holding it, shared with frank, moves into dillon's Board while he is hidden. He returns: carol
        reads it through Board, and frank again by himself."""
        everyone = [*world(box_api, graph), FRANK]
        add(box_api, graph, FRANK)
        if what == "a folder":
            box_api.add_folder("200", "Plans", ALICE, parent="fold-q")
            box_api.add_file("300", "plan.txt", ALICE, parent="200")
        else:
            box_api.add_file("200", "plan.txt", ALICE, parent="fold-q")
        box_api.collaborate("200", FRANK)
        connector = await synced(box_api, graph, checkpoints, KEPT)
        move_into(box_api, "200", "fold-board")
        moved(box_api, "200", ALICE)
        assert await extra_after(connector, box_api, graph, everyone, 1) == [{}]
        reactivated(box_api, DILLON)

        assert await extra_after(connector, box_api, graph, everyone, 2) == [{}, {}]
        assert under_shares(box_api, graph, everyone) == {}

"""Items that move across owners, and what the walk's sweep does with the stored records no walk reached.

Box re-owns what moves into another account's folder, with everything under it. The walk reads Box as it is; its sweep
then asks about the stored records the walk did not reach, every read before any write. A 403 or 404 tells only that
one identity cannot see an item. The sweep only rescues:

- a record Box shows to someone it asks (its owner as far as the run knows, its stored owner, then up to
  ``SWEEP_GRANTEES`` linked accounts holding a grant on it or on a folder of its drive above it, members of granted
  groups among them) is written as Box shows it: its place, its owner's drive, its grants;
- one whose ask failed with an error that is not final (a 5xx, a 429 after its retries, an account Box refuses to act
  as) is noted as kept by the full sync in progress, for that run only;
- any other (everyone asked answered 403 or 404, Box named it trashed, or nobody could be asked) is left as it is: its
  earlier readers keep it until the next complete platform full sync, whose unlink takes it, as on base.

What a PipesHub user reads is the fake database's model of the graph's access query, with its rule that a parent in
another record group lends no audience (``FakeBoxRecordsDb.readable``). Its unlink is the providers' one: every edge
of the record goes and its node stays (``FakeBoxRecordsDb.unlink``).
"""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    ready_connector,
)
from box_walk_worlds import add, differences, mail, platform_full_sync, runner_graph

from app.config.constants.arangodb import AppStatus
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.box import connector as box_connector_module
from app.connectors.sources.box.state import OwedWalk, WalkCheckpoint, WalkState
from tests.support.log_capture import logged_line

PEOPLE = ["u-ann", "u-bob", "u-dee"]


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


def subtree(api: FakeBoxApi, item_id: str) -> set[str]:
    below, grew = {item_id}, True
    while grew:
        more = {i for i, it in api.items.items() if it["parent"] in below} - below
        below |= more
        grew = bool(more)
    return below


def move_across_owners(api: FakeBoxApi, item_id: str, folder_id: str) -> None:
    """Box re-owns a subtree moved into another account's folder."""
    owner = api.items[folder_id]["owner"]
    for i in subtree(api, item_id):
        api.items[i]["owner"] = owner
    api.items[item_id]["parent"] = folder_id


def extra(api: FakeBoxApi, db: FakeBoxRecordsDb, users: list[str]) -> dict[str, set[str]]:
    return {u: d["extra"] for u, d in differences(api, db, users).items() if d["extra"]}


def missing(api: FakeBoxApi, db: FakeBoxRecordsDb, users: list[str]) -> dict[str, set[str]]:
    return {u: d["missing"] for u, d in differences(api, db, users).items() if d["missing"]}


def who_reads(db: FakeBoxRecordsDb, external_ids: set[str], users: list[str]) -> dict[str, set[str]]:
    return {u: got for u in users if (got := db.readable(mail(u)) & set(external_ids))}


def unlinked(db: FakeBoxRecordsDb, external_ids: set[str]) -> set[str]:
    """Of these, the records a platform full sync unlinked: their node is stored, with no edge left."""
    return {e for e in external_ids if e in db.records and not db.live(e)}


async def walk_again(connector: Any, checkpoints: Any, db: Any, run: str) -> None:  # noqa: ANN401
    if run == "ordinary walk":
        checkpoints.sync_points.clear()
        await connector.run_sync()
    else:
        await platform_full_sync(connector, checkpoints, db)


async def complete_full_sync(connector: Any, checkpoints: Any, db: Any, most: int = 2) -> list[bool]:  # noqa: ANN401
    """Platform full syncs until one is complete (at most ``most``); whether each was. One that finds an item whose
    stored folder no listing confirmed is incomplete, and places it at the top for the next."""
    runs: list[bool] = []
    for _ in range(most):
        await platform_full_sync(connector, checkpoints, db)
        runs.append(connector.full_sync_coverage().complete)
        if runs[-1]:
            break
    return runs


def team_world(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """ann's Outer (shared with bob) holds Box, which holds Team (shared with dee), which holds doc.txt. cat and dan:
    Box accounts outside PipesHub (the app can act as them); u-ext: an account outside the enterprise."""
    api.reports_has_collaborations = True
    for user_id in PEOPLE:
        add(api, db, user_id)
    add(api, db, "u-cat", pipeshub=False)
    add(api, db, "u-dan", pipeshub=False)
    api.add_folder("fold-o", "Outer", "u-ann")
    api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
    api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
    api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-o", "u-bob")
    api.collaborate("fold-t", "u-dee")
    api.add_folder("fold-c", "Cat's", "u-cat")
    api.add_folder("fold-d", "Dan's", "u-dan")
    api.add_folder("fold-x", "Ext's", "u-ext")
    api.add_folder("fold-p", "Private", "u-ann")


def cross_owner_world(api: FakeBoxApi, db: FakeBoxRecordsDb, new_owner: str, *, via_group: bool) -> None:
    """ann (PipesHub) or zed (a Box account outside PipesHub) owns Shared, shared with bob; f.txt is in it.
    ``new_owner`` (outside PipesHub) owns Cat's, where the old owner keeps access without it being at anyone's root
    in PipesHub. ``via_group``: the old owner is zed, and f.txt is also shared with a group of accounts outside
    PipesHub, so its own grants name a reader in PipesHub."""
    old_owner = "u-zed" if via_group else "u-ann"
    add(api, db, "u-ann", pipeshub=not via_group)
    add(api, db, "u-bob")
    if via_group:
        add(api, db, "u-zed", pipeshub=False)
    add(api, db, new_owner, pipeshub=False)
    add(api, db, "u-out", pipeshub=False)
    api.add_folder("fold-p", "Shared", old_owner)
    api.add_file("file-f", "f.txt", old_owner, parent="fold-p")
    api.collaborate("fold-p", "u-bob")
    api.add_folder("fold-q", "Cat's", new_owner)
    if via_group:
        api.add_group("g-out", "Outside", ("u-out",))
        api.collaborate("file-f", "g-out", kind="group")
        api.collaborate("fold-q", old_owner, role="editor")
    else:
        # Access-only: Cat's is not in ann's All Files, so no root shows it.
        api.collaborate("fold-q", old_owner, role="editor", access_only=True)


def grantee_world(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """ann's Team (shared with bob) holds f.txt; cat (a Box account outside PipesHub) owns Cat's, where bob has an
    access-only collaboration: what moves there stays visible to bob, though no root shows it."""
    api.reports_has_collaborations = True
    add(api, db, "u-ann")
    add(api, db, "u-bob")
    add(api, db, "u-cat", pipeshub=False)
    api.add_folder("fold-t", "Team", "u-ann")
    api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-t", "u-bob")
    api.add_folder("fold-c", "Cat's", "u-cat")
    api.collaborate("fold-c", "u-bob", access_only=True)


class TestTheOldOwnersAnswer:
    @pytest.mark.parametrize("run", ["ordinary walk", "platform full sync"])
    async def test_a_folder_moved_to_another_owner_keeps_what_a_user_still_reads(self, box_api, db, checkpoints, run) -> None:
        """ann's Outer (shared with bob) holds Box, which holds Team (shared with dee), which holds doc.txt. An admin
        moves Box into cat's private folder (cat: a Box account outside PipesHub); Box re-owns the subtree, ann and bob
        lose it, and dee still sees Team. The old owner's 404 for Box settles nothing: Box is read as cat, whose read
        of Team placed it, and Team and doc.txt stay for dee."""
        box_api.reports_has_collaborations = True
        for user_id in ("u-ann", "u-bob", "u-dee"):
            add(box_api, db, user_id)
        add(box_api, db, "u-cat", pipeshub=False)
        box_api.add_folder("fold-o", "Outer", "u-ann")
        box_api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
        box_api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.collaborate("fold-o", "u-bob")
        box_api.collaborate("fold-t", "u-dee")
        box_api.add_folder("fold-c", "Cat's", "u-cat")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-t", "doc"} <= db.readable(mail("u-dee"))
        move_across_owners(box_api, "fold-b", "fold-c")

        await walk_again(connector, checkpoints, db, run)

        assert db.readable(mail("u-dee")) == {"fold-t", "doc"}, f"deleted: {db.deleted_records}"
        assert extra(box_api, db, ["u-ann", "u-bob", "u-dee"]) == {}
        assert db.records["fold-b"].external_record_group_id == "u-cat"

    async def test_a_folder_moved_to_an_owner_the_app_cannot_act_as_is_left_to_the_unlink(self, box_api, db, checkpoints) -> None:
        """The same move into the folder of an account outside the enterprise: Box answers ann and bob 404 for Box, and
        nobody in PipesHub sees it, so the sweep leaves it as it is; until a complete platform full sync, ann and bob
        read it as before, as on base. Team, which the walk reached through dee's root, cannot stay under Box, which no
        listing confirmed: it goes to the top, with doc.txt, for dee alone. The platform full sync unlinks Box, keeping
        its node."""
        box_api.reports_has_collaborations = True
        for user_id in ("u-ann", "u-bob", "u-dee"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-o", "Outer", "u-ann")
        box_api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
        box_api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.collaborate("fold-o", "u-bob")
        box_api.collaborate("fold-t", "u-dee")
        box_api.add_folder("fold-x", "Ext's", "u-ext")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        stored = {k: db.records[k].id for k in ("fold-b", "fold-t", "doc")}
        move_across_owners(box_api, "fold-b", "fold-x")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.deleted_records == [] and {k: db.records[k].id for k in stored} == stored
        assert db.records["fold-t"].parent_external_record_id is None
        assert db.readable(mail("u-dee")) == {"fold-t", "doc"}
        assert extra(box_api, db, PEOPLE) == {"u-ann": {"fold-b"}, "u-bob": {"fold-b"}}

        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert unlinked(db, set(stored)) == {"fold-b"} and {k: db.records[k].id for k in stored} == stored
        assert differences(box_api, db, PEOPLE) == {}

    async def test_a_record_only_a_grantee_still_sees_is_written_where_it_is(self, box_api, db, checkpoints) -> None:
        """f.txt, in ann's Team (shared with bob), moves into cat's folder, where bob has an access-only collaboration:
        no root shows it, so the walk does not reach it, and ann gets a 404. bob, who holds a grant on it through Team,
        still reads it in Box: it is written where it is now, in cat's folder and drive."""
        grantee_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-c")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert "file-f" in db.records and db.deleted_records == []
        assert [r.as_user for r in box_api.calls("GET", "/2.0/files/file-f")][-3:] == ["u-ann", "u-bob", "u-cat"]
        assert (db.records["file-f"].parent_external_record_id, db.records["file-f"].external_record_group_id) == ("fold-c", "u-cat")
        assert extra(box_api, db, ["u-ann", "u-bob"]) == {}

    async def test_what_nobody_can_see_any_more_is_kept_until_a_complete_full_sync_unlinks_it(self, box_api, db, checkpoints) -> None:
        """Box moved into cat's folder, and nobody in PipesHub sees anything of it now. The sweep asks its owner and its
        grantees, all answer 404, and it leaves both records as they are: ann and bob read them until the platform
        full sync, whose unlink takes their edges. The nodes stay, under the same ids, and nobody reads them."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        add(box_api, db, "u-cat", pipeshub=False)
        box_api.add_folder("fold-o", "Outer", "u-ann")
        box_api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-b")
        box_api.collaborate("fold-o", "u-bob")
        box_api.add_folder("fold-c", "Cat's", "u-cat")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        ids = {k: db.records[k].id for k in ("fold-b", "doc")}
        move_across_owners(box_api, "fold-b", "fold-c")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.deleted_records == [] and {k: db.records[k].id for k in ids} == ids
        assert who_reads(db, set(ids), ["u-ann", "u-bob"]) == {"u-ann": set(ids), "u-bob": set(ids)}

        assert await complete_full_sync(connector, checkpoints, db) == [True]

        assert unlinked(db, set(ids)) == set(ids) and {k: db.records[k].id for k in ids} == ids
        assert who_reads(db, set(ids), ["u-ann", "u-bob"]) == {}
        assert differences(box_api, db, ["u-ann", "u-bob"]) == {}


class TestCrossOwnerMoves:
    @pytest.mark.parametrize("new_owner", ["u-abe", "u-cat"], ids=["new owner sorts first", "new owner sorts last"])
    @pytest.mark.parametrize("via_group", [False, True], ids=["old owner in pipeshub", "group grant"])
    async def test_a_cross_owner_move_then_a_platform_full_sync(self, box_api, db, checkpoints, new_owner, via_group) -> None:
        """f.txt moves silently into a folder of another account no PipesHub user sees. Read again as its old owner,
        who still reaches it, it is read again as its new owner and placed there: bob no longer reads it through
        Shared."""
        box_api.reports_has_collaborations = True
        cross_owner_world(box_api, db, new_owner, via_group=via_group)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.records["file-f"].parent_external_record_id == "fold-p"
        assert "file-f" in db.readable(mail("u-bob"))
        move_across_owners(box_api, "file-f", "fold-q")

        await platform_full_sync(connector, checkpoints, db)

        assert extra(box_api, db, ["u-bob"]) == {}
        if db.live("file-f"):
            assert db.records["file-f"].parent_external_record_id != "fold-p"

    @pytest.mark.parametrize("new_owner", ["u-abe", "u-cat"], ids=["new owner sorts first", "new owner sorts last"])
    async def test_a_cross_owner_move_then_an_ordinary_walk(self, box_api, db, checkpoints, new_owner) -> None:
        box_api.reports_has_collaborations = True
        cross_owner_world(box_api, db, new_owner, via_group=False)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-q")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert extra(box_api, db, ["u-bob"]) == {}
        assert (db.records["file-f"].parent_external_record_id, db.records["file-f"].external_record_group_id) == ("fold-q", new_owner)

    async def test_the_new_owners_walk_places_a_moved_item(self, box_api, db, checkpoints) -> None:
        """Control: the new owner is a PipesHub user, so its own walk lists the item in its new folder."""
        box_api.reports_has_collaborations = True
        for user_id in ("u-ann", "u-bob", "u-abe"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-p", "Shared", "u-ann")
        box_api.add_file("file-f", "f.txt", "u-ann", parent="fold-p")
        box_api.collaborate("fold-p", "u-bob")
        box_api.add_folder("fold-q", "Abe's", "u-abe")
        box_api.collaborate("fold-q", "u-ann", role="editor")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-q")

        await platform_full_sync(connector, checkpoints, db)

        assert db.records["file-f"].parent_external_record_id == "fold-q"
        assert differences(box_api, db, ["u-ann", "u-bob", "u-abe"]) == {}

    async def test_an_item_moved_to_another_owner_leaves_its_old_folder_though_nobody_reads_it(self, box_api, db, checkpoints) -> None:
        """zed (outside PipesHub) keeps access to f.txt as a co-owner of abe's folder it moved into; no PipesHub user
        reads it there. It is read again as abe, its new owner: it leaves Shared, so bob stops reading it."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        add(box_api, db, "u-abe", pipeshub=False)
        box_api.add_folder("fold-p", "Shared", "u-zed")
        box_api.add_file("file-f", "f.txt", "u-zed", parent="fold-p")
        box_api.collaborate("fold-p", "u-bob")
        box_api.add_folder("fold-q", "Abe's", "u-abe")
        box_api.collaborate("fold-q", "u-zed", role="co-owner")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-q")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert extra(box_api, db, ["u-bob"]) == {}
        assert db.records["file-f"].parent_external_record_id == "fold-q"

    async def test_what_is_inside_a_folder_moved_to_another_owner_moves_to_that_owners_drive(self, box_api, db, checkpoints) -> None:
        """zed's Sub (in Shared, shared with bob) moves into abe's folder, where zed is a co-owner: Box re-owns Sub and
        its file. Read again, the file keeps its folder, Sub, but leaves zed's drive for abe's."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        add(box_api, db, "u-abe", pipeshub=False)
        box_api.add_folder("fold-p", "Shared", "u-zed")
        box_api.add_folder("fold-s", "Sub", "u-zed", parent="fold-p")
        box_api.add_file("file-f", "f.txt", "u-zed", parent="fold-s")
        box_api.collaborate("fold-p", "u-bob")
        box_api.add_folder("fold-q", "Abe's", "u-abe")
        box_api.collaborate("fold-q", "u-zed", role="co-owner")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "fold-s", "fold-q")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert (db.records["fold-s"].parent_external_record_id, db.records["fold-s"].external_record_group_id) == ("fold-q", "u-abe")
        assert (db.records["file-f"].parent_external_record_id, db.records["file-f"].external_record_group_id) == ("fold-s", "u-abe")
        assert extra(box_api, db, ["u-bob"]) == {}

    async def test_a_moved_item_whose_new_owner_cannot_be_acted_as_leaves_its_old_folder(self, box_api, db, checkpoints) -> None:
        """The same move into the folder of an account the app cannot act as (outside the enterprise): its place in
        that tree is unknown, so it is stored at the top, never under the folder it left."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-p", "Shared", "u-zed")
        box_api.add_file("file-f", "f.txt", "u-zed", parent="fold-p")
        box_api.collaborate("fold-p", "u-bob")
        box_api.add_folder("fold-q", "Ext's", "u-ext")
        box_api.collaborate("fold-q", "u-zed", role="co-owner")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-q")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert extra(box_api, db, ["u-bob"]) == {}
        assert db.records["file-f"].parent_external_record_id is None


class TestWhoTheSweepAsks:
    async def test_the_sweep_asks_linked_grantees_and_the_members_of_granted_groups(self, box_api, db, checkpoints) -> None:
        """The users holding a grant on a stored record (on it or through a folder of its drive above it) and the
        members of groups holding one, by this run's group lists, in Box-id order; only linked accounts, since the app
        can act as no other. Its owner is asked before them, as its stored owner."""
        box_api.resolves_groups = True
        grantee_world(box_api, db)
        add(box_api, db, "u-dee")
        box_api.add_group("g-team", "Team readers", ("u-dee",))
        box_api.collaborate("file-f", "g-team", kind="group")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert await connector._grantees_of("file-f") == ["u-bob", "u-dee"]

        bob = connector._linked_users.pop("u-bob")
        assert await connector._grantees_of("file-f") == ["u-dee"]
        connector._linked_users["u-bob"] = bob
        connector._linked_users.pop("u-dee")
        assert await connector._grantees_of("file-f") == ["u-bob"]

    async def test_unlicensed_a_group_held_record_is_held_not_taken_as_unseen(self, box_api, db, checkpoints) -> None:
        """Unlicensed, no group's members are read, so who holds f.txt through g-team is unknown: the sweep's lookup
        puts it in ``held`` (kept by the full sync, uncounted, unless someone shows it) and still names bob to ask."""
        box_api.resolves_groups = True
        grantee_world(box_api, db)
        add(box_api, db, "u-dee")
        box_api.add_group("g-team", "Team readers", ("u-dee",))
        box_api.collaborate("file-f", "g-team", kind="group")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed
        connector._group_members = {}  # as the unlicensed group refresh leaves it

        held: set[str] = set()
        assert await connector._grantees_of("file-f", held=held) == ["u-bob"] and held == {"file-f"}
        assert await connector._grantees_of("file-f") is not None, "walks and events keep their answer"

    async def test_unlicensed_a_held_record_a_grantee_shows_keeps_its_stored_folder(self, box_api, db, checkpoints) -> None:
        """f.txt moves with no event into the folder of cat, whom the app cannot act as, where bob still sees it; Team, where it was stored, is shared with
        g-team, whose members an unlicensed run does not read. The sweep writes it from bob's read, at its stored
        place: written at the top, it would leave Team and lose the group's access a licensed run has not settled."""
        box_api.resolves_groups = True
        grantee_world(box_api, db)
        add(box_api, db, "u-dee")
        box_api.add_group("g-team", "Team readers", ("u-dee",))
        box_api.collaborate("fold-t", "g-team", kind="group")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.records["file-f"].parent_external_record_id == "fold-t"
        move_across_owners(box_api, "file-f", "fold-c")
        box_api.set_status("u-cat", "inactive", keep_available=True)  # the app cannot act as cat; bob still sees it
        db.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed

        await platform_full_sync(connector, checkpoints, db)

        assert db.live("file-f") and db.records["file-f"].parent_external_record_id == "fold-t"

    async def test_unlicensed_a_held_record_whose_asks_fail_is_kept_and_not_counted(self, box_api, db, checkpoints) -> None:
        """As above, but every read of f.txt fails with a 503: it is held for g-team, so it is kept and its failed asks
        take no slot and no strike towards the unlink."""
        box_api.resolves_groups = True
        grantee_world(box_api, db)
        add(box_api, db, "u-dee")
        box_api.add_group("g-team", "Team readers", ("u-dee",))
        box_api.collaborate("fold-t", "g-team", kind="group")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-c")
        box_api.set_status("u-cat", "inactive", keep_available=True)
        box_api.fail("GET", "/2.0/files/file-f", 503, times=100_000)
        db.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed

        await platform_full_sync(connector, checkpoints, db)

        assert db.live("file-f")
        asks = [v for k, v in checkpoints.sync_points.items() if k.endswith("/sweep_asks")]
        assert "file-f" not in json.loads((asks[0] if asks else {}).get("failures") or "{}")

    async def test_the_sweep_writes_what_a_pipeshub_user_inactive_in_pipeshub_reads(self, box_api, db, checkpoints) -> None:
        """zed (a Box account outside PipesHub) shares f.txt with bob, who is then inactive in PipesHub: no walk reads
        bob's root, and none reads zed's. The sweep asks zed, who sees f.txt where it was. Every PipesHub user, active or
        not, counts as a reader of what the sweep writes, as for the inactive-account re-reads: f.txt is written with bob's grant, so
        the platform full sync keeps it, and bob reads it the moment he is active again, with no walk between."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_file("file-f", "f.txt", "u-zed")
        box_api.collaborate("file-f", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-f" in db.readable(mail("u-bob"))
        db.active_emails.discard(mail("u-bob"))

        assert await complete_full_sync(connector, checkpoints, db) == [True]

        assert db.live("file-f") and mail("u-bob") in db.access("file-f")
        db.active_emails.add(mail("u-bob"))
        assert "file-f" in db.readable(mail("u-bob"))

    async def test_the_sweep_asks_a_grantee_inactive_in_pipeshub(self, box_api, db, checkpoints) -> None:
        """f.txt (ann's, shared with bob directly) moves into cat's folder with no event; bob is inactive in PipesHub, so
        no walk reads his root, and ann answers 404. The graph still names bob among those holding a grant (the stores'
        lookup returns every user with one, active or not), so the sweep asks him; he sees it, and it is written where it
        is, in cat's drive with his grant: he reads it the moment he is active again."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        add(box_api, db, "u-cat", pipeshub=False)
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
        box_api.collaborate("file-f", "u-bob")
        box_api.add_folder("fold-c", "Cat's", "u-cat")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-bob"))
        move_across_owners(box_api, "file-f", "fold-c")
        before = len(box_api.requests)

        assert await complete_full_sync(connector, checkpoints, db) == [True]

        assert ("/2.0/files/file-f", "u-bob") in [(r.path, r.as_user) for r in box_api.requests[before:]]
        assert db.live("file-f") and db.records["file-f"].external_record_group_id == "u-cat"
        db.active_emails.add(mail("u-bob"))
        assert "file-f" in db.readable(mail("u-bob"))

    async def test_the_records_of_an_owner_who_cannot_sign_in_are_not_asked_about(self, box_api, db, checkpoints) -> None:
        """ann is deactivated with her content kept available, so she is not a linked account this run and the sweep
        does not ask about her records: what no walk reaches is left to the unlink, as on base. f.txt, moved with no
        event into cat's folder, where bob's collaboration is access-only, is unlinked (KNOWN: no walk finds what an
        access-only share alone opens); g.txt, still in Team, is reached through bob's root and stays his."""
        grantee_world(box_api, db)
        box_api.add_file("file-g", "g.txt", "u-ann", parent="fold-t")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status("u-ann", "inactive", keep_available=True)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-c")
        before = len(box_api.requests)

        assert await complete_full_sync(connector, checkpoints, db) == [True]

        assert [r for r in box_api.requests[before:] if r.path == "/2.0/files/file-f"] == []
        assert unlinked(db, {"file-f", "file-g"}) == {"file-f"}
        assert "file-g" in db.readable(mail("u-bob"))

    async def test_a_grantee_box_refused_earlier_in_the_run_is_not_asked(self, box_api, db, checkpoints) -> None:
        """f.txt has moved into cat's folder, where only bob (access-only) sees it, and Box refused As-User for bob earlier
        in this run. The sweep cannot ask him, and the owner answers 404: nobody it can ask sees f.txt, so it is left
        as it is (no ask failed, so nothing keeps it from a complete full sync's unlink)."""
        from app.connectors.sources.box.connector import _Sweep

        grantee_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-c")
        connector._refused_ids = connector._refused_ids | {"u-bob"}
        sweep = _Sweep(lambda _item_id: None)
        ann = connector._linked_users["u-ann"]
        before = len(box_api.requests)

        entry, _ = await connector._read_stored_item(
            ann, "file-f", is_folder=False, ds=connector.data_source.for_user("u-ann"), sweep=sweep,
        )

        assert entry is None and sweep.failed == set() and sweep.shown == set()
        assert [(r.path, r.as_user) for r in box_api.requests[before:]] == [("/2.0/files/file-f", "u-ann")]

    async def test_a_record_whose_owner_box_refuses_to_act_as_is_kept_by_that_full_sync(self, box_api, db, checkpoints) -> None:
        """zed (outside PipesHub) shared Shared with bob, and the share is removed with no event. As the sweep reads
        Shared as zed, zed is deactivated (kept available): Box refuses As-User for zed, a failed ask, and bob cannot
        see it. The platform full sync keeps Shared as it is (bob keeps his stored grant) and its unlink runs. The next
        one cannot act as zed and bob answers 404: nobody it asks sees Shared, so its unlink takes it, as on base."""
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-p", "Shared", "u-zed")
        box_api.add_file("file-f", "f.txt", "u-zed", parent="fold-p")
        box_api.collaborate("fold-p", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(mail("u-bob")) == {"fold-p", "file-f"}
        access = db.access("fold-p")
        box_api.collaborations["fold-p"] = []

        def deactivate() -> None:
            box_api.set_status("u-zed", "inactive", keep_available=True)

        box_api.flip("/2.0/folders/fold-p", "u-zed", deactivate)
        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        assert graph.unlink_nodes_missed_by_full_sync.await_count == 1
        assert db.live("fold-p") and db.access("fold-p") == access and db.deleted_records == []

        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        assert unlinked(db, {"fold-p", "file-f"}) == {"fold-p", "file-f"}
        assert differences(box_api, db, ["u-bob"]) == {}

    async def test_a_record_whose_only_grantee_box_refuses_as_the_sweep_reads_it_is_left_as_it_is(self, box_api, db, checkpoints) -> None:
        """f.txt moves into cat's folder, where bob alone (access-only) still sees it, and bob is deactivated as the
        sweep reads it: a failed ask, so f.txt stays as it was. When bob is back, a walk writes it where it is now, as
        if he had never been away."""
        grantee_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        stored_id = db.records["file-f"].id
        move_across_owners(box_api, "file-f", "fold-c")
        box_api.flip("/2.0/files/file-f", "u-bob", lambda: box_api.set_status("u-bob", "inactive"))

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.records["file-f"].parent_external_record_id == "fold-t"
        assert connector.full_sync_coverage().complete is True
        box_api.set_status("u-bob", "active")
        await connector.run_sync()                                    # bob is linked anew: his restore
        checkpoints.sync_points.clear()
        await connector.run_sync()                                    # and a walk

        assert db.deleted_records == [] and db.records["file-f"].id == stored_id
        assert (db.records["file-f"].parent_external_record_id, db.records["file-f"].external_record_group_id) == ("fold-c", "u-cat")
        assert extra(box_api, db, ["u-ann", "u-bob"]) == {}

    async def test_a_grantee_deactivated_before_the_run_is_not_asked(self, box_api, db, checkpoints) -> None:
        """Declared: bob, deactivated before the run, was withdrawn with his grants, so nothing names him. f.txt, which
        only he sees (access-only, in cat's folder), is left as it is, read by ann as before, and the platform full
        sync unlinks it, as base's does. When bob is back, no walk finds access-only content (KNOWN)."""
        grantee_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        stored_id = db.records["file-f"].id
        move_across_owners(box_api, "file-f", "fold-c")
        box_api.set_status("u-bob", "inactive")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.records["file-f"].id == stored_id and db.live("file-f")
        assert who_reads(db, {"file-f"}, ["u-ann", "u-bob"]) == {"u-ann": {"file-f"}}
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert unlinked(db, {"file-f"}) == {"file-f"} and db.records["file-f"].id == stored_id
        assert extra(box_api, db, ["u-ann", "u-bob"]) == {}

    async def test_a_record_with_more_grantees_than_the_sweep_asks_is_left_to_the_unlink(self, box_api, db, checkpoints) -> None:
        """Team is shared with eleven PipesHub users; f.txt moves into cat's folder, where only the eleventh in Box-id
        order (access-only) still sees it. The sweep asks its owner and ten grantees, none sees it, and it leaves f.txt
        as it is; the platform
        full sync unlinks it, as base's does, and the eleventh no longer reads it (KNOWN: no walk finds content an
        access-only share alone opens)."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-ann")
        people = [f"u-p{n:02d}" for n in range(11)]
        for user_id in people:
            add(box_api, db, user_id)
        add(box_api, db, "u-cat", pipeshub=False)
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
        for user_id in people:
            box_api.collaborate("fold-t", user_id)
        box_api.add_folder("fold-c", "Cat's", "u-cat")
        box_api.collaborate("fold-c", people[-1], access_only=True)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-c")
        before = len(box_api.requests)

        checkpoints.sync_points.clear()
        await connector.run_sync()

        asked = [r.as_user for r in box_api.requests[before:] if r.path == "/2.0/files/file-f"]
        assert asked == ["u-ann", *people[:10]]
        assert db.live("file-f") and "file-f" in db.readable(mail(people[-1]))
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert unlinked(db, {"file-f"}) == {"file-f"}

    async def test_a_record_shared_with_a_group_of_everyone_is_asked_about_like_any_other(self, box_api, db, checkpoints) -> None:
        """f.txt, shared with a group holding every account (a company link would grant no one), moves into the folder
        of an account outside the enterprise. Its owner and bob answer 404, so the sweep leaves it as it is, and the
        platform full sync unlinks it: nobody reads it, as on base."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zoe")
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_group("g-all", "Everyone", ("u-ann", "u-bob", "u-zoe"))
        box_api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
        box_api.collaborate("file-f", "g-all", kind="group")
        box_api.collaborate("fold-t", "u-bob")
        box_api.add_folder("fold-x", "Ext's", "u-ext")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "g-all" in db.access("file-f")
        move_across_owners(box_api, "file-f", "fold-x")

        assert await complete_full_sync(connector, checkpoints, db) == [True]

        assert unlinked(db, {"file-f"}) == {"file-f"}
        assert who_reads(db, {"file-f"}, ["u-ann", "u-bob", "u-zoe"]) == {}

    async def test_a_record_shared_with_a_group_whose_members_were_not_read_is_left_as_it_is(self, box_api, db, checkpoints) -> None:
        """ann's Team is shared with a Box group; ann is away (kept available) and Box moves into cat's folder; she comes
        back in a run whose read of the group's members fails. The restore's sweep cannot name who sees Team, so Team and
        doc.txt stay as they were, under the same records, and dee reads them by her stored group grant. The platform
        full sync that follows walks dee's root and writes them where they are."""
        box_api.resolves_groups = True
        box_api.reports_has_collaborations = True
        for user_id in PEOPLE:
            add(box_api, db, user_id)
        add(box_api, db, "u-cat", pipeshub=False)
        box_api.add_group("g-team", "Team readers", ("u-dee",))
        box_api.add_folder("fold-o", "Outer", "u-ann")
        box_api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
        box_api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.collaborate("fold-o", "u-bob")
        box_api.collaborate("fold-t", "g-team", kind="group")
        box_api.add_folder("fold-c", "Cat's", "u-cat")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        before = {k: db.records[k].id for k in ("fold-t", "doc")}
        box_api.set_status("u-ann", "inactive", keep_available=True)
        await connector.run_sync()
        move_across_owners(box_api, "fold-b", "fold-c")
        box_api.set_status("u-ann", "active")
        box_api.fail("GET", "/2.0/groups/g-team/memberships", 503, times=50)

        await connector.run_sync()

        assert {k: db.records[k].id for k in before} == before and db.deleted_records == []
        assert {"fold-t", "doc"} <= db.readable(mail("u-dee"))
        box_api.faults.clear()
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert {k: db.records[k].id for k in before} == before
        assert differences(box_api, db, PEOPLE) == {}


class TestTheTrash:
    async def test_a_trashed_folder_and_what_is_in_it_are_left_to_the_unlink_on_their_owners_answer(self, box_api, db, checkpoints) -> None:
        """Box names the trash to everyone who could see an item (404 ``trashed``): a folder trashed with no event, and
        the files in it, are asked about once each, as their owner, never as bob, who held a grant on them. The sweep
        leaves them as they are; the platform full sync unlinks them. ann's other file is untouched."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        box_api.add_folder("fold-a", "Old", "u-ann")
        box_api.add_file("f-1", "a.txt", "u-ann", parent="fold-a")
        box_api.add_file("f-2", "b.txt", "u-ann", parent="fold-a")
        box_api.add_file("f-3", "keep.txt", "u-ann")
        box_api.collaborate("fold-a", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        trashed = {"fold-a", "f-1", "f-2"}
        box_api.trash("fold-a")
        before = len(box_api.requests)

        await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        assert db.deleted_records == [] and set(db.records) == trashed | {"f-3"}
        assert unlinked(db, trashed | {"f-3"}) == trashed
        assert who_reads(db, trashed, ["u-ann", "u-bob"]) == {} and "f-3" in db.readable(mail("u-ann"))
        reads = [(r.path, r.as_user) for r in box_api.requests[before:]
                 if r.path in ("/2.0/folders/fold-a", "/2.0/files/f-1", "/2.0/files/f-2")]
        assert sorted(reads) == [("/2.0/files/f-1", "u-ann"), ("/2.0/files/f-2", "u-ann"), ("/2.0/folders/fold-a", "u-ann")]


def mass_world(api: FakeBoxApi, db: FakeBoxRecordsDb, files: int = 14) -> None:
    """ann's Team (shared with bob) holds ``files`` files, and ann keeps one more file of her own."""
    add(api, db, "u-ann")
    add(api, db, "u-bob")
    api.add_folder("fold-t", "Team", "u-ann")
    for n in range(files):
        api.add_file(f"f-{n:02d}", f"{n}.txt", "u-ann", parent="fold-t")
    api.add_file("f-own", "own.txt", "u-ann")
    api.collaborate("fold-t", "u-bob")


def files(*numbers: int) -> set[str]:
    return {f"f-{n:02d}" for n in numbers}


def state_sizes(checkpoints: Any) -> dict[str, int]:  # noqa: ANN401
    """The size of each value the connector keeps between runs: its KV keys and its sync points."""
    kept = {**{f"kv {k}": v for k, v in checkpoints.kv.items()}, **{f"sync point {k}": v for k, v in checkpoints.sync_points.items()}}
    return {key: len(json.dumps(value, sort_keys=True, default=str)) for key, value in kept.items()}


class TestWhatBoxShowsToNobody:
    """These cases close by removal: no hold, no cut-off, no notice, no state."""

    async def test_files_deleted_with_no_event_stay_for_their_readers_until_a_complete_full_sync(self, box_api, db, checkpoints) -> None:
        """Three files of Team are deleted in Box with no event. The walk's sweep asks ann and bob, both answer 404, and
        it changes nothing: they keep reading them, as on base, the full sync is complete, the walk settles, and the
        admin is told nothing. The platform full sync unlinks them; their nodes stay, under the same ids."""
        mass_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        await connector.run_sync()
        gone = files(0, 1, 2)
        ids = {k: db.records[k].id for k in gone}
        for item_id in gone:
            box_api.items.pop(item_id)

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert {k: db.records[k].id for k in gone} == ids and db.deleted_records == []
        assert who_reads(db, gone, ["u-ann", "u-bob"]) == {"u-ann": gone, "u-bob": gone}
        assert connector.full_sync_coverage().complete is True and checkpoints.cursor() is not None
        connector.notify.assert_not_awaited()

        assert await complete_full_sync(connector, checkpoints, db) == [True]

        assert unlinked(db, gone) == gone and {k: db.records[k].id for k in gone} == ids
        assert differences(box_api, db, ["u-ann", "u-bob"]) == {}
        connector.notify.assert_not_awaited()

    @pytest.mark.parametrize("how", ["eleven readers", "a group of eleven", "a group with a deactivated member"])
    async def test_a_file_gone_from_a_widely_shared_folder_is_read_by_nobody_after_a_complete_full_sync(
        self, box_api, db, checkpoints, how,
    ) -> None:
        """Team is shared with eleven PipesHub users, directly or through one Box group, or with
        a group whose member eve is deactivated (Box still lists her in it). f.txt in it is deleted for good with no
        event. After the next complete platform full sync, nobody reads it, as on base."""
        box_api.reports_has_collaborations = True
        box_api.resolves_groups = True
        add(box_api, db, "u-ann")
        people = [f"u-p{n:02d}" for n in range(11)] if how != "a group with a deactivated member" else ["u-bob", "u-eve"]
        for user_id in people:
            add(box_api, db, user_id)
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
        box_api.add_file("file-g", "g.txt", "u-ann", parent="fold-t")
        if how == "eleven readers":
            for user_id in people:
                box_api.collaborate("fold-t", user_id)
        else:
            box_api.add_group("g-team", "Team", tuple(people))
            box_api.collaborate("fold-t", "g-team", kind="group")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-f" in db.readable(mail(people[0]))
        if how == "a group with a deactivated member":
            box_api.set_status("u-eve", "inactive")
        box_api.items.pop("file-f")

        assert await complete_full_sync(connector, checkpoints, db) == [True]

        assert who_reads(db, {"file-f"}, ["u-ann", *people]) == {}
        assert "file-g" in db.readable(mail(people[0]))
        assert differences(box_api, db, ["u-ann", *people]) == {}

    async def test_nothing_unlinked_is_read_from_box_again_and_each_later_loss_is_unlinked_in_turn(self, box_api, db, checkpoints) -> None:
        """f.txt is deleted with no event, and a platform full sync unlinks it (its edges go, its node stays).
        No later run asks Box about it: the sweep asks only about records stored with their owner's edges. g.txt, deleted
        later the same way, is unlinked by the next platform full sync in turn."""
        mass_world(box_api, db, files=3)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.items.pop("f-00")
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert unlinked(db, {"f-00"}) == {"f-00"}
        before = len(box_api.requests)

        await connector.run_sync()
        await connector.run_sync()
        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert [r for r in box_api.requests[before:] if r.path == "/2.0/files/f-00"] == []
        box_api.items.pop("f-01")
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert unlinked(db, files(0, 1, 2)) == files(0, 1)
        assert differences(box_api, db, ["u-ann", "u-bob"]) == {}

    async def test_no_kv_value_grows_with_the_number_of_records(self, box_api, db, checkpoints) -> None:
        """The sweep keeps nothing between runs. Team's files are deleted with no event, 3 of them and then 37
        more: after each walk and each platform full sync, the connector keeps the same KV keys and sync points, each
        the same size."""
        mass_world(box_api, db, files=41)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await platform_full_sync(connector, checkpoints, db)
        sizes = []
        for numbers in (range(3), range(3, 40)):
            for n in numbers:
                box_api.items.pop(f"f-{n:02d}")
            checkpoints.sync_points.clear()
            await connector.run_sync()
            after_walk = state_sizes(checkpoints)
            await platform_full_sync(connector, checkpoints, db)
            sizes.append((after_walk, state_sizes(checkpoints)))

        assert unlinked(db, files(*range(41))) == files(*range(40))
        assert sizes[0] == sizes[1]

    async def test_records_box_shows_again_before_the_full_sync_lose_nothing(self, box_api, db, checkpoints) -> None:
        """A fault made everything in Team look gone to one walk: nothing changed, so when it ends the walk and the
        platform full sync find every file where it was, and nothing is unlinked."""
        mass_world(box_api, db, files=12)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        kept = {i: box_api.items.pop(i) for i in sorted(files(*range(12)))}
        checkpoints.sync_points.clear()
        await connector.run_sync()
        assert who_reads(db, files(0), ["u-bob"]) == {"u-bob": files(0)}
        box_api.items.update(kept)

        assert await complete_full_sync(connector, checkpoints, db) == [True]

        assert unlinked(db, set(db.records)) == set() and db.deleted_records == []
        assert differences(box_api, db, ["u-ann", "u-bob"]) == {}

    async def test_a_record_its_grantee_alone_sees_after_a_passing_404_is_written_by_the_next_walk(self, box_api, db, checkpoints) -> None:
        """f.txt moves into cat's folder, where bob (access-only) still sees it, and Box answers 404 to every
        identity once. The sweep leaves it as it is, so the graph still names bob; the next walk's sweep asks him and
        writes it where it is. (A complete platform full sync meeting such a 404 unlinks it, as base's unlinks every
        record no walk reaches: KNOWN, no walk finds content an access-only share alone opens.)"""
        grantee_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "file-f", "fold-c")
        box_api.fail("GET", "/2.0/files/file-f", 404, times=2)

        checkpoints.sync_points.clear()
        await connector.run_sync()
        assert db.records["file-f"].parent_external_record_id == "fold-t"
        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.deleted_records == []
        assert (db.records["file-f"].parent_external_record_id, db.records["file-f"].external_record_group_id) == ("fold-c", "u-cat")
        assert extra(box_api, db, ["u-ann", "u-bob"]) == {}

    @pytest.mark.parametrize("where", ["at its root", "in its folder"])
    async def test_a_record_moved_into_an_account_newly_in_scope_is_read_by_that_accounts_walk(self, box_api, db, checkpoints, where) -> None:
        """f.txt (ann's, in Team, shared with bob) moves into cat's account, at its root or in its folder Cat's; cat is
        not a PipesHub user, so nobody the sweep asks sees it, and it stays as stored. cat then becomes a PipesHub user:
        the walk of what cat's root shows reads it, since the graph holds it in ann's drive, not cat's, and writes it
        where it is (seed 93272)."""
        grantee_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        if where == "at its root":
            box_api.items["file-f"]["owner"] = "u-cat"
            box_api.items["file-f"]["parent"] = "0"
        else:
            box_api.collaborations["fold-c"] = []
            move_across_owners(box_api, "file-f", "fold-c")
        checkpoints.sync_points.clear()
        await connector.run_sync()
        assert db.records["file-f"].external_record_group_id == "u-ann"
        db.active_emails.add(mail("u-cat"))

        await connector.run_sync()                                    # incremental: cat's root is walked

        assert db.deleted_records == [] and db.records["file-f"].external_record_group_id == "u-cat"
        assert differences(box_api, db, ["u-ann", "u-bob", "u-cat"]) == {}


class TestReturningAccounts:
    async def test_a_file_deleted_while_its_owner_could_not_be_read_stays_until_a_complete_full_sync(self, box_api, db, checkpoints) -> None:
        """ann is deactivated (hidden); while she is, own.txt is deleted with no event, and a walk cannot read her
        records. Reactivated, ann is linked anew: the walk of her root does not find own.txt, and her own 404 leaves it
        stored; her drive grant does not reach it, so nobody reads it until the platform full sync unlinks it."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.add_file("own", "own.txt", "u-ann")
        box_api.collaborate("fold-t", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status("u-ann", "inactive")
        await connector.run_sync()
        box_api.items.pop("own")
        checkpoints.sync_points.clear()
        await connector.run_sync()
        assert "own" in db.records                                       # nobody could read ann's records
        box_api.set_status("u-ann", "active")

        await connector.run_sync()

        assert db.live("own") and db.deleted_records == []
        assert extra(box_api, db, ["u-ann", "u-bob"]) == {}
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert unlinked(db, {"own", "doc", "fold-t"}) == {"own"}
        assert differences(box_api, db, ["u-ann", "u-bob"]) == {}


    async def test_what_a_returning_accounts_restore_places_stays_placed_in_that_run(self, box_api, db, checkpoints) -> None:
        """Seed 9830236. ann's Shared (shared with bob) holds Sub, which bob reads only through Shared. While bob is
        deactivated, Shared moves into the folder of an account outside the enterprise (shared with bob as an uploader),
        and Box re-owns it with Sub; nobody the sweep asks sees either, so both stay as stored. bob comes back: his
        restore lists Ext's and Shared as him and writes them where they are, Sub under Shared. Nothing later in that run
        reads them again and moves them: an earlier hold check did, and put Sub at the top, out of the folder bob reads
        it through, so he lost it."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        box_api.add_folder("fold-s", "Shared", "u-ann")
        box_api.add_folder("fold-u", "Sub", "u-ann", parent="fold-s")
        box_api.collaborate("fold-s", "u-bob", role="previewer")
        box_api.add_folder("fold-x", "Ext's", "u-ext")
        box_api.collaborate("fold-x", "u-bob", role="uploader")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-s", "fold-u"} <= db.readable(mail("u-bob"))
        box_api.set_status("u-bob", "inactive")
        await connector.run_sync()
        move_across_owners(box_api, "fold-s", "fold-x")
        checkpoints.sync_points.clear()
        await connector.run_sync()
        box_api.set_status("u-bob", "active")

        await connector.run_sync()                                    # incremental: bob's restore

        assert {"fold-s", "fold-u"} <= db.readable(mail("u-bob"))
        assert (db.records["fold-s"].parent_external_record_id, db.records["fold-u"].parent_external_record_id) == ("fold-x", "fold-s")
        assert missing(box_api, db, ["u-ann", "u-bob"]) == {}


def big_moved_tree(api: FakeBoxApi, db: FakeBoxRecordsDb, sub_folders: int, *, access_only: bool) -> None:
    """team_world's Outer > Box > Team (shared with dee) with ``sub_folders`` folders in Team, the last holding
    doc.txt. ``access_only``: dee's share does not put Team at her root."""
    api.reports_has_collaborations = True
    for user_id in PEOPLE:
        add(api, db, user_id)
    add(api, db, "u-cat", pipeshub=False)
    api.add_folder("fold-o", "Outer", "u-ann")
    api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
    api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
    parent = "fold-t"
    for n in range(sub_folders):
        api.add_folder(f"sub-{n:03d}", f"Sub {n}", "u-ann", parent="fold-t")
        parent = f"sub-{n:03d}"
    api.add_file("doc", "doc.txt", "u-ann", parent=parent)
    api.collaborate("fold-o", "u-bob")
    api.collaborate("fold-t", "u-dee", access_only=access_only)
    api.add_folder("fold-c", "Cat's", "u-cat")


def tree_of(sub_folders: int) -> set[str]:
    return {"fold-t", "doc"} | {f"sub-{n:03d}" for n in range(sub_folders)}


# Box, moved into cat's folder with the tree, is seen by nobody in PipesHub: its readers keep it until the next
# complete platform full sync unlinks it.
BOX_FOR_ITS_READERS = {"u-ann": {"fold-b"}, "u-bob": {"fold-b"}}


class TestMovedTrees:
    """A moved tree is read, every read before any write, and written parents first; what is still
    in Box keeps its records through a complete platform full sync and its unlink."""

    @pytest.mark.parametrize("size", [2, 120], ids=["batch of 1", "120 folders"])
    async def test_an_access_only_tree_moved_across_owners_keeps_what_its_reader_reads(self, box_api, db, checkpoints, size) -> None:
        """dee's access-only share of Team: no root shows it, so the sweep reads the moved tree. Every grantee read
        comes before the sweep writes anything: none finds the graph half rewritten. A platform full sync then keeps
        every record of the tree and unlinks Box alone."""
        big_moved_tree(box_api, db, size, access_only=True)
        connector = await ready_connector(db, checkpoints)
        if size == 2:
            connector.batch_size = 1
        await connector.run_sync()
        assert "doc" in db.readable(mail("u-dee"))
        before = {k: db.records[k].id for k in tree_of(size)}
        move_across_owners(box_api, "fold-b", "fold-c")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.deleted_records == [] and {k: db.records[k].id for k in before} == before
        assert missing(box_api, db, ["u-dee"]) == {} and extra(box_api, db, PEOPLE) == BOX_FOR_ITS_READERS
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert unlinked(db, tree_of(size) | {"fold-b"}) == {"fold-b"} and {k: db.records[k].id for k in before} == before
        assert differences(box_api, db, PEOPLE) == {}

    @pytest.mark.parametrize("away", ["hidden", "kept available"])
    @pytest.mark.parametrize("size", [2, 120], ids=["batch of 1", "120 folders"])
    @pytest.mark.parametrize("event", [False, True], ids=["no move event", "with Box's move event"])
    async def test_a_returning_owners_tree_moved_while_away_is_kept_under_the_same_records(
        self, box_api, db, checkpoints, away, size, event,
    ) -> None:
        """ann is away (hidden, or kept available) while an admin moves Box into cat's folder; dee sees Team at her
        root. ann comes back: her restore walks her root and asks by the sweep's rule about what it did not reach.
        Every record is kept, under the same id. Kept available, the sweep asks dee and writes the tree where it is.
        Hidden, the hide step took dee's grants with ann's, so nobody the sweep asks sees the tree: it stays as stored,
        not read by dee, until Box's move event or the next walk writes it. What ann's walk did not list and nobody
        showed (Box, and the tree when hidden) is not hers in Box: her drive grant does not reach it, so ann and bob
        do not read it.

        With Box's move event, the records left out of ann's drive grant are read again in the same run, and dee, who
        sees Team at her root, is asked: she reads the tree again."""
        big_moved_tree(box_api, db, size, access_only=False)
        connector = await ready_connector(db, checkpoints)
        if size == 2:
            connector.batch_size = 1
        await connector.run_sync()
        before = {k: db.records[k].id for k in tree_of(size)}
        box_api.set_status("u-ann", "inactive", keep_available=(away == "kept available"))
        await connector.run_sync()
        move_across_owners(box_api, "fold-b", "fold-c")
        if event:
            box_api.add_event("MOVE", {"type": "folder", "id": "fold-b", "item_type": "folder", "name": "Box",
                                            "owned_by": {"type": "user", "id": "u-cat", "login": mail("u-cat")}})
        box_api.set_status("u-ann", "active")

        await connector.run_sync()

        assert {k: db.records[k].id for k in before} == before and db.deleted_records == []
        withheld = away == "hidden" and not event
        assert missing(box_api, db, ["u-dee"]) == ({"u-dee": tree_of(size)} if withheld else {})
        assert extra(box_api, db, PEOPLE) == {}
        checkpoints.sync_points.clear()
        await connector.run_sync()
        assert missing(box_api, db, PEOPLE) == {}
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert differences(box_api, db, PEOPLE) == {}
        assert {k: db.records[k].id for k in before} == before and unlinked(db, set(before)) == set()

    @pytest.mark.parametrize("access_only", [False, True], ids=["restore's sweep", "walk's sweep"])
    async def test_a_moved_tree_is_written_parents_first(self, box_api, checkpoints, access_only) -> None:
        """On fakes whose inheritance is fixed when a record is written, as the graph's is, with the store
        answering children before their folders: a sub-folder written before Team joined cat's drive would inherit
        cat's drive, which nobody in PipesHub reads. Written parents first, every sub-folder stays dee's, through the
        platform full sync that unlinks Box."""
        db = FakeBoxRecordsDb(inherit_at_write=True)
        big_moved_tree(box_api, db, 120, access_only=access_only)
        real = db.get_records_owned_by

        async def children_first(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            return list(reversed(await real(*args, **kwargs)))

        db.get_records_owned_by = children_first
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert tree_of(120) <= db.readable(mail("u-dee"))
        if access_only:
            move_across_owners(box_api, "fold-b", "fold-c")
            checkpoints.sync_points.clear()
        else:
            box_api.set_status("u-ann", "inactive", keep_available=True)
            await connector.run_sync()
            move_across_owners(box_api, "fold-b", "fold-c")
            box_api.set_status("u-ann", "active")

        await connector.run_sync()

        # The restore's sweep leaves Box out of ann's drive grant: her walk did not list it, and nobody showed it.
        assert missing(box_api, db, ["u-dee"]) == {}
        assert extra(box_api, db, PEOPLE) == (BOX_FOR_ITS_READERS if access_only else {})
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert differences(box_api, db, PEOPLE) == {}

    async def test_a_returning_owners_group_shared_tree_moved_while_away_keeps_what_the_groups_member_reads(
        self, box_api, db, checkpoints,
    ) -> None:
        """Team is shared with a Box group dee is in. The grantees the sweep asks include the members of a group
        holding a grant (by the run's group lists), so dee is asked, and sees Team. Box, which ann's walk did not
        list and nobody showed, is left out of her drive grant."""
        box_api.resolves_groups = True
        box_api.reports_has_collaborations = True
        for user_id in PEOPLE:
            add(box_api, db, user_id)
        add(box_api, db, "u-cat", pipeshub=False)
        box_api.add_group("g-team", "Team readers", ("u-dee",))
        box_api.add_folder("fold-o", "Outer", "u-ann")
        box_api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
        box_api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
        box_api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
        box_api.collaborate("fold-o", "u-bob")
        box_api.collaborate("fold-t", "g-team", kind="group")
        box_api.add_folder("fold-c", "Cat's", "u-cat")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        before = {k: db.records[k].id for k in ("fold-t", "doc")}
        box_api.set_status("u-ann", "inactive", keep_available=True)
        await connector.run_sync()
        move_across_owners(box_api, "fold-b", "fold-c")
        box_api.set_status("u-ann", "active")

        await connector.run_sync()

        assert {k: db.records[k].id for k in before} == before and db.deleted_records == []
        assert missing(box_api, db, ["u-dee"]) == {} and extra(box_api, db, PEOPLE) == {}
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert differences(box_api, db, PEOPLE) == {} and {k: db.records[k].id for k in before} == before

    async def test_a_returning_owners_moved_tree_whose_reader_cannot_be_asked_keeps_what_she_reads(
        self, box_api, db, checkpoints, governor_clock,
    ) -> None:
        """ann is away (kept available) while Box moves into cat's folder; she comes back in a run where every read of
        the tree as dee fails with a 503. The restore's sweep cannot say who sees the tree, so it is left as it is:
        dee keeps Team and doc.txt by her stored grant, and the next walk writes them where they are."""
        big_moved_tree(box_api, db, 1, access_only=False)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        before = {k: db.records[k].id for k in tree_of(1)}
        box_api.set_status("u-ann", "inactive", keep_available=True)
        await connector.run_sync()
        move_across_owners(box_api, "fold-b", "fold-c")
        box_api.set_status("u-ann", "active")
        reads = [("folders", "fold-t"), ("folders", "sub-000"), ("files", "doc")]
        for kind, item in reads:
            box_api.fail("GET", f"/2.0/{kind}/{item}", 503, times=100, as_user="u-dee")

        await connector.run_sync()

        assert all(f.remaining < 100 for f in box_api.faults)                   # dee was asked, and each ask failed
        assert {k: db.records[k].id for k in before} == before and db.deleted_records == []
        assert missing(box_api, db, ["u-dee"]) == {}
        box_api.faults.clear()
        governor_clock.now += 3600                                              # past the pause those errors opened
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert differences(box_api, db, PEOPLE) == {} and {k: db.records[k].id for k in before} == before


class TestKeptPlaces:
    """An item whose owner the app cannot act as keeps its stored folder only when a listing this run
    completed has it among that folder's children; otherwise it goes to the top, and the full sync is incomplete."""

    async def test_nested_folders_nobody_sees_are_left_to_the_unlink_and_their_survivor_is_read_only_by_its_reader(
        self, box_api, db, checkpoints,
    ) -> None:
        """ann's Outer (shared with bob) holds G1 > G2 > {f.txt, s.txt (shared with dee)}. G1 moves into the folder of
        an account outside the enterprise: G1, G2 and f.txt are left as they are, read by ann and bob until the
        platform full sync unlinks them; s.txt, which the walk wrote through dee's root, leaves G2 for the top, and
        only dee reads it."""
        box_api.reports_has_collaborations = True
        for user_id in PEOPLE:
            add(box_api, db, user_id)
        box_api.add_folder("fold-o", "Outer", "u-ann")
        box_api.add_folder("g1", "G1", "u-ann", parent="fold-o")
        box_api.add_folder("g2", "G2", "u-ann", parent="g1")
        box_api.add_file("f", "f.txt", "u-ann", parent="g2")
        box_api.add_file("s", "s.txt", "u-ann", parent="g2")
        box_api.collaborate("fold-o", "u-bob")
        box_api.collaborate("s", "u-dee")
        box_api.add_folder("fold-x", "Ext's", "u-ext")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "g1", "fold-x")

        checkpoints.sync_points.clear()
        await connector.run_sync()

        left = {"g1", "g2", "f"}
        assert db.deleted_records == [] and db.records["s"].parent_external_record_id is None
        assert who_reads(db, {"s"}, PEOPLE) == {"u-dee": {"s"}}
        assert extra(box_api, db, PEOPLE) == {"u-ann": left, "u-bob": left}
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert unlinked(db, left | {"s"}) == left
        assert differences(box_api, db, PEOPLE) == {}

    async def test_an_item_whose_new_place_is_unknown_leaves_its_old_folder_and_the_full_sync_is_incomplete(
        self, box_api, db, checkpoints, caplog,
    ) -> None:
        """s.txt (in ann's G1, under Outer, shared with bob; s.txt shared with dee) moves alone into the folder of an
        account outside the enterprise. The walk reaches it through dee's root and cannot read its owner: no listing of
        this run has it in G1, so it does not stay there, and bob stops reading it. Where it is now is not known, so
        the platform full sync reports itself incomplete; the next one, with s.txt at the top, is complete."""
        box_api.reports_has_collaborations = True
        for user_id in PEOPLE:
            add(box_api, db, user_id)
        box_api.add_folder("fold-o", "Outer", "u-ann")
        box_api.add_folder("g1", "G1", "u-ann", parent="fold-o")
        box_api.add_file("s", "s.txt", "u-ann", parent="g1")
        box_api.collaborate("fold-o", "u-bob")
        box_api.collaborate("s", "u-dee")
        box_api.add_folder("fold-x", "Ext's", "u-ext")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "s", "fold-x")
        caplog.set_level(logging.INFO)
        caplog.clear()

        graph = await platform_full_sync(connector, checkpoints, db)

        assert db.records["s"].parent_external_record_id is None
        assert differences(box_api, db, PEOPLE) == {}
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert logged_line(caplog.records, logging.INFO, "box.walk.done").place_unknown == 1, "the log says why"
        graph = await platform_full_sync(connector, checkpoints, db)
        assert graph.unlink_nodes_missed_by_full_sync.await_count == 1
        assert differences(box_api, db, PEOPLE) == {}

    async def test_a_survivor_whose_file_node_is_missing_still_leaves_its_old_folder(self, box_api, db, checkpoints) -> None:
        """G1 moves outside the enterprise, and the file node of s.txt (in it, shared with dee) is missing.
        Nothing is deleted; s.txt, whose place is not known, is written at the top all the same (no step reads its file
        node), so bob does not read it through G1, and the run is incomplete for that unknown place. The next platform
        full sync, the node still missing, is complete: its unlink takes G1, and s.txt stays dee's alone."""
        box_api.reports_has_collaborations = True
        for user_id in PEOPLE:
            add(box_api, db, user_id)
        box_api.add_folder("fold-o", "Outer", "u-ann")
        box_api.add_folder("g1", "G1", "u-ann", parent="fold-o")
        box_api.add_file("s", "s.txt", "u-ann", parent="g1")
        box_api.collaborate("fold-o", "u-bob")
        box_api.collaborate("s", "u-dee")
        box_api.add_folder("fold-x", "Ext's", "u-ext")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "g1", "fold-x")
        db.missing_file_nodes.add(db.records["s"].id)

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert "g1" in db.records and db.deleted_records == []
        assert connector.full_sync_coverage().complete is False
        assert "s" not in db.readable(mail("u-bob")) and db.records["s"].parent_external_record_id is None
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert unlinked(db, {"g1", "s"}) == {"g1"}
        assert differences(box_api, db, PEOPLE) == {}

    @pytest.mark.parametrize("how", ["the walk ends with a root failed", "a resumed walk skips Outer"])
    async def test_an_item_kept_under_a_folder_that_left_with_it_is_not_read_through_it(self, box_api, db, checkpoints, how) -> None:
        """G1 moves into Ext's, and Box re-owns s.txt with it. dee still sees s.txt at her root; its owner cannot be
        read as, and no listing of this run has it in G1, so s.txt does not stay under G1, which bob reads through
        Outer: neither when the run does not sweep (a root failed) nor when a resumed walk skips Outer. G1 itself, left
        as it is, is unlinked by the next complete platform full sync."""
        box_api.reports_has_collaborations = True
        for user_id in PEOPLE:
            add(box_api, db, user_id)
        box_api.add_folder("fold-o", "Outer", "u-ann")
        box_api.add_folder("g1", "G1", "u-ann", parent="fold-o")
        box_api.add_file("s", "s.txt", "u-ann", parent="g1")
        box_api.collaborate("fold-o", "u-bob")
        box_api.collaborate("s", "u-dee")
        box_api.add_folder("fold-e", "Dee's", "u-dee")
        box_api.add_folder("fold-e2", "Inner", "u-dee", parent="fold-e")
        box_api.collaborate("fold-e", "u-bob")
        box_api.add_folder("fold-x", "Ext's", "u-ext")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        if how == "the walk ends with a root failed":
            move_across_owners(box_api, "g1", "fold-x")
            box_api.fail("GET", "/2.0/folders/fold-e2/items", 500, times=50)
            checkpoints.sync_points.clear()
            await connector.run_sync()
        else:
            budget_left = {"on": True}
            connector._walk_budget = lambda: budget_left["on"]
            box_api.flip("/2.0/folders/fold-e/collaborations", "u-dee", lambda: budget_left.update(on=False))
            checkpoints.sync_points.clear()
            await connector.run_sync()                                # Outer done, Dee's stopped: the walk is owed
            move_across_owners(box_api, "g1", "fold-x")
            budget_left["on"] = True
            await connector.run_sync()                                # resumes: Outer skipped
            assert checkpoints.cursor() is not None

        assert "s" in db.readable(mail("u-dee"))
        assert "s" not in db.readable(mail("u-bob")) and db.records["s"].parent_external_record_id is None
        box_api.faults.clear()
        # After a root failed, the walk is owed: the first platform full sync resumes it, skips the roots it finished,
        # and so is incomplete; the next walks every root.
        resumes = how == "the walk ends with a root failed"
        assert await complete_full_sync(connector, checkpoints, db) == ([False, True] if resumes else [True])
        assert unlinked(db, {"g1", "s"}) == {"g1"}
        assert differences(box_api, db, PEOPLE) == {}

    @pytest.mark.parametrize("owner", ["outside the enterprise", "deactivated, kept available"])
    async def test_an_item_is_not_kept_under_a_folder_whose_listing_failed(self, box_api, db, checkpoints, owner) -> None:
        """Team (shared with bob) holds z.txt, also shared with dee; their owner is one the app cannot act
        as. With no event, z.txt moves into its owner's Private folder, which nobody shares. The walk's listing of Team
        as bob fails, and the walk's next run settles. bob must not read z.txt; dee must."""
        box_api.reports_has_collaborations = True
        add(box_api, db, "u-bob")
        add(box_api, db, "u-dee")
        if owner == "outside the enterprise":
            who = "u-ext"
        else:
            add(box_api, db, "u-ann")
            who = "u-ann"
        box_api.add_folder("fold-t", "Team", who)
        box_api.add_file("z-file", "z.txt", who, parent="fold-t")
        box_api.add_folder("fold-p", "Private", who)
        box_api.collaborate("fold-t", "u-bob")
        box_api.collaborate("z-file", "u-dee")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-t", "z-file"} <= db.readable(mail("u-bob"))
        if who == "u-ann":
            box_api.set_status("u-ann", "inactive", keep_available=True)
            await connector.run_sync()
        box_api.items["z-file"]["parent"] = "fold-p"
        box_api.fail("GET", "/2.0/folders/fold-t/items", 500, times=50, as_user="u-bob")

        checkpoints.sync_points.clear()
        await connector.run_sync()
        assert connector.full_sync_coverage().complete is False
        box_api.faults.clear()
        await connector.run_sync()
        await connector.run_sync()

        assert who_reads(db, {"z-file"}, ["u-bob", "u-dee"]) == {"u-dee": {"z-file"}}
        assert db.records["z-file"].parent_external_record_id is None


    async def test_a_restore_does_not_keep_an_item_under_a_folder_whose_listing_failed(self, box_api, db, checkpoints) -> None:
        """In a restore: ann's Team is shared with bob and dee, and z.txt in it with dee too. While dee is away,
        z.txt moves into ann's Private with no event. dee comes back, and her restore lists her root as her: Team is
        written, but its listing fails, which says nothing of where z.txt is now; so z.txt, at dee's root, does not
        keep Team as its folder, and bob stops reading it."""
        box_api.reports_has_collaborations = True
        for user_id in PEOPLE:
            add(box_api, db, user_id)
        box_api.add_folder("fold-t", "Team", "u-ann")
        box_api.add_file("z-file", "z.txt", "u-ann", parent="fold-t")
        box_api.add_folder("fold-p", "Private", "u-ann")
        box_api.collaborate("fold-t", "u-bob")
        box_api.collaborate("fold-t", "u-dee")
        box_api.collaborate("z-file", "u-dee")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status("u-dee", "inactive")
        await connector.run_sync()
        box_api.items["z-file"]["parent"] = "fold-p"
        assert "z-file" in db.readable(mail("u-bob"))
        box_api.set_status("u-dee", "active")
        box_api.fail("GET", "/2.0/folders/fold-t/items", 500, times=50, as_user="u-dee")

        await connector.run_sync()                                    # incremental: dee's restore

        assert db.records["z-file"].parent_external_record_id is None
        assert "z-file" not in db.readable(mail("u-bob"))


class TestMovesDuringTheWalk:
    """Box moves into cat's folder in the middle of the walk."""

    @pytest.mark.parametrize("run", ["ordinary walk", "platform full sync"])
    @pytest.mark.parametrize("when", ["at Outer's listing", "at dee's root", "at Team's owner read"])
    async def test_a_move_during_the_walk_loses_nothing_and_shares_nothing(self, box_api, db, checkpoints, run, when) -> None:
        """At Outer's listing, discovery has already named ann as Team's owner: the root's owner answers 404 as its
        listing is read, so the root is listed as another who sees it, read again and written as its new owner has it.
        When the walk read Team's place before the move, it never learns Box's new owner: Box, which nobody in PipesHub
        sees now, stays for ann and bob until the next walk, which reads Team's place as cat and asks cat about Box. A
        platform full sync's unlink takes it at once. At Team's owner read, ann's plain 404 does not drop Team: dee,
        who found it, still reads it, so it is walked with its place unknown and read again as its new owner has it."""
        team_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        where = {"at Outer's listing": ("/2.0/folders/fold-o/items", "u-ann"),
                 "at dee's root": ("/2.0/folders/0/items", "u-dee"),
                 "at Team's owner read": ("/2.0/folders/fold-t", "u-ann")}[when]
        box_api.flip(where[0], where[1], lambda: move_across_owners(box_api, "fold-b", "fold-c"))

        await walk_again(connector, checkpoints, db, run)

        stale = run == "ordinary walk" and when == "at Outer's listing"
        assert missing(box_api, db, PEOPLE) == {}
        assert extra(box_api, db, PEOPLE) == (BOX_FOR_ITS_READERS if stale else {})
        await walk_again(connector, checkpoints, db, run)
        assert differences(box_api, db, PEOPLE) == {}

    @pytest.mark.parametrize("then", ["fold-x", "fold-o"], ids=["moved again outside the enterprise", "moved back"])
    async def test_a_folder_moved_again_while_the_sweep_reads_it(self, box_api, db, checkpoints, then) -> None:
        """Box moves into cat's folder, and again as the sweep reads it as cat. Moved back, ann sees it and it is written
        where it is. Moved outside the enterprise, nobody the sweep asks sees it: it stays for ann and bob until the
        platform full sync, which finds Team's place unknown (its owner cannot be acted as) and so is incomplete; the
        next one unlinks Box."""
        team_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "fold-b", "fold-c")
        box_api.flip("/2.0/folders/fold-b", "u-cat", lambda: move_across_owners(box_api, "fold-b", then))

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert missing(box_api, db, ["u-dee"]) == {} and db.deleted_records == []
        assert extra(box_api, db, PEOPLE) == ({} if then == "fold-o" else BOX_FOR_ITS_READERS)
        assert await complete_full_sync(connector, checkpoints, db) == ([True] if then == "fold-o" else [False, True])
        assert differences(box_api, db, PEOPLE) == {}

    @pytest.mark.parametrize("run", ["ordinary walk", "platform full sync"])
    @pytest.mark.parametrize("second", ["fold-d", "fold-x", "fold-o", "fold-p"],
                             ids=["then to dan", "then outside the enterprise", "then back to Outer", "then to ann's private"])
    async def test_a_folder_moved_across_owners_twice(self, box_api, db, checkpoints, run, second) -> None:
        team_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "fold-b", "fold-c")
        await walk_again(connector, checkpoints, db, run)
        assert extra(box_api, db, PEOPLE) == {} and missing(box_api, db, PEOPLE) == {}
        move_across_owners(box_api, "fold-b", second)

        await walk_again(connector, checkpoints, db, run)

        assert extra(box_api, db, PEOPLE) == {} and missing(box_api, db, PEOPLE) == {}
        assert await complete_full_sync(connector, checkpoints, db) == [True]
        assert differences(box_api, db, PEOPLE) == {}


class TestTheOwnersPlainNotFound:
    """Box answers a plain 404 both for a deleted item and for one the user cannot reach. zed (a Box account outside
    PipesHub) owns Shared, shared with bob, who finds it at his root. zed's read of Shared answers a plain 404."""

    @pytest.mark.parametrize("item", ["folder", "file"])
    async def test_a_root_its_seer_still_reads_is_walked(self, box_api, db, checkpoints, item) -> None:
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        if item == "folder":
            box_api.add_folder("shared", "Shared", "u-zed")
            box_api.add_file("file-in", "in.txt", "u-zed", parent="shared")
            expected = {"shared", "file-in"}
        else:
            box_api.add_file("shared", "shared.txt", "u-zed")
            expected = {"shared"}
        box_api.collaborate("shared", "u-bob")
        box_api.fail("GET", f"/2.0/{item}s/shared", 404, as_user="u-zed")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert expected <= db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))

    async def test_a_root_nobody_reads_any_more_is_not_written(self, box_api, db, checkpoints) -> None:
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_file("shared", "shared.txt", "u-zed")
        box_api.collaborate("shared", "u-bob")
        box_api.fail("GET", "/2.0/files/shared", 404, as_user="u-zed")
        box_api.fail("GET", "/2.0/files/shared", 404, as_user="u-bob")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "shared" not in db.records


def gone_file_world(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    api.reports_has_collaborations = True
    add(api, db, "u-ann")
    add(api, db, "u-bob")
    api.add_folder("fold-t", "Team", "u-ann")
    api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
    api.add_file("file-g", "g.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-t", "u-bob")


def fault_on(api: FakeBoxApi, fault: str, path: str) -> None:
    if fault == "429 to the owner":
        api.fail("GET", path, 429, times=50, headers={"Retry-After": "1"}, as_user="u-ann")
    elif fault == "429 to the grantee":
        api.fail("GET", path, 429, times=50, headers={"Retry-After": "1"}, as_user="u-bob")
    elif fault == "throttled mid-sweep":
        api.flip(path, "u-ann", lambda: api.throttle(3600))
    else:
        api.fail("GET", path, 503, times=50, as_user="u-ann")


class TestFailedAsks:
    """An ask that fails with an error that is not final spares its record for the
    full sync in progress, and that record alone."""

    @pytest.mark.parametrize("fault", ["429 to the owner", "429 to the grantee", "throttled mid-sweep", "503 to the owner"])
    async def test_a_failed_ask_keeps_its_record_for_that_full_sync_and_the_next_one_takes_it(self, box_api, db, checkpoints, fault) -> None:
        """f.txt is deleted in Box with no event. A platform full sync's ask about it meets a rate limit or a 5xx: that
        full sync keeps it (or, when the rate limit also cuts what follows, is incomplete), and bob reads it as before.
        g.txt stays. Once Box answers again, the next platform full sync finds nobody who sees f.txt and unlinks it."""
        gone_file_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.items.pop("file-f")
        fault_on(box_api, fault, "/2.0/files/file-f")

        graph = await platform_full_sync(connector, checkpoints, db)

        complete = connector.full_sync_coverage().complete
        assert complete is (fault != "throttled mid-sweep")
        assert graph.unlink_nodes_missed_by_full_sync.await_count == int(complete)
        assert db.live("file-f") and db.live("file-g") and db.deleted_records == []
        assert who_reads(db, {"file-f", "file-g"}, ["u-bob"]) == {"u-bob": {"file-f", "file-g"}}
        box_api.faults.clear()
        box_api._throttle_until = 0.0

        # The rate limit that cut the run left the walk owed: the next platform full sync resumes it, skipping the
        # roots it finished, and is incomplete; the one after walks every root.
        assert await complete_full_sync(connector, checkpoints, db) == ([True] if complete else [False, True])

        assert unlinked(db, {"file-f", "file-g"}) == {"file-f"}
        assert differences(box_api, db, ["u-ann", "u-bob"]) == {}

    async def test_a_failed_ask_spares_its_record_alone(self, box_api, db, checkpoints) -> None:
        """Three records no walk reaches: f.txt (deleted; its asks meet a 503), g.txt (deleted; ann and bob answer 404)
        and x.txt (an outside account's file shared with bob, deleted; no run writes it). One complete platform full
        sync: f.txt is kept, under the same record with the access it had; g.txt and x.txt are unlinked."""
        gone_file_world(box_api, db)
        box_api.add_file("file-x", "x.txt", "u-ext")
        box_api.collaborate("file-x", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        stored, access = db.records["file-f"].id, db.access("file-f")
        assert "file-x" in db.readable(mail("u-bob"))
        for item_id in ("file-f", "file-g", "file-x"):
            box_api.items.pop(item_id)
        box_api.fail("GET", "/2.0/files/file-f", 503, times=50)

        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        assert graph.unlink_nodes_missed_by_full_sync.await_count == 1
        assert db.live("file-f") and db.records["file-f"].id == stored and db.access("file-f") == access
        assert unlinked(db, {"file-f", "file-g", "file-x"}) == {"file-g", "file-x"}

    async def test_a_graph_read_that_fails_in_the_sweep_leaves_the_full_sync_incomplete(self, box_api, db, checkpoints) -> None:
        """The sweep cannot read an account's stored records from the graph: it cannot know what is stored that no walk
        reached, so the full sync is incomplete and its unlink does not run. f.txt, deleted with no event, stays."""
        gone_file_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.items.pop("file-f")
        db.failing.add("get_records_owned_by")

        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert db.live("file-f")
        db.failing.discard("get_records_owned_by")
        # The walk is owed: the next platform full sync resumes it, and its roots skipped make it incomplete.
        assert await complete_full_sync(connector, checkpoints, db) == [False, True]
        assert unlinked(db, {"file-f", "file-g"}) == {"file-f"}

    async def test_a_walk_cut_short_sweeps_nothing_and_unlinks_nothing(self, box_api, db, checkpoints, monkeypatch: pytest.MonkeyPatch) -> None:
        """Box moves into Ext's; the walk is stopped by the run's budget before its last root: no sweep, and the
        platform full sync is incomplete, so nothing is unlinked."""
        team_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_across_owners(box_api, "fold-b", "fold-x")
        calls = {"n": 0}

        def budget() -> bool:
            calls["n"] += 1
            return calls["n"] < 4

        monkeypatch.setattr(connector, "_walk_budget", budget)
        before = len(box_api.requests)
        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert [r for r in box_api.requests[before:] if r.path == "/2.0/folders/fold-b"] == []
        assert unlinked(db, set(db.records)) == set() and db.deleted_records == []

    async def test_a_move_between_a_walks_runs_is_set_right_by_its_event_once_the_walk_settles(self, box_api, db, checkpoints) -> None:
        """A walk's first run finishes Outer and stops in Dee's; Box then moves into cat's folder; the next run resumes,
        skips Outer and settles with Box still under it (the declared limit of a resumed walk: a record the first run
        reached counts as reached). Box logs the move after the walk's anchor, and the event stream replays it once
        the walk settles."""
        team_world(box_api, db)
        box_api.add_folder("fold-e", "Dee's", "u-dee")
        box_api.add_folder("fold-e2", "Inner", "u-dee", parent="fold-e")
        box_api.collaborate("fold-e", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        budget_left = {"on": True}
        connector._walk_budget = lambda: budget_left["on"]
        box_api.flip("/2.0/folders/fold-e/collaborations", "u-dee", lambda: budget_left.update(on=False))
        checkpoints.sync_points.clear()
        await connector.run_sync()
        move_across_owners(box_api, "fold-b", "fold-c")
        box_api.add_event("MOVE", {"type": "folder", "id": "fold-b", "item_type": "folder", "name": "Box",
                                        "owned_by": {"type": "user", "id": "u-cat", "login": mail("u-cat")}})
        budget_left["on"] = True
        await connector.run_sync()
        assert checkpoints.cursor() is not None

        await connector.run_sync()

        assert differences(box_api, db, PEOPLE) == {}


def listed_since(api: FakeBoxApi, since: int) -> list[str]:
    """The folder listings read after ``since`` (a resumed walk lists none of the roots it skips)."""
    return [r.path for r in api.requests[since:] if r.path.endswith("/items")]


def kept_folder_world(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """zed's Bob's (shared with bob) holds Nested (shared with ann), which holds old.txt. zed is a PipesHub user at first."""
    for user_id in ("u-ann", "u-bob", "u-zed"):
        add(api, db, user_id)
    api.add_folder("fold-bob", "Bob's", "u-zed")
    api.collaborate("fold-bob", "u-bob")
    api.add_folder("fold-nest", "Nested", "u-zed", parent="fold-bob")
    api.collaborate("fold-nest", "u-ann")
    api.add_file("file-old", "old.txt", "u-zed", parent="fold-nest")
    api.add_folder("fold-own", "Mine", "u-zed")
    api.add_file("file-mine", "salaries.xlsx", "u-zed", parent="fold-own")
    api.add_folder("fold-sub", "Sub", "u-zed", parent="fold-own")
    api.add_file("file-in", "in.txt", "u-zed", parent="fold-sub")


async def zed_away_and_back(api: FakeBoxApi, db: FakeBoxRecordsDb, connector: Any, arrival: str) -> set[str]:  # noqa: ANN401
    """zed leaves PipesHub and Box (content kept available). While zed is away, with no event, bob's share of Bob's is
    removed and ``arrival`` happens in Nested; zed comes back to Box only. What arrived, with what is under it."""
    db.active_emails.discard(mail("u-zed"))
    api.set_status("u-zed", "inactive", keep_available=True)
    await connector.run_sync()
    api.collaborations["fold-bob"] = []
    if arrival == "new file":
        api.add_file("file-new", "new.txt", "u-zed", parent="fold-nest")
        came = {"file-new"}
    elif arrival == "file moved in":
        api.items["file-mine"]["parent"] = "fold-nest"
        came = {"file-mine"}
    elif arrival == "new folder holding a new file":
        api.add_folder("fold-fresh", "Fresh", "u-zed", parent="fold-nest")
        api.add_file("file-fresh", "fresh.txt", "u-zed", parent="fold-fresh")
        came = {"fold-fresh", "file-fresh"}
    else:
        api.items["fold-sub"]["parent"] = "fold-nest"
        came = {"fold-sub", "file-in"}
    api.set_status("u-zed", "active")
    return came


def spare_world(api: FakeBoxApi, db: FakeBoxRecordsDb, *, depth: int) -> None:
    """zed (a Box account outside PipesHub, the app can act as it) owns Bob's (shared with bob); ``depth`` plain folders
    lie between Bob's and Nested (shared with ann), which holds old.txt."""
    add(api, db, "u-ann")
    add(api, db, "u-bob")
    add(api, db, "u-zed", pipeshub=False)
    api.add_folder("fold-bob", "Bob's", "u-zed")
    api.collaborate("fold-bob", "u-bob")
    above = "fold-bob"
    for n in range(depth):
        api.add_folder(f"fold-x{n}", f"X{n}", "u-zed", parent=above)
        above = f"fold-x{n}"
    api.add_folder("fold-nest", "Nested", "u-zed", parent=above)
    api.collaborate("fold-nest", "u-ann")
    api.add_file("file-old", "old.txt", "u-zed", parent="fold-nest")


class TestWhatTheRunCannotVouchFor:
    """A walk lists a folder shared with a PipesHub user (Nested, ann's) and writes what it holds under it, and Nested
    under the stored folder above it (Bob's), which no walk lists. When the run's read of Bob's fails, its stored grants
    are kept as stored (bob's, which Box removed), and they reach what is stored under it. What the walk placed there
    anew (new, or moved in) must not take them on: it goes to the top until a read of Bob's succeeds."""

    @pytest.mark.parametrize("arrival", ["new file", "file moved in", "folder moved in", "new folder holding a new file"])
    @pytest.mark.parametrize("run", ["ordinary walk", "platform full"])
    async def test_what_a_walk_places_anew_under_a_folder_whose_read_fails_does_not_take_on_its_stored_grants(
        self, box_api, db, checkpoints, run, arrival,
    ) -> None:
        kept_folder_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-bob", "fold-nest", "file-old"} <= db.readable(mail("u-bob"))
        came = await zed_away_and_back(box_api, db, connector, arrival)
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")

        await walk_again(connector, checkpoints, db, run)

        assert not db.readable(mail("u-bob")) & came, sorted(db.readable(mail("u-bob")))
        top = {"folder moved in": "fold-sub", "new folder holding a new file": "fold-fresh"}.get(arrival) or next(iter(came))
        assert db.live(top) and db.records[top].parent_external_record_id is None
        if arrival == "new folder holding a new file":
            # Only the topmost arrival moves: the new file stays in the new folder.
            assert db.records["file-fresh"].parent_external_record_id == "fold-fresh"
        # What is stored under Bob's keeps its place there while its read fails (a declared limit): bob keeps it.
        assert db.records["file-old"].parent_external_record_id == "fold-nest"
        assert db.records["fold-nest"].parent_external_record_id == "fold-bob"
        if arrival == "folder moved in":
            assert db.records["file-in"].parent_external_record_id == "fold-sub"

    @pytest.mark.parametrize("run", ["ordinary walk", "platform full"])
    async def test_control_when_the_read_succeeds_what_arrived_stays_where_box_has_it(self, box_api, db, checkpoints, run) -> None:
        kept_folder_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        came = await zed_away_and_back(box_api, db, connector, "file moved in")

        await walk_again(connector, checkpoints, db, run)

        assert db.records["file-mine"].parent_external_record_id == "fold-nest"
        assert "file-mine" in db.readable(mail("u-ann")) and not db.readable(mail("u-bob")) & (came | {"fold-bob", "fold-nest"})
        assert extra(box_api, db, ["u-ann", "u-bob"]) == {}

    @pytest.mark.parametrize("run", ["ordinary walk", "platform full"])
    async def test_a_failed_sweep_ask_vouches_for_nothing_under_it(self, box_api, db, checkpoints, run) -> None:
        """zed is a Box account outside PipesHub. bob's walk wrote Bob's while bob could see it. His share is removed
        with no event, and new.txt is added to Nested. Now no walk reaches Bob's, and the sweep's ask about it fails as
        zed (a 5xx): the full sync in progress keeps it, with bob's grant. new.txt, which ann's walk writes in Nested,
        goes to the top."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-bob", "Bob's", "u-zed")
        box_api.collaborate("fold-bob", "u-bob")
        box_api.add_folder("fold-nest", "Nested", "u-zed", parent="fold-bob")
        box_api.collaborate("fold-nest", "u-ann")
        box_api.add_file("file-old", "old.txt", "u-zed", parent="fold-nest")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-bob", "fold-nest", "file-old"} <= db.readable(mail("u-bob"))
        box_api.collaborations["fold-bob"] = []
        box_api.add_file("file-new", "new.txt", "u-zed", parent="fold-nest")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")

        await walk_again(connector, checkpoints, db, run)

        assert db.live("fold-bob") and "fold-bob" in db.readable(mail("u-bob"))      # kept: the ask failed
        assert "file-new" not in db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))
        assert db.live("file-new") and db.records["file-new"].parent_external_record_id is None
        assert db.records["file-old"].parent_external_record_id == "fold-nest"

    async def test_an_arrival_moved_to_the_top_keeps_that_place_when_the_reread_applies_its_own_grants(
        self, box_api, db, checkpoints,
    ) -> None:
        """Both rules on one record. salaries.xlsx, shared with dee, moves into Nested while zed is away, and the read of
        Bob's keeps failing. The full sync's walk writes it in Nested and then moves it to the top. Then Box removes dee's
        share with no event. The next incremental run's re-read cannot vouch for Bob's, so the record is undecided there:
        it applies the record's whole own list (dee's share goes) and writes it at its stored place, the top, not back
        in Nested. Nobody reads it through Bob's at any point."""
        kept_folder_world(box_api, db)
        add(box_api, db, "u-dee")
        box_api.collaborate("file-mine", "u-dee")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await zed_away_and_back(box_api, db, connector, "file moved in")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")
        await walk_again(connector, checkpoints, db, "ordinary walk")
        assert db.records["file-mine"].parent_external_record_id is None
        assert "file-mine" in db.readable(mail("u-dee")) and "file-mine" not in db.readable(mail("u-bob"))
        box_api.collaborations["file-mine"] = []
        mark = len(db.record_batches)

        await connector.run_sync()                                    # incremental: the re-read, not the walk

        rewritten = [r for batch in db.record_batches[mark:] for r in batch if r.external_record_id == "file-mine"]
        assert rewritten and all(r.parent_external_record_id is None for r in rewritten)
        assert db.records["file-mine"].parent_external_record_id is None
        assert not {u for u in ("u-ann", "u-bob", "u-dee") if "file-mine" in db.readable(mail(u))}

    @pytest.mark.parametrize("run", ["incremental", "ordinary walk"])
    async def test_a_record_nobody_reads_moved_under_a_folder_whose_read_fails_is_not_written_there(
        self, box_api, db, checkpoints, run,
    ) -> None:
        """zed, a Box account outside PipesHub, shares Bob's and salaries.xlsx with bob. While zed is away, with no event,
        bob's shares are removed and salaries.xlsx moves into Nested, inside Bob's. zed comes back, and the read of
        Bob's keeps failing. The re-read cannot decide salaries.xlsx (under Bob's) and nobody reads it now: its own
        grants go and it is not written, so it is not placed in Nested, where Bob's stale grant would reach it. A record
        the re-read can decide is the only kind the moved-record rule writes."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-bob", "Bob's", "u-zed")
        box_api.collaborate("fold-bob", "u-bob")
        box_api.add_folder("fold-nest", "Nested", "u-zed", parent="fold-bob")
        box_api.add_folder("fold-own", "Mine", "u-zed")
        box_api.add_file("file-mine", "salaries.xlsx", "u-zed", parent="fold-own")
        box_api.collaborate("file-mine", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-bob", "fold-nest", "file-mine"} <= db.readable(mail("u-bob"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.collaborations["fold-bob"] = []
        box_api.collaborations["file-mine"] = []
        box_api.items["file-mine"]["parent"] = "fold-nest"
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")

        if run == "incremental":
            await connector.run_sync()
        else:
            await walk_again(connector, checkpoints, db, run)

        assert "file-mine" not in db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))
        assert db.records["file-mine"].parent_external_record_id == "fold-own"

    @pytest.mark.parametrize("depth", [1, 2])
    @pytest.mark.parametrize("run", ["ordinary walk", "platform full"])
    async def test_a_failed_sweep_ask_folders_up_vouches_for_nothing_under_the_folders_it_wrote(
        self, box_api, db, checkpoints, run, depth,
    ) -> None:
        """As the sweep case above, with ``depth`` folders between Bob's and Nested. The sweep writes them (Box
        shows them to zed) under Bob's, whose ask fails, so Bob's stale grant reaches them: what arrived in Nested is
        under Bob's however far up, and goes to the top."""
        spare_world(box_api, db, depth=depth)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-old" in db.readable(mail("u-bob"))
        box_api.collaborations["fold-bob"] = []
        box_api.add_file("file-new", "new.txt", "u-zed", parent="fold-nest")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")

        await walk_again(connector, checkpoints, db, run)

        assert "file-new" not in db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))
        assert db.live("file-new") and db.records["file-new"].parent_external_record_id is None
        assert db.records["fold-x0"].parent_external_record_id == "fold-bob"
        assert db.records["file-old"].parent_external_record_id == "fold-nest"

    @pytest.mark.parametrize("run", ["ordinary walk", "platform full"])
    async def test_what_arrived_goes_back_where_box_has_it_at_the_next_walk_after_the_fault(
        self, box_api, db, checkpoints, run,
    ) -> None:
        """The declared bound. After the sweep's ask about Bob's fails, new.txt is at the top. When the fault ends,
        incremental runs do not move it back: nothing in them reads Bob's. The next walk, which the sweep or the re-read
        can vouch for, puts it back in Nested, and ann reads it again; bob never does."""
        spare_world(box_api, db, depth=0)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.collaborations["fold-bob"] = []
        box_api.add_file("file-new", "new.txt", "u-zed", parent="fold-nest")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")
        await walk_again(connector, checkpoints, db, run)
        assert db.records["file-new"].parent_external_record_id is None
        box_api.faults.clear()

        await connector.run_sync()                                    # incremental: nothing reads Bob's
        assert db.records["file-new"].parent_external_record_id is None
        assert "file-new" not in db.readable(mail("u-bob"))
        await walk_again(connector, checkpoints, db, run)

        assert db.records["file-new"].parent_external_record_id == "fold-nest"
        assert "file-new" in db.readable(mail("u-ann")) and "file-new" not in db.readable(mail("u-bob"))

    @pytest.mark.parametrize("run", ["ordinary walk", "platform full"])
    async def test_a_run_that_fails_after_its_walk_still_places_what_arrived(self, box_api, db, checkpoints, run) -> None:
        """The run raises after the walk (a later step fails): what arrived under Bob's still goes to the top,
        because the placement runs however the run ends."""
        kept_folder_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await zed_away_and_back(box_api, db, connector, "new file")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")
        connector._replay_share_history = AsyncMock(side_effect=RuntimeError("a later step failed"))

        with pytest.raises(RuntimeError, match="a later step failed"):
            await walk_again(connector, checkpoints, db, run)

        assert db.records["file-new"].parent_external_record_id is None
        assert "file-new" not in db.readable(mail("u-bob"))

    async def test_a_failed_write_at_the_top_keeps_the_walk_owed_until_a_later_run_places_it(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """The write that takes new.txt to the top fails. The walk must not settle: settled, the next run would be an
        incremental one that never reads new.txt again, and bob would keep reading it through Bob's stale grant. It
        stays owed, and the next run walks again, counts new.txt as arrived and takes it to the top."""
        kept_folder_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await zed_away_and_back(box_api, db, connector, "new file")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")
        write, failed = db.on_new_records, []

        async def on_new_records(records_with_permissions: list[tuple[Any, list[Any]]]) -> None:
            if not failed and any(r.external_record_id == "file-new" and r.parent_external_record_id is None
                                  for r, _ in records_with_permissions):
                failed.append(True)
                raise RuntimeError("database unavailable")
            await write(records_with_permissions)

        monkeypatch.setattr(db, "on_new_records", on_new_records)
        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert failed and db.records["file-new"].parent_external_record_id == "fold-nest"
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert db.records["file-new"].parent_external_record_id is None
        assert "file-new" not in db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))

    async def test_a_failed_write_at_the_top_whose_checkpoint_save_fails_is_still_placed_before_the_walk_settles(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """As above, and the save of the checkpoint that names new.txt fails too, so the stored one is the earlier save:
        finished roots, swept or not, and no word of new.txt. Resumed, the next walk would skip the root that holds
        new.txt and settle with bob still reading it through Bob's stale grant. It walks afresh instead, and takes
        new.txt to the top before it settles."""
        monkeypatch.setattr(box_connector_module, "CHECKPOINT_EVERY", 1)
        kept_folder_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await zed_away_and_back(box_api, db, connector, "new file")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")
        write, failed = db.on_new_records, []

        async def on_new_records(records_with_permissions: list[tuple[Any, list[Any]]]) -> None:
            if not failed and any(r.external_record_id == "file-new" and r.parent_external_record_id is None
                                  for r, _ in records_with_permissions):
                failed.append(True)
                raise RuntimeError("database unavailable")
            await write(records_with_permissions)

        save = WalkState.save_checkpoint

        async def save_checkpoint(state: WalkState, checkpoint: WalkCheckpoint) -> bool:
            return False if checkpoint.arrivals and len(failed) == 1 else await save(state, checkpoint)

        monkeypatch.setattr(db, "on_new_records", on_new_records)
        monkeypatch.setattr(WalkState, "save_checkpoint", save_checkpoint)
        checkpoints.sync_points.clear()
        await connector.run_sync()
        failed.append(True)

        stored = await connector._walk_state.read_checkpoint()
        assert stored is not None and stored.completed_roots and not stored.arrivals
        assert db.records["file-new"].parent_external_record_id == "fold-nest"
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert db.records["file-new"].parent_external_record_id is None
        assert "file-new" not in db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))
        assert checkpoints.cursor() is not None

    async def test_a_failed_write_at_the_top_in_a_run_that_ends_early_is_kept_on_the_checkpoint(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """The run raises after its walk, so the write that takes new.txt to the top runs at its end and fails, and so
        does the write of the owed walk that would name new.txt. The checkpoint stored before then has finished roots.
        The checkpoint is saved naming new.txt, so the next run walks again rather than skip new.txt's root, and takes
        it to the top before it settles."""
        monkeypatch.setattr(box_connector_module, "CHECKPOINT_EVERY", 1)
        kept_folder_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await zed_away_and_back(box_api, db, connector, "new file")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")
        write, failed = db.on_new_records, []

        async def on_new_records(records_with_permissions: list[tuple[Any, list[Any]]]) -> None:
            if not failed and any(r.external_record_id == "file-new" and r.parent_external_record_id is None
                                  for r, _ in records_with_permissions):
                failed.append(True)
                raise RuntimeError("database unavailable")
            await write(records_with_permissions)

        owe = WalkState.owe

        async def owe_failing(state: WalkState, owed: OwedWalk) -> None:
            if owed.arrivals and len(failed) == 1:
                raise RuntimeError("sync point store unavailable")
            await owe(state, owed)

        monkeypatch.setattr(db, "on_new_records", on_new_records)
        monkeypatch.setattr(WalkState, "owe", owe_failing)
        replay = connector._replay_share_history
        connector._replay_share_history = AsyncMock(side_effect=RuntimeError("a later step failed"))
        checkpoints.sync_points.clear()
        with pytest.raises(RuntimeError, match="a later step failed"):
            await connector.run_sync()
        failed.append(True)
        connector._replay_share_history = replay

        assert db.records["file-new"].parent_external_record_id == "fold-nest"
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert db.records["file-new"].parent_external_record_id is None
        assert "file-new" not in db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))
        assert checkpoints.cursor() is not None

    async def test_a_failed_ask_of_a_returning_accounts_restore_vouches_for_nothing_under_it(
        self, box_api, db, checkpoints,
    ) -> None:
        """``_sweep_returning``: ann's Shared (shared with bob) holds Sub. While ann is away, with no event,
        Box moves Shared into zed's Z (zed, outside PipesHub, now owns both), removes bob's share, shares Sub with ann and
        adds new.txt to Sub. ann comes back: her restore walks her root, where Sub is, and keeps Sub under Shared (its
        stored folder, which the restore did not reach). Its sweep then asks about Shared, still stored as ann's, and
        the ask fails: Shared is kept with bob's stale grant, so new.txt, which arrived under it, goes to the top."""
        add(box_api, db, "u-ann")
        add(box_api, db, "u-bob")
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-z", "Z", "u-zed")
        box_api.add_folder("fold-s", "Shared", "u-ann")
        box_api.collaborate("fold-s", "u-bob")
        box_api.add_folder("fold-u", "Sub", "u-ann", parent="fold-s")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-s", "fold-u"} <= db.readable(mail("u-bob"))
        box_api.set_status("u-ann", "inactive", keep_available=True)
        await connector.run_sync()                                    # ann withdrawn
        move_across_owners(box_api, "fold-s", "fold-z")
        box_api.collaborations["fold-s"] = []
        box_api.collaborate("fold-u", "u-ann")
        box_api.add_file("file-new", "new.txt", "u-zed", parent="fold-u")
        box_api.set_status("u-ann", "active")
        box_api.fail("GET", "/2.0/folders/fold-s", 503, times=100_000, as_user="u-ann")

        await connector.run_sync()                                    # incremental: ann's restore

        assert db.live("file-new") and db.records["file-new"].parent_external_record_id is None
        assert "file-new" not in db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))


class TestMovedWhileAwayAndTheUnlink:
    """zed's Team (shared with bob) holds plan.txt. While zed is away, with no event, plan.txt moves to zed's own folder.
    On zed's return the re-read finds it moved and read by nobody in PipesHub. A platform full run leaves it to its
    unlink, as one no walk sees; a run with no unlink writes it where it is now. Either way bob does not read it through
    Team."""

    @pytest.mark.parametrize("run", ["ordinary walk", "platform full, complete", "platform full, cut short"])
    async def test_a_record_moved_while_its_owner_was_away_is_not_read_at_its_old_place(self, box_api, db, checkpoints, run) -> None:
        for user_id in ("u-ann", "u-bob", "u-zed"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", "u-bob")
        box_api.add_folder("fold-own", "Mine", "u-zed")
        box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
        box_api.add_folder("fold-ann", "Ann's", "u-ann")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-plan" in db.readable(mail("u-bob"))
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items["file-plan"]["parent"] = "fold-own"
        box_api.set_status("u-zed", "active")
        if run == "platform full, cut short":
            box_api.fail("GET", "/2.0/folders/fold-ann/items", 503, times=100_000)

        await walk_again(connector, checkpoints, db, "ordinary walk" if run == "ordinary walk" else "platform full")

        assert "file-plan" not in db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))
        if run == "platform full, complete":
            assert connector.full_sync_coverage().complete and unlinked(db, {"file-plan"}) == {"file-plan"}
        else:
            # No unlink follows: written where Box has it now.
            assert not connector.full_sync_coverage().complete or run == "ordinary walk"
            assert db.live("file-plan") and db.records["file-plan"].parent_external_record_id == "fold-own"

    @pytest.mark.parametrize("bob", ["bob inactive in PipesHub", "bob walked"])
    @pytest.mark.parametrize("carol", ["outside PipesHub", "walked"])
    @pytest.mark.parametrize("item", ["file", "folder"])
    async def test_a_walk_that_sees_a_moved_record_does_not_keep_it_readable_at_its_old_place(
        self, box_api, db, checkpoints, item, carol, bob,
    ) -> None:
        """zed's Team (shared with bob) holds plan.txt (or Sub with in.txt),
        shared with ann and carol. While zed is away, with no event, Box moves it into zed's Up/Dest and removes ann's
        share. zed comes back, and the read of Dest as zed keeps failing. In a platform full run carol's walk, when she
        is a PipesHub user, sees it at its new place. Nobody reads it through Team: the walk writes it where Box has it,
        and under a folder the run cannot vouch for it goes to the top."""
        for user_id in ("u-ann", "u-bob", "u-zed"):
            add(box_api, db, user_id)
        add(box_api, db, "u-carol", pipeshub=carol == "walked")
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", "u-bob")
        box_api.add_folder("fold-up", "Up", "u-zed")
        box_api.add_folder("fold-dest", "Dest", "u-zed", parent="fold-up")
        if item == "file":
            box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
            top, inside = "file-plan", {"file-plan"}
        else:
            box_api.add_folder("fold-sub", "Sub", "u-zed", parent="fold-team")
            box_api.add_file("file-in", "in.txt", "u-zed", parent="fold-sub")
            top, inside = "fold-sub", {"fold-sub", "file-in"}
        box_api.collaborate(top, "u-ann")
        box_api.collaborate(top, "u-carol")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        if bob == "bob inactive in PipesHub":
            db.active_emails.discard(mail("u-bob"))
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items[top]["parent"] = "fold-dest"
        box_api.collaborations[top] = [c for c in box_api.collaborations[top] if c["accessible_by"]["id"] != "u-ann"]
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/folders/fold-dest", 503, times=100_000, as_user="u-zed")

        await platform_full_sync(connector, checkpoints, db)

        assert not inside & db.readable(mail("u-bob")), sorted(db.readable(mail("u-bob")))
        assert not inside & db.readable(mail("u-ann")), sorted(db.readable(mail("u-ann")))
        assert all(db.records[x].parent_external_record_id != "fold-team" for x in inside if db.live(x))

    async def test_a_moved_record_left_to_an_unlink_that_fails_keeps_no_grant_box_removed(self, box_api, db, checkpoints) -> None:
        """zed's Team holds plan.txt, shared with bob directly. While zed is away, with no event, Box moves it
        into Mine and removes bob's share. The platform full run is complete and leaves the moved record to its unlink,
        taking its own grants off first; the unlink then fails. plan.txt stays at its old place, and bob, whose share Box
        removed, does not read it."""
        for user_id in ("u-ann", "u-bob", "u-zed"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.add_folder("fold-own", "Mine", "u-zed")
        box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
        box_api.collaborate("file-plan", "u-bob")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-plan" in db.readable(mail("u-bob"))
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items["file-plan"]["parent"] = "fold-own"
        box_api.collaborations["file-plan"] = []
        box_api.set_status("u-zed", "active")
        checkpoints.sync_points.clear()
        graph = runner_graph(db)
        graph.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=RuntimeError("the unlink failed"))

        await run_sync_task(
            connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"), start_status=AppStatus.FULL_SYNCING.value,
        )

        assert connector.full_sync_coverage().complete and db.live("file-plan")
        assert db.records["file-plan"].parent_external_record_id == "fold-team"
        assert "file-plan" not in db.readable(mail("u-bob"))

    async def test_a_record_set_aside_at_its_old_place_is_moved_by_the_next_walk_that_sees_it(self, box_api, db, checkpoints) -> None:
        """The set-aside and the move above on one record. zed's Team (shared with bob, who is walked) holds
        plan.txt, shared with ann and carol, who is outside PipesHub. While zed is away, with no event, Box moves
        plan.txt into Up/Dest and removes ann's share; zed comes back, and the read of Dest as zed keeps failing; dan's
        listing fails too, so no platform run is complete.
        - Run 1, a platform full run: the re-read sets plan.txt aside, and as the run ends incomplete writes it at its
          stored place, Team, with its own full list: ann loses it (bob reads it through Team: the stale place).
        - Run 2, carol now a PipesHub user: her walk sees plan.txt in Dest and writes it there; Dest cannot be vouched
          for, so it goes to the top. Nothing keeps it under Team: bob loses it, carol keeps it.
        - Run 3, the faults over: a complete platform full sync puts it in Dest; carol reads it, nobody else."""
        for user_id in ("u-ann", "u-bob", "u-zed", "u-dan"):
            add(box_api, db, user_id)
        add(box_api, db, "u-carol", pipeshub=False)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", "u-bob")
        box_api.add_folder("fold-up", "Up", "u-zed")
        box_api.add_folder("fold-dest", "Dest", "u-zed", parent="fold-up")
        box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
        box_api.collaborate("file-plan", "u-ann")
        box_api.collaborate("file-plan", "u-carol")
        box_api.add_folder("fold-dan", "Dan's", "u-dan")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items["file-plan"]["parent"] = "fold-dest"
        box_api.collaborations["file-plan"] = [c for c in box_api.collaborations["file-plan"] if c["accessible_by"]["id"] != "u-ann"]
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/folders/fold-dest", 503, times=100_000, as_user="u-zed")
        box_api.fail("GET", "/2.0/folders/fold-dan/items", 503, times=100_000)

        await platform_full_sync(connector, checkpoints, db)          # run 1
        assert not connector.full_sync_coverage().complete
        assert db.records["file-plan"].parent_external_record_id == "fold-team"
        assert "file-plan" not in db.readable(mail("u-ann"))

        db.active_emails.add(mail("u-carol"))
        await platform_full_sync(connector, checkpoints, db)          # run 2
        assert db.records["file-plan"].parent_external_record_id is None
        assert "file-plan" in db.readable(mail("u-carol"))
        assert "file-plan" not in db.readable(mail("u-bob")) | db.readable(mail("u-ann"))

        box_api.faults.clear()
        for _ in range(3):                                            # run 3 (a resumed walk may need one more)
            await platform_full_sync(connector, checkpoints, db)
            if connector.full_sync_coverage().complete:
                break
        assert connector.full_sync_coverage().complete
        assert db.records["file-plan"].parent_external_record_id == "fold-dest"
        assert [u for u in ("u-ann", "u-bob", "u-carol", "u-dan") if "file-plan" in db.readable(mail(u))] == ["u-carol"]

    async def test_a_record_set_aside_is_written_when_the_walk_leaves_the_run_incomplete(self, box_api, db, checkpoints) -> None:
        """The set-aside on the walk's coverage. As above, but Dest's collaborator list comes back in part (the read itself is
        complete) and the run resumes a walk an earlier run left unfinished, so its coverage is incomplete and nothing is
        unlinked. The set-aside record is written at its stored place with its own full list: ann, whose share Box
        removed, does not read it."""
        for user_id in ("u-ann", "u-bob", "u-zed", "u-dan", "u-eve"):
            add(box_api, db, user_id)
        db.active_emails.discard(mail("u-bob"))
        db.active_emails.discard(mail("u-ann"))                      # linked, not walked: no walk lists plan.txt
        add(box_api, db, "u-carol", pipeshub=False)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", "u-bob")
        box_api.add_folder("fold-up", "Up", "u-zed")
        box_api.add_folder("fold-dest", "Dest", "u-zed", parent="fold-up")
        box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
        box_api.collaborate("file-plan", "u-ann")
        box_api.collaborate("file-plan", "u-carol")
        box_api.add_folder("fold-dan", "Dan's", "u-dan")
        box_api.add_folder("fold-eve", "Eve's", "u-eve")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/folders/fold-dan/items", 503, times=100_000)
        await platform_full_sync(connector, checkpoints, db)          # finishes Eve's, not the walk
        box_api.faults.clear()
        box_api.items["file-plan"]["parent"] = "fold-dest"
        box_api.collaborations["file-plan"] = [c for c in box_api.collaborations["file-plan"] if c["accessible_by"]["id"] != "u-ann"]
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/folders/fold-dest/collaborations", 503, times=100_000, as_user="u-zed")

        await platform_full_sync(connector, checkpoints, db)          # resumes it

        assert not connector.full_sync_coverage().complete and connector._read_complete
        assert db.records["file-plan"].parent_external_record_id == "fold-team"
        assert "file-plan" not in db.readable(mail("u-ann"))

    @pytest.mark.parametrize("before", ["an incremental run", "a complete platform full sync"])
    async def test_a_moved_record_in_a_platform_full_sync_whose_preparation_failed_is_written_where_box_has_it(
        self, box_api, db, checkpoints, before,
    ) -> None:
        """The world above: zed's Team (shared with bob) holds plan.txt; ann is walked. While zed is
        away, with no event, plan.txt moves into Mine; zed comes back, and the next run is a platform full sync whose
        preparation failed. It keeps the cursor and runs incrementally, and the platform unlinks nothing after it, so
        its coverage must read incomplete: the moved record is written where Box has it, not left to an unlink that
        never comes. bob does not read it through Team, then or after the next complete run."""
        for user_id in ("u-ann", "u-bob", "u-zed"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", "u-bob")
        box_api.add_folder("fold-own", "Mine", "u-zed")
        box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
        box_api.add_folder("fold-ann", "Ann's", "u-ann")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        if before == "a complete platform full sync":
            await platform_full_sync(connector, checkpoints, db)
        box_api.items["file-plan"]["parent"] = "fold-own"
        box_api.set_status("u-zed", "active")

        await run_sync_task(
            connector, CONNECTOR_ID, runner_graph(db), logging.getLogger("test.box.runner"),
            start_status=AppStatus.FULL_SYNCING.value, sync_points_reset=False,
        )

        assert "file-plan" not in db.readable(mail("u-bob"))
        assert db.records["file-plan"].parent_external_record_id == "fold-own"
        await platform_full_sync(connector, checkpoints, db)
        assert "file-plan" not in db.readable(mail("u-bob"))

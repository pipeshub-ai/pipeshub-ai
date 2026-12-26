"""The Box owner filter (``owner_ids``): owners outside the enterprise, a held filter, and what runs learn under it.

The same fakes and company as ``test_box_scope_behaviour`` (alice 11, bob 12, carol 13, dan 14). zed (Box ID 99) is
outside the enterprise: the app cannot act as zed, and zed's items shared with PipesHub users are stored with no drive,
so only their stored owner's login ties them to zed. erin (15) cannot sign in and her content is kept available to her
collaborators: it is stored with no drive too.
"""

from __future__ import annotations

import pytest
from box_behaviour_fakes import CONNECTOR_ID, ready_connector
from box_walk_worlds import platform_full_sync
from test_box_scope_behaviour import (
    ALICE,
    BOB,
    CAROL,
    DAN,
    DOCS,
    EVERYTHING,
    FLYER,
    MINE,
    NOTES,
    OWNER_STATE_KEY,
    OWNERS_MARK,
    PLAN,
    PRIV,
    PUB,
    SCOPE_HELD_ITEM,
    SECRET,
    SPEC,
    SUB,
    TODO,
    again_as_a_full_sync,
    company,
    deleted,
    is_incremental,
    listed,
    login,
    move,
    no_full_sync_retry_owed,  # noqa: F401 - autouse: no test starts owing the platform's full sync retry
    reads,
    record_ids,
    reindex_batch,
    scoped_connector,
    set_filters,
    touched,
    upload,
)

from app.connectors.core.registry.filters import FilterCollection

ALICES = {DOCS, SUB, SPEC, PLAN, PRIV, SECRET, NOTES}
HELD_TITLE = "Box: owners in the owner filter were not found"


def zed_shares_a_file_with_alice(api) -> str:
    api.add_file("901", "zed.txt", "99", parent="0")
    return api.collaborate("901", ALICE)


def held_notices(connector) -> list[str]:
    return [c.kwargs["message"] for c in connector.notify.await_args_list if c.kwargs.get("title") == HELD_TITLE]


class TestOwnersWithNoDrive:
    """Under In, an owner named by Box ID whose records have no drive: a fresh read names them, and what is stored
    alone names only their login. A record that cannot be matched is unsure, never outside."""

    @pytest.mark.parametrize("zed", ["99", "99@box.test"], ids=["by-box-id", "by-login"])
    async def test_an_owner_outside_the_enterprise_kept_by_in_survives_a_reindex(self, box_api, db, checkpoints, zed) -> None:
        company(box_api, db)
        zed_shares_a_file_with_alice(box_api)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, zed))
        await connector.run_sync()
        assert "901" in db.records and "901" in reads(db, ALICE)
        assert connector.full_sync_coverage().complete is True

        kept = await reindex_batch(db, checkpoints, connector, ["901", NOTES])

        assert "901" in db.records, f"the reindex removed zed.txt, which the filter keeps (zed given as {zed!r})"
        assert kept == {"901", NOTES}

    async def test_an_inactive_kept_available_owner_kept_by_in_survives_a_reindex(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        box_api.add_user("15", "erin@acme.test", "Erin", status="inactive", keep_available=True)
        box_api.add_file("905", "erin.txt", "15", parent="0")
        box_api.collaborate("905", ALICE)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, "15"))
        await connector.run_sync()
        assert "905" in db.records and "905" in reads(db, ALICE)

        kept = await reindex_batch(db, checkpoints, connector, ["905", NOTES])

        assert "905" in db.records, "the reindex removed erin.txt, which the filter keeps"
        assert kept == {"905", NOTES}

    async def test_an_incremental_whole_pass_keeps_an_outside_owner_kept_by_in(self, box_api, db, checkpoints) -> None:
        """The whole pass runs again in an incremental run when no run finished it (its mark is not saved)."""
        company(box_api, db)
        zed_shares_a_file_with_alice(box_api)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, "99"))
        await connector.run_sync()
        assert "901" in db.records
        checkpoints.kv.pop(OWNERS_MARK)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert "901" in db.records, "the incremental run's whole pass removed zed.txt, which the filter keeps"

    async def test_a_box_id_whose_login_no_run_learned_leaves_a_record_with_no_drive_unsure(
        self, box_api, db, checkpoints,
    ) -> None:
        """The same filter in a process that never synced, with nothing learned under it: zed.txt cannot be matched to
        an owner the filter names, nor ruled out, so the reindex leaves it as it is."""
        company(box_api, db)
        zed_shares_a_file_with_alice(box_api)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, "99"))
        await connector.run_sync()
        assert checkpoints.kv[OWNER_STATE_KEY]["logins"] == {ALICE: login(ALICE), "99": "99@box.test"}
        checkpoints.kv[OWNER_STATE_KEY]["logins"] = {}

        kept = await reindex_batch(db, checkpoints, connector, ["901", NOTES])

        assert "901" in db.records and kept == {NOTES}

    async def test_an_outside_owner_kept_by_box_id_keeps_their_records_and_the_unlink_runs(
        self, box_api, db, checkpoints,
    ) -> None:
        """zed takes the share back with no event. No walk meets zed.txt any more: the filter still knows zed's login,
        so zed.txt is zed's (kept, not removed), and the platform's unlink after the full sync takes alice's access."""
        company(box_api, db)
        collab = zed_shares_a_file_with_alice(box_api)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, "99"))
        await connector.run_sync()
        assert "901" in reads(db, ALICE)
        box_api.collaborations["901"] = [c for c in box_api.collaborations["901"] if c["id"] != collab]
        checkpoints.kv.pop(OWNERS_MARK)

        graph = await platform_full_sync(connector, checkpoints, db)

        assert db.deleted_records == []
        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert "901" not in reads(db, ALICE)


    async def test_a_drive_whose_login_is_not_known_is_unsure_under_a_filter_of_logins(self, box_api, db, checkpoints) -> None:
        """The filter keeps alice by login and a sync applied it. In a process that never synced, alice's account is no
        longer stored: her drive's records cannot be matched to that login, so they are unsure, not outside."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", login(ALICE)))
        await connector.run_sync()
        assert set(db.records) == ALICES and OWNERS_MARK in checkpoints.kv
        records = [await db.get_record_by_external_id(CONNECTOR_ID, k) for k in (NOTES, PRIV, SECRET)]
        db.app_users.pop(login(ALICE).lower(), None)
        fresh = await scoped_connector(db, checkpoints)

        check = await fresh.records_outside_sync_filters(records, FilterCollection.from_dict(
            {"owner_ids": listed("in", login(ALICE))},
        ))

        assert check.outside == frozenset() and check.unsure == {r.id for r in records}

    async def test_an_outside_owner_left_out_by_box_id_is_removed_by_a_later_incremental_pass(
        self, box_api, db, checkpoints,
    ) -> None:
        """zed is left out by Box ID. The full sync learns zed's login but cannot delete; the next run, an incremental
        one that meets nothing of zed's, matches zed.txt by that login and removes it."""
        company(box_api, db)
        zed_shares_a_file_with_alice(box_api)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, owner_ids=listed("not_in", "99"))
        again_as_a_full_sync(checkpoints)
        db.failing.add("on_record_deleted")
        await connector.run_sync()
        assert "901" in db.records and checkpoints.kv[OWNER_STATE_KEY]["logins"] == {"99": "99@box.test"}
        db.failing.discard("on_record_deleted")

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert "901" not in db.records


    async def test_under_not_in_an_owner_that_cannot_be_matched_is_kept_and_the_pass_completes(
        self, box_api, db, checkpoints,
    ) -> None:
        """zed took back the share with no event, so no walk meets zed.txt. The filter leaves out Box ID 98, whose login
        no run learned: zed.txt cannot be matched to it, so it is kept as content of an owner the filter does not name,
        and the whole pass completes (its mark is saved) instead of running again on every run."""
        company(box_api, db)
        collab = zed_shares_a_file_with_alice(box_api)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        box_api.collaborations["901"] = [c for c in box_api.collaborations["901"] if c["id"] != collab]
        set_filters(connector, owner_ids=listed("not_in", "98"))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert "901" in db.records and db.deleted_records == []
        assert OWNERS_MARK in checkpoints.kv


class TestHeldOwnerFilter:
    """An owner the In filter names is not found: nothing is removed, every owner's changes are still read (stored
    records stay up to date), nothing new outside the owners found is written, and the admin is told once."""

    @pytest.mark.parametrize("owners", [None, [ALICE, BOB, "nobody@acme.test"]], ids=["no-filter", "held-in"])
    async def test_a_move_of_an_owner_left_out_by_a_held_filter_is_applied(self, box_api, db, checkpoints, owners) -> None:
        """dan's Public is shared with alice and holds flyer.pdf. dan moves flyer.pdf to his own root (the event is
        read): in Box alice no longer reads it."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        if owners:
            set_filters(connector, owner_ids=listed("in", *owners))
            again_as_a_full_sync(checkpoints)
            await connector.run_sync()
            assert connector._scope.held is True
        assert FLYER in reads(db, ALICE)
        move(box_api, FLYER, "0", by=DAN)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert FLYER not in reads(db, ALICE), "alice still reads flyer.pdf, which Box no longer shows her"
        assert db.records[FLYER].parent_external_record_id is None

    async def test_while_held_a_new_item_of_an_owner_left_out_is_read_but_not_written(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, owner_ids=listed("in", ALICE, "nobody@acme.test"))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        upload(box_api, "303", "new.pdf", DAN, PUB)
        start = len(box_api.requests)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert touched(box_api, {"303"}, since=start), "a held filter settled an owner it leaves out before reading"
        assert "303" not in db.records
        assert {PUB, FLYER} <= set(db.records) and db.deleted_records == []

    async def test_a_held_full_sync_leaves_every_reader_as_before(self, box_api, db, checkpoints) -> None:
        """Nothing is removed and no access is narrowed: dan's content, which the filter would leave out, stays readable
        to everyone Box lets read it. The walk reads through what the held filter leaves out and writes it again, so the
        platform's unlink runs and finds every record written (as with no filter)."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        readers_before = {u: reads(db, u) for u in (ALICE, BOB, CAROL, DAN)}
        set_filters(connector, owner_ids=listed("in", ALICE, BOB, "nobody@acme.test"))

        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector._scope.held is True and connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert not db.unlinked and db.deleted_records == []
        assert {u: reads(db, u) for u in (ALICE, BOB, CAROL, DAN)} == readers_before
        assert {PUB, FLYER} <= reads(db, ALICE) and {PUB, FLYER} <= reads(db, DAN)

    async def test_a_reindex_in_a_fresh_process_under_a_held_filter_publishes_what_is_stored(
        self, box_api, db, checkpoints,
    ) -> None:
        """Held, the filter removes nothing and withholds no stored record: dan's flyer.pdf, which it would leave out, is
        reindexed from a fresh read."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, owner_ids=listed("in", ALICE, "nobody@acme.test"))
        record = await db.get_record_by_external_id(CONNECTOR_ID, FLYER)
        api_process = await ready_connector(db, checkpoints, config_service=connector.config_service)
        writes = len(db.record_batches)

        await api_process.reindex_records([record])

        assert FLYER in db.records
        assert [r.external_record_id for r in db.reindexed] == [FLYER] or any(
            r.external_record_id == FLYER for batch in db.record_batches[writes:] for r in batch
        )

    async def test_a_held_owner_filter_and_its_clearing_both_let_the_full_sync_unlink(self, box_api, db, checkpoints) -> None:
        """The held filter's full sync is complete (its walk read through what the filter leaves out), and so is the
        next one once the filter is cleared: the platform's unlink runs after each, and no run's coverage follows an
        earlier run's filter."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, "nobody@acme.test"))
        graph = await platform_full_sync(connector, checkpoints, db)
        assert connector._scope.held is True and connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        set_filters(connector)

        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_a_held_owner_filter_does_not_hold_back_what_the_folder_filter_removes(self, box_api, db, checkpoints) -> None:
        """notes.txt moves into Docs, which the folder filter leaves out, while the owner filter is held: the folder
        filter's removal is complete, so it goes in that incremental run and the stream moves on."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS),
                                           owner_ids=listed("in", ALICE, BOB, "nobody@acme.test"))
        await connector.run_sync()
        assert connector._scope.held is True
        position = checkpoints.cursor()["cursor"]
        move(box_api, NOTES, DOCS)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert NOTES not in db.records
        assert checkpoints.cursor()["cursor"] != position

    async def test_a_held_owner_filter_removes_nothing_of_a_left_out_owners_item_the_folder_filter_removes(
        self, box_api, db, checkpoints,
    ) -> None:
        """dan's report.pdf, at his root and stored before the filters, moves into Public, which the folder filter leaves
        out, while the owner filter (which leaves dan out) is held. The folder filter removes it in that incremental run
        and the stream moves on: the held owner filter, which removes nothing, is not asked."""
        company(box_api, db)
        box_api.add_file("304", "report.pdf", DAN)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("not_in", PUB), owner_ids=listed("in", ALICE, BOB, "nobody@acme.test"))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert connector._scope.held is True and "304" in db.records
        position = checkpoints.cursor()["cursor"]
        move(box_api, "304", PUB, by=DAN)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert "304" not in db.records
        assert checkpoints.cursor()["cursor"] != position

    async def test_a_mistyped_owner_holds_in_an_incremental_run_too(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        before = set(db.records)
        set_filters(connector, owner_ids=listed("in", ALICE, "nobody@acme.test"))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == before and db.deleted_records == []
        move(box_api, TODO, "0", by=BOB)

        await connector.run_sync()

        assert db.deleted_records == []
        assert connector._scope.held is True

    async def test_the_admin_is_told_once_which_owners_were_not_found(self, box_api, db, checkpoints) -> None:
        """Named by position, never quoted (a value may be an email); told again only when another set of owners is not
        found, and the card's item goes once every owner is found."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, "nobody@acme.test", BOB))

        await connector.run_sync()

        assert len(held_notices(connector)) == 1
        message = held_notices(connector)[0]
        assert "Owners: entry 2 of the owner filter" in message and "nobody" not in message
        assert [i.code for i in connector.last_action_items] == [SCOPE_HELD_ITEM]
        await connector.run_sync()
        assert is_incremental(checkpoints) and len(held_notices(connector)) == 1

        set_filters(connector, owner_ids=listed("in", ALICE, "nobody@acme.test", "ghost@acme.test"))
        await connector.run_sync()
        assert len(held_notices(connector)) == 2 and "entries 2, 3 of the owner filter" in held_notices(connector)[1]

        set_filters(connector, owner_ids=listed("in", ALICE, BOB))
        await connector.run_sync()
        assert len(held_notices(connector)) == 2
        assert SCOPE_HELD_ITEM not in [i.code for i in connector.last_action_items]
        assert connector._scope.held is False

    async def test_an_owner_filter_with_every_owner_found_tells_nothing(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, BOB))

        await connector.run_sync()
        await connector.run_sync()

        assert held_notices(connector) == []
        assert checkpoints.kv[OWNER_STATE_KEY]["told"] == []


class TestOwnerStateAcrossFilters:
    async def test_owners_found_under_another_filter_do_not_count(self, box_api, db, checkpoints) -> None:
        """zed was found under In [alice, zed]. The share goes with no event, and the filter becomes In [bob, zed]:
        zed must be found anew under it, so the filter holds and removes nothing."""
        company(box_api, db)
        collab = zed_shares_a_file_with_alice(box_api)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, "99@box.test"))
        await connector.run_sync()
        assert connector._scope.held is False
        box_api.collaborations["901"] = [c for c in box_api.collaborations["901"] if c["id"] != collab]
        set_filters(connector, owner_ids=listed("in", BOB, "99@box.test"))

        await connector.run_sync()

        assert connector._scope.held is True
        assert db.deleted_records == []

    async def test_a_stored_item_whose_owner_became_one_left_out_is_removed_by_its_event(self, box_api, db, checkpoints) -> None:
        """bob's Mine passes to dan, whom the filter leaves out. The event on Mine is settled without a read: Mine and
        what is stored in it go in that incremental run."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("not_in", DAN))
        await connector.run_sync()
        assert {MINE, TODO} <= set(db.records)
        ids = record_ids(db)
        box_api.items[MINE]["owner"] = DAN
        box_api.items[TODO]["owner"] = DAN
        box_api.add_event("RENAME", {"item_type": "folder", "item_id": MINE, "item_name": "Mine",
                                          "owned_by": {"type": "user", "id": DAN}},
                          created_by={"type": "user", "id": BOB, "login": login(BOB)})

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert deleted(db, ids) == [TODO, MINE]


class TestOwnerFilterCases:
    async def test_owner_and_folder_filters_together(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE), folder_ids=listed("not_in", SUB))

        await connector.run_sync()

        assert set(db.records) == {DOCS, PLAN, PRIV, SECRET, NOTES}
        assert reads(db, BOB) == {DOCS, PLAN}

    async def test_an_unknown_owner_under_not_in_leaves_everything(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("not_in", "nobody@acme.test", "424242"))

        await connector.run_sync()

        assert set(db.records) == EVERYTHING
        assert connector.full_sync_coverage().complete is True

    async def test_an_owner_left_out_costs_no_call_for_their_content(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        box_api.add_folder("801", "DanMore", DAN, parent=PUB)
        box_api.add_file("802", "more.pdf", DAN, parent="801")
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("not_in", DAN))

        await connector.run_sync()

        assert touched(box_api, {PUB, FLYER, "801", "802"}) == []
        assert not {PUB, FLYER, "801", "802"} & set(db.records)

    async def test_an_owner_filter_change_from_in_to_not_in(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE))
        await connector.run_sync()
        assert set(db.records) == ALICES
        set_filters(connector, owner_ids=listed("not_in", ALICE))

        await platform_full_sync(connector, checkpoints, db)

        assert set(db.records) == {MINE, TODO, PUB, FLYER}

    async def test_an_upload_by_an_owner_left_out_into_a_folder_of_theirs_shared_in_scope(self, box_api, db, checkpoints) -> None:
        """dan (left out) uploads into Public, which alice sees: not written."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("not_in", login(DAN)))
        await connector.run_sync()
        upload(box_api, "303", "new.pdf", DAN, PUB)

        await connector.run_sync()

        assert not {PUB, FLYER, "303"} & set(db.records)
        assert reads(db, ALICE) & {PUB, FLYER, "303"} == set()

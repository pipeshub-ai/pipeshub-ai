"""End dates of shares where grants are kept, handed over or written late: an item that moves out of reach, an owner who
comes back, an account or an app Box refuses.

Such an item is often stored again without a read of who it is shared with: the grants it holds stay as they are, also when
it changes drive or leaves its folder. An end date belongs to the item and its grantee, not to where the item is, so it has to
hold in each of these places. In every test it is frank's share that ends. What Box lets someone read (``in_box``) leaves out a
share past its date also where the test has Box go on listing it.

The worlds are those of ``test_box_moves_on_behaviour``: alice's Q4 (bob reads it) holds report.pdf; dillon's Board (carol
edits it) holds Contracts.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxRecordsDb,
    ccg_config,
    ready_connector,
)
from box_behaviour_fakes import FakeConfigService as Store
from box_expiry_worlds import (
    Clock,
    failing,
    files_from_outside,
    ids_in_one_shard,
    key_of,
    pending,
    run,
    scheduled,
)
from box_walk_worlds import box_reads
from box_walk_worlds import platform_full_sync_ends as platform_full_sync
from test_box_departed_accounts_behaviour import (
    ALICE,
    BOB,
    CAROL,
    DILLON,
    TestMovesIntoAnInactiveOwnersFolder,
    add,
    deactivated,
    mail,
    move_into,
    moved,
)

from app.connectors.core.sync import sync_runner
from app.connectors.sources.box import expiry
from app.connectors.sources.box.events import (
    LEFT_BEHIND,
    LISTING_REFUSED,
    MAX_MARK_ATTEMPTS,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from box_behaviour_fakes import FakeBoxApi, FakeCheckpointStore

    from app.connectors.sources.box.connector import BoxConnector

world, reactivated = TestMovesIntoAnInactiveOwnersFolder.world, TestMovesIntoAnInactiveOwnersFolder.reactivated
del TestMovesIntoAnInactiveOwnersFolder                              # its tests are not this module's
ERIN, FRANK, GIL = "u-erin", "u-frank", "u-gil"
EVERYONE = [ALICE, BOB, CAROL, DILLON, ERIN, FRANK, GIL]
HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def no_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(expiry, "utc_now", clock.utc_now)
    return clock


@pytest.fixture(params=[False, True], ids=["read-time", "write-time"])
def graph(request: pytest.FixtureRequest) -> FakeBoxRecordsDb:
    """What a record inherits, read from what is stored now, or fixed when it is written, as the graph's edges are."""
    return FakeBoxRecordsDb(inherit_at_write=request.param)


def company(api: FakeBoxApi, db: FakeBoxRecordsDb, **dillon: Any) -> None:  # noqa: ANN401
    """``world`` with erin, frank and gil. dillon and gil are away, and Box keeps what is theirs for whom it is shared with."""
    world(api, db, **({"keep": True} | dillon))
    add(api, db, ERIN)
    add(api, db, FRANK)
    add(api, db, GIL, status="inactive", keep=True)
    api.add_folder("fold-gil", "Gil's", GIL)


def share(api: FakeBoxApi, item: str, ends: datetime) -> str:
    """The item, shared with erin for good and with frank until ``ends``. frank's collaboration."""
    api.collaborate(item, ERIN)
    return api.collaborate(item, FRANK, expires_at=ends)


def in_box(api: FakeBoxApi, user: str, now: datetime) -> set[str]:
    """What Box lets them read, with nothing from a share past its date, listed or not."""
    listed = api.collaborations
    api.collaborations = {
        item: [c for c in collabs if not c.get("expires_at") or datetime.fromisoformat(c["expires_at"]) > now]
        for item, collabs in listed.items()
    }
    try:
        return box_reads(api, user)
    finally:
        api.collaborations = listed


def wrong(api: FakeBoxApi, db: FakeBoxRecordsDb, clock: Clock) -> dict[str, dict[str, set[str]]]:
    """Who reads in PipesHub what Box does not show them (extra), and the other way round (missing)."""
    out: dict[str, dict[str, set[str]]] = {}
    for user in EVERYONE:
        have, want = db.readable(mail(user)), in_box(api, user, clock.now)
        if have != want:
            out[user] = {"extra": have - want, "missing": want - have}
    return out


def extra(api: FakeBoxApi, db: FakeBoxRecordsDb, clock: Clock) -> dict[str, set[str]]:
    return {user: diff["extra"] for user, diff in wrong(api, db, clock).items() if diff["extra"]}


async def process(db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, **filters: Any) -> tuple[BoxConnector, Store]:  # noqa: ANN401
    """A process of the connector: a new one, on the same stores."""
    store = Store(CONNECTOR_ID, ccg_config(**filters), checkpoints.kv)
    return await ready_connector(db, checkpoints, config_service=store), store


# ---- the places: what is shared, and what makes the connector store it again without reading its shares -------------------


def into_contracts(api: FakeBoxApi) -> None:
    move_into(api, "file-r", "fold-contracts")
    moved(api, "file-r", ALICE)


def its_folder_into_contracts(api: FakeBoxApi) -> None:
    move_into(api, "fold-sub", "fold-contracts")
    moved(api, "fold-sub", ALICE)


def through_a_new_folder(api: FakeBoxApi) -> None:
    api.add_folder("fold-new", "New", CAROL)
    move_into(api, "file-r", "fold-new")
    moved(api, "file-r", ALICE)
    move_into(api, "fold-new", "fold-board")
    moved(api, "fold-new", CAROL)


def its_closed_folder_to_carol(api: FakeBoxApi) -> None:
    api.fail("GET", "/2.0/folders/fold-sub/items", 403, times=100_000, code="forbidden_by_policy")
    move_into(api, "fold-sub", "fold-carol")
    moved(api, "fold-sub", ALICE)


def unseen_while_dillon_is_away(api: FakeBoxApi) -> None:
    move_into(api, "file-p", "fold-gil")
    reactivated(api, DILLON)


def dillon_comes_back(api: FakeBoxApi) -> None:
    reactivated(api, DILLON)


PLACES: dict[str, tuple[str, Callable[[FakeBoxApi], None]]] = {
    "a file that moves, read by its collaborators": ("file-r", into_contracts),
    "a file in a folder that moves": ("file-s", its_folder_into_contracts),
    "a file whose new folder is not stored": ("file-r", through_a_new_folder),
    "a file in a closed folder that changes owner": ("file-s", its_closed_folder_to_carol),
    "a file its owner left behind": ("file-p", unseen_while_dillon_is_away),
    "a folder whose owner comes back": ("fold-plans", dillon_comes_back),
}


def seeded(api: FakeBoxApi, db: FakeBoxRecordsDb, place: str, ends: datetime) -> tuple[str, Callable[[FakeBoxApi], None]]:
    """The company with what the place needs, its item shared. Where dillon comes back, dillon has no PipesHub account, so what
    dillon owns is read again, not walked."""
    company(api, db, dillon="inactive")
    item, happens = PLACES[place]
    api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
    api.add_file("file-s", "a.txt", ALICE, parent="fold-sub")
    api.add_folder("fold-carol", "Carol's", CAROL)
    api.add_folder("fold-plans", "Plans", DILLON, parent="fold-board")
    api.add_file("file-p", "plan.txt", DILLON, parent="fold-plans")
    if "owner" in place:
        db.active_emails.discard(mail(DILLON))
    share(api, item, ends)
    return item, happens


class TestAnEndDateHoldsWhereverItsItemGoes:
    @pytest.mark.parametrize("listed_on", [False, True], ids=["Box ends it", "Box goes on listing it"])
    @pytest.mark.parametrize("when", ["before that run", "after that run", "before it, while Box answers nothing about the item"])
    @pytest.mark.parametrize("place", list(PLACES))
    async def test_the_share_gives_nothing_after_its_date(self, box_api, graph, checkpoints, clock, place, when, listed_on) -> None:
        """frank's share of the item ends about when the item is stored again elsewhere. erin keeps hers throughout."""
        ends = clock.now + 2 * HOUR + timedelta(minutes=30)
        item, happens = seeded(box_api, graph, place, ends)
        connector, _ = await process(graph, checkpoints)
        await run(connector)
        assert wrong(box_api, graph, clock) == {} and {item} <= graph.readable(mail(FRANK)) & graph.readable(mail(ERIN))

        for hour in range(1, 7):
            clock.now += HOUR
            if clock.now > ends and not listed_on:
                box_api.remove_ended(clock.now)
            box_api.faults = [f for f in box_api.faults if f.path.endswith("/items")]
            if when.endswith("about the item") and hour == 3:
                kind = "folders" if item.startswith("fold") else "files"
                box_api.fail("GET", f"/2.0/{kind}/{item}", 503, times=1000)
            if hour == {"before that run": 3, "after that run": 2}.get(when, 4):
                happens(box_api)
            await run(connector)
            assert (item in graph.readable(mail(FRANK))) is (clock.now < ends), hour
            assert item in graph.readable(mail(ERIN)), hour
            assert extra(box_api, graph, clock) == {}, hour
        left = pending(checkpoints.kv)
        assert wrong(box_api, graph, clock) == {} and scheduled(checkpoints.kv) == {}
        assert {m["event_type"] for m in left.values()} <= ({LISTING_REFUSED} if "closed" in place else set())


    @pytest.mark.parametrize("write", ["a colleague renames it where its new owner was never synced", "a full sync keeps it in a closed folder"])
    async def test_it_holds_when_the_item_is_written_again_where_it_is(self, box_api, graph, checkpoints, clock, write) -> None:
        """Drafts goes into away gil's folder, which nobody in PipesHub sees, and an hour later erin renames it. Or Box stops
        listing Plans, in away dillon's Board, and an admin's full sync asks carol about plan.txt in it; frank, outside PipesHub,
        shows it to no one at a root."""
        ends, renames = clock.now + timedelta(hours=4.5), "renames" in write
        company(box_api, graph)
        item = "fold-sub" if renames else "file-p"
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_folder("fold-plans", "Plans", DILLON, parent="fold-board")
        box_api.add_file("file-p", "plan.txt", DILLON, parent="fold-plans")
        if renames:
            share(box_api, item, ends)
        else:
            graph.active_emails.discard(mail(FRANK))
            box_api.collaborate(item, FRANK, expires_at=ends)
        connector, _ = await process(graph, checkpoints)
        await run(connector)
        clock.now += HOUR
        if renames:
            move_into(box_api, item, "fold-gil")
            moved(box_api, item, ALICE)
            await run(connector)
            box_api.add_event("RENAME", {"item_type": "folder", "item_id": item, "item_name": "Drafts, 2", "owned_by": {"type": "user", "id": GIL},
                                         "parent": {"type": "folder", "id": "fold-gil"}}, created_by={"type": "user", "id": ERIN})
            await run(connector)
            assert graph.records[item].external_record_group_id == GIL
        else:
            box_api.fail("GET", "/2.0/folders/fold-plans/items", 403, times=100_000, code="forbidden_by_policy")
            await platform_full_sync(connector, checkpoints, graph)
            assert connector.full_sync_coverage().complete and graph.live(item)
        assert item in scheduled(checkpoints.kv) and item in graph.readable(mail(ERIN if renames else CAROL))

        while clock.now < ends + HOUR:
            clock.now += HOUR
            await run(connector)
            assert (mail(FRANK) in graph.access(item)) is (clock.now < ends)
        assert item in graph.readable(mail(ERIN if renames else CAROL)) and scheduled(checkpoints.kv) == {}


class TestADateIsNotMissed:
    """The read of an item whose share ended may have to wait, or be given up. The share does not."""

    @staticmethod
    async def one_hour(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, clock: Clock, *, refuses: str = "") -> str:
        """The hourly run, by a new process, while the store refuses this key's writes."""
        clock.now += HOUR
        api.remove_ended(clock.now)
        connector, store = await process(db, checkpoints)
        if refuses:
            failing(store, "update_config", lambda key: key == refuses, RuntimeError("the store refuses this key"))
        return await run(connector)

    @pytest.mark.parametrize("kept", ["in the schedule", "with the mark"])
    async def test_when_the_removal_waits_for_a_refused_owner(self, box_api, graph, checkpoints, clock, kept) -> None:
        """alice takes bob off Q4. Box refuses to let the app act as alice, who alone could say who reads it now, so after a few
        tries the change waits with no call, in each run in which a change of alice's Attic, tried before it, finds alice still
        refused. frank's share of Q4 ends in that time."""
        world(box_api, graph)
        box_api.add_folder("fold-attic", "Attic", ALICE)
        add(box_api, graph, FRANK)
        ends = clock.now + timedelta(hours=MAX_MARK_ATTEMPTS + 5.5)
        box_api.collaborate("fold-q", FRANK, expires_at=ends)
        refuses = key_of("fold-q") if kept == "with the mark" else ""
        await self.one_hour(box_api, graph, checkpoints, clock, refuses=refuses)
        assert "fold-q" in graph.readable(mail(FRANK))
        box_api.refuse_content("terms_of_service_required", 400, as_user=ALICE)
        box_api.collaborations["fold-q"] = [c for c in box_api.collaborations["fold-q"] if c["accessible_by"]["id"] != BOB]
        box_api.add_event("COLLABORATION_REMOVE", {"folder_id": "fold-q", "user_id": BOB, "owned_by": {"type": "user", "id": ALICE}},
                          created_by={"type": "user", "id": ALICE})
        moved(box_api, "fold-attic", ALICE)
        # frank reads it, but Box does not say as frank who else does: nobody but alice can.
        box_api.fail("GET", "/2.0/folders/fold-q", 404, times=1000, as_user=FRANK)
        waited = 0
        while clock.now + HOUR < ends:
            await self.one_hour(box_api, graph, checkpoints, clock, refuses=refuses)
            assert "fold-q" in graph.readable(mail(FRANK))
            mark = pending(checkpoints.kv)["item:fold-q"]
            waited += mark.get("attempts") == MAX_MARK_ATTEMPTS and mark.get("waits_for") == [ALICE]
        assert waited >= 2 and (kept == "with the mark") is ("dates" in mark)
        before = len(box_api.requests)

        await self.one_hour(box_api, graph, checkpoints, clock, refuses=refuses)

        assert {"fold-q", "file-r"} & graph.readable(mail(FRANK)) == set()
        assert [r.path for r in box_api.requests[before:] if r.path.startswith("/2.0/folders/fold-q")] == []
        box_api.allow_content()
        for _ in range(2):
            await self.one_hour(box_api, graph, checkpoints, clock)
            assert extra(box_api, graph, clock) == {}
        assert pending(checkpoints.kv) == {} and scheduled(checkpoints.kv) == {}

    async def test_when_a_full_sync_settles_the_change_it_is_kept_with(self, box_api, graph, checkpoints, clock) -> None:
        """The store refuses the key of Q4's end dates, so frank's is kept with the mark of another change of Q4: alice takes bob off it,
        and is refused. An admin's full sync settles that change. Nobody it asks may see who works in Q4, so only what was kept
        says when frank's share ends."""
        world(box_api, graph)
        add(box_api, graph, FRANK)
        ends, refuses = clock.now + timedelta(hours=4.5), key_of("fold-q")
        box_api.collaborate("fold-q", FRANK, expires_at=ends)
        await self.one_hour(box_api, graph, checkpoints, clock, refuses=refuses)
        box_api.refuse_content("terms_of_service_required", 400, as_user=ALICE)
        box_api.collaborations["fold-q"] = [c for c in box_api.collaborations["fold-q"] if c["accessible_by"]["id"] != BOB]
        box_api.add_event("COLLABORATION_REMOVE", {"folder_id": "fold-q", "user_id": BOB, "owned_by": {"type": "user", "id": ALICE}},
                          created_by={"type": "user", "id": ALICE})
        box_api.fail("GET", "/2.0/folders/fold-q/collaborations", 403, times=1000, code="forbidden_by_policy")
        await self.one_hour(box_api, graph, checkpoints, clock, refuses=refuses)
        assert "dates" in pending(checkpoints.kv)["item:fold-q"]
        connector, store = await process(graph, checkpoints)
        failing(store, "update_config", lambda key: key == refuses, RuntimeError("the store refuses this key"))

        await platform_full_sync(connector, checkpoints, graph, partial=True)                 # for that key alone

        assert connector.full_sync_coverage().complete
        mark = pending(checkpoints.kv)["item:fold-q"]
        assert mark["event_type"] == expiry.EXPIRY_UNWRITTEN and "dates" in mark
        while clock.now < ends + HOUR:
            await self.one_hour(box_api, graph, checkpoints, clock, refuses=refuses)
            assert ("fold-q" in graph.readable(mail(FRANK))) is (clock.now < ends)

    @pytest.mark.parametrize("fails", ["nothing", "the first full sync"])
    async def test_what_has_another_owner_since_is_not_written_as_the_old_ones(self, box_api, graph, checkpoints, clock, fails) -> None:
        """A policy keeps alice's Drafts from the app. Within one hour it goes into a folder of carol's, and carol's own share of a.txt, in it,
        ends, the last there was. An admin's full sync runs next. The file is carol's now, and alice reads it no more."""
        world(box_api, graph)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-s", "a.txt", ALICE, parent="fold-sub")
        box_api.add_folder("fold-carol", "Carol's", CAROL)
        ends = clock.now + timedelta(hours=2.5)
        box_api.collaborate("file-s", CAROL, expires_at=ends)
        await self.one_hour(box_api, graph, checkpoints, clock)
        box_api.fail("GET", "/2.0/folders/fold-sub/items", 403, times=100_000, code="forbidden_by_policy")
        await self.one_hour(box_api, graph, checkpoints, clock)
        assert wrong(box_api, graph, clock) == {}
        move_into(box_api, "fold-sub", "fold-carol")
        clock.now += HOUR
        box_api.remove_ended(clock.now)
        if fails == "the first full sync":
            connector, _ = await process(graph, checkpoints)
            box_api.fail("GET", "/2.0/folders/fold-carol/items", 503, times=100)
            await platform_full_sync(connector, checkpoints, graph, partial=True)
            assert "file-s" in graph.readable(mail(CAROL)) - graph.readable(mail(ALICE)), "though nothing was unlinked"
            box_api.faults = [f for f in box_api.faults if f.status != 503]

        for _ in range(2 if fails == "the first full sync" else 1):                         # the first after it goes on with its walk
            connector, _ = await process(graph, checkpoints)
            await platform_full_sync(connector, checkpoints, graph)

        assert connector.full_sync_coverage().complete and wrong(box_api, graph, clock) == {}
        assert "item:file-s" not in pending(checkpoints.kv)

    async def test_what_was_deleted_in_a_folder_with_another_owner_since_does_not_outlive_a_full_sync(self, box_api, graph, checkpoints, clock) -> None:
        """Within one hour alice's Drafts goes into a folder of carol's, frank's share of Notes, in it, ends, while erin keeps hers, and old.txt,
        in Notes, is deleted. An admin's full sync runs next."""
        company(box_api, graph)
        for folder, name, owner, parent in (("fold-sub", "Drafts", ALICE, "fold-q"), ("fold-n", "Notes", ALICE, "fold-sub"), ("fold-carol", "Carol's", CAROL, "0")):
            box_api.add_folder(folder, name, owner, parent=parent)
        for file, name in (("file-s", "a.txt"), ("file-o", "old.txt")):
            box_api.add_file(file, name, ALICE, parent="fold-n")
        ends = clock.now + timedelta(hours=2.5)
        share(box_api, "fold-n", ends)
        for _ in range(2):
            await self.one_hour(box_api, graph, checkpoints, clock)
        assert wrong(box_api, graph, clock) == {}
        move_into(box_api, "fold-sub", "fold-carol")
        box_api.trash("file-o")
        clock.now += HOUR
        box_api.remove_ended(clock.now)

        connector, _ = await process(graph, checkpoints)
        await platform_full_sync(connector, checkpoints, graph)

        assert connector.full_sync_coverage().complete and wrong(box_api, graph, clock) == {}

    @pytest.mark.parametrize("kept", ["in the schedule", "with the mark"])
    @pytest.mark.parametrize("hours", range(1, MAX_MARK_ATTEMPTS + 3))
    async def test_when_nobody_can_say_where_the_item_is(self, box_api, graph, checkpoints, clock, hours, kept) -> None:
        """report.pdf goes into a new folder, and that into Board, whose owner is away: nothing stored says where it is, and its
        mark ends after a few runs. Box refuses frank, so frank's own share stays, until its date, ``hours`` after the move."""
        world(box_api, graph, keep=True)
        add(box_api, graph, FRANK)
        ends = clock.now + timedelta(hours=1.5 + hours)
        box_api.collaborate("file-r", FRANK, expires_at=ends)
        refuses = key_of("file-r") if kept == "with the mark" else ""
        await self.one_hour(box_api, graph, checkpoints, clock, refuses=refuses)
        assert "file-r" in graph.readable(mail(FRANK))
        box_api.refuse_content("terms_of_service_required", 400, as_user=FRANK)
        through_a_new_folder(box_api)

        for hour in range(1, MAX_MARK_ATTEMPTS + 5):
            await self.one_hour(box_api, graph, checkpoints, clock, refuses=refuses)
            assert ("file-r" in graph.readable(mail(FRANK))) is (clock.now < ends), hour
            assert {u: e for u, e in extra(box_api, graph, clock).items() if u != FRANK} == {}, hour
        assert scheduled(checkpoints.kv) == {} and not any(m.get("dates") for m in pending(checkpoints.kv).values())

    async def test_while_box_refuses_the_app(self, box_api, graph, checkpoints, clock) -> None:
        """The run reads no item from then on, tries no mark again, and ends failed."""
        world(box_api, graph)
        add(box_api, graph, FRANK)
        box_api.collaborate("fold-q", FRANK, expires_at=clock.now + timedelta(hours=1.5))
        await self.one_hour(box_api, graph, checkpoints, clock)
        assert {"fold-q", "file-r"} <= graph.readable(mail(FRANK))
        box_api.refuse_content("insufficient_scope")

        assert await self.one_hour(box_api, graph, checkpoints, clock) == "BoxSyncIncompleteError"

        assert {"fold-q", "file-r"} & graph.readable(mail(FRANK)) == set()
        assert {"fold-q", "file-r"} <= graph.readable(mail(BOB))

    async def test_when_the_other_reads_owed_for_dates_wait_for_a_refused_owner(self, box_api, graph, checkpoints, clock, monkeypatch) -> None:
        """Two reads for end dates a run. Two of alice's files wait for alice, whom Box refuses, and make no call. carol's file,
        whose share was given a later date with no event, is read as soon as Box answers for it: frank has it back."""
        monkeypatch.setattr(expiry, "EXPIRY_READS_PER_RUN", 2)
        world(box_api, graph)
        add(box_api, graph, FRANK)
        for item in ("a-1", "a-2"):
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, FRANK, expires_at=clock.now + 1.5 * HOUR)
        ends = clock.now + timedelta(hours=MAX_MARK_ATTEMPTS + 3.5)
        box_api.add_file("z-1", "z.txt", CAROL)
        kept = box_api.collaborate("z-1", FRANK, expires_at=ends)
        await self.one_hour(box_api, graph, checkpoints, clock)
        box_api.refuse_content("terms_of_service_required", 400, as_user=ALICE)
        for item in ("a-1", "a-2"):
            box_api.fail("GET", f"/2.0/files/{item}", 404, times=1000, as_user=FRANK)
        while clock.now + HOUR < ends:
            await self.one_hour(box_api, graph, checkpoints, clock)
        waiting = pending(checkpoints.kv)
        assert {m["id"]: m["waits_for"] for m in waiting.values() if m.get("attempts", 0) >= MAX_MARK_ATTEMPTS} == {"a-1": [ALICE], "a-2": [ALICE]}
        box_api.end_on(kept, ends + timedelta(days=30))
        box_api.fail("GET", "/2.0/files/z-1", 503, times=20)
        await self.one_hour(box_api, graph, checkpoints, clock)
        assert "z-1" not in graph.readable(mail(FRANK)) and "item:z-1" in pending(checkpoints.kv)
        box_api.faults = [f for f in box_api.faults if not f.path.endswith("z-1")]

        await self.one_hour(box_api, graph, checkpoints, clock)

        assert "z-1" in graph.readable(mail(FRANK))


class TestAnOwnerWhoComesBack:
    """dillon was away. What dillon owns is read again: all of it first, and the folders are written last."""

    @staticmethod
    def dillons(api: FakeBoxApi, db: FakeBoxRecordsDb, *, pipeshub: bool = False) -> None:
        """Board (carol reads it) holds Plans with plan.txt in it, and notes.txt."""
        company(api, db, dillon="active")
        api.add_folder("fold-plans", "Plans", DILLON, parent="fold-board")
        api.add_file("file-p", "plan.txt", DILLON, parent="fold-plans")
        api.add_file("file-n", "notes.txt", DILLON, parent="fold-board")
        if not pipeshub:
            db.active_emails.discard(mail(DILLON))

    async def test_a_full_key_leaves_no_grant_without_a_date_on_the_owners_folders(self, box_api, graph, checkpoints, clock, monkeypatch) -> None:
        """One date a key. While dillon is away, frank's shares of two of dillon's folders are given dates of one key, and plan.txt
        moves on, so the run that reads it all again saves marks before it writes the folders. The later date has no room: that
        folder's grant goes in this run, not never."""
        monkeypatch.setattr(expiry, "SHARD_CAP", 1)
        self.dillons(box_api, graph)
        folders = ids_in_one_shard("fold-x", 2)
        for folder in folders:
            box_api.add_folder(folder, folder, DILLON, parent="fold-board")
        shares = [box_api.collaborate(folder, FRANK) for folder in folders]
        connector, _ = await process(graph, checkpoints)
        await run(connector)
        assert set(folders) <= graph.readable(mail(FRANK))
        deactivated(box_api, DILLON)
        await run(connector)
        for n, collab in enumerate(shares, start=1):
            box_api.end_on(collab, clock.now + timedelta(days=n))
        unseen_while_dillon_is_away(box_api)
        clock.now += HOUR

        await run(connector)

        assert "file-p" in {m["id"] for m in pending(checkpoints.kv).values() if m["event_type"] == LEFT_BEHIND}
        assert sorted(scheduled(checkpoints.kv)) == [folders[0]]
        assert set(folders) & graph.readable(mail(FRANK)) == {folders[0]}

    @pytest.mark.parametrize("kept_away", [False, True], ids=["hidden", "kept"])
    async def test_an_ended_share_goes_though_nothing_the_owner_has_can_be_written(self, box_api, graph, checkpoints, clock, kept_away) -> None:
        """frank's share of Plans ends in the hour in which dillon comes back, and the graph takes no write of notes.txt, for hours.
        dillon's folders wait for the rest, so they are not written either. Plans was read, though, without frank."""
        self.dillons(box_api, graph)
        ends = clock.now + 1.5 * HOUR
        share(box_api, "fold-plans", ends)
        connector, _ = await process(graph, checkpoints)
        await run(connector)
        deactivated(box_api, DILLON, keep=kept_away)
        clock.now += HOUR
        await run(connector)
        assert ("fold-plans" in graph.readable(mail(FRANK))) is kept_away
        reactivated(box_api, DILLON)
        graph.fail_write_for.add("file-n")
        for _ in range(2):
            clock.now += HOUR
            box_api.remove_ended(clock.now)

            await run(connector)

            assert {"fold-plans", "file-p"} & graph.readable(mail(FRANK)) == set()
        graph.fail_write_for.clear()
        await run(connector)
        assert wrong(box_api, graph, clock) == {}

    async def test_a_read_written_only_at_the_end_of_a_run_gives_no_ended_share_back(self, box_api, graph, checkpoints, clock) -> None:
        """notes.txt, frank's until a date, moves into another folder of dillon's while dillon is away, whose collaborators Box
        hides. When dillon comes back, that folder's readers are not known, so the file is set aside and written at the end of
        the run: a full sync does so when it could not start as one, and reads events. The date passes after the file was read
        and before the run looks for ended shares. Were it settled then, by a read of its own, the write at the end would give
        the share back, and nothing would end it any more."""
        self.dillons(box_api, graph)
        box_api.add_folder("fold-new", "New", DILLON)
        box_api.collaborate("fold-new", CAROL)
        ends = clock.now + 2.5 * HOUR
        box_api.collaborate("file-n", FRANK, expires_at=ends)
        connector, _ = await process(graph, checkpoints)
        await run(connector)
        deactivated(box_api, DILLON, keep=True)
        clock.now += HOUR
        await run(connector)
        move_into(box_api, "file-n", "fold-new")
        reactivated(box_api, DILLON)
        box_api.fail("GET", "/2.0/folders/fold-new/collaborations", 403, times=1000, code="forbidden_by_policy")
        set_aside: list[str] = []
        save_owner_state = connector._save_owner_state

        async def then_it_ends() -> None:
            set_aside.extend(update.record.external_record_id for update in connector._unplaced)
            clock.now = ends + timedelta(minutes=1)
            await save_owner_state()

        connector._save_owner_state = then_it_ends
        full_sync_running, graph.full_sync_running = graph.full_sync_running, lambda _connector_id: True
        clock.now += HOUR
        await run(connector)
        assert set_aside == ["file-n"]
        connector._save_owner_state, graph.full_sync_running = save_owner_state, full_sync_running
        box_api.remove_ended(clock.now)

        for _ in range(2):
            clock.now += HOUR
            await run(connector)
            assert "file-n" not in graph.readable(mail(FRANK))
        assert wrong(box_api, graph, clock) == {}

    @pytest.mark.parametrize("pipeshub", [True, False], ids=["a PipesHub user", "not a user"])
    @pytest.mark.parametrize("mark", ["of a date that passed", "of a date its key refuses", "of a change an admin made"])
    async def test_what_the_owner_left_behind_is_asked_about_though_it_has_a_mark_already(
        self, box_api, graph, checkpoints, clock, mark, pipeshub,
    ) -> None:
        """plan.txt, which bob, erin and frank read too, moves into gil's folder while dillon is away, and erin is taken off it.
        When dillon comes back, it has a mark already: for frank's end date, or for a change that alice made, who cannot open
        it. Such a mark would read it where it was, or not at all before the date: but it has moved, and erin has lost it."""
        self.dillons(box_api, graph, pipeshub=pipeshub)
        passes, refused = mark.endswith("passed"), mark.endswith("refuses")
        box_api.collaborate("file-p", BOB)
        share(box_api, "file-p", clock.now + (1.5 * HOUR if passes else timedelta(days=30)))
        connector, store = await process(graph, checkpoints)
        refuses = failing(store, "update_config", lambda key: refused and key == key_of("file-p"), RuntimeError("refused"))
        await run(connector)
        deactivated(box_api, DILLON, keep=True)
        for reader in (BOB, ERIN, FRANK):
            box_api.fail("GET", "/2.0/files/file-p", 503, times=100_000, as_user=reader)
        if not passes and not refused:
            box_api.add_event("COLLABORATION_ROLE_CHANGE", {"file_id": "file-p", "user_id": BOB, "owned_by": {"type": "user", "id": DILLON}},
                              created_by={"type": "user", "id": ALICE}, additional_details={"role": "Viewer"})
        for _ in range(2):
            clock.now += HOUR
            box_api.remove_ended(clock.now)
            await run(connector)
        assert pending(checkpoints.kv)["item:file-p"]["event_type"] == (
            expiry.EXPIRY_PASSED if passes else expiry.EXPIRY_UNWRITTEN if refused else "COLLABORATION_ROLE_CHANGE")
        unseen_while_dillon_is_away(box_api)
        box_api.collaborations["file-p"] = [c for c in box_api.collaborations["file-p"] if c["accessible_by"]["id"] != ERIN]
        clock.now += HOUR
        await run(connector)
        assert extra(box_api, graph, clock) == {ERIN: {"file-p"}}, "nobody could be asked yet: whoever holds a grant keeps it"
        box_api.faults.clear()

        for _ in range(3):
            clock.now += HOUR
            await run(connector)
            assert wrong(box_api, graph, clock) == {}
        refuses["on"] = False
        await run(connector)
        assert wrong(box_api, graph, clock) == {}


class TestWhatAFullSyncKeepsForAnAccountBoxRefuses:
    @pytest.mark.parametrize("ends_first", [True, False], ids=["it ends, then a full sync", "a full sync, then it ends"])
    async def test_a_partners_file_goes_when_its_share_ends(self, box_api, graph, checkpoints, clock, ends_first) -> None:
        """A partner shares two files with frank alone, one until a date. Box refuses frank, so a full sync writes them again for
        frank from what is stored: nobody can be asked who reads them."""
        world(box_api, graph)
        add(box_api, graph, FRANK)
        files_from_outside(box_api, "doc-dated", "doc-kept")
        box_api.collaborate("doc-dated", FRANK, expires_at=clock.now + 1.5 * HOUR)
        box_api.collaborate("doc-kept", FRANK)
        connector, _ = await process(graph, checkpoints)
        await platform_full_sync(connector, checkpoints, graph)
        assert {"doc-dated", "doc-kept"} <= graph.readable(mail(FRANK))
        box_api.refuse_content("terms_of_service_required", 400, as_user=FRANK)

        for step in ("ends", "full") if ends_first else ("full", "ends"):
            if step == "full":
                await platform_full_sync(connector, checkpoints, graph)
            else:
                clock.now += 2 * HOUR
                box_api.remove_ended(clock.now)
                await run(connector)
            assert ("doc-dated" in graph.readable(mail(FRANK))) is (step == "full" and not ends_first), step
            assert "doc-kept" in graph.readable(mail(FRANK)), step
        await run(connector)
        assert {"doc-dated", "doc-kept"} & graph.readable(mail(FRANK)) == {"doc-kept"}


class TestAFolderAboveAChosenOne:
    async def test_its_date_is_kept_by_a_run_with_nothing_else_to_save(self, box_api, graph, checkpoints, clock) -> None:
        """Only Drafts is synced. It moves into Archive, which frank reads until a date, and the event of the move is lost. The
        next run finds it there and stores Archive above it, so that who reads Archive reaches it. Nothing else happens in that
        run, and nothing reads Archive again: a restarted process still ends the share."""
        drafts = {"sync": {"values": {"folder_ids": {"operator": "in", "type": "list", "value": ["501"]}}}, "indexing": {"values": {}}}
        world(box_api, graph)
        add(box_api, graph, FRANK)
        box_api.add_folder("501", "Drafts", ALICE, parent="fold-q")
        box_api.add_folder("502", "Archive", ALICE)
        ends = clock.now + timedelta(days=2)
        box_api.collaborate("502", FRANK, expires_at=ends)
        connector, _ = await process(graph, checkpoints, **drafts)
        await run(connector)
        assert "501" in graph.records and "502" not in graph.records
        move_into(box_api, "501", "502")
        clock.now += HOUR
        await run(connector)
        assert "502" in graph.readable(mail(FRANK)) and pending(checkpoints.kv) == {}
        restarted, _ = await process(graph, checkpoints, **drafts)
        clock.now = ends + HOUR
        box_api.remove_ended(clock.now)

        await run(restarted)

        assert "502" not in graph.readable(mail(FRANK))

"""Where an item lies whose owner the app cannot ask, under a folder filter.

Only an item's owner sees every folder above it, and under a folder filter that decides whether it is synced. Some owners cannot be asked while others work on
in their folders: they have left the company, they are outside of it, or Box refuses to let the app act as them for now (new terms to accept, a password to
reset). Then

- "Not in" takes a new folder of theirs in, and "In" leaves it out, unless the filter names that folder itself. A new item lies where its folder is stored;
- nothing stored is taken away for it;
- where it really lies matters only when one of the filter's folders is its owner's, as whoever owns a folder owns all that is in it. The folder browser keeps
  whose the folders are that it offers, and a walk remembers whose those are that it meets. If a chosen folder may be theirs, an owner who is refused for now is
  asked later: their account is owed, once, however many saw something of theirs. The other two never answer, so nothing is owed for them. Nor is anything owed
  under "Not in": what came in and lies in a folder that is left out goes with the next full sync;
- that debt is paid with a read of the account only for somebody who uses PipesHub. For anybody else one full walk follows, as PipesHub holds of theirs what its
  users see, and no more.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    FakeConfigService,
    ccg_config,
    ready_connector,
    run_incomplete,
    run_may_fail,
)
from box_walk_worlds import MARKS_KEY, add, box_reads, mail
from box_walk_worlds import platform_full_sync_ends as platform_full_sync
from test_box_refusals_behaviour import (
    EACH_REFUSAL,
    MARKS_PATH,
    allow_account,
    marks,
    mini,
    refuse_account,
    tell,
    tell_share,
    unshare,
)
from test_box_scope_behaviour import filters, listed
from test_box_walk_once_behaviour import calls_allowed

from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.sync import sync_runner
from app.connectors.sources.box.connector import BoxConnector
from app.connectors.sources.box.events import (
    MAX_MARK_ATTEMPTS,
    OWNER_WALK,
    STUCK_ATTEMPTS_BEFORE_WALK,
)
from app.connectors.sources.box.walk import BoxWalk

if TYPE_CHECKING:
    from collections.abc import Callable

ANN, BOB, CAT, EVE, GIL, HAL = "901", "902", "903", "904", "905", "906"
TOP, DEPT, TEAM, PART, PRIVATE, INNER, CATS = "80", "90", "100", "120", "130", "131", "70"
SPARE, PLAN, DEEP, SECRET, KEY, NOTE = "91", "101", "121", "132", "133", "71"
IN_TEAM = {TEAM, PART, PLAN, DEEP}
OWNER_OF = {TOP: ANN, DEPT: ANN, TEAM: ANN, PART: ANN, PRIVATE: ANN, INNER: ANN, CATS: CAT}
OF_ANN = {TOP, DEPT, TEAM, PART, PRIVATE, INNER, SPARE, PLAN, DEEP, SECRET, KEY}
A_WEEK = 7 * 24
# A read of a whole account is tried less and less often while Box refuses it, at most 32 runs apart (``STUCK_SPACING_STEPS``).
A_DAY_AND_A_HALF = 33
# A folder filter, and whether it keeps Team.
FILTERS = {
    "not in, a folder beside it": (listed("not_in", PRIVATE), True),
    "not in, the folder itself": (listed("not_in", TEAM), False),
    "not in, the one above it": (listed("not_in", DEPT), False),
    "in, the folder itself": (listed("in", TEAM), True),
    "in, the one above it": (listed("in", DEPT), True),
    "in, two above it": (listed("in", TOP), True),
    "in, a folder beside it": (listed("in", PRIVATE), False),
}
EACH_FILTER = pytest.mark.parametrize("only", FILTERS)
WHOSE = pytest.mark.parametrize("in_pipeshub", [True, False], ids=["ann uses PipesHub", "ann does not"])


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    monkeypatch.setattr(BaseConnector, "_notification_cache", {})


def company(api: FakeBoxApi, db: FakeBoxRecordsDb, *, in_pipeshub: bool = False, read: bool = True) -> None:
    """ann's Top holds Dept, that Team, and that Part; a file lies in each but Top. Her Private holds Inner, with a file in each. hal works in Team, Private and
    Inner, and gil may open Team; neither uses PipesHub. Cat's holds a note. ``read``: bob and the group cat is in have Team."""
    api.resolves_groups = True
    for user in (ANN, BOB, CAT, EVE, GIL, HAL):
        add(api, db, user, pipeshub=user not in (GIL, HAL) and (user != ANN or in_pipeshub))
    api.add_group("g-team", "Team", (CAT,))
    api.add_group("g-new", "New", ())
    for folder, name, owner, parent in (
        (TOP, "Top", ANN, "0"), (DEPT, "Dept", ANN, TOP), (TEAM, "Team", ANN, DEPT), (PART, "Part", ANN, TEAM), (PRIVATE, "Private", ANN, "0"),
        (INNER, "Inner", ANN, PRIVATE), (CATS, "Cat's", CAT, "0"),
    ):
        api.add_folder(folder, name, owner, parent=parent)
    for file, name, owner, parent in (
        (SPARE, "spare.txt", ANN, DEPT), (PLAN, "plan.txt", ANN, TEAM), (DEEP, "deep.txt", ANN, PART), (SECRET, "secret.txt", ANN, PRIVATE),
        (KEY, "key.txt", ANN, INNER), (NOTE, "note.txt", CAT, CATS),
    ):
        api.add_file(file, name, owner, parent=parent)
    for folder in (TEAM, PRIVATE, INNER, CATS):
        api.collaborate(folder, HAL, role="editor")
    api.collaborate(TEAM, GIL)
    if read:
        api.collaborate(TEAM, BOB)
        api.collaborate(TEAM, "g-team", kind="group")


async def connected(
    db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, chosen: dict[str, Any] | None, *, offered: str = ANN + CAT, **others: Any,  # noqa: ANN401
) -> BoxConnector:
    """The connector as a process holds it, under this folder filter. ``offered``: whose folders were chosen in the folder browser, which keeps whose they are;
    an ID that was typed in tells nothing."""
    values = ({"folder_ids": chosen} if chosen else {}) | others
    connector = await ready_connector(db, checkpoints, config_service=FakeConfigService(CONNECTOR_ID, ccg_config(**filters(**values)), checkpoints.kv))
    connector.notify = AsyncMock()
    if chosen:
        await connector.remember_browsed_owners({folder: OWNER_OF[folder] for folder in chosen["value"] if OWNER_OF.get(folder, "nobody") in offered})
    return connector


async def synced(
    db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, chosen: dict[str, Any] | None, *, offered: str = ANN + CAT, **others: Any,  # noqa: ANN401
) -> BoxConnector:
    connector = await connected(db, checkpoints, chosen, offered=offered, **others)
    await platform_full_sync(connector, checkpoints, db)
    await connector.run_sync()
    return connector


def live(db: FakeBoxRecordsDb) -> set[str]:
    return {item_id for item_id in db.records if db.live(item_id)}


def reads(db: FakeBoxRecordsDb, user: str) -> set[str]:
    return db.readable(mail(user))


def gets(db: FakeBoxRecordsDb, user: str) -> set[str]:
    """What they read of ann's, and the file that came in."""
    return reads(db, user) & (OF_ANN | {"109"})


def owed(checkpoints: FakeCheckpointStore) -> dict[str, Any]:
    """The changes and the walks that are still to be made."""
    return marks(checkpoints) | (checkpoints.kv.get(MARKS_KEY) or {})


def share(api: FakeBoxApi, item_id: str, grantee: str) -> None:
    """hal, who works there, gives it to somebody."""
    item, kind = api.items[item_id], "group" if grantee in api.groups else "user"
    api.collaborate(item_id, grantee, kind=kind)
    source = {
        f"{item['type']}_id": item_id, f"{item['type']}_name": item["name"], f"{kind}_id": grantee, f"{kind}_name": grantee,
        "parent": {"type": "folder", "id": item["parent"]}, "owned_by": mini(api, item["owner"]),
    }
    api.add_event("COLLABORATION_ACCEPT", source, created_by=mini(api, HAL), additional_details={"role": "Viewer"})


def joins_the_group(api: FakeBoxApi) -> None:
    api.memberships["g-new"].append(EVE)
    api.add_event("GROUP_ADD_USER", mini(api, EVE), additional_details={"group_id": "g-new", "group_name": "New"})


def puts(api: FakeBoxApi, item_id: str, folder: str, *, event: str = "UPLOAD", kind: str = "file") -> str:
    """hal puts a new file or folder into a folder; it is its owner's."""
    (api.add_folder if kind == "folder" else api.add_file)(item_id, f"new-{item_id}", api.items[folder]["owner"], parent=folder)
    tell(api, event, item_id, by=HAL)
    return item_id


def belongs(api: FakeBoxApi, item_id: str, owner: str, folder: str) -> None:
    """The item and all that is in it are somebody's from now on, and lie in this folder of theirs."""
    below, grew = {item_id}, True
    while grew:
        more = {i for i, it in api.items.items() if it["parent"] in below} - below
        below, grew = below | more, bool(more)
    for i in below:
        api.items[i]["owner"] = owner
    api.items[item_id]["parent"] = folder


def moves(api: FakeBoxApi, item_id: str, folder: str, *, by: str = HAL) -> None:
    """Into another folder, whose owner owns it and what is in it from then on."""
    belongs(api, item_id, api.items[folder]["owner"], folder)
    tell(api, "MOVE", item_id, by=by)


def is_handed_to(api: FakeBoxApi, folder: str, new: str) -> None:
    """Its owner makes somebody else the owner and stays an editor. Box logs a change of role, twice, a move, and the end of the new owner's own share."""
    old = api.items[folder]["owner"]
    belongs(api, folder, new, "0")
    api.collaborations[folder] = [c for c in api.collaborations.get(folder, []) if c["accessible_by"]["id"] != new]
    api.collaborate(folder, old, role="editor")
    for event in ("COLLABORATION_ROLE_CHANGE", "COLLABORATION_ROLE_CHANGE", "MOVE", "COLLABORATION_REMOVE"):
        tell(api, event, folder, by=old) if event == "MOVE" else tell_share(api, event, folder, new, role="Owner")


def leaves(api: FakeBoxApi) -> None:
    """ann leaves the company. An admin keeps what she shared open to the others."""
    api.set_status(ANN, "inactive", keep_available=True)


def is_a_partner(api: FakeBoxApi) -> None:
    api.external_users.add(ANN)
    api.refuse_as_user.add(ANN)


# How somebody gets something of ann's that PipesHub has not stored: who, and what.
WAYS: dict[str, tuple[str, set[str], Callable[[FakeBoxApi, FakeBoxRecordsDb], object]]] = {
    "a share": (EVE, IN_TEAM, lambda api, _: share(api, TEAM, EVE)),
    "a group's share": (CAT, IN_TEAM, lambda api, _: share(api, TEAM, "g-team")),
    "a share of one file": (EVE, {PLAN}, lambda api, _: share(api, PLAN, EVE)),
    "a share, and a file comes in": (EVE, IN_TEAM | {"109"}, lambda api, _: (share(api, TEAM, EVE), puts(api, "109", TEAM))),
    "they start to use PipesHub": (GIL, IN_TEAM, lambda _, db: db.active_emails.add(mail(GIL))),
    "they join a group that has it": (EVE, IN_TEAM, lambda api, _: joins_the_group(api)),
}


class TestSomebodyGetsAFolderWhileItsOwnerIsRefused:
    """Nobody in PipesHub had Team before. Box refuses ann in the hour in which somebody gets it. "Not in" takes it in, "In" leaves it out, and she is asked where it lies once Box
    allows it."""

    @staticmethod
    async def before(
        api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, only: str = "in, the one above it", *, in_pipeshub: bool = False,
    ) -> BoxConnector:
        company(api, db, in_pipeshub=in_pipeshub, read=False)
        api.collaborate(TEAM, "g-new", kind="group")
        return await synced(db, checkpoints, FILTERS[only][0])

    @WHOSE
    @EACH_FILTER
    @pytest.mark.parametrize("way", WAYS)
    async def test_not_in_takes_it_in_and_in_waits_for_the_owner(self, box_api, db, checkpoints, way, only, in_pipeshub) -> None:
        """What the filter names itself is settled at once, and so is what is stored: all that it keeps of ann's, when she uses PipesHub. What "In" kept waiting comes after the refusal.
        What "Not in" took in and should not have goes with the next full sync, and nothing is owed for it."""
        connector = await self.before(box_api, db, checkpoints, only, in_pipeshub=in_pipeshub)
        who, what, change = WAYS[way]
        named = only.endswith("the folder itself") and TEAM in what
        refuse_account(box_api, ANN, "terms to accept")
        change(box_api, db)

        for _ in range(3):
            await connector.run_sync()

        kept, taken_in = what if FILTERS[only][1] else set(), what if only.startswith("not in") and not named else set()
        assert gets(db, who) == (kept if named or in_pipeshub else set()) | taken_in and (only.startswith("in") or owed(checkpoints) == {})
        allow_account(box_api, ANN)
        for _ in range(8):
            await connector.run_sync()
        assert owed(checkpoints) == {} and gets(db, who) == kept | taken_in
        await platform_full_sync(connector, checkpoints, db)
        assert gets(db, who) == kept

    @EACH_REFUSAL
    @pytest.mark.parametrize("only", ["not in, a folder beside it", "in, the one above it"])
    async def test_however_box_refuses(self, box_api, db, checkpoints, how, only) -> None:
        connector = await self.before(box_api, db, checkpoints, only)
        refuse_account(box_api, ANN, how)
        share(box_api, TEAM, EVE)
        await connector.run_sync()
        assert reads(db, EVE) == (IN_TEAM if only.startswith("not in") else set())
        allow_account(box_api, ANN)

        for _ in range(4):
            await connector.run_sync()

        assert reads(db, EVE) == IN_TEAM and owed(checkpoints) == {}

    @WHOSE
    @pytest.mark.parametrize("left_out", [INNER, "13"], ids=["asked about second", "asked about first"])
    async def test_two_of_their_folders_at_once(self, box_api, db, checkpoints, left_out, in_pipeshub) -> None:
        """One lies in Private, which is left out, and nobody can say so. Both come in, whichever is asked about first, as eve has both in Box. The next full sync tells them apart."""
        company(box_api, db, in_pipeshub=in_pipeshub, read=False)
        box_api.add_folder("13", "Also in Private", ANN, parent=PRIVATE)
        connector = await synced(db, checkpoints, listed("not_in", PRIVATE))
        refuse_account(box_api, ANN, "terms to accept")
        for folder in (TEAM, left_out):
            share(box_api, folder, EVE)

        await connector.run_sync()

        assert reads(db, EVE) == box_reads(box_api, EVE) >= IN_TEAM | {left_out}
        allow_account(box_api, ANN)
        for _ in range(4):
            await connector.run_sync()
        assert reads(db, EVE) == box_reads(box_api, EVE) and owed(checkpoints) == {}
        await platform_full_sync(connector, checkpoints, db)
        assert reads(db, EVE) == IN_TEAM and left_out not in live(db)

    @pytest.mark.parametrize("way", ["a share", "they start to use PipesHub"])
    async def test_a_refusal_that_comes_back_and_then_lasts(self, box_api, db, checkpoints, way) -> None:
        """When she is let in for an hour, Box fails for the read that says where Team is; then she is refused for longer than anything waits between two tries."""
        connector = await self.before(box_api, db, checkpoints)
        who, _, change = WAYS[way]
        refuse_account(box_api, ANN, "terms to accept")
        change(box_api, db)
        for _ in range(2):
            await connector.run_sync()
        allow_account(box_api, ANN)
        box_api.fail("GET", f"/2.0/folders/{TEAM}", 503, times=50, as_user=ANN)
        await run_may_fail(connector.run_sync())
        assert TEAM not in db.records
        box_api.faults.clear()
        refuse_account(box_api, ANN, "terms to accept")
        for _ in range(A_DAY_AND_A_HALF):
            await run_may_fail(connector.run_sync())
        assert not reads(db, who) and f"{OWNER_WALK}:{ANN}" in owed(checkpoints)
        allow_account(box_api, ANN)

        for _ in range(A_DAY_AND_A_HALF):
            await connector.run_sync()

        assert reads(db, who) == IN_TEAM and owed(checkpoints) == {}

    async def test_an_owner_who_is_switched_off_instead(self, box_api, db, checkpoints) -> None:
        """What she shared stays open. Nobody can say any more where it lies, and each run asks for the full sync that settles it as for everybody who left."""
        connector = await self.before(box_api, db, checkpoints)
        refuse_account(box_api, ANN, "terms to accept")
        share(box_api, TEAM, EVE)
        for _ in range(2):
            await connector.run_sync()
        leaves(box_api)

        for _ in range(3):
            assert "wait for a manual Full sync" in await run_incomplete(connector)

        await platform_full_sync(connector, checkpoints, db)
        assert reads(db, EVE) == set() and owed(checkpoints) == {}
        await connector.run_sync()

    @pytest.mark.parametrize("way", ["a group's share", "a share each", "they start to use PipesHub"])
    async def test_what_waits_is_owed_once_and_not_for_each_reader(self, box_api, db, checkpoints, way) -> None:
        """ann's account is owed, however many wait for her. She is asked now and then whether the app may act as her, less and less often, and nobody else is asked for anything. (The chosen
        folder is looked for in each run, as before.)"""
        company(box_api, db, read=False)
        people = [f"8{n:02}" for n in range(12)]
        for user in people:
            add(box_api, db, user, pipeshub="share" in way)
        box_api.add_group("g-many", "Many", tuple(people))
        if way == "they start to use PipesHub":
            box_api.collaborate(TEAM, "g-many", kind="group")
        connector = await synced(db, checkpoints, FILTERS["in, the one above it"][0])
        refuse_account(box_api, ANN, "terms to accept")
        for grantee in {"a group's share": ["g-many"], "a share each": people}.get(way, []):
            share(box_api, TEAM, grantee)
        db.active_emails.update(mail(user) for user in people)
        for _ in range(MAX_MARK_ATTEMPTS + 1):      # the change is tried, too
            await connector.run_sync()
        since = len(box_api.requests)

        for _ in range(A_DAY_AND_A_HALF):
            await connector.run_sync()

        assert f"{OWNER_WALK}:{ANN}" in owed(checkpoints) and not set(people) & owed(checkpoints).keys()
        assert not [r for r in box_api.requests[since:] if r.as_user in people]
        assert len([r for r in box_api.requests[since:] if r.as_user in (ANN, HAL) and not r.path.endswith(f"/folders/{DEPT}")]) <= 2 * 6
        allow_account(box_api, ANN)
        for _ in range(A_DAY_AND_A_HALF):
            await connector.run_sync()
        assert all(reads(db, user) == IN_TEAM for user in people) and owed(checkpoints) == {}

    async def test_the_change_is_tried_without_its_readers(self, box_api, db, checkpoints) -> None:
        """Twelve people get Team through a group, and only Private is chosen, which is ann's, too. Their roots are read in the first two syncs, and in none of those that try the change
        again."""
        company(box_api, db, in_pipeshub=True, read=False)
        people = [f"8{n:02}" for n in range(12)]
        for user in people:
            add(box_api, db, user, pipeshub=True)
        box_api.add_group("g-many", "Many", tuple(people))
        connector = await synced(db, checkpoints, listed("in", PRIVATE))
        refuse_account(box_api, ANN, "terms to accept")
        share(box_api, TEAM, "g-many")
        for _ in range(2):
            await connector.run_sync()
        since = len(box_api.requests)

        for _ in range(MAX_MARK_ATTEMPTS):
            await connector.run_sync()

        assert not [r for r in box_api.requests[since:] if r.as_user in people] and TEAM not in live(db)

    @pytest.mark.parametrize("dies", ["before ann's account is owed", "never"])
    async def test_a_process_that_dies_does_not_forget_it(self, box_api, db, checkpoints, monkeypatch, dies) -> None:
        """gil starts to use PipesHub, and no event says what he may see. His own mark goes only when a later run finds that ann's account is owed."""
        connector = await self.before(box_api, db, checkpoints)
        refuse_account(box_api, ANN, "terms to accept")
        db.active_emails.add(mail(GIL))

        class Dead(BaseException):
            pass

        if dies != "never":
            monkeypatch.setattr(connector, "_save_owner_state", AsyncMock(side_effect=Dead))      # right after the walks
            with pytest.raises(Dead):
                await connector.run_sync()
            assert list(owed(checkpoints)) == [GIL]
            connector = await connected(db, checkpoints, FILTERS["in, the one above it"][0])
        for _ in range(4):
            await connector.run_sync()
        assert list(owed(checkpoints)) == [f"{OWNER_WALK}:{ANN}"]
        allow_account(box_api, ANN)

        for _ in range(8):
            await connector.run_sync()

        assert reads(db, GIL) == IN_TEAM and owed(checkpoints) == {}

    async def test_an_account_that_comes_back_is_restored_once(self, box_api, db, checkpoints) -> None:
        """eve was away, and got Team meanwhile. All else of hers is there again in one run, and Team once ann can be asked. Until then her account is not walked again."""
        company(box_api, db, read=False)
        box_api.add_folder("60", "Eve's", EVE)
        box_api.add_file("61", "own.txt", EVE, parent="60")
        connector = await synced(db, checkpoints, listed("in", DEPT, "60"))
        box_api.set_status(EVE, "inactive")
        await connector.run_sync()
        box_api.collaborate(TEAM, EVE)
        box_api.set_status(EVE, "active")
        refuse_account(box_api, ANN, "terms to accept")

        await connector.run_sync()

        assert reads(db, EVE) == {"60", "61"}
        since = len(box_api.requests)
        for _ in range(4):
            await connector.run_sync()
        assert not [r for r in box_api.requests[since:] if r.path == "/2.0/folders/60/items"]
        allow_account(box_api, ANN)
        for _ in range(8):
            await connector.run_sync()
        assert reads(db, EVE) == {"60", "61"} | IN_TEAM and owed(checkpoints) == {}

    async def test_a_full_sync_goes_on_meanwhile(self, box_api, db, checkpoints) -> None:
        """What is gone elsewhere goes, though Box logged nothing of it."""
        connector = await self.before(box_api, db, checkpoints)
        share(box_api, CATS, EVE)
        await connector.run_sync()
        stored = live(db)
        refuse_account(box_api, ANN, "terms to accept")
        share(box_api, TEAM, EVE)
        box_api.items.pop(NOTE)

        await platform_full_sync(connector, checkpoints, db)

        assert live(db) & OF_ANN == stored & OF_ANN and NOTE not in reads(db, CAT)
        allow_account(box_api, ANN)
        for _ in range(4):
            await connector.run_sync()
        assert reads(db, EVE) == IN_TEAM and owed(checkpoints) == {}


CANNOT_BE_ASKED: dict[str, Callable[[FakeBoxApi], None]] = {
    "who has left": leaves, "a partner": is_a_partner, "whom Box refuses for now": lambda api: refuse_account(api, ANN, "terms to accept"),
}
EACH_OWNER = pytest.mark.parametrize("owner", CANNOT_BE_ASKED)
# What hal does in Team: the items that are new.
ADDS: dict[str, Callable[[FakeBoxApi], set[str]]] = {
    "uploads a file": lambda api: {puts(api, "109", TEAM)},
    "uploads two": lambda api: {puts(api, "109", TEAM), puts(api, "129", PART)},
    "copies a file": lambda api: {puts(api, "109", TEAM, event="COPY")},
    "makes a folder with a file in it": lambda api: {puts(api, "108", TEAM, kind="folder"), puts(api, "109", "108")},
    "moves a file of cat's in": lambda api: moves(api, NOTE, TEAM) or {NOTE},
}
# The note is stored already where the filter leaves only a folder of ann's out.
NEW_BY = [(does, only) for does in ADDS for only in FILTERS if not does.startswith("moves") or only.startswith("in")]


class TestANewItemInAFolderWhoseOwnerCannotBeAsked:
    """bob, and cat by a group, read ann's Team. hal, who works in it, puts something new there."""

    @staticmethod
    async def before(
        api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, owner: str, chosen: dict[str, Any] | None, *, in_pipeshub: bool = True,
        offered: str = ANN + CAT, **others: Any,  # noqa: ANN401
    ) -> BoxConnector:
        company(api, db, in_pipeshub=in_pipeshub)
        if owner == "a partner":
            is_a_partner(api)
            offered = offered.replace(ANN, "")
        connector = await synced(db, checkpoints, chosen, offered=offered, **others)
        CANNOT_BE_ASKED[owner](api)
        await connector.run_sync()
        return connector

    @pytest.mark.parametrize(("does", "only"), NEW_BY)
    @EACH_OWNER
    async def test_it_is_there_after_the_run_and_a_full_sync_agrees(self, box_api, db, checkpoints, owner, does, only) -> None:
        """Whatever the filter does with Team, it does with what is new in it. A partner's Team lies at the top for all that anybody can tell: a filter that
        leaves out what is above it cannot leave it out, and one that chooses that cannot keep it."""
        connector = await self.before(box_api, db, checkpoints, owner, FILTERS[only][0])
        kept = TEAM in live(db)
        assert kept == (only in ("not in, a folder beside it", "not in, the one above it", "in, the folder itself") if owner == "a partner" else FILTERS[only][1])
        new = ADDS[does](box_api)
        assert not new & live(db)

        await connector.run_sync()

        assert {i for i in new if i in reads(db, BOB)} == new & live(db) == (new if kept else set())
        if owner != "whom Box refuses for now":
            await connector.run_sync()
            assert owed(checkpoints) == {}
        await platform_full_sync(connector, checkpoints, db)
        if owner == "a partner" or only != "not in, the one above it":      # who else could say that Team is in Dept? A full sync brings all of it, as before
            assert new & live(db) == (new if kept else set())

    @pytest.mark.parametrize("stand_in", [False, True], ids=["nothing is stored above Team", "a stand-in is stored above Team"])
    @EACH_OWNER
    async def test_what_nobody_can_place_is_not_written(self, box_api, db, checkpoints, owner, stand_in) -> None:
        """Top is chosen, two above Team. ann does not use PipesHub, so nothing stored says that Dept, in between, lies in Top: there is no record of Dept, or the one
        that the store makes for a folder it knows by its ID alone, which lies nowhere. A change waits for her when she may answer later; else it is dropped, for no
        call in the hours after it."""
        connector = await self.before(box_api, db, checkpoints, owner, listed("in", TOP), in_pipeshub=False)
        assert (TEAM in live(db)) == (owner != "a partner") and DEPT not in db.records
        if stand_in and TEAM in live(db):
            db.records[DEPT] = db.records[TEAM].model_copy(update={"id": "stand-in", "external_record_id": DEPT, "parent_external_record_id": None})
        stored = live(db)
        puts(box_api, "109", TEAM)
        await connector.run_sync()
        assert live(db) == stored
        assert bool(owed(checkpoints)) == (owner == "whom Box refuses for now")
        since = len(box_api.requests)

        for _ in range(3):
            await connector.run_sync()

        assert live(db) == stored
        if owner != "whom Box refuses for now":
            assert not [r for r in box_api.requests[since:] if "/files/109" in r.path]
            await platform_full_sync(connector, checkpoints, db)
            assert "109" not in live(db)
            return
        allow_account(box_api, ANN)
        await connector.run_sync()
        assert "109" in reads(db, BOB) and owed(checkpoints) == {}

    async def test_a_new_folder_nobody_can_place_is_read_once(self, box_api, db, checkpoints) -> None:
        """Top is chosen, and hal makes a folder in Team. One read as hal says that nobody can tell yet where it lies."""
        connector = await self.before(box_api, db, checkpoints, "whom Box refuses for now", listed("in", TOP), in_pipeshub=False)
        puts(box_api, "104", TEAM, kind="folder")
        since = len(box_api.requests)

        await connector.run_sync()

        assert "104" not in live(db) and list(owed(checkpoints)) == ["item:104"]
        assert len([r for r in box_api.requests[since:] if r.as_user == HAL and r.path.endswith("/folders/104")]) == 1

    @EACH_OWNER
    async def test_in_a_folder_that_is_not_stored(self, box_api, db, checkpoints, owner) -> None:
        """Nobody in PipesHub reads Private. The file is dropped, or waits for ann; then her own read says that it is kept."""
        connector = await self.before(box_api, db, checkpoints, owner, listed("not_in", TOP), in_pipeshub=False)
        stored = live(db)
        puts(box_api, "139", INNER)

        await connector.run_sync()

        assert live(db) == stored and bool(owed(checkpoints)) == (owner == "whom Box refuses for now")
        allow_account(box_api, ANN) if owner == "whom Box refuses for now" else None
        await connector.run_sync()
        assert ("139" in live(db)) == (owner == "whom Box refuses for now") and owed(checkpoints) == {}

    @pytest.mark.parametrize("left_out", [INNER, PART], ids=["in a folder that is not stored", "in a folder that is stored"])
    @EACH_OWNER
    async def test_what_is_put_into_a_folder_that_is_left_out_is_settled_at_once(self, box_api, db, checkpoints, owner, left_out) -> None:
        connector = await self.before(box_api, db, checkpoints, owner, listed("not_in", left_out), in_pipeshub=False)
        stored = live(db)
        assert left_out not in stored and TEAM in stored
        puts(box_api, "139", left_out)

        await connector.run_sync()

        assert live(db) == stored and owed(checkpoints) == {}

    @EACH_OWNER
    async def test_a_file_in_a_new_folder_that_box_tells_of_later(self, box_api, db, checkpoints, owner) -> None:
        """Box logs events out of order. Team, which the new folder is in, is stored, so the file is, too. bob reads it once the folder is told of."""
        connector = await self.before(box_api, db, checkpoints, owner, listed("not_in", PRIVATE))
        box_api.add_folder("108", "new-108", ANN, parent=TEAM)
        puts(box_api, "109", "108")

        await connector.run_sync()

        assert "109" in live(db) and "108" not in db.records
        tell(box_api, "UPLOAD", "108", by=HAL)
        await connector.run_sync()
        assert {"108", "109"} <= reads(db, BOB) and owed(checkpoints) == {}

    @EACH_OWNER
    async def test_a_folder_in_the_trash_of_pipeshub_says_nothing(self, box_api, db, checkpoints, owner) -> None:
        """A filter that was changed put it there, say."""
        connector = await self.before(box_api, db, checkpoints, owner, listed("not_in", PRIVATE))
        for item_id in IN_TEAM:
            db.records[item_id].is_deleted = True
        puts(box_api, "109", TEAM)

        await connector.run_sync()

        assert "109" not in db.records

    @pytest.mark.parametrize("does", ["renames it", "adds a version", "moves it deeper", "moves it into a folder that is left out"])
    @pytest.mark.parametrize("only", ["not in, a folder beside it", "in, the folder itself"])
    @EACH_OWNER
    async def test_what_is_stored_is_never_placed_so(self, box_api, db, checkpoints, monkeypatch, owner, only, does) -> None:
        connector = await self.before(box_api, db, checkpoints, owner, FILTERS[only][0])
        stored, places, place = live(db), [], BoxConnector._place_in_its_folder
        assert PLAN in stored

        async def noted(self: BoxConnector, entry: dict[str, Any]) -> object:
            places.append((entry["id"], found := await place(self, entry)))
            return found

        monkeypatch.setattr(BoxConnector, "_place_in_its_folder", noted)
        if does == "renames it":
            box_api.items[PLAN]["name"] = "renamed.txt"
            tell(box_api, "RENAME", PLAN, by=HAL)
        elif does == "adds a version":
            box_api.items[PLAN]["sha1"] = "sha-new"
            tell(box_api, "UPLOAD", PLAN, by=HAL)
        else:
            moves(box_api, PLAN, PART if does == "moves it deeper" else PRIVATE)

        await connector.run_sync()

        assert live(db) == stored
        assert not [item_id for item_id, found in places if found is not None and item_id in stored]

    @pytest.mark.parametrize("first", ["the upload", "the move"])
    @EACH_OWNER
    async def test_the_folder_is_moved_in_the_same_hour(self, box_api, db, checkpoints, owner, first) -> None:
        """hal moves Part, which holds the new file, into Private, which is left out. The file shares the fate of those beside it."""
        connector = await self.before(box_api, db, checkpoints, owner, listed("not_in", PRIVATE))
        if first == "the move":
            moves(box_api, PART, PRIVATE)
        puts(box_api, "129", PART)
        if first == "the upload":
            moves(box_api, PART, PRIVATE)

        for _ in range(3):
            await connector.run_sync()

        assert "129" not in reads(db, BOB) or DEEP in reads(db, BOB)
        allow_account(box_api, ANN) if owner == "whom Box refuses for now" else None
        for _ in range(2):
            await connector.run_sync()
        await platform_full_sync(connector, checkpoints, db)
        assert not reads(db, BOB) & {PART, DEEP, "129"} and reads(db, BOB) == {TEAM, PLAN}

    @WHOSE
    @pytest.mark.parametrize("where", [TEAM, PART, "15"], ids=["a shared folder in others", "a folder in it", "a shared folder at the top"])
    async def test_not_in_takes_in_what_comes_into_a_stored_folder(self, box_api, db, checkpoints, where, in_pipeshub) -> None:
        """One account owns all of it, the folder that is left out as well. While Box refuses it, the others work on, and nothing waits."""
        company(box_api, db, in_pipeshub=in_pipeshub)
        box_api.add_folder("15", "Projects", ANN)
        for reader in (BOB, HAL):
            box_api.collaborate("15", reader, role="editor")
        connector = await synced(db, checkpoints, listed("not_in", PRIVATE))
        refuse_account(box_api, ANN, "terms to accept")
        await connector.run_sync()
        new = {puts(box_api, "108", where, kind="folder"), puts(box_api, "109", "108"), puts(box_api, "129", where)}
        await connector.run_sync()

        assert new <= reads(db, BOB) and not [m for m in marks(checkpoints).values() if m["kind"] == "item"]

    @EACH_OWNER
    async def test_what_is_stored_is_all_there_is_until_the_owner_says_more(self, box_api, db, checkpoints, owner) -> None:
        """ann does not use PipesHub, and nothing above Team is stored. Dept, which Team is in, was moved into Private, which is left out: nobody but ann can read that. What is new in Team
        comes in. Once Box lets her say so, a full sync takes out all of it. The two others never answer."""
        connector = await self.before(box_api, db, checkpoints, owner, listed("not_in", PRIVATE), in_pipeshub=False)
        assert TEAM in live(db) and DEPT not in db.records
        moves(box_api, DEPT, PRIVATE, by=ANN)
        puts(box_api, "109", TEAM)

        await connector.run_sync()

        assert "109" in reads(db, BOB)
        allow_account(box_api, ANN) if owner == "whom Box refuses for now" else None
        for _ in range(4):
            await connector.run_sync()
        await platform_full_sync(connector, checkpoints, db)
        assert ("109" in reads(db, BOB)) == (owner != "whom Box refuses for now") and owed(checkpoints) == {}

    async def test_an_owner_who_can_be_asked_is_not_guessed_about(self, box_api, db, checkpoints) -> None:
        """The event names no owner, so the new file is read as hal, who put it there. ann has moved Team into Private meanwhile: Box has not logged it yet, and fails
        for the read as her that would say so."""
        company(box_api, db, in_pipeshub=True)
        box_api.collaborations[PRIVATE] = []
        connector = await synced(db, checkpoints, listed("not_in", PRIVATE))
        box_api.items[TEAM]["parent"] = PRIVATE
        puts(box_api, "109", TEAM)
        box_api.events[-1]["source"].pop("owned_by")
        box_api.fail("GET", "/2.0/files/109", 503, times=50, as_user=ANN)

        await connector.run_sync()

        assert "109" not in db.records
        box_api.faults.clear()
        await connector.run_sync()
        assert "109" not in db.records and owed(checkpoints) == {}

    @EACH_OWNER
    async def test_nothing_of_this_is_reached_without_a_folder_filter(self, box_api, db, checkpoints, monkeypatch, owner) -> None:
        reached = AsyncMock(side_effect=AssertionError("asked for a place without a folder filter"))
        monkeypatch.setattr(BoxConnector, "filters_theirs", reached)
        monkeypatch.setattr(BoxConnector, "_place_in_its_folder", reached)
        monkeypatch.setattr(BoxWalk, "_out_of_scope", reached)
        monkeypatch.setattr(BoxConnector, "_stored_above", reached)
        connector = await self.before(box_api, db, checkpoints, owner, None)
        for does in ("uploads two", "makes a folder with a file in it", "moves a file of cat's in"):
            box_api.items.pop("109", None)
            ADDS[does](box_api)
        share(box_api, TEAM, EVE)
        db.active_emails.add(mail(GIL))

        await connector.run_sync()

        assert not reached.called
        assert all(reads(db, user) == box_reads(box_api, user) for user in (BOB, EVE, GIL))

    async def test_what_a_long_refusal_leaves(self, box_api, db, checkpoints, monkeypatch) -> None:
        """Each change waits by itself, with no question of its own to ann, and is read in the end. Nothing else of theirs is: ann does not use PipesHub. (She is asked where the chosen folder
        is, and whether the app may act as her.)"""
        connector = await self.before(box_api, db, checkpoints, "whom Box refuses for now", listed("in", TOP), in_pipeshub=False)
        before, new = live(db), {f"10{n:02}" for n in range(24)}
        for item_id in sorted(new):
            puts(box_api, item_id, TEAM)
            await connector.run_sync()
        assert {(v["kind"], v["id"]) for v in marks(checkpoints).values()} == {("item", item_id) for item_id in new}
        since = len(box_api.requests)
        await connector.run_sync()
        assert len([r for r in box_api.requests[since:] if r.as_user == ANN]) <= 3 < len(new)
        asked = AsyncMock(side_effect=connector._pipeshub_emails)      # who uses PipesHub: one question to the store for all that wait
        monkeypatch.setattr(connector, "_pipeshub_emails", asked)
        for item_id in sorted(new):
            tell(box_api, "UPLOAD", item_id, by=HAL)
        for _ in range(MAX_MARK_ATTEMPTS):
            asked.reset_mock()
            await connector.run_sync()
            assert asked.await_count <= 3
        allow_account(box_api, ANN)

        for _ in range(A_DAY_AND_A_HALF):
            await connector.run_sync()

        assert reads(db, BOB) == IN_TEAM | new and live(db) == before | new and owed(checkpoints) == {}


class TestWhoseFoldersTheFilterNames:
    """Whoever owns a folder owns all that is in it. Where an item lies whose owner cannot be asked matters only when one of the filter's folders is theirs."""

    @pytest.mark.parametrize("when", ["the first sync", "any other hour"])
    @EACH_OWNER
    async def test_a_folder_of_somebody_else_left_out_changes_nothing_for_them(self, box_api, db, checkpoints, owner, when) -> None:
        """Cat's is left out. All else that Box shows bob and eve of ann's is there at once, and stays."""
        company(box_api, db)
        if owner == "a partner":
            is_a_partner(box_api)
        connector = await connected(db, checkpoints, listed("not_in", CATS))
        if when != "the first sync":
            await platform_full_sync(connector, checkpoints, db)
        CANNOT_BE_ASKED[owner](box_api)
        await connector.run_sync() if when != "the first sync" else None
        for folder in (TEAM, INNER):
            share(box_api, folder, EVE)
        ADDS["makes a folder with a file in it"](box_api)

        await (platform_full_sync(connector, checkpoints, db) if when == "the first sync" else connector.run_sync())

        for _ in range(2):
            assert all(reads(db, user) == box_reads(box_api, user) != set() for user in (BOB, EVE))
            await connector.run_sync()
        assert not {CATS, NOTE} & live(db)
        assert owed(checkpoints) == {} or when == "the first sync"

    async def test_the_first_folder_they_are_asked_for_is_no_exception(self, box_api, db, checkpoints) -> None:
        """gil starts to use PipesHub, and nothing in this run has found out yet that Box refuses ann."""
        company(box_api, db, read=False)
        connector = await synced(db, checkpoints, listed("not_in", CATS))
        refuse_account(box_api, ANN, "terms to accept")
        db.active_emails.add(mail(GIL))

        await connector.run_sync()

        assert reads(db, GIL) == IN_TEAM and owed(checkpoints) == {}

    @pytest.mark.parametrize("offered", [CAT, ""], ids=["chosen in the folder browser", "typed in"])
    @EACH_OWNER
    async def test_a_folder_of_somebody_else_chosen_leaves_them_out_and_nobody_waits(self, box_api, db, checkpoints, owner, offered) -> None:
        """An ID that was typed in tells nothing of its owner. "In" finds that out when it looks for the folder."""
        connector = await TestANewItemInAFolderWhoseOwnerCannotBeAsked.before(box_api, db, checkpoints, owner, listed("in", CATS), offered=offered)
        since = len(box_api.requests)
        await connector.run_sync()
        quiet = len(box_api.requests) - since
        share(box_api, TEAM, EVE)
        puts(box_api, "109", TEAM)

        await connector.run_sync()

        assert live(db) == {CATS, NOTE} and owed(checkpoints) == {}
        since = len(box_api.requests)
        await connector.run_sync()
        assert len(box_api.requests) - since == quiet

    @pytest.mark.parametrize("known_by", [
        "the folder browser", "a walk that met the folder", "a walk that met something in it", "nobody", "the folder browser, but dora has left",
    ])
    async def test_how_it_is_known_whose_the_folder_is(self, box_api, db, checkpoints, known_by) -> None:
        """Dora's folder is left out. While Box refuses ann, eve gets Team, and hal puts a file into Inner, which is not stored. When it is known that the folder is dora's, ann need not be
        asked where the file lies. When it is not, or when dora has left and an admin may have given it to ann, the file waits for her. What is known outlives the process and a full
        sync."""
        dora = "907"
        company(box_api, db, read=False)
        add(box_api, db, dora, pipeshub=False)
        box_api.add_folder("75", "Dora's", dora)
        box_api.add_folder("76", "In Dora's", dora, parent="75")
        if known_by.startswith("a walk"):
            box_api.collaborate("75" if known_by == "a walk that met the folder" else "76", BOB)
        connector = await synced(db, checkpoints, listed("not_in", "75"), offered="")
        if known_by.startswith("the folder browser"):
            await connector.remember_browsed_owners({"75": dora})
        for folder in ("75", "76"):
            box_api.collaborations[folder] = []      # no later walk meets it
        if known_by.endswith("has left"):
            box_api.delete_user(dora)
        connector = await connected(db, checkpoints, listed("not_in", "75"), offered="")
        refuse_account(box_api, ANN, "terms to accept")
        for _ in range(2):
            await platform_full_sync(connector, checkpoints, db)
        assert owed(checkpoints) == {}
        share(box_api, TEAM, EVE)
        puts(box_api, "109", INNER)

        for _ in range(3):
            await connector.run_sync()

        assert reads(db, EVE) == IN_TEAM and list(owed(checkpoints)) == (["item:109"] if known_by == "nobody" or known_by.endswith("has left") else [])

    @pytest.mark.parametrize(("folders", "answers"), [((CATS,), [True, False, None]), ((CATS, "999"), [True, None, None])], ids=["cat's", "cat's, and one nobody has met"])
    async def test_yes_no_or_not_known(self, box_api, db, checkpoints, folders, answers) -> None:
        """Yes as soon as one of them is theirs, no only if it is known of each that it is somebody else's. Of an item for which Box names no owner nothing is known."""
        company(box_api, db)
        connector = await synced(db, checkpoints, listed("not_in", *folders))

        assert [await connector.filters_theirs(owner) for owner in (CAT, ANN, "")] == answers

    @pytest.mark.parametrize("when", ["before the refusal", "during the refusal", "while the connector was stopped", "its owner has left"])
    async def test_a_left_out_folder_that_becomes_theirs(self, box_api, db, checkpoints, when) -> None:
        """Cat's is left out and becomes ann's. An hour later eve gets something that lies in it, while Box refuses ann. Nobody can say so, and it comes in. It goes with the next full sync in
        which ann can be asked."""
        company(box_api, db)
        box_api.add_folder("72", "In Cat's", CAT, parent=CATS)
        box_api.add_file("73", "in cat's.txt", CAT, parent="72")
        connector = await synced(db, checkpoints, listed("not_in", CATS))
        if when in ("during the refusal", "while the connector was stopped"):
            refuse_account(box_api, ANN, "terms to accept")
        if when == "its owner has left":      # an admin gives all of cat's to ann: Box logs the folder that it comes in, and nothing of what is in it
            box_api.add_folder("74", "Cat's files", ANN)
            belongs(box_api, CATS, ANN, "74")
            box_api.delete_user(CAT)
            tell(box_api, "UPLOAD", "74", by=HAL)
            refuse_account(box_api, ANN, "terms to accept")
        else:
            is_handed_to(box_api, CATS, ANN)
        if when == "while the connector was stopped":
            connector = await connected(db, checkpoints, listed("not_in", CATS), offered="")
        await connector.run_sync()
        if when == "before the refusal":
            refuse_account(box_api, ANN, "terms to accept")
        share(box_api, "72", EVE)

        for _ in range(3):
            await connector.run_sync()
        assert reads(db, EVE) == {"72", "73"} and not {CATS, NOTE} & live(db)
        allow_account(box_api, ANN)
        for _ in range(A_DAY_AND_A_HALF):
            await connector.run_sync()
        await platform_full_sync(connector, checkpoints, db)

        assert not {CATS, NOTE, "72", "73"} & live(db) and reads(db, BOB) == IN_TEAM and owed(checkpoints) == {}

    async def test_a_change_of_hands_of_which_only_the_event_tells(self, box_api, db, checkpoints) -> None:
        """Cat's is left out. It becomes ann's while Box refuses her, and nobody else sees it any more. hal puts a file into a folder in it, of which he sees no more than that. It may lie in
        Cat's, so it waits for her."""
        company(box_api, db)
        box_api.add_folder("72", "In Cat's", CAT, parent=CATS)
        box_api.collaborate("72", HAL, role="editor")
        connector = await synced(db, checkpoints, listed("not_in", CATS))
        refuse_account(box_api, ANN, "terms to accept")
        is_handed_to(box_api, CATS, ANN)
        box_api.collaborations[CATS] = []
        await connector.run_sync()
        puts(box_api, "109", "72")

        for _ in range(2):
            await connector.run_sync()

        assert "109" not in live(db) and "item:109" in owed(checkpoints)

    async def test_an_old_share_does_not_say_whose_it_is(self, box_api, db, checkpoints) -> None:
        """Cat's is left out. It was ann's once, and Box's history of shares says so, which the first sync reads after its walk has met the folder as cat's. So ann need not be asked where a
        file lies that hal puts into Inner, which is not stored."""
        company(box_api, db)
        belongs(box_api, CATS, ANN, "0")
        tell_share(box_api, "COLLABORATION_ACCEPT", CATS, HAL)
        belongs(box_api, CATS, CAT, "0")
        connector = await synced(db, checkpoints, listed("not_in", CATS), offered="")
        refuse_account(box_api, ANN, "terms to accept")
        puts(box_api, "109", INNER)

        await connector.run_sync()

        assert owed(checkpoints) == {}

    async def test_who_can_be_asked_is_asked_whatever_is_known(self, box_api, db, checkpoints) -> None:
        """Cat's is left out. It has become ann's, and Box has told nothing of it. hal puts a file into a folder in it, of which he sees no more, and the event names no owner. ann can say
        where it lies, so it stays out."""
        company(box_api, db)
        box_api.add_folder("72", "In Cat's", CAT, parent=CATS)
        box_api.collaborations[CATS] = []
        box_api.collaborate("72", HAL, role="editor")
        connector = await synced(db, checkpoints, listed("not_in", CATS))
        belongs(box_api, CATS, ANN, "0")
        puts(box_api, "109", "72")
        box_api.events[-1]["source"].pop("owned_by")

        await connector.run_sync()

        assert "109" not in live(db) and owed(checkpoints) == {}

    async def test_a_chosen_folder_that_became_theirs_and_is_not_found(self, box_api, db, checkpoints) -> None:
        """Cat's is chosen and becomes ann's while Box refuses her: nobody can say where it lies now. A new file in a folder in it, of which hal and bob see no more
        than that folder, waits for her."""
        company(box_api, db, read=False)
        box_api.collaborations[CATS] = []
        box_api.add_folder("72", "In Cat's", CAT, parent=CATS)
        box_api.collaborate("72", HAL, role="editor")
        box_api.collaborate("72", BOB)
        connector = await synced(db, checkpoints, listed("in", CATS))
        assert reads(db, BOB) == {"72"}
        refuse_account(box_api, ANN, "terms to accept")
        is_handed_to(box_api, CATS, ANN)
        for _ in range(2):
            await connector.run_sync()
        puts(box_api, "79", "72")

        await connector.run_sync()

        assert owed(checkpoints)
        allow_account(box_api, ANN)
        await connector.run_sync()
        assert reads(db, BOB) == {"72", "79"}

    async def test_a_chosen_folder_that_went_to_them_without_a_word(self, box_api, db, checkpoints) -> None:
        """Cat's is chosen and has become ann's, whom Box refuses, and Box has told nothing of it. eve gets a new folder that lies in it. Cat's is not found any more, so whose it was says
        nothing: ann is asked later, and then eve has the folder."""
        company(box_api, db)
        connector = await synced(db, checkpoints, listed("in", CATS))
        assert CATS in live(db)
        belongs(box_api, CATS, ANN, "0")
        box_api.add_folder("74", "New in Cat's", ANN, parent=CATS)
        refuse_account(box_api, ANN, "terms to accept")
        share(box_api, "74", EVE)
        for _ in range(3):
            await connector.run_sync()
        assert "74" not in live(db) and f"{OWNER_WALK}:{ANN}" in owed(checkpoints)
        allow_account(box_api, ANN)

        for _ in range(8):
            await connector.run_sync()

        assert "74" in reads(db, EVE) and owed(checkpoints) == {}

    async def test_a_filter_that_names_folders_of_several_people(self, box_api, db, checkpoints) -> None:
        """One is cat's, one ann's, one of dora's has never been met, and one is gone. Box refuses ann and kim, and eve gets a folder of each and one of who has left. All come in at once,
        and nothing is owed for any of them."""
        kim, lee, kims = "907", "908", ("50", "53", "56")
        company(box_api, db, read=False)
        for user in (kim, lee):
            add(box_api, db, user, pipeshub=False)
        for folder in kims:
            box_api.add_folder(folder, f"Kim's {folder}", kim)
        box_api.add_folder("57", "Lee's", lee)
        for folder in (*kims, "57"):
            box_api.collaborate(folder, HAL, role="editor")
        connector = await synced(db, checkpoints, listed("not_in", CATS, PRIVATE, "998", "999"))
        for owner in (ANN, kim):
            refuse_account(box_api, owner, "terms to accept")
        box_api.set_status(lee, "inactive", keep_available=True)
        await connector.run_sync()
        for folder in (TEAM, *kims, "57"):
            share(box_api, folder, EVE)

        await connector.run_sync()

        assert reads(db, EVE) == {*kims, "57"} | IN_TEAM and owed(checkpoints) == {}
        for owner in (ANN, kim):
            allow_account(box_api, owner)
        await platform_full_sync(connector, checkpoints, db)
        assert reads(db, EVE) == {*kims, "57"} | IN_TEAM and owed(checkpoints) == {}

    @pytest.mark.parametrize("offered", [ANN, ""], ids=["chosen in the folder browser", "typed in"])
    async def test_the_first_sync_of_a_new_connector_while_one_of_the_filters_folders_is_theirs(self, box_api, db, checkpoints, offered) -> None:
        """Private is left out. eve has Inner, which lies in it. All that ann shares is there after that sync, whether it is known whose Private is or not, and Inner goes with the next full
        sync in which she can be asked."""
        company(box_api, db)
        box_api.collaborate(INNER, EVE)
        connector = await connected(db, checkpoints, listed("not_in", PRIVATE), offered=offered)
        refuse_account(box_api, ANN, "terms to accept")

        await platform_full_sync(connector, checkpoints, db)
        await connector.run_sync()

        assert reads(db, BOB) == IN_TEAM and reads(db, EVE) == {INNER, KEY}
        allow_account(box_api, ANN)
        await platform_full_sync(connector, checkpoints, db)
        assert reads(db, BOB) == IN_TEAM and not reads(db, EVE) and owed(checkpoints) == {}

    async def test_nobody_is_asked_about_when_only_an_owner_filter_is_set(self, box_api, db, checkpoints, monkeypatch) -> None:
        asked = AsyncMock(side_effect=AssertionError("asked whose folders a filter names that names none"))
        monkeypatch.setattr(BoxConnector, "filters_theirs", asked)
        connector = await TestANewItemInAFolderWhoseOwnerCannotBeAsked.before(
            box_api, db, checkpoints, "whom Box refuses for now", None, owner_ids=listed("not_in", CAT),
        )
        share(box_api, TEAM, EVE)
        puts(box_api, "109", TEAM)

        await connector.run_sync()

        assert not asked.called and reads(db, EVE) == IN_TEAM | {"109"}


# Box begins to refuse ann, and a full sync falls into the refusal. It returns the connector, under this folder filter.
async def refused_at_the_first_sync(
    api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, chosen: dict[str, Any] | None, offered: str,
) -> BoxConnector:
    refuse_account(api, ANN, "terms to accept")
    connector = await connected(db, checkpoints, chosen, offered=offered)
    await platform_full_sync(connector, checkpoints, db)
    return connector


async def refused_at_a_later_full_sync(
    api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, chosen: dict[str, Any] | None, offered: str,
) -> BoxConnector:
    connector = await synced(db, checkpoints, chosen, offered=offered)
    refuse_account(api, ANN, "terms to accept")
    await platform_full_sync(connector, checkpoints, db)
    return connector


async def refused_when_the_filter_is_set(
    api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, chosen: dict[str, Any] | None, offered: str,
) -> BoxConnector:
    connector = await synced(db, checkpoints, None)
    refuse_account(api, ANN, "terms to accept")
    await connector.run_sync()
    await sets_the_filter(connector, chosen, offered=offered)
    return connector


async def sets_the_filter(connector: BoxConnector, chosen: dict[str, Any] | None, *, offered: str = ANN + CAT) -> None:
    """An admin saves another folder filter. The next run is a full walk under it."""
    connector.config_service.config["filters"] = filters(folder_ids=chosen) if chosen else {}
    if chosen:
        await connector.remember_browsed_owners({folder: OWNER_OF[folder] for folder in chosen["value"] if OWNER_OF.get(folder, "nobody") in offered})
    await connector.run_sync()


def who_listed_a_root(api: FakeBoxApi) -> list[str | None]:
    return [r.as_user for r in api.requests if r.path.endswith("/folders/0/items")]


def above_the_chosen(only: str) -> set[str]:
    """What is stored of the way to a chosen folder, whoever sees it."""
    return {TOP, DEPT} if only == "in, the folder itself" else set()


REFUSED_AT = {"the first sync": refused_at_the_first_sync, "a later full sync": refused_at_a_later_full_sync, "a change of the filter": refused_when_the_filter_is_set}
WITH_AND_WITHOUT = {"no filter": (None, True), **FILTERS}
HOW_KNOWN = pytest.mark.parametrize("offered", [ANN + CAT, ""], ids=["chosen in the folder browser", "typed in"])


class TestWhatIsReadOfAnOwnerOnceBoxAllowsIt:
    """A full sync falls into the hours in which Box refuses ann. All that she has is read afterwards only if she uses PipesHub. Of anybody else PipesHub holds what its users see, so one
    full walk follows, and only if a chosen folder may be hers: without that the full sync has missed nothing."""

    @WHOSE
    @HOW_KNOWN
    @pytest.mark.parametrize("only", WITH_AND_WITHOUT)
    @pytest.mark.parametrize("when", REFUSED_AT)
    async def test_what_is_stored_and_read_in_the_end(self, box_api, db, checkpoints, when, only, offered, in_pipeshub) -> None:
        """Nothing is stored of ann's own files unless she uses PipesHub, nor of the folders above the one she shares, but for the way to a chosen one."""
        company(box_api, db, in_pipeshub=in_pipeshub)
        chosen, keeps = WITH_AND_WITHOUT[only]
        connector = await REFUSED_AT[when](box_api, db, checkpoints, chosen, offered)
        await connector.run_sync()
        allow_account(box_api, ANN)

        for _ in range(8):
            await connector.run_sync()

        if only == "in, a folder beside it" and when == "a change of the filter" and not in_pipeshub:
            keeps = True      # it names a folder that nobody in PipesHub sees, and takes nothing away until somebody does
        kept, everybody = IN_TEAM if keeps else set(), (ANN, BOB, CAT, EVE)
        if only == "not in, the one above it" and when == "a later full sync":
            assert reads(db, BOB) == IN_TEAM and owed(checkpoints) == {}      # taken in, as nobody could say where it lies
            await platform_full_sync(connector, checkpoints, db)
        assert reads(db, BOB) == reads(db, CAT) & OF_ANN == kept and owed(checkpoints) == {}
        assert in_pipeshub or live(db) & OF_ANN == kept | above_the_chosen(only)
        before = {user: reads(db, user) for user in everybody}
        await platform_full_sync(connector, checkpoints, db)
        assert before == {user: reads(db, user) for user in everybody}

    @WHOSE
    async def test_what_came_in_at_a_first_sync_goes_in_the_first_good_hour(self, box_api, db, checkpoints, in_pipeshub) -> None:
        """Dept is left out, and nobody could say that Team lies in it. What the filter leaves out is looked for in each run until all of it could be placed."""
        company(box_api, db, in_pipeshub=in_pipeshub)
        connector = await refused_at_the_first_sync(box_api, db, checkpoints, listed("not_in", DEPT), ANN + CAT)
        for _ in range(3):
            await connector.run_sync()
            assert reads(db, BOB) == IN_TEAM
        allow_account(box_api, ANN)

        await connector.run_sync()

        assert not reads(db, BOB) and not live(db) & IN_TEAM

    @pytest.mark.parametrize("only", [only for only in FILTERS if only != "in, the one above it"])
    @pytest.mark.parametrize("when", ["during the refusal", "after it"])
    async def test_who_starts_to_use_pipeshub_has_all_that_is_theirs(self, box_api, db, checkpoints, when, only) -> None:
        """What was caught up on before stands in the way of nothing."""
        company(box_api, db)
        connector = await refused_at_the_first_sync(box_api, db, checkpoints, FILTERS[only][0], ANN + CAT)
        if when == "during the refusal":
            db.active_emails.add(mail(ANN))
        await connector.run_sync()
        allow_account(box_api, ANN)
        for _ in range(4):
            await connector.run_sync()
        db.active_emails.add(mail(ANN))
        for _ in range(4):
            await connector.run_sync()

        hers = reads(db, ANN)
        await platform_full_sync(connector, checkpoints, db)

        assert hers == reads(db, ANN) != set()

    @pytest.mark.parametrize("only", WITH_AND_WITHOUT)
    async def test_who_stops_using_pipeshub_meanwhile_is_read_as_anybody_else(self, box_api, db, checkpoints, only) -> None:
        company(box_api, db, in_pipeshub=True)
        chosen, keeps = WITH_AND_WITHOUT[only]
        connector = await refused_at_the_first_sync(box_api, db, checkpoints, chosen, ANN + CAT)
        db.active_emails.discard(mail(ANN))
        await connector.run_sync()
        allow_account(box_api, ANN)

        for _ in range(6):
            await connector.run_sync()

        kept = IN_TEAM if keeps else set()
        assert live(db) & OF_ANN == kept | above_the_chosen(only) and reads(db, BOB) == kept and owed(checkpoints) == {}

    @pytest.mark.parametrize("only", ["in, the one above it", "in, two above it"])
    async def test_what_nobody_sees_any_more_is_not_stored(self, box_api, db, checkpoints, only) -> None:
        """Those who saw Team have lost it by the time ann can be asked, and Box told of nothing."""
        company(box_api, db)
        connector = await refused_at_the_first_sync(box_api, db, checkpoints, FILTERS[only][0], ANN + CAT)
        assert not live(db) & OF_ANN
        for reader in (BOB, "g-team"):
            unshare(box_api, TEAM, reader)
        allow_account(box_api, ANN)

        for _ in range(6):
            await connector.run_sync()

        assert not live(db) & OF_ANN and owed(checkpoints) == {}

    @WHOSE
    async def test_a_change_only_they_can_tell_of(self, box_api, db, checkpoints, in_pipeshub) -> None:
        """ann, whom Box refuses only for the app, puts a file into Team, and no event says who else sees it. After five tries her account is owed if she uses PipesHub. Else the change
        waits. It comes in the end whoever she is, and nothing else of hers does."""
        company(box_api, db, in_pipeshub=in_pipeshub)
        connector = await synced(db, checkpoints, None)
        before = live(db)
        refuse_account(box_api, ANN, "terms to accept")
        box_api.add_file("109", "hers.txt", ANN, parent=TEAM)
        tell(box_api, "UPLOAD", "109", by=ANN)
        for _ in range(MAX_MARK_ATTEMPTS + 12):
            await connector.run_sync()
        assert list(marks(checkpoints)) == [f"{OWNER_WALK}:{ANN}" if in_pipeshub else "item:109"]
        allow_account(box_api, ANN)

        for _ in range(A_DAY_AND_A_HALF):
            await connector.run_sync()

        assert reads(db, BOB) == IN_TEAM | {"109"} and live(db) == before | {"109"} and owed(checkpoints) == {}

    async def test_one_change_asks_for_all_that_wait(self, box_api, db, checkpoints) -> None:
        """ann does not use PipesHub and puts eight files into Team herself, of which only she can tell. Once each has been tried five times, only the first that is due asks whether the app may
        act as her, less and less often. The others lose no time by it: they come in the first good hour."""
        company(box_api, db)
        connector = await synced(db, checkpoints, None)
        refuse_account(box_api, ANN, "terms to accept")
        files = {f"10{n}" for n in range(2, 10)}
        for file in sorted(files):
            box_api.add_file(file, f"{file}.txt", ANN, parent=TEAM)
            tell(box_api, "UPLOAD", file, by=ANN)
        for _ in range(MAX_MARK_ATTEMPTS + 3):
            await connector.run_sync()
        allow_account(box_api, ANN)

        await connector.run_sync()

        assert len(files & reads(db, BOB)) >= 6
        for _ in range(4):
            await connector.run_sync()
        assert reads(db, BOB) == IN_TEAM | files and owed(checkpoints) == {}

    @WHOSE
    async def test_a_file_box_keeps_failing_for(self, box_api, db, checkpoints, in_pipeshub) -> None:
        """Nobody is refused. After many tries the account of its owner is read instead, but only of somebody who uses PipesHub."""
        company(box_api, db, in_pipeshub=in_pipeshub)
        connector = await synced(db, checkpoints, None)
        puts(box_api, "109", TEAM)
        box_api.fail("GET", "/2.0/files/109", 503, times=100000)
        await connector.run_sync()
        stuck = checkpoints.kv[MARKS_PATH]["marks"][0]
        assert stuck["id"] == "109"
        stuck |= {"attempts": STUCK_ATTEMPTS_BEFORE_WALK - 1, "waited": A_WEEK}

        for _ in range(2):
            await connector.run_sync()

        assert list(marks(checkpoints)) == ([] if in_pipeshub else ["item:109"]) and ("109" in reads(db, BOB)) == in_pipeshub
        assert in_pipeshub or live(db) & OF_ANN == IN_TEAM
        box_api.faults.clear()
        for _ in range(A_DAY_AND_A_HALF):
            await connector.run_sync()
        assert reads(db, BOB) == IN_TEAM | {"109"} and owed(checkpoints) == {}

    @WHOSE
    async def test_nothing_is_missed_of_somebody_with_no_folder_in_the_filter(self, box_api, db, checkpoints, in_pipeshub) -> None:
        company(box_api, db, in_pipeshub=in_pipeshub)
        connector = await refused_at_a_later_full_sync(box_api, db, checkpoints, listed("not_in", CATS), ANN + CAT)

        assert list(owed(checkpoints)) == ([f"{OWNER_WALK}:{ANN}"] if in_pipeshub else [])
        for _ in range(2):
            assert reads(db, BOB) == IN_TEAM
            await connector.run_sync()

    @WHOSE
    @pytest.mark.parametrize("when", REFUSED_AT)
    async def test_a_long_refusal_costs_next_to_nothing(self, box_api, db, checkpoints, when, in_pipeshub) -> None:
        """The full sync is not made again. If something is owed, ann is asked now and then whether the app may act as her, less and less often, and nobody else is asked for anything. If
        not, a run that asks her finds out that it is she alone whom Box refuses, with one call as somebody else."""
        company(box_api, db, in_pipeshub=in_pipeshub)
        connector = await REFUSED_AT[when](box_api, db, checkpoints, listed("not_in", PRIVATE), ANN + CAT)
        await connector.run_sync()
        since = len(box_api.requests)

        for _ in range(A_DAY_AND_A_HALF):
            await connector.run_sync()

        assert len([r for r in box_api.requests[since:] if r.as_user == ANN]) <= (6 if in_pipeshub else 0) or when == "the first sync"      # whose own drive no run has read yet
        as_others = [r for r in box_api.requests[since:] if r.as_user in (BOB, CAT, EVE, HAL)]
        assert not as_others or (not in_pipeshub and when == "the first sync" and len(as_others) <= A_DAY_AND_A_HALF)
        assert reads(db, BOB) == IN_TEAM

    async def test_a_change_that_waits_for_people_inside_and_outside_pipeshub(self, box_api, db, checkpoints) -> None:
        """Team belongs to a partner. hal shares it with gil, who does not use PipesHub, and Box refuses both and everybody who reads it. However long that lasts, the change waits itself: a
        read of their accounts would not make up for it, as gil's is never read."""
        company(box_api, db)
        is_a_partner(box_api)
        connector = await synced(db, checkpoints, None)
        for user in (BOB, CAT, GIL, HAL):
            refuse_account(box_api, user, "terms to accept")
        share(box_api, TEAM, GIL)

        for _ in range(MAX_MARK_ATTEMPTS + 2):
            await run_may_fail(connector.run_sync())

        assert f"item:{TEAM}" in owed(checkpoints) and f"{OWNER_WALK}:{GIL}" not in owed(checkpoints)

    async def test_one_full_walk_follows_and_never_a_read_of_the_account(self, box_api, db, checkpoints) -> None:
        """It is made in the run after the one in which ann can be asked again. What it cannot read yet stays owed, and once it is through, nothing is walked again."""
        company(box_api, db)
        connector = await refused_at_the_first_sync(box_api, db, checkpoints, listed("in", DEPT), ANN + CAT)
        await connector.run_sync()
        assert not live(db) & OF_ANN
        allow_account(box_api, ANN)
        box_api.fail("GET", f"/2.0/folders/{PART}/items", 503, times=100000)

        for _ in range(2):
            await run_may_fail(connector.run_sync())

        assert owed(checkpoints) != {} and PLAN in live(db) and DEEP not in live(db)
        box_api.faults.clear()
        for _ in range(3):
            await connector.run_sync()
        assert live(db) & OF_ANN == reads(db, BOB) == IN_TEAM and owed(checkpoints) == {}
        roots = who_listed_a_root(box_api)
        assert BOB in roots and ANN not in roots
        for _ in range(4):
            await connector.run_sync()
        assert who_listed_a_root(box_api) == roots

    @pytest.mark.parametrize("chosen", [None, listed("not_in", PRIVATE)], ids=["no filter", "Private is left out"])
    async def test_nothing_is_owed_for_who_stops_using_pipeshub(self, box_api, db, checkpoints, chosen) -> None:
        """A read of ann's account was owed since the full sync, and then she stops using PipesHub. Nobody missed anything of hers, as only "In" leaves out what cannot be placed. So she is not
        asked again, neither then nor when the refusal ends."""
        company(box_api, db, in_pipeshub=True)
        connector = await refused_at_a_later_full_sync(box_api, db, checkpoints, chosen, ANN + CAT)
        assert f"{OWNER_WALK}:{ANN}" in owed(checkpoints)
        db.active_emails.discard(mail(ANN))

        for _ in range(2):
            await connector.run_sync()

        assert owed(checkpoints) == {}
        allow_account(box_api, ANN)
        roots = who_listed_a_root(box_api)
        for _ in range(3):
            await connector.run_sync()
        assert who_listed_a_root(box_api) == roots and reads(db, BOB) == IN_TEAM

    async def test_the_admin_is_told_while_only_she_is_asked(self, box_api, db, checkpoints) -> None:
        """eve's share has been given up for ann's account, who does not use PipesHub. Each sync that asks whether the app may act as her tells the admin that Box refuses an account."""
        company(box_api, db, read=False)
        connector = await synced(db, checkpoints, listed("in", DEPT))
        refuse_account(box_api, ANN, "terms to accept")
        share(box_api, TEAM, EVE)
        for _ in range(MAX_MARK_ATTEMPTS + 2):
            await connector.run_sync()
        asked = 0

        for _ in range(A_DAY_AND_A_HALF):
            since = len(box_api.requests)
            await connector.run_sync()
            if any(r.path.endswith("/folders/0") and r.as_user == ANN for r in box_api.requests[since:]):
                asked += 1
                assert "some of its active accounts" in connector._run_notes.get("accounts_refused", "")

        assert asked

    async def test_one_of_two_may_be_asked_again(self, box_api, db, checkpoints) -> None:
        """Neither ann nor kim uses PipesHub, and a folder of each is chosen. While Box refuses both, eve gets a folder that lies in either. Once ann may be asked again, eve has hers, though
        kim is refused still."""
        kim = "907"
        company(box_api, db, read=False)
        add(box_api, db, kim, pipeshub=False)
        box_api.add_folder("50", "Kim's", kim)
        box_api.add_folder("51", "In Kim's", kim, parent="50")
        box_api.collaborate("51", HAL, role="editor")
        connector = await synced(db, checkpoints, listed("in", DEPT, "50"), offered="")
        for owner in (ANN, kim):
            refuse_account(box_api, owner, "terms to accept")
        for folder in (TEAM, "51"):
            share(box_api, folder, EVE)
        for _ in range(3):
            await connector.run_sync()
        assert not reads(db, EVE)
        allow_account(box_api, ANN)

        for _ in range(8):
            await connector.run_sync()

        assert reads(db, EVE) == IN_TEAM and f"{OWNER_WALK}:{kim}" in owed(checkpoints)

    async def test_an_owner_who_is_switched_off_instead_needs_a_full_sync(self, box_api, db, checkpoints) -> None:
        """Nobody can be asked any more where Inner lies, and what it was missed for is read by a full sync alone, which each run says."""
        company(box_api, db)
        box_api.collaborate(INNER, EVE)
        connector = await refused_at_a_later_full_sync(box_api, db, checkpoints, listed("in", DEPT), ANN + CAT)
        leaves(box_api)
        allow_account(box_api, ANN)

        for _ in range(3):
            assert "wait for a manual Full sync" in await run_incomplete(connector)

        await platform_full_sync(connector, checkpoints, db)
        assert owed(checkpoints) == {}
        await connector.run_sync()


class TestTheFolderFilterChangesWhileAnOwnerIsRefused:
    """What is stored of ann's may lie in a folder the new filter names, and only she can say so. eve has Inner, which lies in her Private."""

    # From, to, and what bob and eve read of hers in the end.
    CHANGES = {
        "her private folder is left out": (None, listed("not_in", PRIVATE), IN_TEAM, set()),
        "the shared folder is left out": (None, listed("not_in", TEAM), set(), {INNER, KEY}),
        "the shared folder is chosen": (None, listed("in", TEAM), IN_TEAM, set()),
        "the folder above it is chosen": (None, listed("in", DEPT), IN_TEAM, set()),
        "from the shared folder to the one above it": (listed("in", TEAM), listed("in", DEPT), IN_TEAM, set()),
        "left out before, now the one above it is chosen": (listed("not_in", TEAM), listed("in", DEPT), IN_TEAM, set()),
        "the filter is taken away": (listed("not_in", TEAM), None, IN_TEAM, {INNER, KEY}),
    }

    @WHOSE
    @HOW_KNOWN
    @pytest.mark.parametrize("change", CHANGES)
    async def test_it_applies_once_the_owner_can_be_asked(self, box_api, db, checkpoints, change, offered, in_pipeshub) -> None:
        """And what somebody goes on reading is never taken from them on the way there. What is left out need not wait: where it lies is stored."""
        before, after, bobs, eves = self.CHANGES[change]
        if after == listed("in", DEPT) and before != listed("in", TEAM) and not in_pipeshub:
            eves = {INNER, KEY}      # Dept is not stored, as nobody in PipesHub sees it, and such a filter takes nothing away
        company(box_api, db, in_pipeshub=in_pipeshub)
        box_api.collaborate(INNER, EVE)
        connector = await synced(db, checkpoints, before, offered=offered)
        refuse_account(box_api, ANN, "terms to accept")
        await connector.run_sync()
        await sets_the_filter(connector, after, offered=offered)
        for _ in range(3):
            await connector.run_sync()
        assert not change.endswith("is left out") or (reads(db, BOB), reads(db, EVE)) == (bobs, eves)
        allow_account(box_api, ANN)

        had = {user: reads(db, user) for user in (BOB, EVE)}
        for hour in range(8):
            await connector.run_sync()
            assert reads(db, BOB) >= had[BOB] & bobs and reads(db, EVE) >= had[EVE] & eves, hour

        assert (reads(db, BOB), reads(db, EVE)) == (bobs, eves) and owed(checkpoints) == {}
        await platform_full_sync(connector, checkpoints, db)
        assert (reads(db, BOB), reads(db, EVE)) == (bobs, eves)

    @pytest.mark.parametrize("chosen", [listed("not_in", TEAM), listed("in", CATS)], ids=["Team is left out", "Cat's is chosen"])
    async def test_what_could_not_be_removed_does_not_wait_for_her(self, box_api, db, checkpoints, chosen) -> None:
        """The filter changes while Box refuses ann, and PipesHub's database fails in that sync. Team goes with the next one, though she is refused still: the filter names it, or none of
        the filter's folders is hers."""
        company(box_api, db, in_pipeshub=True)
        connector = await synced(db, checkpoints, None)
        refuse_account(box_api, ANN, "terms to accept")
        await connector.run_sync()
        db.failing.add("on_record_deleted")
        await run_may_fail(sets_the_filter(connector, chosen))
        assert reads(db, BOB) == IN_TEAM
        db.failing.discard("on_record_deleted")

        await connector.run_sync()

        assert not live(db) & IN_TEAM

    @WHOSE
    @pytest.mark.parametrize("first", [ANN, CAT], ids=["ann first", "cat first"])
    async def test_two_owners_come_back_one_after_the_other(self, box_api, db, checkpoints, first, in_pipeshub) -> None:
        """The new filter names a folder of each. The walk that follows it finds nobody to ask where Team lies and puts it at the top, and the filter applies once both can be asked. Until
        ann has said where Team lies, it takes nothing away."""
        company(box_api, db, in_pipeshub=in_pipeshub)
        connector = await synced(db, checkpoints, listed("in", TEAM, CATS))
        for owner in (ANN, CAT):
            refuse_account(box_api, owner, "terms to accept")
        await sets_the_filter(connector, listed("in", DEPT, CATS))
        assert db.records[TEAM].parent_external_record_id is None
        for back in (first, CAT if first == ANN else ANN):
            for _ in range(3):
                assert reads(db, BOB) == IN_TEAM
                await connector.run_sync()
            allow_account(box_api, back)

        for _ in range(A_DAY_AND_A_HALF):
            await connector.run_sync()
            assert reads(db, BOB) == IN_TEAM

        await platform_full_sync(connector, checkpoints, db)
        assert reads(db, BOB) == IN_TEAM and owed(checkpoints) == {}

    async def test_a_walk_that_takes_two_runs(self, box_api, db, checkpoints) -> None:
        """The first run meets Inner, which lies at the top since a full sync in the refusal, and stops at its limit of calls. Before the next one Box lets the app act as ann again."""
        company(box_api, db)
        box_api.collaborate(INNER, EVE)
        connector = await synced(db, checkpoints, None)
        refuse_account(box_api, ANN, "terms to accept")
        await platform_full_sync(connector, checkpoints, db)
        connector._walk_budget = calls_allowed(9)
        await sets_the_filter(connector, listed("not_in", PRIVATE))
        assert reads(db, EVE) == {INNER, KEY}
        connector._walk_budget = None
        allow_account(box_api, ANN)

        for _ in range(4):
            await connector.run_sync()

        assert not reads(db, EVE) and reads(db, BOB) == IN_TEAM and owed(checkpoints) == {}


class TestAChosenFolderWhoseOwnerBoxRefuses:
    """Dept is chosen and stored. While Box refuses ann it counts as missing, so the filter takes nothing away; but it is not searched for."""

    @WHOSE
    @pytest.mark.parametrize("told_of", [True, False], ids=["and Box tells of it", "and Box tells nothing"])
    @pytest.mark.parametrize("to", [PRIVATE, "0"], ids=["into another folder", "to the top"])
    async def test_it_is_moved_meanwhile(self, box_api, db, checkpoints, to, told_of, in_pipeshub) -> None:
        """Whoever reads something that lies in it goes on reading it, and what comes into it is there in the first good hour."""
        company(box_api, db, in_pipeshub=in_pipeshub)
        connector = await synced(db, checkpoints, listed("in", DEPT))
        refuse_account(box_api, ANN, "terms to accept")
        await connector.run_sync()
        belongs(box_api, DEPT, ANN, to)
        if told_of:
            tell(box_api, "MOVE", DEPT, by=HAL)
        for _ in range(3):
            await connector.run_sync()
            assert reads(db, BOB) == IN_TEAM
        puts(box_api, "109", TEAM)
        allow_account(box_api, ANN)

        for _ in range(3):
            await connector.run_sync()
            assert reads(db, BOB) == IN_TEAM | {"109"}

        await platform_full_sync(connector, checkpoints, db)
        assert reads(db, BOB) == IN_TEAM | {"109"} and owed(checkpoints) == {}

    @pytest.mark.parametrize("full_sync", [False, True], ids=["an ordinary sync", "a full sync"])
    @pytest.mark.parametrize("owner", [CAT, ANN], ids=["cat's", "ann's"])
    async def test_no_other_folders_are_searched_for_it(self, box_api, db, checkpoints, owner, full_sync) -> None:
        """gil starts to use PipesHub, so what he sees is looked at: Team, and thirty other folders. None of these is opened, neither then nor in the first good hour, whichever sync that
        is."""
        company(box_api, db, in_pipeshub=True)
        others = [f"6{n:02}" for n in range(30)]
        for folder in others:
            box_api.add_folder(folder, f"Other {folder}", owner)
            box_api.add_file(f"{folder}1", f"{folder}.txt", owner, parent=folder)
            box_api.collaborate(folder, GIL)
        connector = await synced(db, checkpoints, listed("in", DEPT))
        refuse_account(box_api, ANN, "terms to accept")
        await connector.run_sync()
        db.active_emails.add(mail(GIL))
        since = len(box_api.requests)
        for _ in range(3):
            await connector.run_sync()
        allow_account(box_api, ANN)

        await (platform_full_sync(connector, checkpoints, db) if full_sync else connector.run_sync())

        assert reads(db, GIL) == IN_TEAM and not live(db) & set(others)
        assert not [r for r in box_api.requests[since:] if r.path.endswith("/items") and r.path.split("/")[-2] in others]

    async def test_one_that_is_not_stored_is_searched_for_all_the_same(self, box_api, db, checkpoints) -> None:
        """Nobody in PipesHub has seen Dept yet. While Box refuses ann, eve gets Top, and Dept is found in it and stored. Only ann can say where it lies: eve can open it in the first good
        hour."""
        company(box_api, db, read=False)
        connector = await synced(db, checkpoints, listed("in", DEPT))
        assert DEPT not in live(db)
        refuse_account(box_api, ANN, "terms to accept")
        await connector.run_sync()
        share(box_api, TOP, EVE)
        for _ in range(3):
            await connector.run_sync()
        allow_account(box_api, ANN)

        await connector.run_sync()

        assert reads(db, EVE) >= IN_TEAM | {DEPT, SPARE}

    async def test_what_else_is_stored_is_read_with_its_folder(self, box_api, db, checkpoints) -> None:
        """The filter is set while Box refuses ann, so what is stored stays for now, thirty files of cat's too. A full sync reads them with the folder they lie in, not one by one."""
        company(box_api, db, in_pipeshub=True)
        thirty = {f"6{n:02}" for n in range(30)}
        for file in thirty:
            box_api.add_file(file, f"{file}.txt", CAT, parent=CATS)
        connector = await synced(db, checkpoints, None)
        refuse_account(box_api, ANN, "terms to accept")
        await sets_the_filter(connector, listed("in", DEPT))
        since = len(box_api.requests)

        await platform_full_sync(connector, checkpoints, db)

        assert reads(db, CAT) >= thirty and len([r for r in box_api.requests[since:] if r.path.split("/")[-1] in thirty]) <= 1

    @pytest.mark.parametrize("goes", ["she is switched off", "she is deleted"])
    async def test_she_has_left_and_all_of_it_is_somebody_elses(self, box_api, db, checkpoints, goes) -> None:
        """An admin gives ann's folders to cat, in a new folder at the top of cat's, and Box tells nothing of it. One full sync finds Dept there, which nobody else in PipesHub reads, also
        in a process that has not seen the user list yet, so that ann looks like somebody whom Box refuses for now."""
        company(box_api, db, in_pipeshub=True, read=False)
        connector = await synced(db, checkpoints, listed("in", DEPT))
        assert reads(db, ANN) >= IN_TEAM | {DEPT, SPARE} and not reads(db, CAT)
        box_api.add_folder("74", "Ann's files", CAT)
        belongs(box_api, TOP, CAT, "74")
        leaves(box_api) if goes == "she is switched off" else box_api.delete_user(ANN)
        await run_may_fail(connector.run_sync())
        connector = await connected(db, checkpoints, listed("in", DEPT))

        await platform_full_sync(connector, checkpoints, db)

        assert reads(db, CAT) >= IN_TEAM | {DEPT, SPARE}

    @pytest.mark.parametrize("refused", [True, False], ids=["and was refused once", "and was never refused"])
    async def test_she_gives_it_away_later(self, box_api, db, checkpoints, refused) -> None:
        """One process all the time, and nobody else in PipesHub reads anything in Dept. It goes to cat, into a new folder at the top of cat's, of which Box tells nothing. One full sync
        finds it there: neither the refusal of some hours ago nor Box's plain answer that ann does not see it counts as a refusal of today."""
        company(box_api, db, in_pipeshub=True, read=False)
        connector = await synced(db, checkpoints, listed("in", DEPT))
        if refused:
            refuse_account(box_api, ANN, "terms to accept")
            await connector.run_sync()
            allow_account(box_api, ANN)
        for _ in range(3):
            await connector.run_sync()
        box_api.add_folder("74", "New", CAT)
        belongs(box_api, DEPT, CAT, "74")

        await platform_full_sync(connector, checkpoints, db)

        assert reads(db, CAT) >= IN_TEAM | {DEPT, SPARE}

    async def test_she_is_refused_only_when_it_is_looked_for(self, box_api, db, checkpoints) -> None:
        """ann has put Dept into a new folder, and a new file into Dept, and Box has told nothing of either. A full sync begins, and Box refuses her for its first question, for no other. So
        her folders are looked through, and the file is found."""
        company(box_api, db, in_pipeshub=True)
        connector = await synced(db, checkpoints, listed("in", DEPT), offered="")
        box_api.add_folder("78", "New", ANN)
        belongs(box_api, DEPT, ANN, "78")
        box_api.add_file("109", "new.txt", ANN, parent=DEPT)
        box_api.fail("GET", f"/2.0/folders/{DEPT}", 400, times=1, as_user=ANN, code="terms_of_service_required")

        await platform_full_sync(connector, checkpoints, db)

        assert reads(db, ANN) == IN_TEAM | {"78", DEPT, SPARE, "109"}

    @WHOSE
    async def test_she_is_not_asked_about_each_of_twenty(self, box_api, db, checkpoints, in_pipeshub) -> None:
        """One refusal says it for all of them, in a run as well as after the one before."""
        company(box_api, db, in_pipeshub=in_pipeshub)
        twenty = [f"5{n:02}" for n in range(20)]
        for folder in twenty:
            box_api.add_folder(folder, f"Ann's {folder}", ANN)
            box_api.collaborate(folder, BOB)
        connector = await synced(db, checkpoints, listed("in", TEAM, *twenty))
        kept = IN_TEAM | set(twenty)
        assert reads(db, BOB) == kept
        refuse_account(box_api, ANN, "terms to accept")
        for _ in range(3):
            since = len(box_api.requests)
            await connector.run_sync()
            assert len([r for r in box_api.requests[since:] if r.as_user == ANN]) <= 2 and reads(db, BOB) == kept
        allow_account(box_api, ANN)

        for _ in range(2):
            await connector.run_sync()

        assert reads(db, BOB) == kept and not connector._scope.folders.missing and owed(checkpoints) == {}

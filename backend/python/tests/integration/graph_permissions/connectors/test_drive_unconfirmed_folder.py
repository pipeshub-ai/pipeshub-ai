# ruff: noqa: F811 -- the fixtures imported below are the cases' own arguments
"""Files of a shared drive whose folder no Manager can be asked for: the only one is of another Google account, or
suspended. A person who holds a share of the file but is no member of the drive is not told its folder.
On Neo4j and ArangoDB here, on PostgreSQL in ``graph_db/postgres/test_drive_unconfirmed_folder_pg.py``."""

import uuid
from collections.abc import Callable

import google_behaviour_fakes as fakes
import pytest
from drive_world import FOLDER

from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.sources.google.drive.team import connector as team_connector
from app.connectors.sources.google.drive.team.connector import PLACES_LISTED
from app.models.entities import RecordType

from .test_drive_returned_files import (  # noqa: F401
    ADMIN,
    ALICE,
    BOB,
    CAROL,
    OWN,
    PEOPLE,
    Sim,
    _back,
    _org,
    _person,
    _right_from_the_first_run,
    graph,
    own,
    run,
    sim,
    store,
)

pytestmark = pytest.mark.integration

THEN = pytest.mark.parametrize("then", ["sync", "full_resync"])
BOSS = {"outside": "boss@partner.org", "suspended": "boss@example.com"}
TEAM = "team@example.com"


def _limit(sim: Sim, monkeypatch: pytest.MonkeyPatch, *folders: str) -> None:
    """Limited access as Google documents it: only the folder's own people and the drive's Managers find or open what it
    holds, and the other members still get the folder's own metadata
    (https://developers.google.com/workspace/drive/api/guides/limited-expansive-access). Whether someone with a share of
    a file below is told its folder is not documented; here they are not."""
    world = sim.world
    role_of, open_to, caller, file_id_of = world.member_role, world.can_open, world._caller, world._file_id
    asked: list[str] = []  # the file a request names

    def member_role(file_id: str, email: str) -> str | None:
        role = role_of(file_id, email)
        return role if role == "organizer" or all(n.meta["id"] not in folders for n in world._chain(file_id)) else None

    def can_open(file_id: str, email: str) -> bool:
        return open_to(file_id, email) or (
            file_id in folders and asked == [file_id] and bool(world.drive_role(world.files[file_id].meta["driveId"], email)))

    def _caller(req: object) -> str:
        asked.clear()
        return caller(req)

    def _file_id(req: object) -> str:
        asked[:] = [file_id_of(req)]
        return asked[0]

    for name, patched in (("member_role", member_role), ("can_open", can_open), ("_caller", _caller), ("_file_id", _file_id)):
        monkeypatch.setattr(world, name, patched)
    for folder in folders:
        world.files[folder].meta["inheritedPermissionsDisabled"] = True


async def _drive(sim: Sim, members: tuple[str, ...], *, boss: str = "outside", folder_shares: tuple[str, ...] = ()) -> None:
    """Folders F, G and H; ``c`` is not there yet."""
    if boss == "suspended":
        sim.world.add_user(BOSS[boss], suspended=True)
    own(sim, {**dict.fromkeys(members, "reader"), BOSS[boss]: "organizer"}, files=0)
    for folder in ("F", "G", "H"):
        sim.world.add_item(
            folder, folder, parent=OWN, mime=FOLDER, perms=[_person(p) for p in folder_shares] if folder == "F" else [])


async def _stored_while_managed(sim: Sim, file_ids: tuple[str, ...] = ("c",), *, admin: str | None = "reader") -> None:
    """Everything is stored while the admin manages the drive; then they do not any more."""
    await sim.sync()
    assert await sim.wrong(list(file_ids)) == []
    if admin:
        sim.world.drives[OWN]["members"][ADMIN] = admin
    else:
        del sim.world.drives[OWN]["members"][ADMIN]
    await sim.sync()
    assert await sim.wrong(list(file_ids)) == []


@THEN
@pytest.mark.parametrize(("boss", "sharee", "stood"), [
    ("outside", "read first", "in a folder"), ("outside", "read first", "at the root"),
    ("outside", "read last", "in a folder"), ("outside", "read last", "at the root"),
    ("outside", "in a group", "in a folder"), ("outside", "nobody", "in a folder"),
    ("suspended", "read last", "in a folder"),
])
async def test_a_file_moved_below_a_limited_folder_is_open_to_no_plain_member(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, boss: str, sharee: str, stood: str, then: str,
) -> None:
    shared_with = ALICE if sharee == "read first" else CAROL
    await _drive(sim, tuple(p for p in PEOPLE if p != shared_with), boss=boss)
    _limit(sim, monkeypatch, "G")
    sim.world.add_group(TEAM, [CAROL])
    shares = {"nobody": [], "in a group": [{"type": "group", "role": "reader", "emailAddress": TEAM, "id": "p-team"}]}
    sim.world.add_item(
        "c", "c.txt", parent="F" if stood == "in a folder" else OWN, perms=shares.get(sharee, [_person(shared_with)]))
    await _stored_while_managed(sim)
    sim.world.move("c", "G")
    await _right_from_the_first_run(sim, then, ["c"])


@THEN
@pytest.mark.parametrize("sharee", [ALICE, CAROL])
async def test_a_file_that_stays_keeps_its_readers(sim: Sim, sharee: str, then: str) -> None:
    """Whoever is read first, a changed file that did not move stays open to the drive's members."""
    await _drive(sim, tuple(p for p in PEOPLE if p != sharee))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(sharee)])
    sim.world.add_item("r", "r.txt", parent=OWN, perms=[_person(sharee)])
    await _stored_while_managed(sim, ("c", "r"))
    for file_id in ("c", "r"):
        sim.world.rename(file_id, "new.txt")
    await _right_from_the_first_run(sim, then, ["c", "r"])


@THEN
async def test_a_file_moved_to_another_folder_leaves_the_people_of_the_old_one(sim: Sim, then: str) -> None:
    await _drive(sim, (ALICE,), folder_shares=(BOB,))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim)
    assert await sim.opens(BOB, "c")
    sim.world.move("c", "H")
    await _right_from_the_first_run(sim, then, ["c"])


@THEN
@pytest.mark.parametrize("moved", ["moved", "stays"])
async def test_nothing_is_decided_while_the_members_cannot_be_asked(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, moved: str, then: str,
) -> None:
    await _drive(sim, (ALICE, BOB))
    _limit(sim, monkeypatch, "G")
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim)
    if moved == "moved":
        sim.world.move("c", "G")
    else:
        sim.world.rename("c", "new.txt")
    sim.http.fail("GET", "/drive/v3/files/c", 500, "backendError", when=lambda r: r.identity != CAROL)
    await run(sim, then)
    assert await sim.opens(CAROL, "c")
    assert [await sim.opens(p, "c") for p in (ALICE, BOB)] == [True, True]
    sim.http.clear_faults()
    await _right_from_the_first_run(sim, then, ["c"])


@THEN
@pytest.mark.parametrize("sharee", [ALICE, CAROL])
async def test_the_people_of_a_folder_keep_its_file_in_a_drive_without_a_member_to_ask(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, sharee: str, then: str,
) -> None:
    """Nobody of this Google account is a member. Bob has the folder, and is shown it with the file."""
    await _drive(sim, (), folder_shares=(BOB,))
    _limit(sim, monkeypatch, "G")
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(sharee)])
    await _stored_while_managed(sim, admin=None)
    assert await sim.opens(BOB, "c")
    sim.world.rename("c", "new.txt")
    await _right_from_the_first_run(sim, then, ["c"])
    assert await sim.opens(BOB, "c")
    sim.world.move("c", "G")
    await _right_from_the_first_run(sim, then, ["c"])


@THEN
@pytest.mark.parametrize("through", ["person", "group"])
@pytest.mark.parametrize("sharee", [ALICE, CAROL])
async def test_a_file_moved_between_limited_folders_leaves_the_people_of_the_first(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, sharee: str, through: str, then: str,
) -> None:
    await _drive(sim, tuple(p for p in (ALICE, CAROL) if p != sharee), folder_shares=(BOB,) if through == "person" else ())
    if through == "group":
        sim.world.add_group(TEAM, [BOB])
        sim.world.share("F", {"type": "group", "role": "reader", "emailAddress": TEAM, "id": "p-team"})
    _limit(sim, monkeypatch, "F", "G")
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(sharee)])
    await _stored_while_managed(sim)
    assert await sim.opens(BOB, "c")
    sim.world.rename("c", "new.txt")
    await _right_from_the_first_run(sim, then, ["c"])
    assert await sim.opens(BOB, "c")
    sim.world.move("c", "G")
    await _right_from_the_first_run(sim, then, ["c"])


async def test_a_file_that_returns_below_a_limited_folder_is_open_to_no_plain_member(
    sim: Sim, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _drive(sim, (ALICE, BOB))
    _limit(sim, monkeypatch, "G")
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim)
    sim.world.trash("c")
    await sim.sync()
    _back(sim, "c", parents=["G"])
    await _right_from_the_first_run(sim, "full_resync", ["c"])


@THEN
async def test_a_member_group_the_directory_does_not_list_keeps_its_file_until_it_is_listed(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, then: str,
) -> None:
    """Nobody can be asked while who is in the group is not known, which is not the same as nobody being there."""
    await _drive(sim, (TEAM,))
    _limit(sim, monkeypatch, "G")
    sim.world.add_group(TEAM, [ALICE, BOB])
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim, admin=None)
    sim.world.unlistable_groups[TEAM] = 403
    sim.world.rename("c", "new.txt")
    await run(sim, then)
    assert await sim.wrong(["c"]) == []
    sim.world.unlistable_groups.clear()
    sim.world.move("c", "G")
    await _right_from_the_first_run(sim, then, ["c"])


@THEN
@pytest.mark.parametrize("directory", ["listed", "unlisted"])
@pytest.mark.parametrize("sharee", [ALICE, CAROL])
async def test_the_group_of_a_limited_folder_keeps_its_file(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, sharee: str, directory: str, then: str,
) -> None:
    """Bob has the folder through a group and is shown it with the file, whoever is read before him."""
    await _drive(sim, ())
    sim.world.add_group(TEAM, [BOB])
    sim.world.share("F", {"type": "group", "role": "reader", "emailAddress": TEAM, "id": "p-team"})
    _limit(sim, monkeypatch, "F", "G")
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(sharee)])
    await _stored_while_managed(sim, admin=None)
    assert await sim.opens(BOB, "c")
    if directory == "unlisted":
        sim.world.unlistable_groups[TEAM] = 403
    sim.world.rename("c", "new.txt")
    await run(sim, then)
    assert await sim.wrong(["c"]) == []
    sim.world.unlistable_groups.clear()
    await _right_from_the_first_run(sim, then, ["c"])


async def _group_folder_the_directory_does_not_list(sim: Sim, monkeypatch: pytest.MonkeyPatch, sharee: str) -> None:
    """Bob has the limited folder F through a group that cannot be listed any more; ``c`` is in F."""
    await _drive(sim, ())
    sim.world.add_group(TEAM, [BOB])
    sim.world.share("F", {"type": "group", "role": "reader", "emailAddress": TEAM, "id": "p-team"})
    _limit(sim, monkeypatch, "F", "G")
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(sharee)])
    await _stored_while_managed(sim, admin=None)
    assert await sim.opens(BOB, "c")
    sim.world.unlistable_groups[TEAM] = 403


@THEN
@pytest.mark.parametrize("sharee", [ALICE, CAROL])
async def test_a_file_moved_out_of_a_folder_leaves_its_group_though_the_directory_does_not_list_it(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, sharee: str, then: str,
) -> None:
    await _group_folder_the_directory_does_not_list(sim, monkeypatch, sharee)
    sim.world.move("c", "G")
    await _right_from_the_first_run(sim, then, ["c"])


async def test_the_group_of_a_limited_folder_has_its_file_again_once_one_of_them_reads_it(
    sim: Sim, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drive reports the change to Carol alone, who is not shown the folder, and nobody is known to ask."""
    await _group_folder_the_directory_does_not_list(sim, monkeypatch, CAROL)
    sim.world.rename("c", "new.txt")
    sim.world.log[-1].affected.intersection_update({CAROL})
    for _ in range(2):
        await sim.sync()
        assert await sim.wrong(["c"]) == ["LOST bob c"]
    sim.world.rename("c", "newer.txt")
    await _right_from_the_first_run(sim, "sync", ["c"])


@THEN
async def test_one_member_who_cannot_be_asked_does_not_hold_the_file(sim: Sim, then: str) -> None:
    await _drive(sim, (ALICE, BOB))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim)
    sim.http.fail("GET", "/drive/v3/files/c", 500, "backendError", when=lambda r: r.identity == ALICE)
    sim.world.rename("c", "new.txt")
    await run(sim, then)
    assert await sim.wrong(["c"]) == [] and (await sim.record("c")).record_name == "new.txt"
    sim.http.clear_faults()
    await _right_from_the_first_run(sim, then, ["c"])


@pytest.mark.parametrize("members", ["answer", "are refused for good", "are refused for good, one manages it", "are not listed"])
async def test_a_file_only_an_outsider_reads_stays_unless_a_member_answers_that_it_moved(sim: Sim, members: str) -> None:
    """Drive reports the change to Carol alone, who is not told the folder. The file is still in it."""
    unlisted = members == "are not listed"
    await _drive(sim, () if unlisted else (ALICE, BOB))
    if unlisted:
        sim.world.add_group(TEAM, [BOB])
        sim.world.drives[OWN]["members"][TEAM] = "reader"
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim, admin=None)
    if members.endswith("manages it"):
        sim.world.drives[OWN]["members"][ALICE] = "organizer"
    if unlisted:
        sim.world.unlistable_groups[TEAM] = 403
    elif members != "answer":
        sim.http.fail("GET", "/drive/v3/files/c", 403, "domainPolicy", when=lambda r: r.identity in (ALICE, BOB))
    sim.world.rename("c", "new.txt")
    sim.world.log[-1].affected.intersection_update({CAROL})
    for _ in range(2):
        await sim.sync()
        assert await sim.wrong(["c"]) == []
        assert (await sim.record("c")).parent_external_record_id == "F"


@THEN
@pytest.mark.parametrize("stood", ["at the root", "in an open folder", "in an open folder, stays", "in a limited folder, stays"])
async def test_a_member_who_answers_settles_an_open_place_though_a_member_group_is_not_listed(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, stood: str, then: str,
) -> None:
    """Whether Carol, who reads the file, is in the group is not known. Alice is a member by name and can be asked. A
    limited folder may name only people of that group, so nothing is settled below it until the group is listed."""
    await _drive(sim, (ALICE, TEAM))
    sim.world.add_group(TEAM, [BOB])
    sim.world.share("F", {"type": "group", "role": "reader", "emailAddress": TEAM, "id": "p-team"})
    _limit(sim, monkeypatch, *(["F", "G"] if "limited" in stood else ["G"]))
    sim.world.add_item("c", "c.txt", parent=OWN if stood == "at the root" else "F", perms=[_person(CAROL)])
    await _stored_while_managed(sim, admin=None)
    assert await sim.opens(BOB, "c")
    sim.world.unlistable_groups[TEAM] = 403
    if stood.endswith("stays"):
        sim.world.rename("c", "new.txt")
    else:
        sim.world.move("c", "G")
    sim.world.log[-1].affected.intersection_update({CAROL})
    await run(sim, then)
    assert await sim.wrong(["c"]) == []
    await sim.sync()
    assert await sim.wrong(["c"]) == []


async def test_a_file_that_moves_to_another_drive_during_a_sync_does_not_take_its_folder_along(sim: Sim) -> None:
    await _drive(sim, (ALICE, BOB))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await sim.sync()
    assert await sim.connector._parents_as_drive_manager({"id": "c", "driveId": OWN}) == ["F"]
    assert await sim.connector._parents_as_drive_manager({"id": "c", "driveId": "0AOTHER"}) is None


@THEN
async def test_a_file_that_moves_below_a_limited_folder_during_a_sync_stays_there_for_later_readers(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, then: str,
) -> None:
    """Alice is shown it in F, then Bob, who has G, in G. Carol, read last, is told no folder."""
    await _drive(sim, (ALICE,))
    _limit(sim, monkeypatch, "G")
    sim.world.share("G", _person(BOB))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim)
    process, readers = sim.connector._process_drive_item, []

    async def then_moves(metadata: dict, user_id: str, user_email: str, *args: object, **kwargs: object) -> object:
        update = await process(metadata, user_id, user_email, *args, **kwargs)
        if metadata["id"] == "c":
            readers.append((user_email, metadata.get("parents")))
            if user_email == ALICE and sim.world.files["c"].meta["parents"] == ["F"]:
                sim.world.move("c", "G")
        return update

    monkeypatch.setattr(sim.connector, "_process_drive_item", then_moves)
    sim.world.rename("c", "new.txt")
    await run(sim, then)
    assert readers == [(ALICE, ["F"]), (BOB, ["G"]), (CAROL, [])]
    assert await sim.wrong(["c"]) == []
    await _right_from_the_first_run(sim, "sync", ["c"])


@THEN
@pytest.mark.parametrize("reader", ["no member", "a member"])
@pytest.mark.parametrize("kept", ["stored", "new", "new, its first reads failed"])
@pytest.mark.parametrize("shown_to", ["of the old folder", "of the new folder"])
async def test_a_folder_a_reader_was_shown_counts_only_while_they_are_shown_it(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, shown_to: str, kept: str, reader: str, then: str,
) -> None:
    """The file moves below G after Bob was shown it in F, or before he is, who has G. Carol, read last, is told no
    folder, and nobody else is shown one. What Drive reports of the move to the people of F is read in the same run."""
    await _drive(sim, (ALICE, CAROL) if reader == "a member" else (ALICE,),
                 folder_shares=(BOB,) if shown_to == "of the old folder" else ())
    _limit(sim, monkeypatch, "G")
    if shown_to == "of the new folder":
        sim.world.share("G", _person(BOB))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim)
    file_id, readers = "c" if kept == "stored" else "new", []
    process, read_access = sim.connector._process_drive_item, sim.connector._read_item_access
    mover = BOB if shown_to == "of the old folder" else ALICE

    async def then_moves(metadata: dict, user_id: str, user_email: str, *args: object, **kwargs: object) -> object:
        update = await process(metadata, user_id, user_email, *args, **kwargs)
        if metadata["id"] == file_id:
            readers.append((user_email, metadata.get("parents")))
            if user_email == mover and sim.world.files[file_id].meta["parents"] == ["F"]:
                sim.world.move(file_id, "G")
                sim.world.log[-1].affected.intersection_update({CAROL} if mover == BOB else {BOB, CAROL})
        return update

    async def fails_for_the_first(item: str, metadata: dict, *args: object, **kwargs: object) -> object:
        if item == file_id and CAROL not in args:
            raise RuntimeError("the sharing could not be read")
        return await read_access(item, metadata, *args, **kwargs)

    monkeypatch.setattr(sim.connector, "_process_drive_item", then_moves)
    if kept == "new, its first reads failed":
        monkeypatch.setattr(sim.connector, "_read_item_access", fails_for_the_first)
    if kept == "stored":
        sim.world.rename("c", "new.txt")
    else:
        sim.world.add_item("new", "new.txt", parent="F", perms=[_person(CAROL)])
    await run(sim, then)
    first = await sim.wrong([file_id])
    monkeypatch.setattr(sim.connector, "_read_item_access", read_access)
    await sim.sync()
    # A member's own share below a limited folder is not kept while nobody can read the file's sharing.
    own = [f"LOST carol {file_id}"] if reader == "a member" else []
    assert [w for w in first if w not in own] == [], readers
    assert [w for w in await sim.wrong([file_id]) if w not in own] == [], readers
    assert readers[:3] == [(ALICE, ["F"]), (BOB, ["F" if mover == BOB else "G"]), (CAROL, [])]


def _nobody_answers_for_now(sim: Sim, file_id: str = "c") -> None:
    """The members are Alice and Carol. Carol still reads the file itself."""
    sim.http.fail("GET", f"/drive/v3/files/{file_id}", 500, "backendError", when=lambda r: r.identity == ALICE or (
        r.identity == CAROL and r.query.get("fields") == "driveId,parents"))


@THEN
@pytest.mark.parametrize(
    "since", ["the file moved", "the file moved from the root", "nothing", "its folder was limited", "the reader left the drive"])
async def test_a_member_told_no_folder_takes_a_file_out_of_an_open_one_until_somebody_answers(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, since: str, then: str,
) -> None:
    """Google does not document that a member is told every folder, and the member list
    may be old, so a file that did not move comes back by itself. Drive reports a change to Carol alone."""
    await _drive(sim, (ALICE, CAROL), folder_shares=(BOB,))
    moved = since.startswith("the file moved")
    if since != "its folder was limited":
        _limit(sim, monkeypatch, "G")
    sim.world.add_item("c", "c.txt", parent=OWN if since.endswith("the root") else "F", perms=[_person(CAROL)])
    await _stored_while_managed(sim, admin=None)
    _nobody_answers_for_now(sim)
    if moved:
        sim.world.move("c", "G")
    else:
        sim.world.rename("c", "new.txt")
    sim.world.log[-1].affected.intersection_update({CAROL})
    if since == "its folder was limited":
        _limit(sim, monkeypatch, "F", "G")
    process = sim.connector._process_drive_item

    async def tells_carol_no_folder(metadata: dict, user_id: str, user_email: str, *args: object, **kwargs: object) -> object:
        if since == "the reader left the drive" and user_email == CAROL:  # the run has read the member list
            await sim.connector._is_drive_member(OWN, CAROL)
            sim.world.drives[OWN]["members"].pop(CAROL, None)
        if metadata["id"] == "c" and user_email == CAROL:
            metadata = {k: v for k, v in metadata.items() if k != "parents"}
        return await process(metadata, user_id, user_email, *args, **kwargs)

    monkeypatch.setattr(sim.connector, "_process_drive_item", tells_carol_no_folder)
    await run(sim, then)
    if moved:
        assert await sim.wrong(["c"]) == []
    elif then == "sync":
        assert (await sim.record("c")).parent_external_record_id is None
    sim.http.clear_faults()
    if since == "its folder was limited":
        sim.world.rename("F", "F2")  # the folder's own change is read later than the file's
    await sim.sync()
    assert (await sim.record("c")).parent_external_record_id == (None if moved else "F")
    assert [w for w in await sim.wrong(["c"]) if w != "LOST carol c"] == []


@THEN
@pytest.mark.parametrize("folder_read", ["after the file", "fails"])
async def test_a_file_whose_folder_was_limited_is_closed_before_the_folder_is_read_and_filed_again_after_it(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, folder_read: str, then: str,
) -> None:
    """Bob has F and is shown the file there. Alice and Carol, plain members, are not shown it any more."""
    await _drive(sim, (ALICE, CAROL), folder_shares=(BOB,))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim)
    _limit(sim, monkeypatch, "F")
    sim.world.rename("c", "new.txt")
    sim.world.rename("F", "F2")
    process, fails, before = sim.connector._process_drive_item, [folder_read == "fails"], []

    async def folder_fails(metadata: dict, *args: object, **kwargs: object) -> object:
        if metadata["id"] == "F" and fails[0]:
            sim.connector._sync_ledger.fail_item("F")
            return None
        if metadata["id"] == "F":
            before.append(await sim.opens(ALICE, "c"))
        return await process(metadata, *args, **kwargs)

    monkeypatch.setattr(sim.connector, "_process_drive_item", folder_fails)
    await run(sim, then)
    assert [w for w in await sim.wrong(["c"]) if w.startswith("EXTRA")] == [], before
    fails[0] = False
    sim.world.rename("F", "F3")
    for _ in range(2):
        await sim.sync()
    assert [w for w in await sim.wrong(["c"]) if w != "LOST carol c"] == []
    assert (await sim.record("c")).parent_external_record_id == "F"


@pytest.mark.parametrize("kept_by_id", [1, 500])
async def test_more_files_than_are_kept_by_id_are_filed_again_by_a_full_listing_of_their_drive(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, kept_by_id: int,
) -> None:
    """What changes between the two runs is still read: a file that is deleted, one that moves below a limited folder and
    one that is not shared with Bob any more."""
    monkeypatch.setattr(team_connector, "MAX_FAILED_ITEMS", kept_by_id)
    owed, others = ["c", "d", "e"], ["gone", "moved", "unshared"]
    await _drive(sim, (ALICE, CAROL), folder_shares=(BOB,))
    _limit(sim, monkeypatch, "G")
    for file_id in owed:
        sim.world.add_item(file_id, f"{file_id}.txt", parent="F", perms=[_person(CAROL)])
    for file_id in others:
        sim.world.add_item(file_id, f"{file_id}.txt", parent="H", perms=[_person(BOB)] if file_id == "unshared" else [])
    await _stored_while_managed(sim, (*owed, *others), admin=None)
    for file_id in owed:
        _nobody_answers_for_now(sim, file_id)
        sim.world.rename(file_id, f"{file_id}2.txt")
        sim.world.log[-1].affected.intersection_update({CAROL})
    process = sim.connector._process_drive_item

    async def tells_carol_no_folder(metadata: dict, user_id: str, user_email: str, *args: object, **kwargs: object) -> object:
        if metadata["id"] in owed and user_email == CAROL:
            metadata = {k: v for k, v in metadata.items() if k != "parents"}
        return await process(metadata, user_id, user_email, *args, **kwargs)

    monkeypatch.setattr(sim.connector, "_process_drive_item", tells_carol_no_folder)
    await sim.sync()
    assert [(await sim.record(f)).parent_external_record_id for f in owed] == [None] * 3
    sim.http.clear_faults()
    sim.world.delete("gone")
    sim.world.move("moved", "G")
    sim.world.unshare("unshared", BOB)
    await sim.sync()
    assert [(await sim.record(f)).parent_external_record_id for f in owed] == ["F"] * 3
    assert [w for w in await sim.wrong([*owed, "moved", "unshared"]) if not w.startswith("LOST carol")] == []
    assert not any([await sim.opens(email, "gone") for email in PEOPLE])


async def test_a_file_taken_out_of_its_folder_is_filed_again_though_the_run_stopped(
    sim: Sim, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run ends after the file was written and before its checkpoint was."""
    await _drive(sim, (ALICE, CAROL), folder_shares=(BOB,))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim, admin=None)
    _nobody_answers_for_now(sim)
    sim.world.rename("c", "new.txt")
    sim.world.log[-1].affected.intersection_update({CAROL})
    process, save, stops = sim.connector._process_drive_item, sim.connector._keep_failed_items, [True]

    async def tells_carol_no_folder(metadata: dict, user_id: str, user_email: str, *args: object, **kwargs: object) -> object:
        if metadata["id"] == "c" and user_email == CAROL:
            metadata = {k: v for k, v in metadata.items() if k != "parents"}
        return await process(metadata, user_id, user_email, *args, **kwargs)

    async def stopped(key: str, failed: set[str]) -> bool:
        if stops and "c" in failed:
            stops.clear()
            raise RuntimeError("the process ends")
        return await save(key, failed)

    monkeypatch.setattr(sim.connector, "_process_drive_item", tells_carol_no_folder)
    monkeypatch.setattr(sim.connector, "_keep_failed_items", stopped)
    await sim.sync()
    assert not stops and (await sim.record("c")).parent_external_record_id is None
    sim.http.clear_faults()
    await sim.restart()
    await sim.sync()
    assert await sim.wrong(["c"]) == [] and (await sim.record("c")).parent_external_record_id == "F"


@THEN
@pytest.mark.parametrize("moved", ["moved", "stays"])
@pytest.mark.parametrize("answer", ["Bob can", "one of two can"])
@pytest.mark.parametrize("stood", ["in an open folder", "in a limited folder"])
async def test_where_the_members_are_refused_for_good_the_people_of_the_folder_tell_whether_a_file_moved(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, stood: str, answer: str, moved: str, then: str,
) -> None:
    """Bob has F and can be asked. Alice, the only member here, is refused. Drive reports the change to Carol alone."""
    await _drive(sim, (ALICE,), folder_shares=(BOB,) if answer == "Bob can" else (ALICE, BOB))
    _limit(sim, monkeypatch, *(("F", "G") if stood == "in a limited folder" else ("G",)))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim, admin=None)
    sim.http.fail("GET", "/drive/v3/files/c", 403, "domainPolicy", when=lambda r: r.identity == ALICE)
    if moved == "moved":
        sim.world.move("c", "G")
    else:
        sim.world.rename("c", "new.txt")
    sim.world.log[-1].affected.intersection_update({CAROL})
    # A member's own share of a limited folder is not kept while nobody can read its sharing.
    own = ["LOST alice c"] if stood == "in a limited folder" and answer == "one of two can" else []
    for step in (then, "sync"):
        await run(sim, step)
        assert [w for w in await sim.wrong(["c"]) if w not in own] == [], step


@pytest.mark.parametrize(("then", "reported"), [
    ("sync", "gone by a member"), ("sync", "by nobody else"), ("full_resync", "by nobody else")])
async def test_a_folder_shown_before_a_file_moved_does_not_stand_against_the_manager(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, then: str, reported: str,
) -> None:
    """Alice is shown it in F, then it moves below G. Bob's feed reports it gone. Carol, read last, is told no folder."""
    await _drive(sim, (ALICE, BOB) if reported == "gone by a member" else (ALICE,))
    _limit(sim, monkeypatch, "G")
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await sim.sync()
    assert await sim.wrong(["c"]) == []
    process, forget = sim.connector._process_drive_item, sim.processor.forget_record_place
    readers, gone = [], []

    async def then_moves(metadata: dict, user_id: str, user_email: str, *args: object, **kwargs: object) -> object:
        update = await process(metadata, user_id, user_email, *args, **kwargs)
        if metadata["id"] == "c":
            readers.append((user_email, metadata.get("parents")))
            if len(readers) == 1:
                sim.world.move("c", "G")
        return update

    async def forgets(record: object) -> bool:
        gone.append(record.external_record_id)
        return await forget(record)

    monkeypatch.setattr(sim.connector, "_process_drive_item", then_moves)
    monkeypatch.setattr(sim.processor, "forget_record_place", forgets)
    sim.world.rename("c", "new.txt")
    await run(sim, then)
    assert (readers, gone) == ([(ALICE, ["F"]), (CAROL, [])], ["c"] if reported == "gone by a member" else [])
    assert await sim.wrong(["c"]) == []
    await _right_from_the_first_run(sim, "sync", ["c"])


@pytest.mark.parametrize(("shared_with", "folder", "missing"), [
    (CAROL, "F", []), (ALICE, None, ["LOST bob new"]),
], ids=["read last", "read first"])
async def test_a_new_file_is_open_to_whom_it_is_shared_with_while_a_member_group_is_not_listed(
    sim: Sim, shared_with: str, folder: str | None, missing: list[str],
) -> None:
    """Bob, in the group, is shown its folder. The one it is shared with is no member, and is told none: read after him,
    they file it there; read before him, it has no folder until his read of it can be decided."""
    own(sim, {TEAM: "reader"}, files=0)
    sim.world.add_group(TEAM, [BOB])
    sim.world.add_item("F", "F", parent=OWN, mime=FOLDER)
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(shared_with)])
    await sim.sync()
    del sim.world.drives[OWN]["members"][ADMIN]
    await sim.sync()
    assert await sim.wrong(["c"]) == []

    sim.world.unlistable_groups[TEAM] = 403
    sim.world.add_item("new", "new.txt", parent="F", perms=[_person(shared_with)])
    sim.world.rename("c", "c2.txt")
    for step in ("sync", "sync", "full_resync", "sync"):
        await run(sim, step)
        assert await sim.wrong(["c", "new"]) == missing, step
        assert (await sim.record("new")).parent_external_record_id == folder, step
    sim.world.unlistable_groups.clear()
    await _right_from_the_first_run(sim, "sync", ["c", "new"])
    assert (await sim.record("new")).parent_external_record_id == "F"


async def test_a_member_a_limited_folder_leaves_out_opens_what_is_shared_with_them(
    sim: Sim, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bob is of the limited folder. A new file in it, and one moved into it, are shared with a member who is not, and
    who is read before him. Nobody can list the sharing, so a later full sync takes a plain member's own share below a
    limited folder: only ordinary syncs are looked at."""
    await _drive(sim, PEOPLE, folder_shares=(BOB,))
    _limit(sim, monkeypatch, "F")
    sim.world.add_item("c", "c.txt", parent="H", perms=[_person(ALICE)])
    await _stored_while_managed(sim)

    sim.world.move("c", "F")
    sim.world.add_item("new", "new.txt", parent="F", perms=[_person(ALICE)])
    for step in ("the first", "the next"):
        await sim.sync()
        assert [w for w in await sim.wrong(["c", "new"]) if "alice" in w] == [], step


async def test_a_reindex_asks_again_where_a_file_is(sim: Sim) -> None:
    await _drive(sim, (ALICE, BOB))
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim)
    await sim.full_resync()
    assert sim.connector._manager_parents["c"][:2] == (OWN, ["F"])
    sim.connector._holders_checked.add("c")
    await sim.connector.reindex_records([])
    assert (sim.connector._manager_parents, sim.connector._holders_checked) == ({}, set())


async def _stored_by_an_earlier_version(sim: Sim) -> None:
    """Every person's and drive's checkpoint as it was before a listing by the present rules was noted on it."""
    points = sim.connector.drive_delta_sync_point
    ids = [u.user_id for u in sim.world.users.values()]
    names = [("users", i) for i in ids] + [("drives", f"{i}_{drive_id}") for i in ids for drive_id in sim.world.drives]
    with sim.bound():
        for key in (generate_record_sync_point_key(RecordType.DRIVE.value, *name) for name in names):
            if (await points.read_sync_point(key) or {}).get("pageToken"):
                await points.update_sync_point(key, {PLACES_LISTED: False})


async def test_what_an_earlier_version_left_filed_is_put_right_by_the_first_sync(
    sim: Sim, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No feed reports a file that did not change, so the first sync after the update lists everything once."""
    await _drive(sim, (ALICE, BOB))
    _limit(sim, monkeypatch, "G")
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await _stored_while_managed(sim)
    sim.world.files["c"].meta["parents"] = ["G"]
    await sim.sync()
    assert await sim.wrong(["c"]) == ["EXTRA alice c", "EXTRA bob c"], "nothing reported it"
    await _stored_by_an_earlier_version(sim)
    await _right_from_the_first_run(sim, "sync", ["c"])


async def test_what_was_removed_before_the_first_sync_goes_though_a_drive_is_unread(
    graph: Callable[[str], object], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first sync after the update reads the changes before it lists everything. Another org with the same ids and
    people, where nothing was removed, is not touched."""
    orgs = [uuid.uuid4().hex[:24] for _ in range(2)]
    ours, theirs = (Sim(graph(org), org, fakes.FakeGoogleHttp(), monkeypatch=monkeypatch) for org in orgs)
    async with _org(ours, hold=False), _org(theirs, hold=False):
        for sim in (ours, theirs):
            own(sim, {ALICE: "reader", BOB: "organizer"})
            sim.world.add_drive("0AOTHER", "Other", {BOB: "organizer"})
            sim.world.add_item("unread", "unread.txt", parent="0AOTHER")
            for name in ("m0", "m1"):
                sim.world.add_item(name, f"{name}.txt", parent="root-bob", owner=BOB, perms=[_person(CAROL)])
            await sim.sync()
            assert await sim.wrong() == []
        await _stored_by_an_earlier_version(ours)
        ours.world.delete("f0")
        ours.world.delete("m0")
        ours.world.unshare("m1", CAROL)
        ours.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: r.query.get("driveId") == "0AOTHER")
        await ours.sync()
        assert ours.incomplete
        removed = {name: (await ours.record(name)).is_deleted for name in ("f0", "f1", "m0", "m1", "unread")}
        assert removed == {"f0": True, "f1": False, "m0": True, "m1": False, "unread": False}
        assert await ours.wrong() == [] and await theirs.wrong() == []

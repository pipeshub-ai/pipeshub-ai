# ruff: noqa: F811 -- the fixtures imported below are the cases' own arguments
"""A file stored in an open folder of a shared drive, read by someone who is synced later and is not told its folder.
Only an answer from somebody who may know moves it."""

import pytest
from test_drive_workspace_sync_behaviour import (  # noqa: F401
    ALICE,
    BOB,
    Workspace,
    no_pacing_delays,
    reaches,
    reader,
    ws,
)

from app.config.constants.arangodb import DeleteSource
from app.models.entities import User

EVE = "eve@example.com"
TEAM = "team@example.com"
FIRST_ASKED = ["amy@example.com", "ann@example.com", "art@example.com"]


def _add(ws: Workspace, *people: str) -> None:
    for person in people:
        ws.world.add_user(person)
        ws.records.active_users.append(User(id=f"u-{person.split('@')[0]}", email=person, is_active=True))


def _refuse(ws: Workspace, *people: str) -> None:
    ws.http.fail("GET", "/drive/v3/.*", 403, "domainPolicy", when=lambda request: request.identity in people)


def _place(ws: Workspace) -> tuple[str | None, bool]:
    record = ws.records.records["f"]
    return record.parent_external_record_id, record.inherit_permissions


async def _stored(ws: Workspace, members: dict[str, str]) -> None:
    ws.world.hide_unreadable_parents = True
    ws.world.add_drive("sd-1", "Team", members)
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "f.txt", parent="dir", perms=[reader(EVE)])
    await ws.sync()
    assert _place(ws) == ("dir", True)


async def _keeps_its_place_when_eve_is_synced(ws: Workspace) -> None:
    """No feed reports the file to anybody else then."""
    _add(ws, EVE)
    for _ in range(2):
        await ws.sync()
        assert _place(ws) == ("dir", True)
        assert reaches(ws, BOB, "f")


async def test_a_member_who_answers_keeps_it(ws: Workspace) -> None:
    await _stored(ws, {BOB: "reader"})
    await _keeps_its_place_when_eve_is_synced(ws)


async def test_an_item_that_waits_for_its_folder_comes_back_from_the_trash(ws: Workspace) -> None:
    """The sync removed it meanwhile, and Drive has it."""
    await _stored(ws, {ALICE: "organizer", BOB: "reader"})
    record = ws.records.records["f"]
    record.is_deleted, record.delete_source, record.inherit_permissions = True, DeleteSource.CONNECTOR, False
    await ws.connector._owe_place("f", "sd-1", [])
    ws.records.new_record_batches.clear()

    await ws.sync()

    assert ["f"] in ws.records.new_record_batches and not ws.records.records["f"].is_deleted
    assert _place(ws) == ("dir", True)
    assert await ws.connector._owed_places() == ({}, set())


async def test_a_member_group_that_is_not_listed_any_more(ws: Workspace) -> None:
    ws.world.add_group(TEAM, [BOB])
    await _stored(ws, {TEAM: "reader", ALICE: "reader"})
    ws.world.unlistable_groups[TEAM] = 403
    del ws.world.drives["sd-1"]["members"][ALICE]

    _add(ws, EVE)
    for _ in range(2):
        await ws.sync()
        assert _place(ws) == ("dir", True)


async def test_everybody_asked_is_refused_for_good(ws: Workspace) -> None:
    _add(ws, *FIRST_ASKED)
    await _stored(ws, {**dict.fromkeys(FIRST_ASKED, "reader"), BOB: "reader"})
    _refuse(ws, *FIRST_ASKED)
    await _keeps_its_place_when_eve_is_synced(ws)


@pytest.mark.parametrize("member_elsewhere", [False, True])
async def test_the_only_manager_is_refused_for_good(ws: Workspace, member_elsewhere: bool) -> None:
    """Passed over as a plain member of one drive, they still count as the Manager of another."""
    manager = FIRST_ASKED[0]
    _add(ws, manager)
    if member_elsewhere:
        ws.world.add_drive("sd-0", "Other", {manager: "reader"})
        ws.world.folder("other-dir", "Closed", parent="sd-0")
        ws.world.add_item("aa", "aa.txt", parent="other-dir", perms=[reader(EVE)])
    await _stored(ws, {manager: "organizer", BOB: "reader"})
    _refuse(ws, manager)
    await _keeps_its_place_when_eve_is_synced(ws)

# ruff: noqa: F811 -- the fixtures imported below are the cases' own arguments
"""A new file in a shared drive, shared with someone who is not told its folder."""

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

from app.models.entities import User

AARON, CAROL = "aaron@example.com", "carol@example.com"  # read before and after the others
TEAM = "team@example.com"


async def _drive(ws: Workspace, members: dict[str, str], *, limited_to: dict | None = None) -> None:
    """A drive with one folder, synced before the new file is there."""
    ws.world.hide_unreadable_parents = ws.world.limited_folders_keep_members_out = True
    ws.world.add_drive("sd-1", "Team", members)
    folder = ws.world.folder("dir", "Plans", parent="sd-1", perms=[limited_to] if limited_to else [])
    if limited_to:
        folder.meta["inheritedPermissionsDisabled"] = True
    await ws.sync()


async def test_a_member_the_folder_leaves_out_reaches_it_by_their_own_share(ws: Workspace) -> None:
    await _drive(ws, {ALICE: "reader", BOB: "reader"}, limited_to=reader(BOB))
    ws.world.add_item("f", "f.txt", parent="dir", perms=[reader(ALICE)])

    await ws.sync()

    assert reaches(ws, ALICE, "f")


@pytest.mark.parametrize(("status", "reason"), [(None, None), (403, "domainPolicy")], ids=["answers", "is refused for good"])
@pytest.mark.parametrize("member", [CAROL, AARON])
async def test_the_only_listed_member_does_not_hold_the_file(
    ws: Workspace, member: str, status: int | None, reason: str | None,
) -> None:
    ws.world.add_user(member)
    ws.records.active_users.append(User(id="u-member", email=member, is_active=True))
    ws.world.add_group(TEAM, [BOB])
    ws.world.unlistable_groups[TEAM] = 403
    await _drive(ws, {member: "reader"}, limited_to={"type": "group", "role": "reader", "emailAddress": TEAM})
    if status:
        ws.http.fail("GET", "/drive/v3/.*", status, reason, when=lambda request: request.identity == member)
    ws.world.add_item("f", "f.txt", parent="dir", perms=[reader(ALICE)])

    for _ in range(2):
        await ws.sync()
        assert reaches(ws, ALICE, "f")


@pytest.mark.parametrize(("inside", "shared_with"), [(ALICE, BOB), (BOB, ALICE)])
async def test_a_member_group_that_is_not_listed_does_not_hold_the_file(
    ws: Workspace, inside: str, shared_with: str,
) -> None:
    ws.world.add_group(TEAM, [inside])
    ws.world.unlistable_groups[TEAM] = 403
    await _drive(ws, {TEAM: "reader"})
    ws.world.add_item("f", "f.txt", parent="dir", perms=[reader(shared_with)])

    for _ in range(2):
        await ws.sync()
        assert reaches(ws, shared_with, "f")

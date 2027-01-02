"""An item that comes to another drive while nobody can read its sharing keeps the grants Drive confirms there, and no
other: from a My Drive to a shared drive, the way back, and between shared drives."""

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, Mock

import pytest
from google_behaviour_fakes import ApiRequest, google_error
from googleapiclient.errors import HttpError
from test_drive_workspace_sync_behaviour import (  # noqa: F401
    ALICE,
    BOB,
    CAROL,
    CONNECTOR_ID,
    DANA,
    ENG,
    GONE_OWNER,
    PARTNER,
    Workspace,
    _folder_of_a_suspended_owner,
    no_pacing_delays,
    opens,
    reaches,
    reader,
    ws,
)

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    ReindexSuperseded,
    removals_refused_after_a_sync,
)
from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS
from app.connectors.sources.google.drive.team.connector import (
    _ItemNotes,
    _ItemReadFailed,
)
from app.ee.permission_sync import google_drive_workspace
from app.models.entities import Record, User
from app.models.permission import EntityType, Permission, PermissionType

TEAM, DAVE, ZOE = "team@example.com", "dave@example.com", "zoe@example.com"


async def _full_sync(ws: Workspace) -> None:  # noqa: F811
    ws.sync_points.prepare_full_sync()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    try:
        await ws.sync()
    finally:
        ws.records.full_sync_seen = None


async def _run(ws: Workspace, then: str) -> None:  # noqa: F811
    await (ws.sync() if then == "sync" else _full_sync(ws))


@pytest.fixture
def drives(ws: Workspace) -> Workspace:  # noqa: F811
    """Two shared drives with readers only, and Bob's My Drive. Carol is in neither drive."""
    w = ws.world
    w.add_user(CAROL)
    ws.records.active_users.append(User(id="u-carol", email=CAROL, is_active=True))
    w.add_drive("sd-1", "One", {ALICE: "reader", BOB: "reader"})
    w.add_drive("sd-2", "Two", {ALICE: "reader", BOB: "reader"})
    w.folder("private", "Private", parent="root-bob", owner=BOB)
    w.folder("shared", "Shared", parent="root-bob", owner=BOB, perms=[reader(CAROL)])
    return ws


def _to(ws: Workspace, item: str, parent: str, drive_id: str | None, *, perms: list | None = None, reported: bool = True) -> None:  # noqa: F811
    """``reported`` False: its old drive does not report it yet."""
    w, before = ws.world, ws.world.files[item].meta.get("driveId")

    def change() -> None:
        w.files[item].meta.pop("owners", None)
        if perms is not None:
            w.files[item].perms[:] = perms
        w._bump(item, parents=[parent], driveId=drive_id, **({} if drive_id else {"owners": [{"emailAddress": BOB}]}))

    w._mutate(item, change)
    if before and reported:  # its old drive reports it as well
        w.log.append(type(w.log[-1])(len(w.log) + 1, item, before, set(w.users)))


def _groups(ws: Workspace, item: str) -> list[str]:  # noqa: F811
    return [p.external_id for p in ws.records.permissions[item] if p.entity_type == EntityType.GROUP]


def _people(ws: Workspace, item: str) -> set[str]:  # noqa: F811
    return {who for who, *_ in ws.grants(item)}


THEN = pytest.mark.parametrize("then", ["sync", "full sync"])


@THEN
@pytest.mark.parametrize("had", ["through its folder", "a share, taken back", "a share, kept"])
async def test_from_a_my_drive_to_a_shared_drive(drives: Workspace, had: str, then: str) -> None:
    ws = drives  # noqa: F811
    inside = had == "through its folder"
    ws.world.add_item("f", "f.txt", parent="shared" if inside else "private", owner=BOB, perms=[] if inside else [reader(CAROL)])
    await ws.sync()
    assert CAROL in _people(ws, "f")
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(CAROL)] if had == "a share, kept" else [])
    for step in (then, "sync"):
        await _run(ws, step)
        assert (CAROL in _people(ws, "f")) == (had == "a share, kept")
        assert ws.records.records["f"].external_record_group_id == "sd-2" and not ws.incomplete


@THEN
async def test_a_folder_and_what_is_in_it_from_a_my_drive_to_a_shared_drive(drives: Workspace, then: str) -> None:
    ws = drives  # noqa: F811
    ws.world.folder("dir", "Folder", parent="shared", owner=BOB)
    ws.world.add_item("f", "f.txt", parent="dir", owner=BOB)
    await ws.sync()
    assert CAROL in _people(ws, "dir") & _people(ws, "f")
    _to(ws, "dir", "sd-2", "sd-2")
    _to(ws, "f", "dir", "sd-2")
    await _run(ws, then)
    assert CAROL not in _people(ws, "dir") | _people(ws, "f")


@THEN
@pytest.mark.parametrize("had", ["a share, taken back", "a share, kept", "the drive"])
@pytest.mark.parametrize("to", ["another shared drive", "a My Drive"])
async def test_out_of_a_shared_drive(drives: Workspace, to: str, had: str, then: str) -> None:
    ws = drives  # noqa: F811
    ws.world.folder("place", "Place", parent="sd-1", drive_id="sd-1")
    ws.world.add_item("f", "f.txt", parent="place", drive_id="sd-1", perms=[] if had == "the drive" else [reader(CAROL)])
    ws.world.drives["sd-1"]["members"][ALICE] = "organizer"
    await ws.sync()
    assert (CAROL in _people(ws, "f")) == (had != "the drive") and ws.records.records["f"].inherit_permissions
    ws.world.drives["sd-1"]["members"][ALICE] = "reader"
    kept = [reader(CAROL)] if had == "a share, kept" else []
    _to(ws, "f", *(("sd-2", "sd-2") if to == "another shared drive" else ("private", None)), perms=kept)
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
    for step in (then, "sync"):
        await _run(ws, step)
        assert (CAROL in _people(ws, "f")) == (had == "a share, kept")
        assert ws.records.records["f"].inherit_permissions == (to == "another shared drive")


async def test_who_cannot_be_asked_does_not_keep_a_grant_of_the_old_drive(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(PARTNER), reader(CAROL)])
    await ws.sync()
    assert {PARTNER, CAROL} <= _people(ws, "f")
    _to(ws, "f", "sd-2", "sd-2", perms=[])
    await _full_sync(ws)
    assert not {PARTNER, CAROL} & _people(ws, "f")


async def test_a_group_of_the_old_drive_goes_and_a_member_who_opens_it_keeps_it(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[{"type": "group", "role": "reader", "emailAddress": TEAM}])
    await ws.sync()
    assert "GROUP" in {kind for _, kind, _ in ws.grants("f")}
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(CAROL)])
    await _full_sync(ws)
    assert "GROUP" not in {kind for _, kind, _ in ws.grants("f")} and CAROL in _people(ws, "f")


@THEN
async def test_an_answer_that_fails_does_not_hold_the_item_and_is_asked_again(drives: Workspace, then: str) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL), reader(PARTNER)])
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2", perms=[])
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == CAROL)
    await _full_sync(ws)
    assert ws.records.records["f"].external_record_group_id == "sd-2" and CAROL in _people(ws, "f")
    ws.http.clear_faults()
    await _run(ws, then)
    assert not {CAROL, PARTNER} & _people(ws, "f")


async def test_a_check_still_owed_goes_when_the_sharing_is_read(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(PARTNER)])
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == CAROL)
    await _full_sync(ws)
    ws.world.drives["sd-2"]["members"][ALICE] = "organizer"
    await _full_sync(ws)
    ws.http.clear_faults()
    await ws.sync()
    assert PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")


async def test_a_file_that_stays_is_not_asked_about(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1", perms=[reader(CAROL)])
    ws.world.add_item("mine", "mine.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    for item in ("f", "mine"):
        ws.world.rename(item, f"{item} 2.txt")
    ws.http.requests.clear()
    await ws.sync()
    assert not [r for r in ws.http.requests if r.identity == CAROL and r.path.endswith(("/files/f", "/files/mine"))]


@pytest.mark.parametrize("then", ["the file changes", "full sync"])
async def test_who_could_not_be_asked_has_it_again_once_its_sharing_is_read(drives: Workspace, then: str) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(PARTNER)])
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(PARTNER)])
    await ws.sync()
    assert PARTNER not in _people(ws, "f")
    ws.world.drives["sd-2"]["members"][ALICE] = "organizer"
    if then == "the file changes":
        ws.world.rename("f", "f 2.txt")
    await _run(ws, "sync" if then == "the file changes" else then)
    assert PARTNER in _people(ws, "f") and not ws.incomplete


@pytest.mark.parametrize("answer", ["no", "yes"])
async def test_a_lasting_failure_is_asked_again_each_run_and_who_cannot_open_it_goes_at_once(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    ws = drives  # noqa: F811
    monkeypatch.setattr(google_drive_workspace, "HOLDER_CHECKS", 1)  # one after the other
    ws.world.add_user(ZOE)
    ws.records.active_users.append(User(id="u-zoe", email=ZOE, is_active=True))
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL), reader(DAVE), reader(ZOE)])
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(DAVE)] if answer == "yes" else [])
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DAVE)
    for _ in range(3):
        ws.http.requests.clear()
        await _full_sync(ws)
        ws.connector = None  # as after a restart
        assert [r for r in ws.http.requests if r.identity == DAVE and r.path.endswith("/files/f")]
        assert not {CAROL, ZOE} & _people(ws, "f") and DAVE in _people(ws, "f")
        assert ws.records.records["f"].external_record_group_id == "sd-2"
    ws.http.clear_faults()
    await ws.sync()
    assert (DAVE in _people(ws, "f")) == (answer == "yes")
    ws.http.requests.clear()
    await ws.sync()
    assert not [r for r in ws.http.requests if r.identity == DAVE and r.path.endswith("/files/f")]  # answered


@pytest.mark.parametrize("once", [False, True], ids=["", "asked once"])
@pytest.mark.parametrize("undecided", [
    "another answer is missing", "nobody is known to open it", "Drive refuses her the item", "a group cannot be read", "the write fails"])
async def test_where_settling_fails_who_cannot_open_a_moved_item_goes_as_from_one_that_stayed(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, undecided: str, once: bool,
) -> None:
    """Carol has the item from a group, or a share of her own where only that can be decided. ``once``: a second question
    about her has no answer."""
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    own = undecided in ("Drive refuses her the item", "a group cannot be read")
    ws.world.add_group(TEAM, [DAVE] if own else [CAROL, DAVE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[
        {"type": "group", "role": "reader", "emailAddress": TEAM}, *([reader(CAROL)] if own else [])])
    await ws.sync()
    connector, record = ws.connector, ws.records.records["f"]
    others = {"another answer is missing": None, "nobody is known to open it": "refused", "Drive refuses her the item": None}
    asked: list[str] = []

    async def answer(_record: Record, user: User, _sources: dict) -> str:
        asked.append(user.email)
        if user.email != CAROL:
            found = others.get(undecided, "open")
        elif once and asked.count(CAROL) > 1:
            found = None
        else:
            found = "refused" if undecided == "Drive refuses her the item" else "not_found"
        if found is None:
            raise RuntimeError("no answer")
        return found

    async def audience_answer(record: Record, user: User, sources: dict) -> str | None:
        with contextlib.suppress(RuntimeError):
            found = await answer(record, user, sources)
            return None if found == "refused" else found
        return None

    monkeypatch.setattr(connector, "_file_state_for", answer)
    monkeypatch.setattr(connector, "_audience_member_state", audience_answer)
    if undecided == "a group cannot be read":
        monkeypatch.setattr(connector, "_synced_group_members", AsyncMock(side_effect=RuntimeError("no answer")))
    elif undecided == "the write fails":
        monkeypatch.setattr(ws.records, "replace_record_grants", AsyncMock(side_effect=RuntimeError("database unavailable")))
    with pytest.raises(Exception):  # noqa: B017
        await connector._settle_moved_item(record)
    # Dave says that he opens it only where the write fails, and keeps it when the group goes.
    assert CAROL not in _people(ws, "f") and (DAVE in _people(ws, "f")) == (undecided == "the write fails")
    assert bool(_groups(ws, "f")) == own


@pytest.mark.parametrize("grant", ["is written", "cannot be written"])
async def test_who_opens_a_moved_item_keeps_it_when_a_group_goes(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, grant: str,
) -> None:
    """Carol cannot open it, Zoe does, Dave's answer is missing."""
    ws = drives  # noqa: F811
    for email in (DAVE, ZOE):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE, ZOE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[{"type": "group", "role": "reader", "emailAddress": TEAM}])
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(ZOE)]
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DAVE)
    with monkeypatch.context() as patched:
        if grant == "cannot be written":
            patched.setattr(ws.records, "add_permission_to_record", AsyncMock(side_effect=RuntimeError("database unavailable")))
        with pytest.raises(HttpError):
            await ws.connector._settle_moved_item(ws.records.records["f"])
    assert not _groups(ws, "f") and not {CAROL, DAVE} & _people(ws, "f")
    assert (ZOE in _people(ws, "f")) == (grant == "is written")

    ws.http.clear_faults()
    await ws.sync()
    assert ZOE in _people(ws, "f") and not {CAROL, DAVE} & _people(ws, "f"), "a grant that could not be written is owed"
    assert not _groups(ws, "f") and not _owed(ws)


async def test_an_owed_grant_is_not_listed_twice_when_no_access_is_written_any_more(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copying access ends while Zoe is asked, and she gives no answer."""
    ws = drives  # noqa: F811
    ws.world.add_user(ZOE)
    ws.records.active_users.append(User(id="u-zoe", email=ZOE, is_active=True))
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB)
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(ZOE)]
    await ws.connector._park_holder_recheck("f", f"=0={ZOE}", changed_drive=True)
    copies = ws.records.skips_permission_writes

    async def ends(*_: object, **__: object) -> None:
        ws.records.skips_permission_writes = AsyncMock(return_value=True)
        raise RuntimeError("no answer")

    with monkeypatch.context() as patched:
        patched.setattr(ws.connector, "_settle_moved_item", ends)
        ws.connector._notes.sharing_read.clear()  # a later run
        await ws.connector._recheck_parked_holders()
    assert _owed(ws) == [f"f:=0={ZOE}:moved"] and ZOE not in _people(ws, "f")

    ws.records.skips_permission_writes = copies
    await ws.sync()
    assert ZOE in _people(ws, "f") and not _owed(ws)


async def test_a_group_that_goes_as_an_owed_grant_is_tried_stays_listed(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    """The check of the item is answered first in this run; the try for Zoe's grant then lists it anew, with the group."""
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB)
    await ws.sync()
    connector = ws.connector
    await connector._park_holder_recheck("f", None, changed_drive=True)
    await connector._park_holder_recheck("f", f"=0={ZOE}", changed_drive=True)

    async def settle(
        record: Record, *, before_losing: Callable[..., Awaitable[None]], owed_to: str | None = None, **_: object,
    ) -> None:
        if owed_to:
            await before_losing([TEAM])
            raise RuntimeError("no answer")

    monkeypatch.setattr(connector, "_settle_stored_grants", settle)
    connector._notes.sharing_read.clear()  # a later run
    await connector._recheck_parked_holders()
    assert _owed(ws) == ["f::moved", f"f:=1={ZOE}:moved"]
    assert ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["groups"] == [f"f:{TEAM}"]


async def test_all_who_are_owed_a_grant_are_listed_in_one_write(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    """Carol cannot open it. Dave and Zoe do, their grants can't be written, and only one write of the list succeeds: the one
    that lists the group before it goes, whose people are then all asked again. Dana's answer is missing."""
    ws = drives  # noqa: F811
    for email in (DANA, DAVE, ZOE):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DANA, DAVE, ZOE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[{"type": "group", "role": "reader", "emailAddress": TEAM}])
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(DAVE), reader(ZOE)]
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DANA)
    change, writes = ws.connector._change_owed_checks, []

    async def once(**kwargs: object) -> None:
        writes.append(kwargs)
        if len(writes) > 1:
            raise RuntimeError("database unavailable")
        await change(**kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(ws.records, "add_permission_to_record", AsyncMock(side_effect=RuntimeError("database unavailable")))
        patched.setattr(ws.connector, "_change_owed_checks", once)
        with pytest.raises(HttpError):
            await ws.connector._settle_moved_item(ws.records.records["f"])
    assert not _groups(ws, "f") and not {CAROL, DAVE, ZOE} & _people(ws, "f")
    assert _owed(ws) == ["f::moved"]
    assert ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["groups"] == [f"f:{TEAM}"]

    ws.http.clear_faults()
    await ws.sync()
    assert {DAVE, ZOE} <= _people(ws, "f") and CAROL not in _people(ws, "f") and not _owed(ws)


@pytest.mark.parametrize("answer", [
    "opens it", "in the trash", "cannot open it", "refused", "no answer", "no answer, then cannot open it", "switched off"])
async def test_an_owed_grant_is_given_only_when_drive_says_the_person_opens_the_item(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, answer: str,
) -> None:
    """Zoe's own grant is owed; Dana opens the item as well, and nothing names her."""
    ws = drives  # noqa: F811
    for email in (DANA, ZOE):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB)
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(DANA), *([] if "cannot open it" in answer else [{**reader(ZOE), "role": "writer"}])]
    await ws.connector._park_holder_recheck("f", f"=0={ZOE}", changed_drive=True)
    if answer == "in the trash":
        ws.world.files["f"].meta["trashed"] = True
    elif answer == "switched off":
        ws.world.users[ZOE].suspended = True
    elif answer == "refused" or answer.startswith("no answer"):
        status, reason = (403, "insufficientFilePermissions") if answer == "refused" else (500, "backendError")
        ws.http.fail("GET", "/drive/v3/files/f", status, reason, when=lambda r: r.identity == ZOE)

    asked: list[tuple[str, str]] = []
    state_for = ws.connector._file_state_for

    async def state(record: Record, user: User, sources: dict) -> str:
        asked.append((record.external_record_id, user.email))
        return await state_for(record, user, sources)

    monkeypatch.setattr(ws.connector, "_file_state_for", state)
    for _ in range(MAX_HELD_RUNS + 1):
        await ws.sync()
        assert _owed(ws) == ([f"f:=0={ZOE}:moved"] if answer.startswith("no answer") else [])
        assert answer == "opens it" or ZOE not in _people(ws, "f")
    ws.http.clear_faults()
    await ws.sync()
    assert not _owed(ws)
    roles = {p.email: p.type for p in ws.records.permissions["f"] if p.entity_type == EntityType.USER}
    assert roles.get(ZOE) == (PermissionType.READ if answer in ("opens it", "no answer") else None)
    assert roles[BOB] == PermissionType.OWNER and DANA not in roles
    assert set(asked) == {("f", BOB), *([] if answer == "switched off" else [("f", ZOE)])}


async def test_an_owed_grant_that_cannot_be_written_is_tried_for_a_limited_time(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = drives  # noqa: F811
    ws.world.add_user(ZOE)
    ws.records.active_users.append(User(id="u-zoe", email=ZOE, is_active=True))
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB)
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(ZOE)]
    await ws.connector._park_holder_recheck("f", f"=0={ZOE}", changed_drive=True)
    for write in ("replace_record_grants", "add_permission_to_record"):
        monkeypatch.setattr(ws.records, write, AsyncMock(side_effect=RuntimeError("database unavailable")))
    for run in range(1, MAX_HELD_RUNS + 1):
        await ws.sync()
        assert _owed(ws) == ([f"f:={run}={ZOE}:moved"] if run < MAX_HELD_RUNS else []) and ZOE not in _people(ws, "f")


@pytest.mark.parametrize("other", ["organization", "connector"])
async def test_the_list_of_owed_grants_is_read_for_this_connector_and_organization_only(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, other: str,
) -> None:
    ws = drives  # noqa: F811
    ws.world.add_user(ZOE)
    ws.records.active_users.append(User(id="u-zoe", email=ZOE, is_active=True))
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB)
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(ZOE)]
    await ws.connector._park_holder_recheck("f", f"=0={ZOE}", changed_drive=True)
    points = ws.sync_points.sync_points
    [ours] = [k for k in points if k.endswith(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)]
    part = ws.connector.data_entities_processor.org_id if other == "organization" else CONNECTOR_ID
    assert ours.count(part) == 1
    theirs = ours.replace(part, f"other-{part}")
    points[theirs] = points.pop(ours)
    before = dict(points[theirs])
    asked = AsyncMock(wraps=ws.connector._file_state_for)
    monkeypatch.setattr(ws.connector, "_file_state_for", asked)
    await ws.sync()
    asked.assert_not_awaited()
    assert ZOE not in _people(ws, "f") and points[theirs] == before


@pytest.mark.parametrize("filed", [False, True])
async def test_an_item_back_in_its_drive_is_owed_a_place_until_it_is_filed_there(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, filed: bool,
) -> None:
    ws = drives  # noqa: F811
    ws.world.folder("dir", "Dir", parent="sd-1", drive_id="sd-1")
    ws.world.add_item("f", "f.txt", parent="dir", drive_id="sd-1")
    await ws.sync()
    assert reaches(ws, ALICE, "f")
    if not filed:
        await ws.records.forget_record_place(ws.records.records["f"])
        assert not reaches(ws, ALICE, "f")
    await ws.connector._owe_place("f", "sd-1", [], was_in="sd-1")
    asked = AsyncMock(wraps=ws.connector._ask_or_failure)
    monkeypatch.setattr(ws.connector, "_ask_or_failure", asked)
    await ws.sync()
    assert reaches(ws, ALICE, "f") and asked.await_count == (0 if filed else 1)
    assert json.loads(ws.sync_points.value(google_drive_workspace.PLACES_OWED_SYNC_POINT_KEY)["items"]) == {}


async def test_who_has_a_moved_item_from_a_group_that_stays_gets_no_grant_of_their_own(drives: Workspace) -> None:
    """Zoe is in both groups. Carol, in one of them, cannot open it, and Dave's answer is missing."""
    ws = drives  # noqa: F811
    for email in (DAVE, ZOE):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    ws.world.add_group(TEAM, [CAROL, ZOE])
    ws.world.add_group(ENG, [ZOE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(DAVE), *(
        {"type": "group", "role": "reader", "emailAddress": group} for group in (TEAM, ENG))])
    await ws.sync()
    ws.world.files["f"].perms[:] = [{"type": "group", "role": "reader", "emailAddress": ENG}]
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DAVE)
    with pytest.raises(HttpError):
        await ws.connector._settle_moved_item(ws.records.records["f"])
    assert _groups(ws, "f") == [ENG] and ZOE not in {who for who, kind, _ in ws.grants("f") if kind == "USER"}


@THEN
async def test_who_meets_a_moved_item_through_a_second_group_holds_a_read_grant_as_well(drives: Workspace, then: str) -> None:
    """Nobody can list its sharing in the new drive, so Carol, who is told of it, gets a grant of her own beside the group's."""
    ws = drives  # noqa: F811
    by_group = [{"type": "group", "role": "reader", "emailAddress": group} for group in (TEAM, ENG)]
    ws.world.add_group(TEAM, [CAROL, BOB])
    ws.world.add_group(ENG, [CAROL])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=by_group)
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2", perms=by_group[1:])
    await _run(ws, then)
    assert ws.world.can_open("f", CAROL) and ENG in _groups(ws, "f")
    assert {(who, role) for who, kind, role in ws.grants("f") if kind == "USER" and who == CAROL} == {(CAROL, "READ")}
    ws.world.groups[ENG]["members"].clear()
    await _run(ws, then)
    assert ENG not in _groups(ws, "f") or CAROL not in {m.email for m in ws.records.user_groups[ENG][1]}
    # A full sync asks her about her own grant, for nobody can list the sharing here. Else it is kept until Drive reports the item to her again.
    assert (CAROL in _people(ws, "f")) == (then == "sync")
    ws.world._mutate("f", lambda: ws.world._bump("f"))
    ws.world.log[-1].affected.add(CAROL)
    await ws.sync()
    assert not ws.world.can_open("f", CAROL) and CAROL not in _people(ws, "f")


@pytest.mark.parametrize("later", ["open", "not found", "refused"])
@pytest.mark.parametrize("undecided", ["his answer is missing", "the write fails", "another group cannot be read"])
async def test_the_people_of_a_group_a_moved_item_lost_are_asked_until_they_answer(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, undecided: str, later: str,
) -> None:
    """Carol and Dave had the item from the group. It goes at once, for Carol does not open the item; no grant names Dave then,
    unless he said that he opens it."""
    ws, other = drives, "other@example.com"  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE])
    ws.world.add_group(other, [BOB])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[
        {"type": "group", "role": "reader", "emailAddress": g}
        for g in (TEAM, *([other] if undecided == "another group cannot be read" else []))])
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(DAVE)] if later == "open" else []  # before the move: Dave's feed says nothing of it
    _to(ws, "f", "sd-2", "sd-2")
    for change in ws.world.log:
        change.affected.discard(DAVE)
    members = type(ws.connector)._synced_group_members

    async def one_unread(self: object, group: str) -> set[str] | None:
        if group == other:
            raise RuntimeError("no answer")
        return await members(self, group)

    with monkeypatch.context() as patched:
        if undecided == "his answer is missing":
            ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DAVE)
        elif undecided == "the write fails":
            patched.setattr(ws.records, "replace_record_grants", AsyncMock(side_effect=RuntimeError("database unavailable")))
        else:
            patched.setattr(type(ws.connector), "_synced_group_members", one_unread)
        # A full sync lists Dave's files, so there he would have an open one from his own listing.
        for run in ("sync", "sync" if later == "open" else "full sync", "sync"):
            await _run(ws, run)
            kept = {DAVE} if undecided != "his answer is missing" and later == "open" else set()
            assert TEAM not in _groups(ws, "f") and {CAROL, DAVE} & _people(ws, "f") == kept and _owed(ws)
    ws.http.clear_faults()
    if later == "refused":
        ws.http.fail("GET", "/drive/v3/files/f", 403, "insufficientFilePermissions", when=lambda r: r.identity == DAVE)
    await ws.sync()
    assert (DAVE in _people(ws, "f")) == (later == "open") and CAROL not in _people(ws, "f") and not _owed(ws)
    assert not ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["groups"]


@pytest.mark.parametrize("unknown", ["the directory refuses to list the group", "the group is deleted", "a refusal that may clear"])
async def test_a_lost_group_waits_while_its_people_or_an_answer_are_not_known(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, unknown: str,
) -> None:
    """Dave still opens the file. He has it as soon as it is known; a group that was deleted holds nobody to wait for."""
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[{"type": "group", "role": "reader", "emailAddress": TEAM}])
    await ws.sync()
    connector, record = ws.connector, ws.records.records["f"]
    ws.world.files["f"].perms[:] = [reader(DAVE)]
    _to(ws, "f", "sd-2", "sd-2")
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DAVE)
    with pytest.raises(HttpError):
        await connector._settle_moved_item(record)
    assert not _groups(ws, "f") and DAVE not in _people(ws, "f") and _owed(ws)
    ws.http.clear_faults()
    connector._sync_notes = _ItemNotes()  # a later run, in which nobody read the file's list

    async def not_listed(group: str) -> None:
        connector._group_people[group] = None

    with monkeypatch.context() as patched:
        if unknown == "a refusal that may clear":
            ws.http.fail("GET", "/drive/v3/files/f", 403, "somethingNew", when=lambda r: r.identity == DAVE)
        else:
            patched.setattr(connector, "_synced_group_members", not_listed)
            patched.setattr(ws.records, "get_user_group_by_external_id", AsyncMock(
                return_value=None if unknown == "the group is deleted" else Mock()), raising=False)
        await connector._recheck_parked_holders()
        assert DAVE not in _people(ws, "f") and bool(_owed(ws)) == (unknown != "the group is deleted")
    ws.http.clear_faults()
    connector._group_people.clear()
    connector._group_members_cache.clear()
    await connector._recheck_parked_holders()
    assert (DAVE in _people(ws, "f")) == (unknown != "the group is deleted") and not _owed(ws)


@pytest.mark.parametrize("answer", ["none", "one that may last", "one that may last, and a rate limit", "the group cannot be listed any more"])
async def test_what_is_known_about_a_moved_item_is_stored_while_an_answer_about_a_lost_group_is_missing(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, answer: str,
) -> None:
    """The file is opened by who reads its new drive. Dave, of the group that goes first, gives no answer; the second group
    cannot be listed and the partner cannot be asked. Dave is asked while an answer may come, and for MAX_HELD_RUNS runs
    where it may never do."""
    ws, other = drives, "other@example.com"  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE])
    ws.world.add_group(other, [CAROL])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[
        *({"type": "group", "role": "reader", "emailAddress": g} for g in (TEAM, other)), reader(PARTNER)])
    await ws.sync()
    assert {TEAM, other} <= set(_groups(ws, "f")) and PARTNER in _people(ws, "f")
    ws.world.files["f"].perms[:] = [reader(DAVE)]  # before the move: Dave's feed says nothing of it
    _to(ws, "f", "sd-2", "sd-2")
    for change in ws.world.log:
        change.affected.discard(DAVE)
    members, unread = type(ws.connector)._synced_group_members, {other}

    async def some_unread(self: object, group: str) -> set[str] | None:
        if group in unread:
            self._group_people[group] = None
            return None
        return await members(self, group)

    monkeypatch.setattr(type(ws.connector), "_synced_group_members", some_unread)
    monkeypatch.setattr(ws.records, "get_user_group_by_external_id", AsyncMock(return_value=Mock()), raising=False)
    waits = answer in ("none", "one that may last, and a rate limit")
    ws.http.fail("GET", "/drive/v3/files/f", *{
        "one that may last": (403, "domainPolicy"), "one that may last, and a rate limit": (403, ["domainPolicy", "rateLimitExceeded"]),
    }.get(answer, (500, "backendError")), when=lambda r: r.identity == DAVE)
    for run in range(1, MAX_HELD_RUNS + 2):
        await ws.sync()
        assert not {TEAM, other} & set(_groups(ws, "f")) and not {CAROL, DAVE, PARTNER} & _people(ws, "f")
        assert _owed(ws) or (run >= MAX_HELD_RUNS and not waits)
        if answer == "the group cannot be listed any more":
            unread.add(TEAM)
    assert bool(_owed(ws)) == waits
    if waits:
        ws.http.clear_faults()
        await ws.sync()
        assert DAVE in _people(ws, "f")
        unread.clear()  # the second group went while Dave was waited for, so its people are asked again too
        await ws.sync()
        assert DAVE in _people(ws, "f") and not _owed(ws)


@pytest.mark.parametrize(("answer", "lasts"), [
    ("the list fails", False), ("the list is refused for a reason not known", True), ("the group cannot be looked up", False),
    ("the list is refused for all, and at a rate limit", False),
])
async def test_what_is_known_about_a_moved_item_is_stored_while_a_lost_group_cannot_be_listed(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, answer: str, lasts: bool,
) -> None:
    """Bob gives no answer in the first run, so only the group whose member Carol cannot open the item goes. Once he answers,
    all is settled though that group's list gives none; it is read for MAX_HELD_RUNS runs where it may never do."""
    ws, other, members = drives, "other@example.com", "/admin/directory/v1/groups/{}/members"  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE])
    ws.world.add_group(other, [CAROL])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[
        *({"type": "group", "role": "reader", "emailAddress": g} for g in (TEAM, other)), reader(PARTNER)])
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(DAVE)]  # before the move: Dave's feed says nothing of it
    _to(ws, "f", "sd-2", "sd-2")
    for change in ws.world.log:
        change.affected.discard(DAVE)
    ws.http.fail("GET", members.format(other), 403, "forbidden")
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity in (BOB, DAVE))
    await ws.sync()
    assert set(_groups(ws, "f")) == {other} and PARTNER in _people(ws, "f") and _owed(ws)

    ws.http.clear_faults()
    ws.http.fail("GET", members.format(other), 403, "forbidden")
    ws.http.fail("GET", members.format(TEAM), *{
        "the list fails": (500, "backendError"), "the group cannot be looked up": (403, "forbidden"),
        "the list is refused for all, and at a rate limit": (403, ["domainPolicy", "rateLimitExceeded"])}.get(answer, (403, "somethingNew")))
    look_up = AsyncMock(return_value=Mock())
    if answer == "the group cannot be looked up":
        look_up.side_effect = RuntimeError("database unavailable")
    monkeypatch.setattr(ws.records, "get_user_group_by_external_id", look_up, raising=False)
    for run in range(1, MAX_HELD_RUNS + 3):
        await ws.sync()
        assert not _groups(ws, "f") and not {CAROL, DAVE, PARTNER} & _people(ws, "f")
        assert bool(_owed(ws)) == (not lasts or run < MAX_HELD_RUNS), run
    if not lasts:
        ws.http.clear_faults()
        look_up.side_effect = None
        await ws.sync()
        assert DAVE in _people(ws, "f") and not _owed(ws)


@THEN
@pytest.mark.parametrize("answer", [(500, "backendError"), (403, "somethingNew")])
async def test_a_moved_item_is_settled_while_the_list_of_a_group_stored_on_it_fails(
    drives: Workspace, answer: tuple[int, str], then: str,
) -> None:
    """The group stays while Google gives an error for its list. Who cannot be asked and the second group go in the first run."""
    ws, other, members = drives, "other@example.com", f"/admin/directory/v1/groups/{TEAM}/members"  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_group(TEAM, [DAVE])
    ws.world.add_group(other, [CAROL])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[
        *({"type": "group", "role": "reader", "emailAddress": g} for g in (TEAM, other)), reader(PARTNER)])
    await ws.sync()
    assert {TEAM, other} <= set(_groups(ws, "f")) and PARTNER in _people(ws, "f")
    _to(ws, "f", "sd-2", "sd-2", perms=[{"type": "group", "role": "reader", "emailAddress": TEAM}])
    ws.http.fail("GET", members, *answer)
    for step in (then, "sync"):
        await _run(ws, step)
        assert TEAM in _groups(ws, "f") and other not in _groups(ws, "f") and _owed(ws)
        assert not {CAROL, PARTNER} & _people(ws, "f")
    ws.http.clear_faults()
    await ws.sync()
    assert TEAM in _groups(ws, "f") and not {CAROL, PARTNER} & _people(ws, "f") and not _owed(ws)


OTHER, TEAM_LIST = "other@example.com", f"/admin/directory/v1/groups/{TEAM}/members"


async def _moved_while_a_list_fails(ws: Workspace, *, now: list[str], perms: tuple = ()) -> None:  # noqa: F811
    """f was shared with TEAM, which holds Zoe, and with OTHER, which holds Zoe, Carol and Dave. It is in sd-2 now, shared with
    TEAM alone. TEAM holds ``now``, and its list gives an error."""
    for email in (DAVE, ZOE):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    ws.world.add_group(TEAM, [ZOE])
    ws.world.add_group(OTHER, [CAROL, DAVE, ZOE])
    shared = {"type": "group", "role": "reader", "emailAddress": TEAM}
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[shared, {**shared, "emailAddress": OTHER}])
    await ws.sync()
    assert {TEAM, OTHER} <= set(_groups(ws, "f"))
    ws.world.groups[TEAM]["members"] = now
    _to(ws, "f", "sd-2", "sd-2", perms=[shared, *perms])
    for change in ws.world.log:
        change.affected.discard(ZOE)  # a change she reads herself gives her a grant of her own in any case
    ws.http.fail("GET", TEAM_LIST, 500, "backendError")


@pytest.mark.parametrize("another", ["every other answer is there", "one more answer is missing"])
@pytest.mark.parametrize("stored", ["its people are stored", "none of its people is stored"])
async def test_who_opens_a_moved_item_through_a_group_has_no_grant_beside_it_once_it_is_listed(
    drives: Workspace, stored: str, another: str,
) -> None:
    """Zoe keeps the file while the list fails. What she is given for that time goes when the list is there."""
    ws = drives  # noqa: F811
    await _moved_while_a_list_fails(ws, now=[ZOE])
    if stored != "its people are stored":
        ws.records.user_groups[TEAM] = (ws.records.user_groups[TEAM][0], [])
    if another != "every other answer is there":
        ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == CAROL)
    for _ in range(2):
        await ws.sync()
        assert TEAM in _groups(ws, "f") and OTHER not in _groups(ws, "f") and _owed(ws)
        assert opens(ws, ZOE, "f") and not opens(ws, CAROL, "f") and not opens(ws, DAVE, "f")
    ws.http.clear_faults()
    await ws.sync()
    assert TEAM in _groups(ws, "f") and ZOE not in _people(ws, "f") and opens(ws, ZOE, "f") and not _owed(ws)
    assert not (ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY) or {}).get("given")
    ws.world.groups[TEAM]["members"] = [BOB]
    await ws.sync()
    assert not opens(ws, ZOE, "f")


@pytest.mark.parametrize("then", ["still in the group", "left the group", "left the group, with a share of her own"])
async def test_who_is_found_to_open_a_moved_item_while_other_answers_are_missing_is_noted_as_well(drives: Workspace, then: str) -> None:
    """Zoe's answer comes in the second run. Bob's is still missing, and the group's list still fails."""
    ws = drives  # noqa: F811
    own = then.endswith("her own")
    await _moved_while_a_list_fails(ws, now=[ZOE], perms=(reader(ZOE),) if own else ())
    silent = {ZOE, BOB}
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity in silent)
    await ws.sync()
    silent.discard(ZOE)
    await ws.sync()
    assert ZOE in _people(ws, "f") and TEAM in _groups(ws, "f") and OTHER not in _groups(ws, "f")
    assert ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["given"] == [f"f:{ZOE}"]
    ws.http.clear_faults()
    if then != "still in the group":
        ws.world.groups[TEAM]["members"] = [BOB]
    await ws.sync()
    assert (ZOE in _people(ws, "f")) == own and opens(ws, ZOE, "f") == (then != "left the group") and not _owed(ws)


async def test_who_left_a_group_whose_list_fails_keeps_a_moved_item_shared_with_them(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    await _moved_while_a_list_fails(ws, now=[BOB], perms=(reader(ZOE),))
    for _ in range(2):
        await ws.sync()
        assert opens(ws, ZOE, "f") and not opens(ws, CAROL, "f") and _owed(ws)
    ws.http.clear_faults()
    for _ in range(2):
        await ws.sync()
        assert ZOE in _people(ws, "f") and not opens(ws, CAROL, "f") and not _owed(ws)


async def test_a_grant_owed_to_one_person_does_not_stay_beside_a_group_whose_list_fails_for_long(drives: Workspace) -> None:
    """Zoe's check is made MAX_HELD_RUNS times; what was noted for the file stays until the group is listed."""
    ws = drives  # noqa: F811
    await _moved_while_a_list_fails(ws, now=[ZOE])
    await ws.connector._park_holder_recheck("f", f"=0={ZOE}", changed_drive=True)
    for _ in range(MAX_HELD_RUNS + 1):
        await ws.sync()
        assert opens(ws, ZOE, "f") and _owed(ws)
    ws.http.clear_faults()
    await ws.sync()
    assert ZOE not in _people(ws, "f") and opens(ws, ZOE, "f") and not _owed(ws)


async def test_a_grant_that_cannot_be_noted_is_not_given(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = drives  # noqa: F811
    await _moved_while_a_list_fails(ws, now=[ZOE])
    change = ws.connector._change_owed_checks

    async def not_noted(**kwargs: object) -> None:
        if kwargs.get("given"):
            raise RuntimeError("database unavailable")
        await change(**kwargs)

    with monkeypatch.context() as failing:
        failing.setattr(ws.connector, "_change_owed_checks", not_noted)
        await ws.sync()
        assert ZOE not in _people(ws, "f") and TEAM in _groups(ws, "f") and _owed(ws)
    await ws.sync()
    assert opens(ws, ZOE, "f") and not opens(ws, CAROL, "f") and _owed(ws)
    ws.http.clear_faults()
    await ws.sync()
    assert ZOE not in _people(ws, "f") and opens(ws, ZOE, "f") and not _owed(ws)


async def test_a_group_goes_while_the_list_of_another_fails_and_nobody_is_shown_the_item(drives: Workspace) -> None:
    """The plain check that follows goes on to the next group."""
    ws, other = drives, "z-other@example.com"  # noqa: F811
    ws.world.add_group(TEAM, [BOB])
    ws.world.add_group(other, [CAROL])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[
        {"type": "group", "role": "reader", "emailAddress": g} for g in (TEAM, other)])
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2", perms=[])
    ws.http.fail("GET", f"/admin/directory/v1/groups/{TEAM}/members", 500, "backendError")
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity in (ALICE, BOB))
    await ws.sync()
    assert TEAM in _groups(ws, "f") and other not in _groups(ws, "f") and _owed(ws)


LOST_LIST, LOST_PERSON = f"/admin/directory/v1/groups/{TEAM}/members", "/drive/v3/files/f"
WAITS_FOR = {  # what has no answer about the group that went first
    "its list fails": (LOST_LIST, 500, "backendError"),
    "its list is refused for a reason not known": (LOST_LIST, 403, "somethingNew"),
    "its list is not shown": (LOST_LIST, 403, "forbidden"),
    "one of its people fails": (LOST_PERSON, 500, "backendError"),
    "one of its people is refused for all": (LOST_PERSON, 403, "domainPolicy"),
    "one of its people is refused for a reason not known": (LOST_PERSON, 403, "somethingNew"),
    "an audience is not loaded": None,
}


async def _second_group_about_to_go(ws: Workspace, monkeypatch: pytest.MonkeyPatch, waits_for: str) -> str:  # noqa: F811
    """f moved. Zoe cannot open it, so her group TEAM went in the first run; Dana is in it too. Of the second group, which is
    still stored, Carol cannot open the file and Dave, who does, is refused for a reason not known. Returns that group."""
    other = "other@example.com"
    for email in (DANA, DAVE, ZOE):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    ws.world.add_group(TEAM, [DANA, ZOE])
    ws.world.add_group(other, [CAROL, DAVE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[
        {"type": "group", "role": "reader", "emailAddress": g} for g in (TEAM, other)])
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(DAVE)]
    _to(ws, "f", "sd-2", "sd-2")
    for change in ws.world.log:
        change.affected -= {DANA, DAVE}
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity in (CAROL, DAVE))
    await ws.sync()
    assert _groups(ws, "f") == [other] and _owed(ws)
    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/files/f", 403, "somethingNew", when=lambda r: r.identity == DAVE)
    if fault := WAITS_FOR[waits_for]:
        path, status, reason = fault
        ws.http.fail("GET", path, status, reason, when=lambda r: path == LOST_LIST or r.identity == DANA)
    else:
        await ws.connector._park_holder_recheck("f", None, changed_drive=True, groups=["domain-members:partner.org"])
    monkeypatch.setattr(ws.records, "get_user_group_by_external_id", AsyncMock(return_value=Mock()), raising=False)
    return other


@pytest.mark.parametrize("waits_for", WAITS_FOR)
async def test_the_people_of_a_group_that_goes_while_another_is_waited_for_are_asked_again_too(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, waits_for: str,
) -> None:
    ws = drives  # noqa: F811
    other = await _second_group_about_to_go(ws, monkeypatch, waits_for)
    await ws.sync()
    assert not _groups(ws, "f") and not {CAROL, DAVE, ZOE} & _people(ws, "f")
    assert f"f:{other}" in ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["groups"]
    ws.http.clear_faults()
    await ws.sync()
    assert DAVE in _people(ws, "f") and not {CAROL, ZOE} & _people(ws, "f")


@pytest.mark.parametrize("waits_for", WAITS_FOR)
async def test_a_second_group_that_goes_does_not_keep_an_item_asked_about_for_good(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, waits_for: str,
) -> None:
    """Each answer that may never come is waited for MAX_HELD_RUNS runs: the one in which the group went is the first of them,
    unless something else had no answer in it."""
    ws = drives  # noqa: F811
    await _second_group_about_to_go(ws, monkeypatch, waits_for)
    lasts = waits_for not in ("its list fails", "one of its people fails", "an audience is not loaded")
    await ws.sync()
    if not lasts:
        ws.http.clear_faults()  # only Dave's answer stays away
        ws.http.fail("GET", "/drive/v3/files/f", 403, "somethingNew", when=lambda r: r.identity == DAVE)
        monkeypatch.setattr(ws.records, "get_user_group_by_external_id", AsyncMock(return_value=None), raising=False)
    for run in range(1, MAX_HELD_RUNS + 2):
        assert bool(_owed(ws)) == (run <= MAX_HELD_RUNS - lasts), run
        await ws.sync()
        assert not _groups(ws, "f") and not {CAROL, DAVE, ZOE} & _people(ws, "f")
    asked = len([r for r in ws.http.requests if r.path.endswith("/files/f") and r.identity == DAVE])
    await ws.sync()
    assert len([r for r in ws.http.requests if r.path.endswith("/files/f") and r.identity == DAVE]) == asked


async def test_the_people_of_a_group_that_goes_beside_one_whose_list_fails_are_asked_again_too(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    other = await _second_group_about_to_go(ws, monkeypatch, "its list fails")
    ws.records.permissions["f"].append(
        Permission(external_id=TEAM, email=TEAM, type=PermissionType.READ, entity_type=EntityType.GROUP))
    for _ in range(MAX_HELD_RUNS + 2):  # as long as the list fails, however long that is
        await ws.sync()
        assert _groups(ws, "f") == [TEAM] and not {CAROL, DAVE, ZOE} & _people(ws, "f")
        assert f"f:{other}" in ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["groups"]
    ws.http.clear_faults()
    await ws.sync()
    assert not _groups(ws, "f") and DAVE in _people(ws, "f") and not {CAROL, ZOE} & _people(ws, "f") and not _owed(ws)


async def _own_grants_about_to_go(ws: Workspace, monkeypatch: pytest.MonkeyPatch, waits_for: str) -> None:  # noqa: F811
    """`_second_group_about_to_go`, but Carol and Dave hold the file by grants of their own."""
    await _second_group_about_to_go(ws, monkeypatch, waits_for)
    ws.records.permissions["f"] = [p for p in ws.records.permissions["f"] if p.entity_type != EntityType.GROUP] + [
        Permission(external_id=f"u-{e}", email=e, type=PermissionType.READ, entity_type=EntityType.USER) for e in (CAROL, DAVE)]


@pytest.mark.parametrize("waits_for", WAITS_FOR)
async def test_who_is_refused_while_a_lost_group_is_waited_for_is_asked_again_for_their_own_grant(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, waits_for: str,
) -> None:
    ws = drives  # noqa: F811
    await _own_grants_about_to_go(ws, monkeypatch, waits_for)
    await ws.sync()
    assert not {CAROL, ZOE} & _people(ws, "f") and not any(CAROL in entry for entry in _owed(ws))
    await ws.sync()  # he is still refused
    ws.http.clear_faults()
    await ws.sync()
    assert DAVE in _people(ws, "f") and not {CAROL, ZOE} & _people(ws, "f")


@pytest.mark.parametrize("waits_for", WAITS_FOR)
async def test_who_is_refused_for_good_is_asked_about_their_own_grant_for_a_limited_time(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, waits_for: str,
) -> None:
    ws = drives  # noqa: F811
    await _own_grants_about_to_go(ws, monkeypatch, waits_for)
    for run in range(MAX_HELD_RUNS):
        await ws.sync()
        assert f"f:={run}={DAVE}:moved" in _owed(ws) and not {CAROL, DAVE, ZOE} & _people(ws, "f")
    await ws.sync()
    assert not any(DAVE in entry for entry in _owed(ws)) and not {CAROL, DAVE, ZOE} & _people(ws, "f")


@pytest.mark.parametrize("given", [False, True])
async def test_who_is_refused_while_the_list_of_a_group_stored_on_the_item_fails_is_asked_again_for_their_own_grant(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, given: bool,
) -> None:
    """Also where that grant was only given while the list failed."""
    ws = drives  # noqa: F811
    await _own_grants_about_to_go(ws, monkeypatch, "its list fails")
    ws.records.permissions["f"].append(
        Permission(external_id=TEAM, email=TEAM, type=PermissionType.READ, entity_type=EntityType.GROUP))
    if given:
        await ws.connector._park_holder_recheck("f", None, changed_drive=True, given=[DAVE])
    for _ in range(MAX_HELD_RUNS + 2):
        await ws.sync()
        assert _groups(ws, "f") == [TEAM] and not {CAROL, DAVE, ZOE} & _people(ws, "f")
    ws.http.clear_faults()
    await ws.sync()
    assert not _groups(ws, "f") and DAVE in _people(ws, "f") and not {CAROL, ZOE} & _people(ws, "f") and not _owed(ws)


async def test_an_own_grant_stays_while_it_cannot_be_noted_that_its_holder_is_to_be_asked_again(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    await _own_grants_about_to_go(ws, monkeypatch, "its list fails")
    ws.connector._group_people.clear()
    ws.connector._group_members_cache.clear()
    with monkeypatch.context() as patched:
        patched.setattr(ws.connector, "_change_owed_checks", AsyncMock(side_effect=RuntimeError("database unavailable")))
        with pytest.raises(Exception):  # noqa: B017
            await ws.connector._settle_moved_item(ws.records.records["f"], lost_groups=[TEAM])
    assert DAVE in _people(ws, "f")


@pytest.mark.parametrize("group", ["other@example.com", "domain-members:partner.org"])
async def test_a_second_group_whose_people_are_not_known_as_it_goes_is_asked_about_once_they_are(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, group: str,
) -> None:
    """Its people are not known only in the run in which the list of the first group fails."""
    ws = drives  # noqa: F811
    await _second_group_about_to_go(ws, monkeypatch, "its list fails")
    ws.records.user_groups.setdefault(group, (Mock(source_user_group_id=group), []))
    connector, people = ws.connector, type(ws.connector)._synced_group_members
    ws.records.permissions["f"] = [p for p in ws.records.permissions["f"] if p.entity_type != EntityType.GROUP]
    ws.records.permissions["f"].append(
        Permission(external_id=group, email=group, type=PermissionType.READ, entity_type=EntityType.GROUP))
    connector._group_people.clear()
    connector._group_members_cache.clear()
    connector._sync_notes = _ItemNotes()  # a later run, in which nobody read the file's list
    connector._audience_members = {}

    async def not_shown(self: object, asked: str) -> set[str] | None:
        if asked != TEAM:
            self._group_people[asked] = None
            return None
        return await people(self, asked)

    with monkeypatch.context() as patched:
        patched.setattr(type(connector), "_synced_group_members", not_shown)
        await connector._recheck_parked_holders()
    assert DAVE not in _people(ws, "f") and _owed(ws)
    ws.http.clear_faults()
    connector._group_people.clear()
    connector._group_members_cache.clear()
    connector._audience_members = {"domain-members:partner.org": {DAVE}}
    await connector._recheck_parked_holders()
    assert (DAVE in _people(ws, "f") or _groups(ws, "f") == ["domain-members:partner.org"]) and not {CAROL, ZOE} & _people(ws, "f") and not _owed(ws)


async def test_a_second_group_stays_while_it_cannot_be_noted_that_its_people_are_to_be_asked_again(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    other = await _second_group_about_to_go(ws, monkeypatch, "its list fails")
    ws.connector._group_people.clear()
    ws.connector._group_members_cache.clear()
    with monkeypatch.context() as patched:
        patched.setattr(ws.connector, "_change_owed_checks", AsyncMock(side_effect=RuntimeError("database unavailable")))
        with pytest.raises(Exception):  # noqa: B017
            await ws.connector._settle_moved_item(ws.records.records["f"], lost_groups=[TEAM])
    assert _groups(ws, "f") == [other]


@pytest.mark.parametrize("stored", [True, False])
async def test_a_lost_audience_waits_while_its_people_are_not_loaded(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, stored: bool,
) -> None:
    """Dave, of another domain, had the file from the partner's domain share and still opens it. The write of the audiences
    failed in this run, so only the people listed on that domain are known: none. One that is not stored holds nobody."""
    ws, audience = drives, "domain-members:partner.org"  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB)
    await ws.sync()
    connector = ws.connector
    ws.world.files["f"].perms[:] = [reader(DAVE)]
    await connector._park_holder_recheck("f", None, changed_drive=True, groups=[audience])
    connector._sync_notes = _ItemNotes()  # a later run, in which nobody read the file's list
    monkeypatch.setattr(ws.records, "get_user_group_by_external_id", AsyncMock(return_value=Mock() if stored else None), raising=False)
    connector._audience_members = {}
    await connector._recheck_parked_holders()
    assert DAVE not in _people(ws, "f") and _owed(ws) == (["f::moved"] if stored else [])
    connector._audience_members = {audience: {DAVE}}
    await connector._recheck_parked_holders()
    assert (DAVE in _people(ws, "f")) == stored and not _owed(ws)


async def test_a_failed_look_up_of_the_grants_does_not_keep_the_people_from_being_asked(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Carol has a grant of her own; the look-up that settling needs fails each time, and the plain check still asks her."""
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    ws.world.files["f"].perms[:] = []
    monkeypatch.setattr(ws.records, "get_roles_on_record", AsyncMock(side_effect=RuntimeError("database unavailable")))
    with pytest.raises(RuntimeError):
        await ws.connector._settle_moved_item(ws.records.records["f"])
    assert CAROL not in _people(ws, "f")


async def test_a_group_stays_when_it_cannot_be_noted_that_its_people_are_to_be_asked_again(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[{"type": "group", "role": "reader", "emailAddress": TEAM}])
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(DAVE)]
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DAVE)
    monkeypatch.setattr(ws.connector, "_change_owed_checks", AsyncMock(side_effect=RuntimeError("database unavailable")))
    with pytest.raises(Exception):  # noqa: B017
        await ws.connector._settle_moved_item(ws.records.records["f"])
    assert _groups(ws, "f")


async def test_an_item_that_stayed_keeps_its_group_while_an_answer_is_missing(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[{"type": "group", "role": "reader", "emailAddress": TEAM}])
    await ws.sync()
    ws.world.files["f"].perms[:] = []
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DAVE)
    with pytest.raises(HttpError):
        await ws.connector._settle_stored_grants(ws.records.records["f"])
    assert _groups(ws, "f")


async def test_the_plain_check_of_a_moved_item_leaves_out_who_met_it(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = drives  # noqa: F811
    await _moved_with_a_check_owed(ws, [])
    assert _owed(ws) == [f"f:{ALICE}:moved"]
    plain = AsyncMock()
    monkeypatch.setattr(ws.connector, "_drop_grants_of_people_who_cannot_open", plain)
    await ws.connector._recheck_parked_holders()
    assert plain.await_args.kwargs["skip_email"] == ALICE and _owed(ws)


async def test_each_stored_person_is_asked_once_for_each_item(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    people = [f"p{i}@example.com" for i in range(5)]
    for i, email in enumerate(people):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-p{i}", email=email, is_active=True))
    files = [f"x{i}" for i in range(60)]
    for item in files:
        ws.world.add_item(item, f"{item}.txt", parent="private", owner=BOB, perms=[reader(p) for p in people])
    await ws.sync()
    for item in files:
        _to(ws, item, "sd-2", "sd-2", perms=[])

    def asked() -> int:
        return len([r for r in ws.http.requests if r.identity in people and r.path.startswith("/drive/v3/files/x")])
    ws.http.requests.clear()
    await _full_sync(ws)
    assert not set(people) & set().union(*(_people(ws, item) for item in files))
    assert asked() == len(people) * len(files)
    await _full_sync(ws)
    assert asked() == len(people) * len(files)


@pytest.mark.parametrize("sharing", ["as it is", "refused"])
@pytest.mark.parametrize("to", ["another shared drive", "a My Drive"])
async def test_a_list_made_before_the_move_does_not_take_the_item_back(drives: Workspace, to: str, sharing: str) -> None:
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"][CAROL] = "reader"
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    row = ws.world._for_viewer(ws.world.files["f"], CAROL)
    _to(ws, "f", *(("sd-2", "sd-2") if to == "another shared drive" else ("private", None)))
    await ws.sync()
    moved_to = ws.records.records["f"].external_record_group_id
    assert moved_to == ("sd-2" if to == "another shared drive" else ws.world.users[BOB].root_id)
    served = []

    def behind(request: ApiRequest) -> object:
        answer = ws.world._files_list(request)
        if request.query.get("driveId") == "sd-1" and request.query.get("q", "").strip() == "trashed = false":
            served.append(True)
            answer["files"] = [*answer["files"], row]
        return answer

    ws.http.route("GET", "/drive/v3/files", behind)
    if sharing == "refused":
        ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
    await _full_sync(ws)
    assert served and ws.records.records["f"].external_record_group_id == moved_to
    assert CAROL not in _people(ws, "f")


NOT_TOLD = {
    "not found": (404, "notFound"), "refused": (403, "insufficientFilePermissions"), "no answer": (500, "backendError"),
}


@pytest.mark.parametrize("kind", ["a group", "their own share"])
async def test_a_move_whose_first_question_alone_has_no_answer_is_followed(drives: Workspace, kind: str) -> None:
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"][BOB] = "organizer"
    ws.world.drives["sd-2"]["members"].pop(BOB)
    ws.world.add_group(TEAM, [CAROL])
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1", perms=[
        {"type": "group", "role": "reader", "emailAddress": TEAM} if kind == "a group" else reader(CAROL)])
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2", perms=[])
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", times=1, when=lambda r: r.identity == ALICE)
    await ws.sync()
    assert not _groups(ws, "f") and CAROL not in _people(ws, "f")
    await ws.sync()
    assert ws.records.records["f"].external_record_group_id == "sd-2" and CAROL not in _people(ws, "f")


@THEN
@pytest.mark.parametrize(("kind", "answer", "reported"), [
    *((kind, answer, False) for kind in ("a group", "their own share") for answer in NOT_TOLD), ("their own share", "refused", True),
])
async def test_a_move_told_only_to_somebody_who_is_not_shown_the_item_by_id_is_followed(
    drives: Workspace, kind: str, answer: str, reported: bool, then: str,
) -> None:
    """Alice alone belongs to the new drive. Drive names the item there, and does not show it to her by its id. Once its old
    drive reports it too, nobody asked is shown it, and it may go."""
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"][BOB] = "organizer"
    ws.world.drives["sd-2"]["members"].pop(BOB)
    ws.world.add_group(TEAM, [CAROL])
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1", perms=[
        {"type": "group", "role": "reader", "emailAddress": TEAM} if kind == "a group" else reader(CAROL)])
    await ws.sync()
    assert (_groups(ws, "f") if kind == "a group" else CAROL in _people(ws, "f")) and ws.records.records["f"].inherit_permissions
    _to(ws, "f", "sd-2", "sd-2", perms=[], reported=reported)
    ws.http.fail("GET", "/drive/v3/files/f(/permissions)?", *NOT_TOLD[answer], when=lambda r: r.identity == ALICE)
    await _run(ws, then)
    if "f" in ws.records.records or not reported:
        assert not _groups(ws, "f") and not {ALICE, CAROL} & _people(ws, "f")
        assert ws.records.records["f"].external_record_group_id == "sd-2" and not ws.records.records["f"].inherit_permissions
    ws.http.clear_faults()
    await ws.sync()
    assert ws.records.records["f"].inherit_permissions and not _groups(ws, "f"), "read again, and filed"
    assert CAROL not in _people(ws, "f")


@pytest.mark.parametrize("answer", ["refused", "no answer"])
async def test_a_list_made_before_the_move_does_not_take_back_an_item_its_reader_is_not_shown(drives: Workspace, answer: str) -> None:
    """Somebody of the drive it is stored in is shown it there."""
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"][CAROL] = "reader"
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    row = ws.world._for_viewer(ws.world.files["f"], CAROL)
    _to(ws, "f", "sd-2", "sd-2")
    await ws.sync()

    def behind(request: ApiRequest) -> object:
        listed = ws.world._files_list(request)
        if request.query.get("driveId") == "sd-1" and request.query.get("q", "").strip() == "trashed = false":
            listed["files"] = [*listed["files"], row]
        return listed

    ws.http.route("GET", "/drive/v3/files", behind)
    ws.http.fail("GET", "/drive/v3/files/f", *NOT_TOLD[answer], when=lambda r: r.identity == CAROL)
    await _full_sync(ws)
    assert ws.records.records["f"].external_record_group_id == "sd-2" and ws.records.records["f"].inherit_permissions
    assert CAROL not in _people(ws, "f")


@pytest.mark.parametrize("unread", ["the manager's list", "the reader's list"])
async def test_a_moved_item_leaves_its_old_place_when_no_list_of_it_can_be_read(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, unread: str,
) -> None:
    """Alice is not shown it by id. Bob belongs to the old drive alone, Dave manages the new one."""
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.drives["sd-1"]["members"][BOB] = "organizer"
    ws.world.drives["sd-2"]["members"] = {ALICE: "reader", **({DAVE: "organizer"} if unread == "the manager's list" else {})}
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    assert ws.records.records["f"].external_record_group_id == "sd-1" and ws.records.records["f"].inherit_permissions
    _to(ws, "f", "sd-2", "sd-2", reported=False)
    ws.http.fail("GET", "/drive/v3/files/f", 404, "notFound", when=lambda r: r.identity == ALICE)
    if unread == "the manager's list":
        ws.http.fail("GET", "/drive/v3/files/f(/permissions)?", 500, "backendError", when=lambda r: r.identity == DAVE)
    else:
        real = type(ws.connector)._fetch_permissions

        async def slow(self: object, file_id: str, *args: object, **kwargs: object) -> object:
            if file_id == "f":
                raise TimeoutError
            return await real(self, file_id, *args, **kwargs)

        monkeypatch.setattr(type(ws.connector), "_fetch_permissions", slow)
    await ws.sync()
    assert ws.records.records["f"].external_record_group_id == "sd-2" and not ws.records.records["f"].inherit_permissions


async def test_a_moved_item_nobody_asked_is_shown_goes_and_is_back_once_the_new_drive_answers(drives: Workspace) -> None:
    """Its old drive reports it at once. Bob belongs to that drive alone, Dave manages the new one and is not asked."""
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.drives["sd-1"]["members"][BOB] = "organizer"
    ws.world.drives["sd-2"]["members"] = {ALICE: "reader", DAVE: "organizer"}
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2")
    ws.http.fail("GET", "/drive/v3/files/f", 404, "notFound", when=lambda r: r.identity == ALICE)
    ws.http.fail("GET", "/drive/v3/files/f(/permissions)?", 500, "backendError", when=lambda r: r.identity == DAVE)
    await ws.sync()
    assert "f" not in ws.records.records and ws.incomplete
    ws.http.clear_faults()
    await ws.sync()
    assert ws.records.records["f"].external_record_group_id == "sd-2" and BOB not in _people(ws, "f")


async def _met(ws: Workspace, reader_email: str, row: dict) -> bool:  # noqa: F811
    """An old list of the drive that ``row`` names, read by this person. Whether anything was written."""
    user = next(u for u in ws.connector.synced_users if u.email == reader_email)
    source = await ws.connector._build_user_drive_data_source(user)
    update = await ws.connector._process_drive_item(
        row, "", reader_email, row["driveId"], is_shared_drive=True, drive_data_source=source)
    if update is not None:
        await ws.connector._handle_record_updates(update)
    return update is not None


async def test_an_item_an_old_list_took_out_of_its_drive_is_filed_back_once_its_people_answer(drives: Workspace) -> None:
    """It never left. Alice, who reads the old list, is not in its drive; Bob is, and gives no answer at first."""
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"] = {BOB: "organizer"}
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == BOB)
    await _met(ws, ALICE, {**ws.world._for_viewer(ws.world.files["f"], BOB), "driveId": "sd-2", "parents": ["sd-2"]})
    assert ws.records.records["f"].external_record_group_id == "sd-2" and not ws.records.records["f"].inherit_permissions
    await ws.connector._place_owed_items()
    assert ws.records.records["f"].external_record_group_id == "sd-2", "no answer yet, and it stays listed"
    ws.http.clear_faults()
    await ws.connector._place_owed_items()
    assert ws.records.records["f"].external_record_group_id == "sd-1" and ws.records.records["f"].inherit_permissions
    assert json.loads(ws.sync_points.value("drive_places_owed")["items"]) == {}


@pytest.mark.parametrize("then", ["shown to him again", "deleted"])
@pytest.mark.parametrize("read", ["refused", "in another drive"])
async def test_an_item_that_could_not_be_filed_back_stays_listed_until_drive_answers(
    drives: Workspace, read: str, then: str,
) -> None:
    """Bob is shown its folder, and the read that would file it there says otherwise."""
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"] = {BOB: "organizer"}
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == BOB)
    await _met(ws, ALICE, {**ws.world._for_viewer(ws.world.files["f"], BOB), "driveId": "sd-2", "parents": ["sd-2"]})
    ws.http.clear_faults()
    contradicts, answers = True, ws.world._files_get

    def second_read(request: ApiRequest) -> object:
        found = answers(request)
        if not contradicts or request.identity != BOB or request.query.get("fields") == "driveId,parents":
            return found
        return google_error(403, "insufficientFilePermissions") if read == "refused" else {
            **found, "driveId": "sd-3", "parents": ["sd-3"]}

    ws.http.route("GET", "/drive/v3/files/f", second_read)
    await ws.connector._place_owed_items()
    assert ws.records.records["f"].external_record_group_id == "sd-2" and not ws.records.records["f"].inherit_permissions
    assert "f" in json.loads(ws.sync_points.value("drive_places_owed")["items"])
    contradicts = False
    if then == "deleted":
        ws.world.delete("f")
    await ws.connector._place_owed_items()
    assert json.loads(ws.sync_points.value("drive_places_owed")["items"]) == {}
    if then != "deleted":
        assert ws.records.records["f"].external_record_group_id == "sd-1" and ws.records.records["f"].inherit_permissions


@pytest.mark.parametrize("file_type", ["selected", "left out by the filter"])
async def test_an_item_that_was_read_but_not_written_stays_listed_unless_a_filter_leaves_it_out(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, file_type: str,
) -> None:
    """Bob is shown it in its old drive; the read that confirms the move then names the drive it is stored in."""
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"] = {BOB: "organizer"}
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == BOB)
    await _met(ws, ALICE, {**ws.world._for_viewer(ws.world.files["f"], BOB), "driveId": "sd-2", "parents": ["sd-2"]})
    ws.http.clear_faults()
    reads, answers = [], ws.world._files_get

    def moving(request: ApiRequest) -> object:
        found = answers(request)
        if request.identity != BOB or request.query.get("fields") == "driveId,parents":
            return found
        reads.append(request)
        return {**found, "driveId": "sd-2", "parents": ["sd-2"]} if len(reads) == 2 else found

    ws.http.route("GET", "/drive/v3/files/f", moving)
    if file_type != "selected":
        monkeypatch.setattr(ws.connector, "_pass_extension_filter", lambda _: False)
    await ws.connector._place_owed_items()
    listed = "f" in json.loads(ws.sync_points.value("drive_places_owed")["items"])
    assert listed == (file_type == "selected")
    assert ws.records.records["f"].external_record_group_id == "sd-2" and not ws.records.records["f"].inherit_permissions
    if listed:
        assert len(reads) >= 2
        await ws.connector._place_owed_items()
        assert ws.records.records["f"].external_record_group_id == "sd-1" and ws.records.records["f"].inherit_permissions
        assert json.loads(ws.sync_points.value("drive_places_owed")["items"]) == {}


@pytest.mark.parametrize(("before", "after"), [("one", "two"), ("sd-1", "two"), ("one", "sd-1")])
@pytest.mark.parametrize("shown_to", ["the reader", "somebody else"])
async def test_an_item_back_in_another_folder_of_its_drive_is_stored_there(
    drives: Workspace, shown_to: str, before: str, after: str,
) -> None:
    """The drive itself stands for its top, where an item is stored without a folder."""
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"] = {BOB: "organizer", **({ALICE: "reader"} if shown_to == "the reader" else {})}
    for folder in ("one", "two"):
        ws.world.folder(folder, folder, parent="sd-1", drive_id="sd-1")
    ws.world.add_item("f", "f.txt", parent=before, drive_id="sd-1")
    await ws.sync()
    assert ws.records.records["f"].parent_external_record_id == (None if before == "sd-1" else before)
    ws.world.files["f"].meta["parents"] = [after]
    row = {**ws.world._for_viewer(ws.world.files["f"], BOB), "driveId": "sd-2", "parents": ["sd-2"]}
    assert await _met(ws, ALICE, row)
    stored = ws.records.records["f"]
    assert (stored.external_record_group_id, stored.parent_external_record_id) == ("sd-1", None if after == "sd-1" else after)
    assert not await _met(ws, ALICE, row), "it is stored where it is now"


@pytest.mark.parametrize("first", [ALICE, BOB])
@pytest.mark.parametrize(("before", "after", "alice_is_shown_it"), [("sd-1", "one", True), ("one", "sd-1", True), ("sd-1", "one", False)])
async def test_an_item_that_left_its_drive_and_came_back_keeps_its_folder_from_then_on(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, before: str, after: str, alice_is_shown_it: bool, first: str,
) -> None:
    """Both read a list of the other drive that is older than the way back. Drive names the item's one folder to Bob, and
    to Alice that folder or none."""
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"][BOB] = "organizer"
    ws.world.folder("one", "one", parent="sd-1", drive_id="sd-1")
    ws.world.add_item("f", "f.txt", parent=before, drive_id="sd-1")
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2")
    old = {email: ws.world._for_viewer(ws.world.files["f"], email) for email in (ALICE, BOB)}
    _to(ws, "f", after, "sd-1")
    shown = ws.world._for_viewer
    if not alice_is_shown_it:
        monkeypatch.setattr(ws.world, "_for_viewer", lambda state, email: {
            **shown(state, email), **({"parents": []} if (state.meta["id"], email) == ("f", ALICE) else {})})
    for email in (first, BOB if first == ALICE else ALICE):
        await _met(ws, email, old[email])
    await ws.sync()

    def stored() -> tuple:
        record = ws.records.records["f"]
        return (record.external_record_group_id, record.parent_external_record_id, record.inherit_permissions, ws.grants("f"))

    settled = stored()
    assert settled[:3] == ("sd-1", None if after == "sd-1" else after, True)
    written, asked, check, place = [], [], ws.records._check_write, type(ws.connector)._stored_item_as_it_is_now

    async def asks(self: object, record: Record, *args: object, **kwargs: object) -> dict | None:
        asked.append(record.external_record_id)
        return await place(self, record, *args, **kwargs)

    monkeypatch.setattr(ws.records, "_check_write", lambda item: (written.append(item), check(item))[1])
    monkeypatch.setattr(type(ws.connector), "_stored_item_as_it_is_now", asks)
    await ws.sync()
    assert "f" not in written and stored() == settled
    await _full_sync(ws)
    assert stored() == settled and "f" not in asked
    assert "f" not in json.loads((ws.sync_points.value("drive_places_owed") or {}).get("items") or "{}")


async def test_a_moved_item_stays_out_of_its_old_drive_while_that_drives_people_give_no_answer(drives: Workspace) -> None:
    """Bob belongs to the old drive alone. Alice, of the new one, is not shown the item by id at first."""
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"] = {BOB: "organizer"}
    ws.world.drives["sd-2"]["members"] = {ALICE: "reader"}
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2")
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == BOB)
    ws.http.fail("GET", "/drive/v3/files/f", 404, "notFound", when=lambda r: r.identity == ALICE)
    for run in range(4):
        if run == 2:
            ws.http.clear_faults()
        await ws.sync()
        assert ws.records.records["f"].external_record_group_id == "sd-2" and BOB not in _people(ws, "f")
        assert run or not ws.records.records["f"].inherit_permissions
    assert ws.records.records["f"].inherit_permissions


async def test_the_others_are_asked_when_the_question_about_the_reader_has_no_answer(drives: Workspace) -> None:
    """Dave, who owns the file, is not synced, so nobody reads its sharing. Alice meets it, without a grant of her own."""
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)
    ws.world.folder("dave", "Dave's", parent="root-dave", owner=DAVE)
    ws.world.add_item("f", "f.txt", parent="dave", owner=DAVE, perms=[reader(CAROL)])
    ws.world.files["f"].perm_access = "sharers"
    await ws.sync()
    assert CAROL in _people(ws, "f")
    ws.world.files["f"].perms[:] = []
    ws.world.share("f", reader(ALICE))
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == ALICE)
    await ws.sync()
    assert not {ALICE, CAROL} & _people(ws, "f")
    ws.http.clear_faults()
    await ws.sync()
    assert ALICE in _people(ws, "f") and CAROL not in _people(ws, "f"), "she is asked again"


@pytest.mark.parametrize("to", ["another shared drive", "a My Drive"])
async def test_a_move_in_the_run_that_read_the_item_before_is_asked_about_again(drives: Workspace, to: str) -> None:
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"][ALICE] = "organizer"
    ws.world.folder("place", "Place", parent="sd-1", drive_id="sd-1")
    ws.world.add_item("f", "f.txt", parent="place", drive_id="sd-1", perms=[reader(CAROL)])
    await ws.sync()
    assert CAROL in _people(ws, "f") and ws.records.records["f"].inherit_permissions
    moved = []

    def as_it_moves(request: ApiRequest) -> object:
        """It moves in the run, when the place it goes to is about to be listed."""
        there = request.query.get("driveId") == "sd-2" if to == "another shared drive" else (
            request.identity == BOB and not request.query.get("driveId"))
        if there and not moved:
            moved.append("f" in (ws.connector._notes.sharing_read if ws.connector else ()))
            _to(ws, "f", *(("sd-2", "sd-2") if to == "another shared drive" else ("private", None)), perms=[])
            ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
        return ws.world._files_list(request)

    ws.http.route("GET", "/drive/v3/files", as_it_moves)
    await _full_sync(ws)
    assert moved == [True]  # its sharing was read in this run, while it was still there
    for _ in range(3):
        assert CAROL not in _people(ws, "f") and ws.records.records["f"].external_record_group_id != "sd-1"
        await ws.sync()


@pytest.mark.parametrize("role", ["reader", "writer"])  # a writer can read the sharing, a reader cannot
async def test_an_item_stored_in_no_drive_is_asked_about_where_it_moves_to_within_a_run(drives: Workspace, role: str) -> None:
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)  # its owner, who is not synced
    ws.world.folder("dave", "Dave's", parent="root-dave", owner=DAVE)
    share = {"type": "user", "role": role, "emailAddress": ALICE}
    ws.world.add_item("f", "f.txt", parent="dave", owner=DAVE, perms=[share, reader(CAROL)])
    await ws.sync()
    assert CAROL in _people(ws, "f") and ws.records.records["f"].external_record_group_id is None
    moved = []

    def as_it_moves(request: ApiRequest) -> object:
        if request.query.get("driveId") == "sd-2" and not moved:
            moved.append(True)
            _to(ws, "f", "sd-2", "sd-2", perms=[])
        return ws.world._files_list(request)

    ws.http.route("GET", "/drive/v3/files", as_it_moves)
    for run in (_full_sync, Workspace.sync, _full_sync):
        await run(ws)
        assert moved and CAROL not in _people(ws, "f")


async def test_a_check_owed_after_the_sharing_was_read_elsewhere_in_the_run_is_still_made(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    ws.world.drives["sd-1"]["members"][ALICE] = "organizer"
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1", perms=[reader(CAROL)])
    await ws.sync()
    moved = []

    def as_it_moves(request: ApiRequest) -> object:
        if request.query.get("driveId") == "sd-2" and not moved:
            moved.append(True)
            _to(ws, "f", "sd-2", "sd-2", perms=[])
            ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == CAROL)
        return ws.world._files_list(request)

    ws.http.route("GET", "/drive/v3/files", as_it_moves)
    await _full_sync(ws)
    assert moved and CAROL in _people(ws, "f") and ws.records.records["f"].external_record_group_id == "sd-2"
    ws.http.clear_faults()
    await ws.sync()
    assert CAROL not in _people(ws, "f")


@pytest.mark.parametrize("access", ["copied", "copied, limited until a full sync", "not copied"])
async def test_a_move_counts_as_settled_only_when_its_holders_were_asked(drives: Workspace, access: str) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    assert CAROL in _people(ws, "f")
    if access == "not copied":
        ws.records.skips_permission_writes = AsyncMock(return_value=True)
    elif access != "copied":
        ws.records.access_limit = "CREATOR"
    _to(ws, "f", "sd-2", "sd-2", perms=[])
    ws.http.requests.clear()
    await _full_sync(ws)
    asked = [r for r in ws.http.requests if r.identity == CAROL and r.path.endswith("/files/f")]
    settled = ws.records.records["f"].id in ws.records.settled_records
    if access == "not copied":  # the processor keeps what is stored, whatever it is handed
        assert not asked and not settled
    else:
        assert asked and settled and CAROL not in _people(ws, "f")


@pytest.fixture(params=["a listed drive", "a drive of others"])
def new_drive(request: pytest.FixtureRequest, drives: Workspace) -> str:
    """The drive an item comes to. One that is not ours to list files its items under no group."""
    if request.param == "a listed drive":
        return "sd-2"
    drives.world.add_drive("sd-x", "Theirs", {PARTNER: "organizer"})
    drives.world.drives["sd-x"]["foreign"] = True
    return "sd-x"


async def test_a_check_owed_stands_when_the_sharing_was_read_before_the_move(drives: Workspace, new_drive: str) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(ALICE), reader(CAROL)])
    await ws.sync()
    moved = []

    def as_it_moves(request: ApiRequest) -> object:
        if request.identity == ALICE and "f" in ws.connector._notes.sharing_read and not moved:
            moved.append(True)
            _to(ws, "f", new_drive, new_drive, perms=[reader(ALICE)])
            ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
            ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == CAROL)
        return ws.world._files_list(request)

    ws.http.route("GET", "/drive/v3/files", as_it_moves)
    await _full_sync(ws)
    assert moved and CAROL in _people(ws, "f")
    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
    await ws.sync()
    assert ALICE in _people(ws, "f") and CAROL not in _people(ws, "f")


@THEN
async def test_a_check_owed_goes_when_the_sharing_is_read_after_the_move(drives: Workspace, new_drive: str, then: str) -> None:
    ws = drives  # noqa: F811
    writer = {"type": "user", "role": "writer", "emailAddress": ALICE}
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[writer, reader(CAROL)])
    await ws.sync()
    ws.world.files["f"].perms[:] = [writer, reader(PARTNER)]  # before the move, so Carol's own feed says nothing of it
    _to(ws, "f", new_drive, new_drive)
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == CAROL)
    await ws.sync()
    assert CAROL in _people(ws, "f")
    ws.http.clear_faults()
    ws.world.rename("f", "g.txt")
    for run in (then, "sync", "sync"):
        await _run(ws, run)
        assert PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")


async def test_a_check_owed_stands_for_an_item_that_left_and_came_back_within_a_run(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    ws.world.add_user(ZOE)
    ws.records.active_users.append(User(id="u-zoe", email=ZOE, is_active=True))
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(ALICE), reader(ZOE), reader(CAROL)])
    await ws.sync()
    steps = []

    def as_it_moves(request: ApiRequest) -> object:
        if request.identity == ALICE and not steps and "f" in ws.connector._notes.sharing_read:
            steps.append("left")
            _to(ws, "f", "sd-2", "sd-2")
            ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
            ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == CAROL)
        if request.identity == ZOE and steps == ["left"]:
            steps.append("came back")
            assert ws.records.records["f"].external_record_group_id == "sd-2"
            ws.world.files["f"].perms[:] = [reader(ALICE), reader(ZOE)]
            _to(ws, "f", "private", None)
        return ws.world._files_list(request)

    ws.http.route("GET", "/drive/v3/files", as_it_moves)
    await _full_sync(ws)
    assert steps == ["left", "came back"] and CAROL in _people(ws, "f")
    assert ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["items"], "she has not answered"
    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
    await ws.sync()
    assert {ALICE, ZOE} <= _people(ws, "f") and CAROL not in _people(ws, "f")


@pytest.mark.parametrize("to", ["a shared drive", "a My Drive"])
async def test_a_check_owed_goes_when_the_sharing_is_read_in_both_places_within_a_run(drives: Workspace, to: str) -> None:
    ws = drives  # noqa: F811
    # Alice is read before Bob, so she reads its sharing where it was and he where it is.
    if to == "a shared drive":
        ws.world.add_drive("sd-3", "Three", {BOB: "organizer"})
        ws.world.folder("home", "Home", parent="root-alice", owner=ALICE)
        ws.world.add_item("f", "f.txt", parent="home", owner=ALICE, perms=[reader(CAROL)])
    else:
        ws.world.add_drive("sd-3", "Three", {ALICE: "organizer"})
        ws.world.add_item("f", "f.txt", parent="sd-3", drive_id="sd-3", perms=[reader(CAROL)])
    await ws.sync()
    moved = []

    def as_it_moves(request: ApiRequest) -> object:
        if request.identity == BOB and not moved and "f" in ws.connector._notes.sharing_read:
            moved.append(True)
            _to(ws, "f", *(("sd-3", "sd-3") if to == "a shared drive" else ("private", None)), perms=[reader(PARTNER)])
        return ws.world._files_list(request)

    ws.http.route("GET", "/drive/v3/files", as_it_moves)
    await ws.connector._park_holder_recheck("f", None, changed_drive=True)
    await _full_sync(ws)
    assert moved and PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")
    await ws.sync()
    assert PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")


async def test_a_reindex_beside_a_sync_does_not_make_an_old_list_count_for_the_new_place(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """f's list is read in this sync, f moves, a re-index begins, and nobody can read the list where f is now."""
    ws = drives  # noqa: F811
    ws.world.add_drive("sd-3", "Three", {BOB: "reader"})
    ws.world.folder("home", "Home", parent="root-alice", owner=ALICE)
    ws.world.add_item("f", "f.txt", parent="home", owner=ALICE, perms=[reader(CAROL)])
    await ws.sync()
    connector, moved, reindexed = type(ws.connector), [], []
    folder_is_unknown = connector._folder_is_unknown

    def as_it_moves(request: ApiRequest) -> object:
        if request.identity == BOB and not moved and "f" in ws.connector._notes.sharing_read:
            moved.append(True)
            _to(ws, "f", "sd-3", "sd-3", perms=[])
        return ws.world._files_list(request)

    async def reindex_first(self: object, metadata: dict, *args: object) -> bool:
        if metadata["id"] == "f" and moved and not reindexed:
            reindexed.append(True)
            await asyncio.create_task(self.reindex_records([]))
        return await folder_is_unknown(self, metadata, *args)

    ws.http.route("GET", "/drive/v3/files", as_it_moves)
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == CAROL)
    monkeypatch.setattr(connector, "_folder_is_unknown", reindex_first)
    await _full_sync(ws)
    assert reindexed and ws.records.records["f"].external_record_group_id == "sd-3"
    assert CAROL in _people(ws, "f") and _owed(ws)
    ws.http.clear_faults()
    await ws.sync()
    assert CAROL not in _people(ws, "f") and not _owed(ws)


async def test_a_reindex_keeps_its_own_notes_of_what_it_reads(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    await ws.sync()
    notes = ws.connector._notes
    notes.sharing_not_stored["f"] = "sd-2"
    seen = []

    async def look(_org_id: str, _record: Record) -> None:
        seen.append((ws.connector._notes, ws.connector._notes.access_written, dict(ws.connector._notes.sharing_not_stored)))

    ws.connector._check_and_fetch_updated_record = look
    with contextlib.suppress(NotImplementedError):  # the publishing of what did not change
        await ws.connector.reindex_records([Mock(id="r")])
    assert seen and seen[0][0] is not notes and seen[0][1:] == (True, {})
    assert ws.connector._notes is notes and notes.sharing_not_stored == {"f": "sd-2"}


async def test_checks_owed_at_the_same_time_are_all_kept(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = drives  # noqa: F811
    await ws.sync()
    point = ws.connector.drive_delta_sync_point
    read = point.read_sync_point

    async def slowly(key: str) -> dict:
        stored = await read(key)
        await asyncio.sleep(0)
        return stored

    monkeypatch.setattr(point, "read_sync_point", slowly)
    await asyncio.gather(*(ws.connector._park_holder_recheck(f"f{i}", None, changed_drive=True) for i in range(5)))
    owed = ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["items"]
    assert owed == [f"f{i}::moved" for i in range(5)]


async def test_a_check_owed_while_the_others_are_asked_again_is_kept(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = drives  # noqa: F811
    await ws.sync()
    await ws.connector._park_holder_recheck("answered", None, changed_drive=True)
    await ws.connector._park_holder_recheck("not-answered", None, changed_drive=True)
    lookup = ws.records.get_record_by_external_id

    async def another_comes(connector_id: str, external_record_id: str) -> object:
        await ws.connector._park_holder_recheck("new", None, changed_drive=True)
        if external_record_id == "not-answered":
            raise RuntimeError("no answer")
        return await lookup(connector_id=connector_id, external_record_id=external_record_id)

    monkeypatch.setattr(ws.records, "get_record_by_external_id", another_comes)
    await ws.connector._recheck_parked_holders()
    owed = ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["items"]
    assert owed == ["new::moved", "not-answered::moved"]


@pytest.mark.parametrize("answer", ["never comes", "comes in the third run"])
@pytest.mark.parametrize("second", [("=1=",), ("=2=",), (f"=1={DAVE}",), (f"=0={ZOE}",), ("=1=", f"=0={ZOE}")], ids="+".join)
@pytest.mark.parametrize("first", ["", ALICE])
async def test_an_answer_that_may_never_come_is_waited_for_as_long_when_the_item_is_listed_twice(
    drives: Workspace, first: str, second: tuple[str, ...], answer: str,
) -> None:
    """Dave opens the file, and Drive refuses to say so, or whether Zoe does. It is on the list as just moved and as waited
    for before, for all its people or for one of them."""
    ws = drives  # noqa: F811
    for email in (DAVE, ZOE):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB)
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(DAVE)])
    for change in ws.world.log:
        change.affected.discard(DAVE)
    ws.http.fail("GET", "/drive/v3/files/f", 403, "domainPolicy", when=lambda r: r.identity in (DAVE, ZOE))
    await ws.connector._park_holder_recheck("f", first, changed_drive=True, groups=[TEAM])
    for entry in second:
        await ws.connector._park_holder_recheck("f", entry, changed_drive=True)
    assert set(_owed(ws)) == {f"f:{entry}:moved" for entry in (first, *second)}
    runs = 0
    while _owed(ws) and runs <= 2 * MAX_HELD_RUNS:
        runs += 1
        if runs == 3 and answer != "never comes":
            ws.http.clear_faults()
        await ws.sync()
    assert runs == (MAX_HELD_RUNS if answer == "never comes" else 3)
    assert (DAVE in _people(ws, "f")) == (answer != "never comes") and not {CAROL, ZOE} & _people(ws, "f")


async def test_a_check_listed_anew_for_a_group_that_goes_stays_though_it_was_answered_before(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dave opens the file, and his answer is missing in the first run. Another group comes back to the file after the check for
    all, and goes in the check for Zoe alone, so the next run asks its people."""
    ws, other = drives, "other@example.com"  # noqa: F811
    for email in (DAVE, ZOE):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    ws.world.add_group(TEAM, [DAVE])
    ws.world.add_group(other, [CAROL, DAVE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB)
    await ws.sync()
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(DAVE)])
    for change in ws.world.log:
        change.affected.discard(DAVE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files/f", 403, "domainPolicy", when=lambda r: r.identity in (DAVE, ZOE))
    await ws.connector._park_holder_recheck("f", "", changed_drive=True, groups=[TEAM])
    await ws.connector._park_holder_recheck("f", f"=0={ZOE}", changed_drive=True)
    settle = type(ws.connector)._settle_moved_item

    async def with_other(self: object, record: Record, **kwargs: object) -> None:
        if kwargs.get("owed_to"):
            ws.records.permissions["f"].append(
                Permission(external_id=other, email=other, type=PermissionType.READ, entity_type=EntityType.GROUP))
        await settle(self, record, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(type(ws.connector), "_settle_moved_item", with_other)
        await ws.sync()
    assert other not in _groups(ws, "f") and "f::moved" in _owed(ws)
    ws.http.clear_faults()
    await ws.sync()
    assert DAVE in _people(ws, "f") and CAROL not in _people(ws, "f") and not _owed(ws)


@pytest.mark.parametrize("later", ["it is written", "it fails again"])
@pytest.mark.parametrize("met_by", ["", BOB])
async def test_a_grant_that_could_not_be_written_stays_owed_beside_the_check_of_its_item(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, met_by: str, later: str,
) -> None:
    """Dave, of a group that went, is listed for his grant as well. Bob's sorts after that one, the check for all before it.
    Dana's answer is missing, so what is found is written at once."""
    ws = drives  # noqa: F811
    for email in (DANA, DAVE):
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    ws.world.add_group(TEAM, [DAVE])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(DANA)])
    await ws.sync()
    ws.world.files["f"].perms[:] = [reader(DAVE)]
    connector = ws.connector
    await connector._park_holder_recheck("f", met_by, changed_drive=True, groups=[TEAM])
    await connector._park_holder_recheck("f", f"=0={DAVE}", changed_drive=True)
    connector._sync_notes = _ItemNotes()  # a later run, in which nobody read the file's list
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DANA)
    tries, write = [], ws.records.add_permission_to_record

    async def fails(*args: object, **kwargs: object) -> None:
        tries.append(args)
        if len(tries) == 1 or later == "it fails again":
            raise RuntimeError("database unavailable")
        await write(*args, **kwargs)

    monkeypatch.setattr(ws.records, "add_permission_to_record", fails)
    await connector._recheck_parked_holders()
    assert len(tries) == 2 and (DAVE in _people(ws, "f")) == (later == "it is written")
    assert [x for x in _owed(ws) if "=" in x] == [f"f:=0={DAVE}:moved"]  # asked once more, and not counted: Dana's answer was missing there too


@pytest.mark.parametrize("failed_runs", [0, 2])
async def test_who_is_refused_after_their_owed_grant_was_given_in_the_same_run_is_asked_again(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, failed_runs: int,
) -> None:
    """Dave's entry comes before the check that leaves out Bob, which waits for the list of a group that went. Dave opens the
    file when he is asked first, and is refused for a reason not known from then on."""
    ws = drives  # noqa: F811
    await _own_grants_about_to_go(ws, monkeypatch, "its list fails")
    connector = ws.connector
    ws.records.permissions["f"] = [p for p in ws.records.permissions["f"] if p.email != DAVE]
    await connector._change_owed_checks(answered=set(_owed(ws)), owed={"f:bob@example.com:moved", f"f:={failed_runs}={DAVE}:moved"})
    await connector._park_holder_recheck("f", BOB, changed_drive=True, groups=[TEAM])
    connector._group_people.clear()
    connector._group_members_cache.clear()
    connector._sync_notes = _ItemNotes()  # a later run, in which nobody read the file's list
    asked: list[ApiRequest] = []

    def not_the_first(request: ApiRequest) -> bool:
        if request.identity == DAVE:
            asked.append(request)
        return request.identity == DAVE and len(asked) > 1

    ws.http.clear_faults()
    ws.http.fail("GET", LOST_LIST, 500, "backendError")
    ws.http.fail("GET", "/drive/v3/files/f", 403, "somethingNew", when=not_the_first)
    await connector._recheck_parked_holders()
    assert len(asked) > 1 and [x for x in _owed(ws) if "=" in x] == [f"f:=0={DAVE}:moved"]
    ws.http.clear_faults()
    await ws.sync()
    assert DAVE in _people(ws, "f") and not {CAROL, ZOE} & _people(ws, "f")


async def test_who_is_refused_while_the_grant_that_was_to_go_is_still_stored_is_asked_in_more_than_one_run(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list of the lost group fails and nothing can be taken off the file; from the next run on only Dave is refused."""
    ws = drives  # noqa: F811
    await _own_grants_about_to_go(ws, monkeypatch, "its list fails")
    with monkeypatch.context() as patched:
        for write in ("replace_record_grants", "delete_permission_from_record"):
            patched.setattr(ws.records, write, AsyncMock(side_effect=RuntimeError("database unavailable")))
        await ws.sync()
    assert DAVE in _people(ws, "f")
    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/files/f", 403, "somethingNew", when=lambda r: r.identity == DAVE)
    for run in range(1, MAX_HELD_RUNS):
        await ws.sync()
        assert _owed(ws) == [f"f:={run}={DAVE}:moved"] and not {CAROL, DAVE, ZOE} & _people(ws, "f")
    ws.http.clear_faults()
    await ws.sync()
    assert DAVE in _people(ws, "f") and not {CAROL, ZOE} & _people(ws, "f") and not _owed(ws)


@pytest.mark.parametrize("refusals", [1, 2])
@pytest.mark.parametrize("whose", [DAVE, BOB])
async def test_runs_in_which_google_gives_no_answer_yet_do_not_count_for_who_was_refused(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, whose: str, refusals: int,
) -> None:
    """Dave is refused for a reason not known. Then ``whose`` answer fails for longer than a refusal is waited for;
    while it is Bob's, Dave is still refused."""
    ws = drives  # noqa: F811
    await _own_grants_about_to_go(ws, monkeypatch, "its list fails")
    await ws.sync()

    def refuse_dave() -> None:
        ws.http.clear_faults()
        ws.http.fail("GET", "/drive/v3/files/f", 403, "somethingNew", when=lambda r: r.identity == DAVE)

    if refusals == 2:
        refuse_dave()
        await ws.sync()
    lists = []
    for run in range(MAX_HELD_RUNS + 2):
        status, reason = [(500, "backendError"), (429, "rateLimitExceeded"), (403, "userRateLimitExceeded")][run % 3]
        refuse_dave()
        if whose == DAVE:
            ws.http.clear_faults()
        ws.http.fail("GET", "/drive/v3/files/f", status, reason, when=lambda r: r.identity == whose)
        await ws.sync()
        lists.append([x for x in _owed(ws) if "=" in x])
    if refusals == 2:
        refuse_dave()
        await ws.sync()
        lists.append([x for x in _owed(ws) if "=" in x])
    ws.http.clear_faults()
    await ws.sync()
    assert DAVE in _people(ws, "f") and not {CAROL, ZOE} & _people(ws, "f") and not _owed(ws)
    assert lists == [[f"f:={run}={DAVE}:moved"] for run in (*[refusals - 1] * (MAX_HELD_RUNS + 2), *[refusals] * (refusals - 1))]


@pytest.mark.parametrize("later", ["refused again", "no answer yet"])
async def test_who_is_waited_for_already_is_not_listed_a_second_time(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, later: str,
) -> None:
    """Dave holds the file again and is refused in the check for all, which comes before his own entry."""
    ws = drives  # noqa: F811
    await _own_grants_about_to_go(ws, monkeypatch, "its list fails")
    connector = ws.connector
    await connector._change_owed_checks(answered=set(_owed(ws)), owed={"f::moved", f"f:=3={DAVE}:moved"})
    await connector._park_holder_recheck("f", None, changed_drive=True, groups=[TEAM])
    connector._group_people.clear()
    connector._group_members_cache.clear()
    connector._sync_notes = _ItemNotes()  # a later run, in which nobody read the file's list
    asked: list[ApiRequest] = []

    def not_the_first(request: ApiRequest) -> bool:
        if request.identity == DAVE:
            asked.append(request)
        return request.identity == DAVE and len(asked) > 1

    ws.http.clear_faults()
    ws.http.fail("GET", LOST_LIST, 500, "backendError")
    if later == "no answer yet":
        ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=not_the_first)
    ws.http.fail("GET", "/drive/v3/files/f", 403, "somethingNew", when=lambda r: r.identity == DAVE)
    await connector._recheck_parked_holders()
    assert DAVE not in _people(ws, "f")
    assert [x for x in _owed(ws) if "=" in x] == [f"f:={4 if later == 'refused again' else 3}={DAVE}:moved"]


async def _moved_with_a_check_owed(ws: Workspace, perms: list) -> None:  # noqa: F811
    """f is in sd-2, where Alice can read its sharing from the next run on; Carol's check has no answer yet."""
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    ws.world.files["f"].perms[:] = perms  # before the move, so Carol's own feed says nothing of it
    _to(ws, "f", "sd-2", "sd-2")
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == CAROL)
    await ws.sync()
    assert CAROL in _people(ws, "f") and _owed(ws)
    ws.world.drives["sd-2"]["members"][ALICE] = "organizer"
    ws.world.rename("f", "g.txt")


def _owed(ws: Workspace) -> list[str]:  # noqa: F811
    return (ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY) or {}).get("items") or []


@pytest.mark.parametrize("later", ["its sharing is read", "nobody can read its sharing"])
@pytest.mark.parametrize("fails", ["the write", "the write of its people", "a step before it", "the write of another", "the sync is stopped"])
async def test_a_check_owed_stands_when_the_list_that_was_read_is_not_stored(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, fails: str, later: str,
) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("other", "other.txt", parent="sd-2", drive_id="sd-2")
    await _moved_with_a_check_owed(ws, [reader(PARTNER)])
    ws.world.rename("other", "other 2.txt")
    with monkeypatch.context() as failing:
        if fails in ("the write", "the write of another"):
            ws.records.fail_writes_for.add("f" if fails == "the write" else "other")
        elif fails == "a step before it":
            failing.setattr(google_drive_workspace, "item_inherits_parent", Mock(side_effect=RuntimeError("no answer")))
        else:
            error = asyncio.CancelledError if fails == "the sync is stopped" else RuntimeError
            failing.setattr(ws.records, "on_updated_record_permissions", AsyncMock(side_effect=error))
        try:
            await ws.sync()
        except asyncio.CancelledError:
            assert fails == "the sync is stopped"
    if fails == "the write of another":
        assert CAROL not in _people(ws, "f") or _owed(ws)
    else:
        # The list goes in before the place; what is stored later in the run can still fail, so the check stands.
        assert (CAROL in _people(ws, "f")) == (fails in ("the write", "a step before it")) and _owed(ws)
    ws.records.fail_writes_for.clear()
    ws.http.clear_faults()
    if later == "nobody can read its sharing":
        ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
    for _ in range(3):
        await ws.sync()
        assert CAROL not in _people(ws, "f") and not _owed(ws)
        assert PARTNER in _people(ws, "f") or later == "nobody can read its sharing"


async def test_who_cannot_open_it_goes_while_the_list_that_was_read_can_never_be_stored(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    await _moved_with_a_check_owed(ws, [reader(PARTNER)])
    ws.http.clear_faults()
    ws.records.fail_writes_for.add("f")
    for _ in range(3):
        await ws.sync()
        assert ws.incomplete and CAROL not in _people(ws, "f") and _owed(ws)
    ws.records.fail_writes_for.clear()
    await ws.sync()
    assert PARTNER in _people(ws, "f") and not _owed(ws)


async def test_a_list_read_that_names_whom_the_item_already_has_settles_the_check(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    await _moved_with_a_check_owed(ws, [reader(CAROL)])
    await ws.sync()
    assert CAROL in _people(ws, "f") and not _owed(ws) and not ws.incomplete


@pytest.mark.parametrize("moves", [False, True], ids=["it stays", "it moves again"])
async def test_another_reader_meets_the_item_while_its_list_waits_to_be_stored(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, moves: bool,
) -> None:
    ws = drives  # noqa: F811
    await _moved_with_a_check_owed(ws, [reader(PARTNER)])
    store, met = ws.records.on_updated_record_permissions, []

    async def met_first(record: Record, permissions: list) -> None:
        if record.external_record_id == "f" and not met:
            met.append(moves)
            if moves:
                _to(ws, "f", "sd-1", "sd-1")
            source = ws.connector._holder_sources[BOB]
            metadata = await source.files_get(
                fileId="f", supportsAllDrives=True, fields=google_drive_workspace.DRIVE_WORKSPACE_FILE_GET_FIELDS)
            drive_id = metadata["driveId"]
            assert await ws.connector._process_drive_item(
                metadata, "", BOB, drive_id, is_shared_drive=True, drive_data_source=source)
        await store(record, permissions)

    with monkeypatch.context() as meeting:
        meeting.setattr(ws.records, "on_updated_record_permissions", met_first)
        await ws.sync()
    assert met and ("f" in ws.connector._notes.sharing_read) != moves and CAROL not in _people(ws, "f")
    ws.http.clear_faults()
    for _ in range(3):
        await ws.sync()
        assert CAROL not in _people(ws, "f") and not _owed(ws)
        assert PARTNER in _people(ws, "f") or moves


@pytest.mark.parametrize("saved", [True, False])
async def test_the_list_of_a_new_item_counts_only_when_the_item_was_saved(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, saved: bool,
) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    if not saved:  # rejected by the store: the call returns, without it
        monkeypatch.setattr(ws.records, "on_new_records", AsyncMock(return_value=[]))
    await ws.sync()
    assert ("f" in ws.connector._notes.sharing_read) == saved


async def test_of_the_records_handed_over_those_the_store_answers_for_count_by_their_drive_id(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    for item in ("f", "rejected"):
        ws.world.add_item(item, f"{item}.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    connector, stored = ws.connector, ws.records.records["f"]  # already stored, as it is: the store answers with it too
    connector._notes.sharing_read, connector._notes.sharing_not_stored = set(), {"f": "sd-1", "rejected": "sd-1"}
    monkeypatch.setattr(ws.records, "on_new_records", AsyncMock(return_value=[stored]))
    await connector._store_new_records([(stored.model_copy(), []), (ws.records.records["rejected"], [])])
    assert connector._notes.sharing_read == {"f"} and connector._notes.sharing_not_stored == {"rejected": "sd-1"}
    assert connector._notes.asked_in["f"] == "sd-1"


@pytest.mark.parametrize("was", ["in a My Drive", "in a shared drive", "in no drive"])
@pytest.mark.parametrize("fails", ["the new list", "the new place", "the sync is stopped"])
async def test_a_move_met_with_a_readable_list_leaves_no_grant_of_the_old_place_when_a_write_fails(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, fails: str, was: str,
) -> None:
    """The move and its new sharing are read in one run, so no check was owed before; later nobody can read the sharing."""
    ws = drives  # noqa: F811
    ws.world.add_group(TEAM, [CAROL])
    ws.world.drives["sd-2"]["members"][ALICE] = "organizer"
    team = {"type": "group", "role": "reader", "emailAddress": TEAM}
    if was == "in a shared drive":
        ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1", perms=[team])
        ws.world.drives["sd-1"]["members"][ALICE] = "organizer"
    elif was == "in no drive":
        ws.world.add_user(DAVE)  # its owner, who is not synced
        ws.world.folder("dave", "Dave's", parent="root-dave", owner=DAVE)
        ws.world.add_item("f", "f.txt", parent="dave", owner=DAVE, perms=[team])
    else:
        ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[team])
    await ws.sync()
    assert _groups(ws, "f")
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(PARTNER)])
    name = "on_record_metadata_update" if fails == "the new place" else "on_updated_record_permissions"
    error = asyncio.CancelledError if fails == "the sync is stopped" else RuntimeError
    with monkeypatch.context() as failing:
        failing.setattr(ws.records, name, AsyncMock(side_effect=error))
        try:
            await ws.sync()
        except asyncio.CancelledError:
            assert fails == "the sync is stopped"
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
    for step in ("sync", "full sync", "sync"):
        await _run(ws, step)
        assert ws.records.records["f"].external_record_group_id == "sd-2"
        assert not _groups(ws, "f") and CAROL not in _people(ws, "f")


async def test_between_the_new_list_and_the_new_place_nobody_has_more_than_the_two_give(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1", perms=[reader(CAROL)])
    for drive in ("sd-1", "sd-2"):
        ws.world.drives[drive]["members"][ALICE] = "organizer"
    await ws.sync()
    before = ws.records.records["f"]
    assert before.inherit_permissions and CAROL in _people(ws, "f")  # who reads sd-1 has it through the drive
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(PARTNER)])
    with monkeypatch.context() as failing:
        failing.setattr(ws.records, "on_record_metadata_update", AsyncMock(side_effect=asyncio.CancelledError))
        with contextlib.suppress(asyncio.CancelledError):
            await ws.sync()
    assert ws.records.records["f"] is before and before.external_record_group_id == "sd-1" and before.inherit_permissions
    assert PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")
    await ws.sync()
    assert ws.records.records["f"].external_record_group_id == "sd-2"
    assert PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")


async def test_the_new_place_is_not_stored_when_the_new_list_could_not_be(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    ws.world.drives["sd-2"]["members"][ALICE] = "organizer"
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    place = ws.records.records["f"].external_record_group_id
    ws.world.files["f"].perms[:] = [reader(PARTNER)]  # before the move, so Carol's own feed says nothing of it
    _to(ws, "f", "sd-2", "sd-2")
    # Alice reads the list; who can't read it stores the place, but owes or settles the check first.
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != ALICE)
    with monkeypatch.context() as failing:
        failing.setattr(ws.records, "replace_record_grants", AsyncMock(side_effect=RuntimeError))
        await ws.sync()
    assert ws.incomplete and ws.records.records["f"].external_record_group_id == place
    ws.http.clear_faults()
    await ws.sync()
    assert ws.records.records["f"].external_record_group_id == "sd-2"
    assert PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")


async def test_a_list_that_cannot_be_read_is_never_stored_as_an_empty_one(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    replaced = AsyncMock(side_effect=ws.records.replace_record_grants)
    monkeypatch.setattr(ws.records, "replace_record_grants", replaced)
    _to(ws, "f", "sd-2", "sd-2")
    await ws.sync()
    assert CAROL in _people(ws, "f") and ws.records.records["f"].external_record_group_id == "sd-2"
    assert not [c for c in replaced.await_args_list if c.args[0].external_record_id == "f" and not c.args[1]]


@pytest.mark.parametrize("how", ["a sync that stops before the checks are made again", "a re-index", "taking it off fails"])
async def test_a_check_owed_leaves_the_list_as_soon_as_the_new_list_is_stored(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    ws = drives  # noqa: F811
    await _moved_with_a_check_owed(ws, [reader(PARTNER)])
    connector = type(ws.connector)
    if how == "a re-index":
        with contextlib.suppress(NotImplementedError):  # the publishing of what did not change
            await ws.connector.reindex_records([ws.records.records["f"]])
        assert not _owed(ws)
    else:
        with monkeypatch.context() as stopped:
            stopped.setattr(connector, "_recheck_parked_holders", AsyncMock(side_effect=asyncio.CancelledError))
            if how == "taking it off fails":
                change = connector._change_owed_checks

                async def not_taken_off(self: object, *, owed: set[str] | None = None, answered: set[str] | None = None) -> None:
                    if answered:
                        raise RuntimeError("no answer")
                    await change(self, owed=owed)

                stopped.setattr(connector, "_change_owed_checks", not_taken_off)
            with contextlib.suppress(asyncio.CancelledError):
                await ws.sync()
            if how == "taking it off fails":
                ws.connector._notes.sharing_not_stored["f"] = "sd-2"
                await ws.connector._note_sharing_stored({"f"})  # nor does it fail the item
        assert bool(_owed(ws)) == (how == "taking it off fails")
    assert PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")
    ws.http.clear_faults()
    if how != "taking it off fails":
        await ws.sync()
        assert PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")


@pytest.mark.parametrize("later", ["the list is stored", "nobody can read the list"])
@pytest.mark.parametrize("moved", [True, False], ids=["it moved", "it stayed"])
async def test_a_group_the_list_no_longer_names_goes_by_the_next_sync_when_that_list_was_not_stored(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, moved: bool, later: str,  # noqa: F811
) -> None:
    """Carol reads the list and storing it fails; Bob, who cannot read it, meets the item after her. One person in the
    group cannot be asked."""
    w, group = ws.world, {"type": "group", "role": "reader", "emailAddress": ENG}
    _folder_of_a_suspended_owner(ws)
    w.add_user(DANA)
    w.add_group(ENG, [DANA, "contractor@partner.org"])
    ws.records.active_users += [User(id=f"u-{e}", email=e, is_active=True) for e in (DANA, "contractor@partner.org")]
    w.add_drive("sd-1", "One", {CAROL: "organizer", BOB: "reader"})
    item = "f" if moved else "doc"
    if moved:
        w.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1", perms=[group])
    else:
        w.files["doc"].perms.append(group)
    await ws.sync()
    assert ENG in _people(ws, item)

    def taken_out() -> None:
        w.files[item].perms[:] = [reader(DANA)]
        w._bump(item, **({"parents": ["dir"], "driveId": None, "owners": [{"emailAddress": GONE_OWNER}]} if moved else {}))

    w._mutate(item, taken_out)
    if moved:
        w.files["f"].perm_access = "sharers"
        w.log.append(type(w.log[-1])(len(w.log) + 1, "f", "sd-1", set(w.users)))
        ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions")
        ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DANA)
        ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity == DANA)
        await ws.sync()
        assert ENG in _people(ws, "f") and _owed(ws), "Dana's answer is still missing"
        ws.http.clear_faults()

    users_to_sync, store = ws.connector._get_users_to_sync, ws.records.on_updated_record_permissions

    async def carol_first(users: list, **how: bool) -> list:
        return sorted(await users_to_sync(users, **how), key=lambda u: u.email != CAROL)

    async def fails_for_the_item(record: Record, permissions: list) -> None:
        if record.external_record_id == item:
            raise RuntimeError("database unavailable")
        await store(record, permissions)

    ws.records.access_limit = "CREATOR"
    monkeypatch.setattr(ws.connector, "_get_users_to_sync", carol_first)
    with monkeypatch.context() as failing:
        failing.setattr(ws.records, "on_updated_record_permissions", fails_for_the_item)
        if moved:
            failing.setattr(ws.records, "replace_record_grants", AsyncMock(side_effect=RuntimeError("database unavailable")))
        await _full_sync(ws)
    assert ENG in _people(ws, item), "the one who cannot be asked may be on the list that was read"
    assert ws.incomplete and (_owed(ws) if moved else True), "the check stands"
    if later == "nobody can read the list":
        ws.http.fail("GET", f"/drive/v3/files/{item}/permissions", 403, "insufficientFilePermissions")
    await ws.sync()
    if not moved and later == "nobody can read the list":
        await _full_sync(ws)  # no check is owed for it: the next full sync asks
    assert ENG not in _people(ws, item) and {BOB, DANA} <= _people(ws, item)
    assert not moved or not _owed(ws)


@pytest.mark.parametrize("held", ["their own grant", "a group"])
async def test_who_google_refuses_goes_at_once_while_another_answer_is_missing(drives: Workspace, held: str) -> None:
    """Carol is refused, Dave's answer fails. A group waits until everybody in it has answered."""
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)
    ws.records.active_users.append(User(id="u-dave", email=DAVE, is_active=True))
    ws.world.add_group(TEAM, [CAROL, DAVE])
    perms = [reader(CAROL), reader(DAVE)] if held == "their own grant" else [
        reader(CAROL), {"type": "group", "role": "reader", "emailAddress": TEAM}]
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=perms)
    await ws.sync()
    ws.world.files["f"].perms[:] = []
    _to(ws, "f", "sd-2", "sd-2", perms=[reader(DAVE)])
    ws.http.fail("GET", "/drive/v3/files/f", 403, "somethingNew", when=lambda r: r.identity == CAROL)
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == DAVE)
    for run in ("sync", "full sync", "sync"):
        await _run(ws, run)
        assert CAROL not in _people(ws, "f") and _owed(ws)
        assert DAVE in _people(ws, "f") if held == "their own grant" else _groups(ws, "f")
    ws.http.clear_faults()
    await ws.sync()
    assert DAVE in _people(ws, "f") and CAROL not in _people(ws, "f") and not _groups(ws, "f") and not _owed(ws)


async def test_who_google_refuses_stays_while_nobody_is_known_to_open_the_item(drives: Workspace) -> None:
    ws = drives  # noqa: F811
    await _moved_with_a_check_owed(ws, [])
    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/files/f", 403, "somethingNew", when=lambda r: r.identity == CAROL)
    ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity != CAROL)
    before = _people(ws, "f")
    with pytest.raises(Exception):  # noqa: B017
        await ws.connector._settle_stored_grants(ws.records.records["f"])
    assert _people(ws, "f") == before and CAROL in before


@pytest.mark.parametrize("item", ["stored before", "new to the store"])
async def test_a_list_whose_grants_are_not_written_settles_no_check(drives: Workspace, monkeypatch: pytest.MonkeyPatch, item: str) -> None:
    """Grants stop being written between the read of the list and its write."""
    ws = drives  # noqa: F811
    await _moved_with_a_check_owed(ws, [reader(PARTNER)])
    name = "on_updated_record_permissions" if item == "stored before" else "on_new_records"
    skips: list[bool] = []

    async def skipped(what: object, *_: object) -> object:
        skips.append(True)
        return [record for record, _ in what] if item == "new to the store" else None

    monkeypatch.setattr(ws.records, "skips_permission_writes", AsyncMock(side_effect=lambda _connector: bool(skips)))
    if item == "new to the store":
        connector = await ws.connector_()
        connector._notes.sharing_not_stored["f"] = "sd-2"
        monkeypatch.setattr(ws.records, name, skipped)
        await connector._store_new_records([(ws.records.records["f"], [])])
        assert "f" not in connector._notes.sharing_read
    else:
        monkeypatch.setattr(ws.records, name, skipped)
        await ws.sync()
        assert "f" not in ws.connector._notes.sharing_read
    assert skips and _owed(ws)


@pytest.mark.parametrize("stops", [True, False], ids=["grants stop being written", "grants are written"])
@pytest.mark.parametrize("later", ["nobody can read the list", "somebody can"])
@pytest.mark.parametrize("at", [
    "the list of a moved item", "the answers about a moved item", "a moved item not read yet",
    "a moved item not read yet, a re-index beside the sync",
    "the list of an item with a check owed", "the answers of a check owed",
])
async def test_a_move_is_settled_only_by_what_is_written(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, at: str, later: str, stops: bool,
) -> None:
    ws = drives  # noqa: F811
    lists = "the list" in at
    if "owed" in at:
        await _moved_with_a_check_owed(ws, [reader(PARTNER)])
        ws.http.clear_faults()
    else:
        ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
        await ws.sync()
        ws.world.files["f"].perms[:] = [reader(PARTNER)]  # before the move, so Carol's own feed says nothing of it
        _to(ws, "f", "sd-2", "sd-2")
    ws.world.drives["sd-2"]["members"][ALICE] = "organizer" if lists else "reader"
    skips: list[bool] = []
    connector = type(ws.connector)
    folder_is_unknown = connector._folder_is_unknown

    async def skipped(*_: object, **__: object) -> None:
        skips.append(True)

    async def stops_before_it_is_read(self: object, metadata: dict, *args: object) -> bool:
        if metadata["id"] == "f":
            skips.append(True)
            if "re-index" in at:
                await asyncio.create_task(self.reindex_records([]))
        return await folder_is_unknown(self, metadata, *args)

    if stops:
        with monkeypatch.context() as unlicensed:
            unlicensed.setattr(ws.records, "skips_permission_writes", AsyncMock(side_effect=lambda _connector: bool(skips)))
            if "not read yet" in at:
                unlicensed.setattr(connector, "_folder_is_unknown", stops_before_it_is_read)
            for name in ("replace_record_grants", "on_updated_record_permissions"):
                unlicensed.setattr(ws.records, name, skipped)
            await ws.sync()
            owed = _owed(ws)
            assert skips and ws.records.records["f"].external_record_group_id == "sd-2" and owed
            for run in ("sync", "full sync", "sync"):  # none of them settles it: they read no access
                await _run(ws, run)
                assert _owed(ws) == owed and CAROL in _people(ws, "f")
    else:
        await ws.sync()
        assert not _owed(ws) and CAROL not in _people(ws, "f") and (PARTNER in _people(ws, "f")) == lists
    ws.world.drives["sd-2"]["members"][ALICE] = "organizer" if later == "somebody can" else "reader"
    await ws.sync()
    await _full_sync(ws)
    assert CAROL not in _people(ws, "f") and not _owed(ws)
    assert (PARTNER in _people(ws, "f")) == (later == "somebody can" or (lists and not stops))


async def test_a_check_without_a_move_whose_answers_are_not_written_stays_owed(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    await ws.connector._park_holder_recheck("f", None)
    ws.world.files["f"].perms[:] = []
    skips: list[bool] = []

    async def skipped(*_: object, **__: object) -> None:
        skips.append(True)

    with monkeypatch.context() as unlicensed:
        unlicensed.setattr(ws.records, "skips_permission_writes", AsyncMock(side_effect=lambda _connector: bool(skips)))
        unlicensed.setattr(ws.records, "delete_permission_from_record", skipped)
        await ws.connector._recheck_parked_holders()
        assert skips and _owed(ws) == ["f:"] and CAROL in _people(ws, "f")
    await ws.connector._recheck_parked_holders()
    assert CAROL not in _people(ws, "f") and not _owed(ws)


async def test_the_people_of_a_run_are_synced_one_after_another(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    """What is noted in a run about an item (its list was read, and is stored) is noted per item, not per reader."""
    ws = drives  # noqa: F811
    connector = type(await ws.connector_())
    sync_one, running, most = connector._run_sync_with_yield, [], []

    async def counted(self: object, user: object) -> None:
        running.append(user)
        most.append(len(running))
        try:
            await sync_one(self, user)
        finally:
            running.remove(user)

    monkeypatch.setattr(connector, "_run_sync_with_yield", counted)
    await ws.sync()
    assert len(most) == 3 and max(most) == 1


@pytest.mark.parametrize("refused", ["the list", "a person", "a person after a missing answer", "a group"])
async def test_a_refused_write_of_a_reindex_ends_it_and_owes_no_check_of_a_move(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, refused: str,
) -> None:
    """The refusal says that a sync has run, whose stored sharing is newer than what the re-index asked Google. That sync
    may not have met the file: where the re-index had asked who opens it, the next run asks once more, plainly."""
    ws = drives  # noqa: F811
    ws.world.add_group(TEAM, [CAROL])
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[
        reader(ALICE), reader(CAROL), {"type": "group", "role": "reader", "emailAddress": TEAM}])
    await ws.sync()
    connector, record = ws.connector, ws.records.records["f"]
    refuse = AsyncMock(side_effect=ReindexSuperseded("a sync ran"))
    name = {"the list": "replace_record_grants", "a group": "delete_group_permission_from_record"}.get(
        refused, "delete_permission_from_record")
    monkeypatch.setattr(ws.records, name, refuse)
    if refused == "the list":
        _to(ws, "f", "sd-2", "sd-2")
        with pytest.raises(ReindexSuperseded):
            await connector.reindex_records([record])
    else:
        ws.world.files["f"].perms[:] = []
        if refused == "a person after a missing answer":
            ws.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == ALICE)
        with pytest.raises(ReindexSuperseded):
            await connector._drop_grants_of_people_who_cannot_open(record, connector._holder_sources)
    assert refuse.await_count and [e.rpartition(":")[0] for e in _owed(ws)] == (["f:"] if refused == "the list" else [])


@pytest.mark.parametrize("list_failed", [True, False], ids=["its list could not be read", "a write was refused"])
async def test_what_a_limited_item_got_from_above_goes_after_a_sync_too(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, list_failed: bool,
) -> None:
    """That it inherits nothing is known from the item itself, so a re-index is not refused this; its other removals are.
    A share that may be its own goes only when its list could not be read."""
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB)
    await ws.sync()
    refused: dict[str, bool] = {}
    for name in ("stop_inheriting_permissions", "delete_group_permission_from_record"):
        async def removes(*_a: object, _name: str = name) -> None:
            refused[_name] = removals_refused_after_a_sync.get()

        monkeypatch.setattr(ws.records, name, removes)
    monkeypatch.setattr(ws.records, "get_record_by_external_id", AsyncMock(
        side_effect=[ws.records.records["f"], RuntimeError("no answer")]))
    monkeypatch.setattr(ws.connector, "_load_audience_groups", AsyncMock())
    ws.connector._audience_groups = {"anyone"}
    failure = RuntimeError("no list") if list_failed else ReindexSuperseded("a sync ran")
    monkeypatch.setattr(ws.connector, "_pass_date_filters", Mock(side_effect=failure))
    token = removals_refused_after_a_sync.set(True)
    try:
        with pytest.raises(_ItemReadFailed if list_failed else ReindexSuperseded):
            await ws.connector._process_drive_item(
                {"id": "f", "inheritedPermissionsDisabled": True}, "u", BOB, "d", bypass_folder_filter=True, raise_on_failure=True)
        assert refused == {"stop_inheriting_permissions": False, **({"delete_group_permission_from_record": False} if list_failed else {})}
        assert removals_refused_after_a_sync.get() is True
    finally:
        removals_refused_after_a_sync.reset(token)


async def test_a_limited_folder_a_reindex_could_not_list_is_left_to_the_sync(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = drives  # noqa: F811
    ws.world.folder("dir", "Dir", parent="sd-1")
    await ws.sync()
    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    monkeypatch.setattr(ws.records, "inheritance_when_unreadable", AsyncMock(return_value=True))
    monkeypatch.setattr(ws.connector, "_queue_limited_subtree", AsyncMock(side_effect=ReindexSuperseded("a sync ran")))
    with pytest.raises(ReindexSuperseded):
        await ws.connector.reindex_records([ws.records.records["dir"]])
    assert "dir" not in ws.connector._limited_subtrees.get("sd-1", ())


@pytest.mark.parametrize("owed", ["before the run", "after its list was stored"])
async def test_a_plain_check_is_settled_by_a_list_read_after_it_came_to_be_owed(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, owed: str,
) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    connector, recheck = ws.connector, type(ws.connector)._recheck_parked_holders
    if owed == "before the run":
        await connector._change_owed_checks(owed={"f:"})
    ws.world.rename("f", "g.txt")
    asked = AsyncMock()
    monkeypatch.setattr(connector, "_drop_grants_of_people_who_cannot_open", asked)

    async def owed_late(self: object) -> None:
        assert "f" in self._notes.sharing_read
        if owed != "before the run":
            await self._change_owed_checks(owed={"f:"})
        await recheck(self)

    monkeypatch.setattr(type(connector), "_recheck_parked_holders", owed_late)
    await ws.sync()
    assert asked.await_count == (owed != "before the run") and not _owed(ws)


@pytest.mark.parametrize(("later", "owes"), [("none", True), ("one that stored its list", False), ("one that did not meet it", True)])
async def test_a_refused_reindex_tells_two_syncs_with_equal_notes_apart(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, later: str, owes: bool,
) -> None:
    """A check is owed for a file whose holders it asked, unless another sync has stored the file's list since."""
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    connector = ws.connector

    def notes_of_a_sync() -> _ItemNotes:
        notes = _ItemNotes(access_written=True, sharing_read={"f"})
        notes.holders_asked["f"] = notes  # it asked, too, before the list was read
        return notes

    before = notes_of_a_sync()
    after = {"none": before, "one that stored its list": notes_of_a_sync()}.get(later) or _ItemNotes(access_written=True)

    async def refused(*_: object) -> None:
        connector._notes.holders_asked["f"] = before
        connector._sync_notes = after
        raise ReindexSuperseded("a sync ran")

    monkeypatch.setattr(connector, "_check_and_fetch_updated_record", refused)
    with pytest.raises(ReindexSuperseded):
        await connector.reindex_records([ws.records.records["f"]])
    assert [e.rpartition(":")[0] for e in _owed(ws)] == (["f:"] if owes else [])


async def _f_refused(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """A re-index asks who opens f, and its write is refused."""
    async def refused(*_: object) -> None:
        ws.connector._notes.holders_asked["f"] = None
        raise ReindexSuperseded("a sync ran")

    with monkeypatch.context() as patched:
        patched.setattr(ws.connector, "_check_and_fetch_updated_record", refused)
        with pytest.raises(ReindexSuperseded):
            await ws.connector.reindex_records([ws.records.records["f"]])


async def test_a_check_owed_while_an_equal_one_is_answered_stays_owed(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    ws.connector._sync_notes = _ItemNotes(access_written=True)
    await _f_refused(ws, monkeypatch)
    ask = ws.connector._drop_grants_of_people_who_cannot_open

    async def shared_no_longer_once_asked(*args: object, **kwargs: object) -> None:
        await ask(*args, **kwargs)
        ws.world.files["f"].perms[:] = []
        await _f_refused(ws, monkeypatch)

    with monkeypatch.context() as patched:
        patched.setattr(ws.connector, "_drop_grants_of_people_who_cannot_open", shared_no_longer_once_asked)
        await ws.connector._recheck_parked_holders()
    assert CAROL in _people(ws, "f") and len(_owed(ws)) == 1
    await ws.connector._recheck_parked_holders()
    assert CAROL not in _people(ws, "f") and not _owed(ws)


async def test_a_file_refused_again_and_again_is_asked_about_once(drives: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    ws.connector._sync_notes = _ItemNotes(access_written=True)
    others = {f"f:{ALICE}", f"f:{ALICE}:moved", "f::moved", "ff:", "ff::0a1b2c3d"}
    await ws.connector._change_owed_checks(owed={*others, "f:"})
    for _ in range(3):
        await _f_refused(ws, monkeypatch)
    assert others < set(_owed(ws)) and len(_owed(ws)) == len(others) + 1


async def test_a_check_only_in_memory_that_is_answered_leaves_a_later_one_listed(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The later one is listed by another connector object while this one asks."""
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    connector = ws.connector
    connector._checks_to_list["f"] = "f::00000001"
    later, ask = "f::00000002", connector._drop_grants_of_people_who_cannot_open

    async def listed_meanwhile(*args: object, **kwargs: object) -> None:
        await ask(*args, **kwargs)
        waiting, connector._checks_to_list = connector._checks_to_list, {}
        await connector._change_owed_checks(owed={later})
        connector._checks_to_list = waiting

    monkeypatch.setattr(connector, "_drop_grants_of_people_who_cannot_open", listed_meanwhile)
    await connector._recheck_parked_holders()
    assert _owed(ws) == [later] and not connector._checks_to_list


@pytest.mark.parametrize("then", ["the next round asks", "another write lists it"])
async def test_a_check_that_could_not_be_listed_is_asked_all_the_same(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch, then: str,
) -> None:
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="private", owner=BOB, perms=[reader(CAROL)])
    await ws.sync()
    connector = ws.connector
    connector._sync_notes = _ItemNotes(access_written=True)
    ws.world.files["f"].perms[:] = []
    with monkeypatch.context() as failing:
        failing.setattr(connector.drive_delta_sync_point, "rewrite_sync_point", AsyncMock(side_effect=RuntimeError("no answer")))
        await _f_refused(ws, monkeypatch)
    assert not _owed(ws)
    if then == "another write lists it":
        await connector._change_owed_checks(owed={"other:"})
        assert len(_owed(ws)) == 2 and not connector._checks_to_list
    await connector._recheck_parked_holders()
    assert CAROL not in _people(ws, "f") and not _owed(ws) and not connector._checks_to_list


@pytest.mark.parametrize("shared", ["still", "no longer"])
async def test_a_list_made_before_a_share_was_taken_back_gives_the_reader_nothing(drives: Workspace, shared: str) -> None:
    ws = drives  # noqa: F811
    ws.world.add_user(DAVE)  # its owner, who is not synced
    ws.world.folder("dave", "Dave's", parent="root-dave", owner=DAVE)
    ws.world.add_item("f", "f.txt", parent="dave", owner=DAVE, perms=[reader(ALICE), reader(CAROL)])
    await ws.sync()
    assert {ALICE, CAROL} <= _people(ws, "f")
    row = ws.world._for_viewer(ws.world.files["f"], CAROL)
    ws.world.unshare("f", CAROL)
    await ws.sync()
    assert CAROL not in _people(ws, "f")
    if shared == "still":
        ws.world.share("f", reader(CAROL))
    served = []

    def behind(request: ApiRequest) -> object:
        answer = ws.world._files_list(request)
        if "trashed = true" in request.query.get("q", "").replace("trashed=true", "trashed = true"):
            return answer
        if request.identity == CAROL and isinstance(answer, dict) and not any(f["id"] == "f" for f in answer.get("files", [])):
            served.append(True)
            answer = {**answer, "files": [*answer.get("files", []), row]}
        return answer

    ws.http.route("GET", "/drive/v3/files", behind)
    await _full_sync(ws)
    assert (CAROL in _people(ws, "f")) == (shared == "still") and (served or shared == "still")
    assert ALICE in _people(ws, "f")


@pytest.mark.parametrize("shared", ["still", "no longer"])
async def test_an_old_list_of_who_a_drive_item_is_shared_with_gives_its_reader_nothing(drives: Workspace, shared: str) -> None:
    """Carol belongs to neither drive and had the file from a share of her own. Drive refuses her its sharing, which is
    also what it answers a person who opens the file, so only the file itself tells."""
    ws = drives  # noqa: F811
    ws.world.add_item("f", "f.txt", parent="sd-1", drive_id="sd-1", perms=[reader(CAROL)])
    await ws.sync()
    assert CAROL in _people(ws, "f")
    row = ws.world._for_viewer(ws.world.files["f"], CAROL)
    ws.world.unshare("f", CAROL)
    await ws.sync()
    assert CAROL not in _people(ws, "f")
    if shared == "still":
        ws.world.share("f", reader(CAROL))
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "insufficientFilePermissions", when=lambda r: r.identity == CAROL)
    await _met(ws, CAROL, row)
    assert (CAROL in _people(ws, "f")) == (shared == "still")

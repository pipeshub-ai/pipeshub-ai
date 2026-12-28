"""An item that comes to another drive while nobody can read its sharing keeps the grants Drive confirms there, and no
other: from a My Drive to a shared drive, the way back, and between shared drives."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from google_behaviour_fakes import ApiRequest
from test_drive_workspace_sync_behaviour import (  # noqa: F401
    ALICE,
    BOB,
    CAROL,
    CONNECTOR_ID,
    PARTNER,
    Workspace,
    no_pacing_delays,
    reader,
    ws,
)

from app.ee.permission_sync import google_drive_workspace
from app.models.entities import Record, User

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


def _to(ws: Workspace, item: str, parent: str, drive_id: str | None, *, perms: list | None = None) -> None:  # noqa: F811
    w, before = ws.world, ws.world.files[item].meta.get("driveId")

    def change() -> None:
        w.files[item].meta.pop("owners", None)
        if perms is not None:
            w.files[item].perms[:] = perms
        w._bump(item, parents=[parent], driveId=drive_id, **({} if drive_id else {"owners": [{"emailAddress": BOB}]}))

    w._mutate(item, change)
    if before:  # its old drive reports it as well
        w.log.append(type(w.log[-1])(len(w.log) + 1, item, before, set(w.users)))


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
            moved.append("f" in (ws.connector._sharing_read if ws.connector else ()))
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
        if request.identity == ALICE and "f" in ws.connector._sharing_read and not moved:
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
        if request.identity == ALICE and not steps and "f" in ws.connector._sharing_read:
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
        if request.identity == BOB and not moved and "f" in ws.connector._sharing_read:
            moved.append(True)
            _to(ws, "f", *(("sd-3", "sd-3") if to == "a shared drive" else ("private", None)), perms=[reader(PARTNER)])
        return ws.world._files_list(request)

    ws.http.route("GET", "/drive/v3/files", as_it_moves)
    await ws.connector._park_holder_recheck("f", None, changed_drive=True)
    await _full_sync(ws)
    assert moved and PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")
    await ws.sync()
    assert PARTNER in _people(ws, "f") and CAROL not in _people(ws, "f")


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
    return ws.sync_points.value(google_drive_workspace.HOLDER_RECHECK_SYNC_POINT_KEY)["items"]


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
        assert CAROL in _people(ws, "f") and _owed(ws)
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
    assert met and ("f" in ws.connector._sharing_read) != moves and CAROL not in _people(ws, "f")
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
    assert ("f" in ws.connector._sharing_read) == saved


async def test_of_the_records_handed_over_those_the_store_answers_for_count_by_their_drive_id(
    drives: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = drives  # noqa: F811
    for item in ("f", "rejected"):
        ws.world.add_item(item, f"{item}.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    connector, stored = ws.connector, ws.records.records["f"]  # already stored, as it is: the store answers with it too
    connector._sharing_read, connector._sharing_not_stored = set(), {"f": "sd-1", "rejected": "sd-1"}
    monkeypatch.setattr(ws.records, "on_new_records", AsyncMock(return_value=[stored]))
    await connector._store_new_records([(stored.model_copy(), []), (ws.records.records["rejected"], [])])
    assert connector._sharing_read == {"f"} and connector._sharing_not_stored == {"rejected": "sd-1"}
    assert connector._asked_in["f"] == "sd-1"

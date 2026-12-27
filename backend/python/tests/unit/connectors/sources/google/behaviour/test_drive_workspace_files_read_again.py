"""A Drive Workspace connector that synced with an earlier version lists every file once more, beside its change feeds."""

import asyncio
import contextlib

import pytest
from drive_world import FOLDER, FileState
from google_behaviour_fakes import ApiRequest
from test_drive_workspace_sync_behaviour import (  # noqa: F401
    ALICE,
    BOB,
    CAROL,
    CONNECTOR_ID,
    Workspace,
    no_pacing_delays,
    reader,
    ws,
)

from app.connectors.sources.google.drive.team.connector import (
    ANCESTORS_UNREAD,
    PLACES_LISTED,
    GoogleDriveTeamConnector,
)

FILES, CHANGES = "/drive/v3/files", "/drive/v3/changes"
TEAM = {"type": "group", "role": "reader", "emailAddress": "team@example.com", "id": "p-team"}
COMPANY = {"type": "domain", "role": "reader", "domain": "example.com", "id": "p-company", "allowFileDiscovery": True}


def _of_an_earlier_version(ws: Workspace) -> None:  # noqa: F811
    for point in ws.sync_points.sync_points.values():
        point.pop(PLACES_LISTED, None)
    ws.http.requests.clear()


async def _full_sync(ws: Workspace) -> None:  # noqa: F811
    ws.sync_points.prepare_full_sync()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    try:
        await ws.sync()
    finally:
        ws.records.full_sync_seen = None


def _listed(ws: Workspace) -> list[tuple[str, str]]:  # noqa: F811
    """Who listed what since the last call: their own Drive ("") or a shared drive."""
    whole = [
        r for r in ws.http.calls("GET", FILES)
        if r.query.get("q", "").strip() == "trashed = false" and not r.query.get("pageToken")  # each first page
    ]
    ws.http.requests.clear()
    return sorted((r.identity, r.query.get("driveId") or "") for r in whole)


def _unread(ws: Workspace, drive_id: str) -> None:  # noqa: F811
    ws.http.fail("GET", FILES, 500, "backendError", when=lambda r: r.query.get("driveId") == drive_id)


async def _page(ws: Workspace, drive_id: str) -> list[dict]:  # noqa: F811
    """The drive's files as its listing hands them to the connector."""
    pages, process = [], (await ws.connector_())._process_drive_files_batch

    async def keeps(files: list, **kwargs: object) -> object:
        pages.extend(f for f in files if f.get("driveId") == drive_id)
        return await process(files=files, **kwargs)

    (await ws.connector_())._process_drive_files_batch = keeps
    await ws.sync()
    (await ws.connector_())._process_drive_files_batch = process
    _of_an_earlier_version(ws)
    return [dict(f) for f in pages]


def _checkpoint(ws: Workspace, email: str, drive_id: str) -> dict:  # noqa: F811
    return ws.sync_points.value(f"drives/{ws.world.users[email].user_id}_{drive_id}")


@pytest.fixture
async def stored(ws: Workspace) -> Workspace:  # noqa: F811
    """Two shared drives and Bob's own Drive, all synced by an earlier version."""
    w = ws.world
    w.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    w.add_drive("sd-2", "Other", {ALICE: "organizer"})
    w.add_item("other", "other.txt", parent="sd-2", drive_id="sd-2")
    w.add_group(TEAM["emailAddress"], [ALICE, CAROL])
    for name in ("there", "there-gone", "there-out"):
        w.add_item(name, f"{name}.txt", parent="sd-1", drive_id="sd-1")
    for name, *more in (("bobs",), ("bobs-gone",), ("bobs-unshared",), ("company", COMPANY), ("team", TEAM)):
        w.add_item(name, f"{name}.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE), *more])
    w.folder("dir", "Folder", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    w.add_item("alices", "alices.txt", parent="dir", owner=ALICE)
    await ws.sync()
    assert not ws.incomplete and {"there-out", "alices", "team", "other"} <= set(ws.records.records)
    _of_an_earlier_version(ws)
    return ws


EVERYTHING = sorted([(ALICE, ""), (BOB, ""), (ALICE, "sd-1"), (ALICE, "sd-2"), (BOB, "sd-1")])


async def test_everything_is_listed_once_beside_the_feeds(stored: Workspace) -> None:
    before = set(stored.records.records)
    await stored.sync()
    listed = _listed(stored)
    assert listed == EVERYTHING
    assert not stored.incomplete and set(stored.records.records) == before
    for run in (stored.sync, stored.sync, lambda: _full_sync(stored), stored.sync):
        await run()
    assert _listed(stored) == EVERYTHING, "the full sync a person started, and nothing beside it"


async def test_a_new_connector_and_one_after_a_full_sync_list_nothing_twice(ws: Workspace) -> None:  # noqa: F811
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer"})
    ws.world.add_item("there", "there.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    first = _listed(ws)
    assert len(first) == len(set(first)) and (ALICE, "sd-1") in first
    await ws.sync()
    assert not _listed(ws)
    _of_an_earlier_version(ws)
    await _full_sync(ws)
    assert _listed(ws) == first
    await ws.sync()
    assert not _listed(ws)


@pytest.mark.parametrize("unread", ["a drive", "a person", "nothing"])
async def test_what_was_removed_before_goes_in_the_same_run_though_part_of_drive_is_unread(
    stored: Workspace, unread: str,
) -> None:
    ws, w = stored, stored.world  # noqa: F811
    before = set(ws.records.records)
    if unread == "a drive":
        _unread(ws, "sd-2")
    elif unread == "a person":
        ws.http.fail("GET", FILES, 500, "backendError", when=lambda r: r.identity == ALICE and not r.query.get("driveId"))
    ws.http.fail("GET", "/drive/v3/files/team", 403, "domainPolicy", when=lambda r: r.identity == CAROL)
    for name in ("there-gone", "bobs-gone", "company", "team", "dir"):
        w.delete(name)
    w.files["alices"].meta.pop("parents", None)  # what others own in it stays theirs
    w.rename("alices", "alices.txt")
    w.trash("there-out")
    w.unshare("bobs-unshared", ALICE)
    await ws.sync()

    assert ws.incomplete is (unread != "nothing")
    assert before - set(ws.records.records) == {"there-gone", "there-out", "bobs-gone", "company", "team", "dir"}
    assert (ALICE, "USER", "READ") not in ws.grants("bobs-unshared") and (ALICE, "USER", "READ") in ws.grants("bobs")

    _listed(ws)
    ws.http.clear_faults()
    await ws.sync()
    left = {"a drive": [(ALICE, "sd-2")], "a person": [(ALICE, "")], "nothing": []}[unread]
    assert _listed(ws) == left and not ws.incomplete, "only what was not listed to its end"
    await ws.sync()
    assert not _listed(ws)


async def test_a_person_whose_own_listing_fails_still_reads_their_shared_drives(stored: Workspace) -> None:
    stored.http.fail("GET", FILES, 500, "backendError", when=lambda r: r.identity == ALICE and not r.query.get("driveId"))
    stored.world.add_item("new", "new.txt", parent="sd-2", drive_id="sd-2")
    await stored.sync()
    assert stored.incomplete and "new" in stored.records.records


@pytest.mark.parametrize("feed", ["a shared drive's", "a person's own"])
async def test_while_a_listing_fails_changes_are_applied_and_read_again_from_where_the_first_of_those_runs_began(
    stored: Workspace, feed: str,
) -> None:
    ws = stored  # noqa: F811
    own = feed == "a person's own"
    person, drive_id, parent = (BOB, "", "root-bob") if own else (ALICE, "sd-2", "sd-2")
    if own:
        ws.http.fail("GET", FILES, 500, "backendError", when=lambda r: r.identity == BOB and not r.query.get("driveId"))
    else:
        _unread(ws, drive_id)

    def add(name: str) -> None:
        ws.world.add_item(name, f"{name}.txt", parent=parent, **({"owner": BOB} if own else {"drive_id": drive_id}))

    def token() -> str:
        return ws.user_checkpoint(BOB) if own else _checkpoint(ws, ALICE, drive_id)["pageToken"]

    start, read_from = token(), []

    async def syncs() -> None:
        ws.http.requests.clear()
        await ws.sync()
        read_from.append(next(
            r for r in ws.http.calls("GET", CHANGES) if r.identity == person and (r.query.get("driveId") or "") == drive_id
        ).query["pageToken"])

    for run in range(4):
        add(f"new-{run}")
        if run:
            ws.world.delete(f"new-{run - 1}")
        await syncs()
        assert f"new-{run}" in ws.records.records and f"new-{run - 1}" not in ws.records.records
    ws.http.clear_faults()
    await syncs()  # its listing ends
    assert token() == start
    await syncs()  # and what it may have brought back goes
    assert set(read_from) == {start} and token() != start
    moved = token()
    await syncs()
    assert read_from[-1] == moved


@pytest.mark.parametrize("owes", [True, False], ids=["a listing is owed", "none is"])
async def test_a_position_google_does_not_accept_any_more_is_kept_and_reported(stored: Workspace, owes: bool) -> None:
    """The same while the start is kept for a listing as for any other position."""
    ws = stored  # noqa: F811
    if not owes:
        await ws.sync()
        await ws.sync()
    before = _checkpoint(ws, ALICE, "sd-2")
    ws.http.fail("GET", CHANGES, 410, "gone", when=lambda r: r.query.get("driveId") == "sd-2")
    ws.world.add_item("late", "late.txt", parent="sd-1", drive_id="sd-1")
    await ws.sync()
    assert ws.incomplete and _checkpoint(ws, ALICE, "sd-2") == before
    assert {"other", "late"} <= set(ws.records.records)
    ws.http.clear_faults()
    await ws.sync()
    assert not ws.incomplete


async def test_a_removal_that_stays_refused_uses_its_five_runs_though_the_listing_fails(stored: Workspace) -> None:
    ws = stored  # noqa: F811
    alice = f"/users/{ws.world.users[ALICE].user_id}"
    start = ws.user_checkpoint(ALICE)
    ws.http.fail("GET", FILES, 500, "backendError", when=lambda r: r.identity == ALICE and not r.query.get("driveId"))
    ws.world.unshare("bobs-unshared", ALICE)
    ws.http.fail("GET", "/drive/v3/files/bobs-unshared", 403, "somethingNew",
                 when=lambda r: r.identity == BOB and r.query.get("fields") == "id, trashed")
    failed, moved = [], []
    for _ in range(8):
        await ws.sync()
        failed.append(ws.sync_points.value(alice)["heldRemovedChanges"])
        moved.append(ws.user_checkpoint(ALICE) != start)
    assert failed[:5] == [[f"bobs-unshared:{run}"] for run in range(1, 6)]
    assert moved == [False] * 8, "it is read once more after the listing"
    ws.http.clear_faults()
    await ws.sync()
    ws.world.rename("bobs", "new.txt")
    await ws.sync()
    assert ws.sync_points.value(alice)["heldRemovedChanges"] == [] and not ws.incomplete
    assert "bobs-unshared" in ws.records.records


async def test_what_a_late_listing_brings_back_goes_in_the_next_run(stored: Workspace) -> None:
    ws, w = stored, stored.world  # noqa: F811
    late = [True]
    page = w.files["bobs-gone"].meta.copy()
    w.delete("bobs-gone")
    process = (await ws.connector_())._process_drive_files_batch

    async def with_the_deleted_one(files: list, user_email: str, **kwargs: object) -> object:
        if late and user_email == BOB and any(f["id"] == "bobs" for f in files):
            late.clear()
            files = [*files, page]
        return await process(files=files, user_email=user_email, **kwargs)

    (await ws.connector_())._process_drive_files_batch = with_the_deleted_one
    await ws.sync()
    assert not late
    await ws.sync()
    assert "bobs-gone" not in ws.records.records


@pytest.mark.parametrize(("place", "gone", "beside", "drive_id", "lister"), [
    ("a shared drive", "there-gone", "there", "sd-1", BOB),
    ("a drive nobody manages", "read-gone", "read", "sd-3", BOB),
    ("an outsider's file", "theirs", "bobs", None, ALICE),
])
async def test_what_the_feed_removed_beside_a_failed_listing_stays_removed_after_a_late_one(
    stored: Workspace, place: str, gone: str, beside: str, drive_id: str | None, lister: str,
) -> None:
    """The removal is read in the run whose listing fails. What the next run is told of the file is from before it: its row,
    and that a reader may not see its sharing."""
    ws, w = stored, stored.world  # noqa: F811
    w.files["ext-root"] = FileState(
        {"id": "ext-root", "name": "My Drive", "mimeType": FOLDER, "owners": [{"emailAddress": "x@partner.org"}], "parents": []}
    )
    w.add_item("theirs", "theirs.txt", parent="ext-root", owner="x@partner.org", perms=[reader(ALICE)])
    w.add_drive("sd-3", "Read", {ALICE: "reader", BOB: "reader"})
    for name in ("read", "read-gone"):
        w.add_item(name, f"{name}.txt", parent="sd-3", drive_id="sd-3")
    await ws.sync()
    await ws.sync()
    assert gone in ws.records.records
    _of_an_earlier_version(ws)
    row = w._for_viewer(w.files[gone], lister)
    ws.http.fail("GET", FILES, 500, "backendError", when=lambda r: r.query.get("driveId") == drive_id)
    w.delete(gone)
    await ws.sync()
    assert ws.incomplete and gone not in ws.records.records

    ws.http.clear_faults()
    late = [True]
    connector = await ws.connector_()
    process = connector._process_drive_files_batch

    async def with_the_late_row(files: list, user_email: str, **kwargs: object) -> object:
        if late and user_email == lister and any(f["id"] == beside for f in files):
            late.clear()
            files = [*files, row]
        return await process(files=files, user_email=user_email, **kwargs)

    connector._process_drive_files_batch = with_the_late_row
    ws.http.fail("GET", f"/drive/v3/files/{gone}/permissions", 403, "insufficientFilePermissions")
    await ws.sync()
    ws.http.clear_faults()
    assert not late and not ws.incomplete
    await ws.sync()
    assert gone not in ws.records.records


@pytest.mark.parametrize(("status", "reason"), [(500, "backendError"), (410, "pageTokenExpired")])
async def test_a_feed_that_stops_at_a_later_page_keeps_its_start_while_a_listing_is_owed(
    stored: Workspace, status: int, reason: str,
) -> None:
    """The first page has the removal. What the listing brings back after it goes only if that page is read again."""
    ws, w = stored, stored.world  # noqa: F811
    before = _checkpoint(ws, BOB, "sd-1")["pageToken"]
    row = w._for_viewer(w.files["there-gone"], BOB)
    w.change_page_size = 1
    w.delete("there-gone")
    w.rename("there", "Renamed.txt")
    ws.http.fail("GET", CHANGES, status, reason,
                 when=lambda r: r.query.get("driveId") == "sd-1" and ":" in r.query["pageToken"])
    await ws.sync()
    assert ws.incomplete and "there-gone" not in ws.records.records, "the removal is applied in the run that reads it"
    assert _checkpoint(ws, BOB, "sd-1")["pageToken"] == before

    ws.http.clear_faults()
    ws.http.requests.clear()
    connector, late = await ws.connector_(), [True]
    process = connector._process_drive_files_batch

    async def with_the_late_row(files: list, user_email: str, **kwargs: object) -> object:
        listed = any(r.identity == BOB and r.query.get("driveId") == "sd-1" for r in ws.http.calls("GET", FILES))
        if late and listed and user_email == BOB and any(f["id"] == "there" for f in files):
            late.clear()
            files = [*files, row]
        return await process(files=files, user_email=user_email, **kwargs)

    connector._process_drive_files_batch = with_the_late_row
    ws.http.fail("GET", "/drive/v3/files/there-gone/permissions", 403, "insufficientFilePermissions")
    await ws.sync()
    ws.http.clear_faults()
    assert not late and "there-gone" in ws.records.records, "the late listing brings it back"
    await ws.sync()
    assert "there-gone" not in ws.records.records


async def test_what_a_late_listing_brings_back_goes_though_the_listing_failed_in_the_runs_before(stored: Workspace) -> None:
    """Bob is shown the file and not its sharing, so nothing but the feed tells that it is gone."""
    ws, w = stored, stored.world  # noqa: F811
    w.add_drive("sd-3", "Third", {"boss@partner.org": "organizer", BOB: "reader"})
    for name in ("third", "third-gone"):
        w.add_item(name, f"{name}.txt", parent="sd-3", drive_id="sd-3")
    await ws.sync()
    assert "third-gone" in ws.records.records
    _of_an_earlier_version(ws)
    page = next(f for f in (await _page(ws, "sd-3")) if f["id"] == "third-gone")
    w.delete("third-gone")
    _unread(ws, "sd-3")
    for _ in range(3):
        await ws.sync()
        assert "third-gone" not in ws.records.records
    ws.http.clear_faults()
    connector, late = await ws.connector_(), [True]
    process, brought_back = connector._process_drive_files_batch, []

    async def with_the_deleted_one(files: list, **kwargs: object) -> object:
        if late and any(f["id"] == "third" for f in files):
            late.clear()
            files = [*files, page]
            result = await process(files=files, **kwargs)
            brought_back.append(True)
            return result
        return await process(files=files, **kwargs)

    connector._process_drive_files_batch = with_the_deleted_one
    ws.http.fail("GET", "/drive/v3/files/third-gone/permissions", 403, "insufficientFilePermissions")
    await ws.sync()
    assert brought_back and "third-gone" in ws.records.records, "the late listing brings it back"
    await ws.sync()
    assert "third-gone" not in ws.records.records


async def test_a_drive_to_be_listed_once_more_keeps_its_position_in_the_feed(stored: Workspace) -> None:
    """Asked for at the end of a run; what changes before the next one is read from where the feed was."""
    ws = stored  # noqa: F811
    await ws.sync()
    _listed(ws)
    before = _checkpoint(ws, ALICE, "sd-1")["pageToken"]
    await (await ws.connector_())._list_drive_once_more("sd-1")
    ws.world.delete("there-gone")
    await ws.sync()
    asked = {r.query["pageToken"] for r in ws.http.calls("GET", CHANGES) if r.identity == ALICE and r.query.get("driveId") == "sd-1"}
    listed = {drive_id for _, drive_id in _listed(ws)}
    assert asked == {before} and listed == {"sd-1"}
    assert "there-gone" not in ws.records.records and "there" in ws.records.records
    await ws.sync()
    assert not _listed(ws)


async def test_an_undecided_removal_stays_on_its_list(stored: Workspace) -> None:
    ws = stored  # noqa: F811
    connector = await ws.connector_()
    user = next(u for u in connector.synced_users if u.email == BOB)
    ws.world.delete("bobs-gone")
    ws.records.records["bobs-gone"].is_deleted = False
    await connector._park_undecided_removal(connector._undecided_key(user), "bobs-gone:")
    ws.http.fail("GET", "/drive/v3/files/bobs-gone", 403, "somethingNew")
    await ws.sync()
    assert ws.sync_points.value(connector._undecided_key(user))["entries"] == ["bobs-gone:"]


async def test_a_deleted_shared_drive_is_noticed(stored: Workspace) -> None:
    stored.world.drives.pop("sd-2")
    _unread(stored, "sd-1")
    await stored.sync()
    assert "other" not in stored.records.records and "there" in stored.records.records


async def test_a_file_that_fails_is_read_again_by_id_not_by_another_listing(stored: Workspace) -> None:
    stored.http.fail("GET", "/drive/v3/files/(bobs|there)/permissions", 500, "backendError")
    for _ in range(6):  # past the runs a listing is held for
        await stored.sync()
        assert stored.incomplete
    _listed(stored)
    await stored.sync()
    assert stored.incomplete and not _listed(stored), "it is read again in every run"
    stored.http.clear_faults()
    await stored.sync()
    assert not stored.incomplete and not _listed(stored)


async def _with_a_folder_above_a_selected_one(ws: Workspace, *, drive: str | None = None) -> None:  # noqa: F811
    if drive:
        ws.world.add_drive(drive, "Team", {ALICE: "organizer"})
        ws.world.folder("parent", "Projects", parent=drive)
    else:
        ws.world.folder("parent", "Projects", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    ws.world.folder("pick", "Picked", parent="parent", **({} if drive else {"owner": BOB}))
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await ws.sync()
    _of_an_earlier_version(ws)


@pytest.mark.parametrize("fails", ["its read", "its read for now", "its sharing", "one person's read"])
async def test_a_folder_above_a_selected_one_is_read_again_without_another_listing(
    ws: Workspace, fails: str,  # noqa: F811
) -> None:
    """No listing of the connector has it, so nothing else would read it."""
    await _with_a_folder_above_a_selected_one(ws)

    def asked(request: ApiRequest) -> bool:
        return fails != "one person's read" or request.identity == ALICE

    path = "/drive/v3/files/parent" + ("/permissions" if fails == "its sharing" else "")
    ws.http.fail("GET", path, 404 if fails == "its read" else 500, "notFound" if fails == "its read" else "backendError", when=asked)
    await ws.sync()
    assert ws.http.calls("GET", path) and _listed(ws)
    ws.http.clear_faults()
    ws.world.files["parent"].meta["name"] = "Renamed"  # no feed reports it
    await ws.sync()
    again = fails in ("its read for now", "its sharing")
    assert (ws.records.records["parent"].record_name == "Renamed") is again, "one that is gone, or was read, is an answer"
    if fails != "its sharing":  # a failed item holds the listing it fell into
        assert not _listed(ws)
    await ws.sync()
    assert not any(point.get(ANCESTORS_UNREAD) for point in ws.sync_points.sync_points.values())


async def test_a_folder_above_a_selected_one_is_read_by_the_next_run_when_the_syncs_that_listed_failed_before_it(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    await _with_a_folder_above_a_selected_one(ws)
    sweep, stopped = GoogleDriveTeamConnector._sweep_placeholder_records, []

    async def stops(self: GoogleDriveTeamConnector, **kwargs: object) -> None:
        if len(stopped) < 2:  # both people's
            stopped.append(kwargs["user_email"])
            raise RuntimeError("the store does not answer")
        await sweep(self, **kwargs)

    monkeypatch.setattr(GoogleDriveTeamConnector, "_sweep_placeholder_records", stops)
    with contextlib.suppress(Exception):
        await ws.sync()
    assert len(stopped) == 2 and _listed(ws)
    ws.world.files["parent"].meta["name"] = "Renamed"  # no feed reports it
    await ws.sync()
    assert ws.records.records["parent"].record_name == "Renamed" and not _listed(ws)
    assert not any(point.get(ANCESTORS_UNREAD) for point in ws.sync_points.sync_points.values())


@pytest.mark.parametrize("listed", ["their own files", "a shared drive"])
async def test_a_run_that_stops_after_a_listing_leaves_the_folders_above_a_selected_one_to_the_next(
    ws: Workspace, listed: str,  # noqa: F811
) -> None:
    await _with_a_folder_above_a_selected_one(ws, drive="sd-1" if listed == "a shared drive" else None)
    connector = await ws.connector_()
    if listed == "a shared drive":  # what else they have was listed before
        for email in ws.world.users:
            (ws.sync_points.value(f"/users/{ws.world.users[email].user_id}") or {})[PLACES_LISTED] = True
    sweep = connector._sweep_placeholder_records

    async def stopped(**_: object) -> None:
        raise asyncio.CancelledError

    connector._sweep_placeholder_records = stopped
    with contextlib.suppress(asyncio.CancelledError):
        await ws.sync()
    assert _listed(ws)
    connector._sweep_placeholder_records = sweep
    ws.world.files["parent"].meta["name"] = "Renamed"  # no feed reports it
    await ws.sync()
    assert ws.records.records["parent"].record_name == "Renamed"
    await ws.sync()
    assert not any(point.get(ANCESTORS_UNREAD) for point in ws.sync_points.sync_points.values())


async def test_the_folders_above_a_selected_one_are_still_owed_when_the_first_listing_could_not_save_that(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Alice's own listing cannot save the mark, the listing of her shared drive can. Then the run stops."""
    await _with_a_folder_above_a_selected_one(ws, drive="sd-1")
    connector, refused = await ws.connector_(), []
    save, sweep = ws.sync_points.update_sync_point, connector._sweep_placeholder_records

    async def refuses_the_first(key: str, data: dict) -> None:
        if data.get(ANCESTORS_UNREAD) == -1 and key.endswith(f"/users/{ws.world.users[ALICE].user_id}") and not refused:
            refused.append(key)
            raise RuntimeError("the store does not answer")
        await save(key, data)

    async def stopped(**_: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(ws.sync_points, "update_sync_point", refuses_the_first)
    connector._sweep_placeholder_records = stopped
    with contextlib.suppress(asyncio.CancelledError):
        await ws.sync()
    assert refused and _checkpoint(ws, ALICE, "sd-1").get(PLACES_LISTED)

    connector._sweep_placeholder_records = sweep
    ws.http.fail("GET", FILES, 500, "backendError", when=lambda r: r.identity == ALICE and not r.query.get("driveId"))
    ws.world.files["parent"].meta["name"] = "Renamed"  # no feed reports it
    await ws.sync()
    assert ws.records.records["parent"].record_name == "Renamed"


@pytest.mark.parametrize(("status", "reason"), [(500, "backendError"), (403, "somethingNew")])
async def test_a_folder_above_a_selected_one_that_is_never_read_is_given_up_after_five_runs(
    ws: Workspace, status: int, reason: str,  # noqa: F811
) -> None:
    await _with_a_folder_above_a_selected_one(ws)
    ws.http.fail("GET", "/drive/v3/files/parent", status, reason)
    asked, listed = [], []
    for _ in range(8):
        await ws.sync()
        asked.append(bool(ws.http.calls("GET", "/drive/v3/files/parent")))
        listed.append(bool(_listed(ws)))
    assert (asked, listed) == ([True] * 5 + [False] * 3, [True] + [False] * 7)
    ws.http.clear_faults()
    await _full_sync(ws)
    assert ws.http.calls("GET", "/drive/v3/files/parent")


async def test_a_connector_that_copies_no_access_lists_nothing_again(
    stored: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def skips(_connector_id: str | None) -> bool:
        return True

    monkeypatch.setattr(stored.records, "skips_permission_writes", skips)
    await stored.sync()
    assert not _listed(stored)

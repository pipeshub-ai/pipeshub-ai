"""A Drive Workspace connector that synced with an earlier version lists every file once more, beside its change feeds."""

import pytest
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


async def test_a_listing_that_fails_in_every_run_holds_no_change_and_reads_none_for_ever(stored: Workspace) -> None:
    ws = stored  # noqa: F811
    _unread(ws, "sd-2")
    tokens = []
    for run in range(6):
        ws.world.add_item(f"new-{run}", f"new-{run}.txt", parent="sd-2", drive_id="sd-2")
        if run:
            ws.world.delete(f"new-{run - 1}")
        ws.http.requests.clear()
        await ws.sync()
        assert f"new-{run}" in ws.records.records and f"new-{run - 1}" not in ws.records.records
        first = next(r for r in ws.http.calls("GET", CHANGES) if r.query.get("driveId") == "sd-2")
        tokens.append((first.query["pageToken"], _checkpoint(ws, ALICE, "sd-2")["feed_read_to"]))
    read_from, read_to = zip(*tokens, strict=True)
    assert read_from[2:] == read_to[:-2], "each run reads again what the one before it read, and no more"
    ws.http.clear_faults()
    await ws.sync()
    await ws.sync()
    point = _checkpoint(ws, ALICE, "sd-2")
    assert point[PLACES_LISTED] and point["pageToken"] == read_to[-1] and not point["feed_read_to"]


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
    assert moved == [False] * 5 + [True] * 3, "given up in the fifth run, read once more in the sixth"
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


async def _with_a_folder_above_a_selected_one(ws: Workspace) -> None:  # noqa: F811
    ws.world.folder("parent", "Projects", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    ws.world.folder("pick", "Picked", parent="parent", owner=BOB)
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

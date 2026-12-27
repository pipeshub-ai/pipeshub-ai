"""A Drive Workspace connector that synced with an earlier version owes one full sync, which reads where every file is."""

import copy
import logging
from types import SimpleNamespace

import pytest
from google_behaviour_fakes import ApiRequest, FakeSyncPointStore
from test_drive_workspace_sync_behaviour import (  # noqa: F401
    ALICE,
    BOB,
    CONNECTOR_ID,
    Workspace,
    no_pacing_delays,
    reader,
    ws,
)

from app.connectors.sources.google.drive.team import connector as drive_connector
from app.connectors.sources.google.drive.team.connector import (
    FILES_READ_AGAIN_ASKED_EVERY_MS,
    FILES_READ_AGAIN_SYNC_POINT_KEY,
)
from app.models.entities import User
from tests.support.log_capture import assert_text_free, logged_line


def _done(ws: Workspace) -> bool:  # noqa: F811
    return bool((ws.sync_points.value(FILES_READ_AGAIN_SYNC_POINT_KEY) or {}).get("done"))


async def _synced_by_an_earlier_version(ws: Workspace) -> None:  # noqa: F811
    ws.world.add_item("mine", "mine.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    ws.sync_points.sync_points = {
        k: v for k, v in ws.sync_points.sync_points.items() if not k.endswith(FILES_READ_AGAIN_SYNC_POINT_KEY)}
    assert ws.records.records and not _done(ws)


async def _full_sync(ws: Workspace) -> None:  # noqa: F811
    ws.sync_points.prepare_full_sync()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    try:
        await ws.sync()
    finally:
        ws.records.full_sync_seen = None


async def _down(*_a: object, **_k: object) -> None:
    raise RuntimeError("store down")


async def test_a_new_connector_owes_none(ws: Workspace) -> None:  # noqa: F811
    ws.world.add_item("mine", "mine.txt", parent="root-alice", owner=ALICE)
    for _ in range(2):
        await ws.sync()
    assert _done(ws) and ws.records.full_syncs_owed == 0


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    now = SimpleNamespace(ms=1_800_000_000_000)
    monkeypatch.setattr(drive_connector, "get_epoch_timestamp_in_ms", lambda: now.ms)
    return now


async def test_a_connector_that_synced_before_asks_once_a_day_until_a_full_sync_read_every_file(
    ws: Workspace, clock: SimpleNamespace, caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer"})
    ws.world.add_item("there", "there.txt", parent="sd-1", drive_id="sd-1")
    await _synced_by_an_earlier_version(ws)
    await ws.sync()
    assert ws.records.full_syncs_owed == 1 and not _done(ws)

    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: r.query.get("driveId") == "sd-1")
    clock.ms += FILES_READ_AGAIN_ASKED_EVERY_MS  # that full sync ran for long, or was started late
    await _full_sync(ws)
    assert ws.incomplete and not _done(ws)
    ws.http.clear_faults()

    clock.ms += FILES_READ_AGAIN_ASKED_EVERY_MS - 1
    await ws.sync()
    assert ws.records.full_syncs_owed == 1, "counted from the end of the last full sync"
    assert "another one is asked for" not in caplog.text
    clock.ms += 1
    await ws.sync()
    assert ws.records.full_syncs_owed == 2
    logged_line(caplog.records, logging.WARNING, "another one is asked for")

    clock.ms += 1
    await _full_sync(ws)
    assert _done(ws), "one that read every file settles it, whenever it runs"
    clock.ms += 2 * FILES_READ_AGAIN_ASKED_EVERY_MS
    for run in (ws.sync, lambda: _full_sync(ws), ws.sync):
        await run()
    assert ws.records.full_syncs_owed == 2 and _done(ws)


async def test_a_full_sync_that_fails_as_a_whole_is_not_the_one(
    ws: Workspace, clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    await _synced_by_an_earlier_version(ws)
    connector = await ws.connector_()
    with monkeypatch.context() as m:
        m.setattr(connector, "_run_sync_steps", _down)
        with pytest.raises(RuntimeError, match="store down"):
            await _full_sync(ws)
    assert not _done(ws)
    await ws.sync()
    assert ws.records.full_syncs_owed == 0
    clock.ms += FILES_READ_AGAIN_ASKED_EVERY_MS
    await ws.sync()
    assert ws.records.full_syncs_owed == 1


async def test_a_file_that_fails_needs_no_other_full_sync(ws: Workspace) -> None:  # noqa: F811
    """It is kept to be read again, so the next runs reach it without one."""
    await _synced_by_an_earlier_version(ws)
    ws.world.add_item("fails", "fails.txt", parent="root-alice", owner=ALICE)
    ws.http.fail("GET", "/drive/v3/files/fails/permissions", 500, "backendError")
    await _full_sync(ws)
    assert ws.incomplete and _done(ws)
    for _ in range(6):  # past the runs a listing is held for
        await ws.sync()
        assert ws.incomplete, "it is read again in every run"
    assert ws.records.full_syncs_owed == 0


async def test_a_folder_above_a_selected_one_that_fails_needs_another_full_sync(ws: Workspace) -> None:  # noqa: F811
    """No listing of the connector has it, so nothing would read it again."""
    ws.world.folder("parent", "Projects", parent="root-bob", owner=BOB)
    ws.world.folder("pick", "Picked", parent="parent", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await _synced_by_an_earlier_version(ws)
    ws.http.fail("GET", "/drive/v3/files/parent/permissions", 500, "backendError")
    await _full_sync(ws)
    assert ws.incomplete and not _done(ws)
    ws.http.clear_faults()
    await _full_sync(ws)
    assert _done(ws)


@pytest.mark.parametrize("answer", [404, 500])
async def test_a_folder_above_a_selected_one_whose_read_failed_for_now_needs_another_full_sync(
    ws: Workspace, answer: int,  # noqa: F811
) -> None:
    ws.world.folder("parent", "Projects", parent="root-bob", owner=BOB)
    ws.world.folder("pick", "Picked", parent="parent", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await _synced_by_an_earlier_version(ws)
    ws.http.fail("GET", "/drive/v3/files/parent", answer, "notFound" if answer == 404 else "backendError")
    await _full_sync(ws)
    assert _done(ws) is (answer == 404), "a folder that is gone or out of reach is an answer"
    ws.http.clear_faults()
    await _full_sync(ws)
    assert _done(ws)


async def test_a_folder_one_person_could_not_read_and_another_did_needs_no_other_full_sync(ws: Workspace) -> None:  # noqa: F811
    ws.world.folder("parent", "Projects", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    ws.world.folder("pick", "Picked", parent="parent", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await _synced_by_an_earlier_version(ws)
    ws.http.fail("GET", "/drive/v3/files/parent", 500, "backendError", when=lambda r: r.identity == ALICE)
    await _full_sync(ws)
    assert ws.http.calls("GET", "/drive/v3/files/parent") and _done(ws)


async def test_a_connector_whose_records_were_all_deleted_synced_before(ws: Workspace) -> None:  # noqa: F811
    await _synced_by_an_earlier_version(ws)
    for record in ws.records.records.values():
        record.is_deleted = True
    await ws.sync()
    assert ws.records.full_syncs_owed == 1 and not _done(ws)


async def _asked_for_with_a_drive_unread(ws: Workspace, *names: str) -> None:  # noqa: F811
    """``names`` in Bob's My Drive and ``there-*`` in a drive, all stored; the full sync is asked for, and from now on
    the drive ``sd-2`` cannot be listed."""
    w = ws.world
    w.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    w.add_drive("sd-2", "Other", {ALICE: "organizer"})
    w.add_item("unread", "unread.txt", parent="sd-2", drive_id="sd-2")
    for name in names:
        if name in w.files:
            continue
        if name.startswith("there"):
            w.add_item(name, f"{name}.txt", parent="sd-1", drive_id="sd-1")
        else:
            w.add_item(name, f"{name}.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    await _synced_by_an_earlier_version(ws)
    await ws.sync()
    assert ws.records.full_syncs_owed == 1 and set(names) <= set(ws.records.records)
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: r.query.get("driveId") == "sd-2")


def _asked_about(ws: Workspace, name: str) -> int:  # noqa: F811
    return len(ws.http.calls("GET", f"/drive/v3/files/{name}"))


@pytest.mark.parametrize("unread", ["a drive", "a person", "nothing"])
async def test_what_was_removed_before_the_full_sync_goes_though_part_of_drive_is_unread(
    ws: Workspace, unread: str,  # noqa: F811
) -> None:
    """The full sync drops the change feeds, so nothing reports these again."""
    stay = ("there", "bobs-1", "bobs-2", "bobs-3")
    await _asked_for_with_a_drive_unread(ws, *stay, "there-gone", "there-out", "bobs-gone", "bobs-unshared")
    if unread != "a drive":
        ws.http.clear_faults()
    if unread == "a person":
        ws.http.fail("GET", "/drive/v3/files", 500, "backendError",
                     when=lambda r: r.identity == ALICE and not r.query.get("driveId"))
    before = set(ws.records.records) - {"root-bob"}
    ws.world.delete("there-gone")
    ws.world.delete("bobs-gone")
    ws.world.trash("there-out")
    ws.world.unshare("bobs-unshared", ALICE)
    await _full_sync(ws)

    assert ws.incomplete is (unread != "nothing") and _done(ws) is (unread == "nothing")
    assert before - set(ws.records.records) == {"there-gone", "there-out", "bobs-gone"}
    assert (ALICE, "USER", "READ") not in ws.grants("bobs-unshared")
    assert all((ALICE, "USER", "READ") in ws.grants(name) for name in stay if name != "there")


async def test_only_what_an_ended_listing_lacks_is_asked_about(ws: Workspace) -> None:  # noqa: F811
    await _asked_for_with_a_drive_unread(ws, "there", "there-moved", "there-binned", "bobs", "bobs-binned")
    stored = ws.records.records
    for name in ("there-binned", "bobs-binned"):  # deleted by a person in PipesHub
        stored[name].is_deleted = True
    twin = stored["other"] = copy.copy(stored["bobs"])
    twin.id, twin.connector_id = "r-other", "another-connector"
    ws.world.move("there-moved", "root-alice")
    ws.world.files["there-moved"].meta.pop("driveId", None)
    ws.world.files["there-moved"].meta["owners"] = [{"emailAddress": ALICE}]
    for name in ("unread", "there-binned", "bobs-binned"):
        ws.world.delete(name)
    ws.http.requests.clear()
    await _full_sync(ws)
    assert ws.incomplete and {"unread", "there-moved", "there-binned", "bobs-binned", "other"} <= set(stored)
    assert not any(_asked_about(ws, name) for name in ("unread", "there-binned", "bobs-binned"))


@pytest.mark.parametrize("name", ["there-gone", "bobs-gone"])
async def test_an_item_nobody_answers_for_stays_and_is_asked_about_in_every_run(ws: Workspace, name: str) -> None:  # noqa: F811
    await _asked_for_with_a_drive_unread(ws, "there", "bobs", name)
    ws.world.delete(name)
    ws.http.fail("GET", f"/drive/v3/files/{name}", 500, "backendError")
    await _full_sync(ws)
    assert name in ws.records.records
    ws.http.clear_faults()
    await ws.sync()
    assert name not in ws.records.records and ws.records.full_syncs_owed == 1


@pytest.mark.parametrize("stopped_by", ["the number", "the questions", "the rate limit"])
async def test_the_next_full_sync_goes_on_where_the_asking_stopped(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, stopped_by: str,  # noqa: F811
) -> None:
    gone = {f"bobs-gone-{i}" for i in range(3)}
    await _asked_for_with_a_drive_unread(ws, "there", "bobs", *gone)
    for name in gone:
        ws.world.delete(name)
    first: set[str] = set()
    if stopped_by == "the number":
        monkeypatch.setattr(drive_connector, "UNSEEN_ASKED_A_RUN", 1)
    elif stopped_by == "the questions":  # each file takes two: one more than the limit
        monkeypatch.setattr(drive_connector, "UNSEEN_QUESTIONS_A_RUN", 1)
    else:

        def past_the_first(request: ApiRequest) -> bool:
            if not first:
                first.add(request.path)
            return request.path not in first

        ws.http.fail("GET", r"/drive/v3/files/bobs-gone-\d", 429, "rateLimitExceeded", when=past_the_first)
    left = [3]
    for _ in range(3):
        await _full_sync(ws)
        left.append(len(gone & set(ws.records.records)))
        first.clear()
    assert left == [3, 2, 1, 0] and "bobs" in ws.records.records and not _done(ws)


async def test_a_file_google_limits_every_time_does_not_hold_the_others(ws: Workspace) -> None:  # noqa: F811
    gone = {"bobs-gone-1", "bobs-gone-2"}
    await _asked_for_with_a_drive_unread(ws, "bobs", "bobs-limited", *gone)
    for name in (*gone, "bobs-limited"):
        ws.world.delete(name)
    ws.http.fail("GET", "/drive/v3/files/bobs-limited", 429, "rateLimitExceeded")
    for _ in range(2):
        await _full_sync(ws)
    assert not gone & set(ws.records.records) and "bobs-limited" in ws.records.records


STAFF = [f"staff{i}@example.com" for i in range(12)]
COMPANY = {"type": "domain", "role": "reader", "domain": "example.com", "id": "p-company", "allowFileDiscovery": True}
TEAM = {"type": "group", "role": "reader", "emailAddress": "team@example.com", "id": "p-team"}
WIDE = pytest.mark.parametrize("wide", [COMPANY, TEAM], ids=["company", "group"])


async def _bobs_file_open_to_all(ws: Workspace, wide: dict, *more: dict) -> None:  # noqa: F811
    """Twelve more people; Bob's ``wide`` is open to them all and to Alice by name, and is asked about next."""
    for email in STAFF:
        ws.world.add_user(email)
    ws.records.active_users += [User(id=f"u-{e}", email=e, is_active=True) for e in STAFF]
    ws.world.add_group(TEAM["emailAddress"], STAFF)
    ws.world.add_item("wide", "wide.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE), wide, *more])
    await _asked_for_with_a_drive_unread(ws, "there", "bobs", "wide")
    ws.http.requests.clear()


def _who_was_asked(ws: Workspace) -> list[str]:  # noqa: F811
    return [r.identity for r in ws.http.calls("GET", "/drive/v3/files/wide")]


@WIDE
@pytest.mark.parametrize("refused", [None, "insufficientFilePermissions", "domainPolicy"])
async def test_a_deleted_file_open_to_many_goes_though_drive_refuses_one_of_them(
    ws: Workspace, wide: dict, refused: str | None,  # noqa: F811
) -> None:
    """A 403 whose reason does not say whether the file is there leaves a group's file undecided, as in the feed."""
    await _bobs_file_open_to_all(ws, wide)
    ws.world.delete("wide")
    if refused:
        ws.http.fail("GET", "/drive/v3/files/wide", 403, refused, when=lambda r: r.identity == STAFF[0])
    await _full_sync(ws)
    if refused == "domainPolicy" and wide is TEAM:
        assert "wide" in ws.records.records
        ws.http.clear_faults()
        await ws.sync()
        assert "wide" not in ws.records.records
        return
    assert "wide" not in ws.records.records
    asked = _who_was_asked(ws)
    assert len(asked) == len(set(asked)) == (2 + 3 if wide is COMPANY else 2 + len(STAFF)), "three speak for a company"


def _asks_first(connector: object, email: str) -> object:
    whose = connector._whose_listing_lacks

    async def first(record: object) -> tuple | None:
        return await whose(record) and next((u, None) for u in connector.synced_users if u.email == email)

    return first


@WIDE
async def test_a_file_still_open_but_in_no_listing_keeps_its_wide_share(ws: Workspace, wide: dict) -> None:  # noqa: F811
    await _bobs_file_open_to_all(ws, wide)
    before = ws.grants("wide")
    hidden = ws.world._listed_to
    ws.world._listed_to = lambda file_id, email: file_id != "wide" and hidden(file_id, email)
    await _full_sync(ws)
    assert ws.grants("wide") == before and len(before) == 3
    assert sorted(_who_was_asked(ws)) == [ALICE, BOB], "only those named on it"


@pytest.mark.parametrize("first", [ALICE, STAFF[0]], ids=["asked first", "asked after one who opens it"])
@pytest.mark.parametrize("answer", ["not found", "a passing error"])
async def test_only_those_whose_listing_lacks_a_file_others_open_lose_their_own_grant(
    ws: Workspace, answer: str, first: str,  # noqa: F811
) -> None:
    await _bobs_file_open_to_all(ws, TEAM)
    ws.world.unshare("wide", ALICE)
    before = ws.grants("wide")
    (await ws.connector_())._whose_listing_lacks = _asks_first(await ws.connector_(), first)
    if answer == "a passing error":
        ws.http.fail("GET", "/drive/v3/files/wide", 500, "backendError", when=lambda r: r.identity == ALICE)
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError",
                 when=lambda r: r.identity not in (ALICE, STAFF[0]) and not r.query.get("driveId"))
    hidden = ws.world._listed_to
    ws.world._listed_to = lambda file_id, email: file_id != "wide" and hidden(file_id, email)
    await _full_sync(ws)
    assert before - ws.grants("wide") == ({(ALICE, "USER", "READ")} if answer == "not found" else set())


async def test_a_persons_my_drive_itself_costs_no_question(ws: Workspace) -> None:  # noqa: F811
    await _asked_for_with_a_drive_unread(ws, "there", "bobs")
    assert "root-bob" in ws.records.records
    ws.http.requests.clear()
    await _full_sync(ws)
    assert "root-bob" in ws.records.records and not _asked_about(ws, "root-bob")


async def test_a_full_sync_the_connector_does_not_owe_asks_about_nothing(ws: Workspace) -> None:  # noqa: F811
    await _asked_for_with_a_drive_unread(ws, "there", "bobs-gone")
    await (await ws.connector_())._note_every_file_read(done=True)
    ws.world.delete("bobs-gone")
    ws.http.requests.clear()
    await _full_sync(ws)
    assert ws.incomplete and "bobs-gone" in ws.records.records and not _asked_about(ws, "bobs-gone")


async def test_a_request_whose_time_was_not_noted_is_made_again(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    await _synced_by_an_earlier_version(ws)
    with monkeypatch.context() as m:
        _the_mark_is_not_written(m)
        await ws.sync()
    assert not ws.incomplete and ws.records.full_syncs_owed == 1
    await ws.sync()
    assert ws.records.full_syncs_owed == 2


async def test_a_full_sync_that_runs_already_is_the_one(ws: Workspace) -> None:  # noqa: F811
    await _synced_by_an_earlier_version(ws)
    await _full_sync(ws)
    assert _done(ws) and ws.records.full_syncs_owed == 0


async def test_a_connector_that_copies_no_access_owes_none(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    await _synced_by_an_earlier_version(ws)

    async def skips(_connector_id: str | None) -> bool:
        return True

    monkeypatch.setattr(ws.records, "skips_permission_writes", skips)
    await ws.sync()
    assert ws.records.full_syncs_owed == 0 and not _done(ws)


def _the_mark_is_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    write = FakeSyncPointStore.update_sync_point

    async def write_all_but_the_mark(store: FakeSyncPointStore, key: str, data: dict) -> None:
        await (_down() if key.endswith(FILES_READ_AGAIN_SYNC_POINT_KEY) else write(store, key, data))

    monkeypatch.setattr(FakeSyncPointStore, "update_sync_point", write_all_but_the_mark)


@pytest.mark.parametrize("fails", ["the mark's read", "the records' listing", "the request"])
async def test_a_look_that_fails_does_not_stop_the_run_and_the_next_one_asks(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fails: str,  # noqa: F811
) -> None:
    await _synced_by_an_earlier_version(ws)
    ws.world.share("mine", reader(BOB))
    with monkeypatch.context() as m:
        if fails == "the mark's read":
            read = FakeSyncPointStore.get_sync_point

            async def read_all_but_the_mark(store: FakeSyncPointStore, key: str, **kwargs: bool) -> dict | None:
                return await (_down() if key.endswith(FILES_READ_AGAIN_SYNC_POINT_KEY) else read(store, key, **kwargs))

            m.setattr(FakeSyncPointStore, "get_sync_point", read_all_but_the_mark)
        elif fails == "the records' listing":
            m.setattr(ws.records, "get_records_by_status", _down)
        else:
            m.setattr(ws.records, "owe_full_sync", _down)
        await ws.sync()
    assert not ws.incomplete and (BOB, "USER", "READ") in ws.grants("mine")
    assert ws.records.full_syncs_owed == 0 and not _done(ws)
    line = logged_line(caplog.records, logging.WARNING, "is not known (RuntimeError)")
    assert_text_free([line], "store down", BOB)
    await ws.sync()
    assert ws.records.full_syncs_owed == 1


async def test_a_full_sync_that_cannot_store_that_it_read_every_file_still_ends_well(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    await _synced_by_an_earlier_version(ws)
    with monkeypatch.context() as m:
        _the_mark_is_not_written(m)
        await _full_sync(ws)
    assert not ws.incomplete and not _done(ws)
    line = logged_line(caplog.records, logging.WARNING, "could not be stored (RuntimeError)")
    assert_text_free([line], "store down")
    await ws.sync()
    assert ws.records.full_syncs_owed == 1

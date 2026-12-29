"""A folder moves into the folders selected for the sync. Drive reports the folder alone, so its contents are listed, and that
list may be behind Drive: each item we don't hold is read by its id before it is stored."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from google_behaviour_fakes import google_error
from test_drive_individual_sync_behaviour import Harness as PersonalDrive
from test_drive_workspace_sync_behaviour import (  # noqa: F401
    Workspace,
    no_pacing_delays,
    restart,
    stopped_sync,
)

from app.config.constants.arangodb import AppStatus
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.google.common.connector_google_exceptions import (
    DriveSyncIncomplete,
)
from app.connectors.sources.google.drive.utils import id_queue
from app.services.graph_db.common.record_visibility import in_connector_trash

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from google_behaviour_fakes import (
        ApiRequest,
        FakeEntitiesProcessor,
        FakeGoogleHttp,
        FakeSyncPointStore,
    )

ME, ALICE, BOB, TEAM = "me@example.com", "alice@example.com", "bob@example.com", "0ATEAM"
HOMES = ["personal, My Drive", "personal, shared drive", "Workspace, My Drive", "Workspace, shared drive"]


class Selection:
    """``picked`` is selected; ``box`` lies beside it with its files, none of them stored."""

    def __init__(self, harness: Any, root: str, owner: str | None, files: list[str]) -> None:  # noqa: ANN401
        self.harness, self.world, self.http, self.owner = harness, harness.world, harness.http, owner
        for folder in ("picked", "elsewhere", "box"):
            self.world.folder(folder, folder, parent=root, owner=owner)
        for name in files:
            self.world.add_item(name, f"{name}.txt", parent="box", owner=owner)
        harness.filters(folder_ids={"operator": "in", "type": "list", "value": ["picked"]})

    def stored(self, *names: str) -> list[bool]:
        return [n in self.harness.records.records for n in names]

    def live(self, name: str) -> bool:
        return name in self.harness.records.records and not in_connector_trash(self.harness.records.records[name])

    def lists_the_box_as_it_is_now(self) -> None:
        """From here on every list of the box's contents names what it held at this moment."""
        earlier = copy.deepcopy(self.world.files)

        def late(request: ApiRequest) -> object:
            if "'box' in parents" not in request.query.get("q", ""):
                return self.world._files_list(request)
            now, self.world.files = self.world.files, earlier
            try:
                return self.world._files_list(request)
            finally:
                self.world.files = now

        self.http.route("GET", "/drive/v3/files", late)

    def reads(self, name: str) -> int:
        return len(self.http.calls("GET", f"/drive/v3/files/{name}"))


@pytest.fixture(params=HOMES)
async def selection(
    request: pytest.FixtureRequest, google_http: FakeGoogleHttp, records: FakeEntitiesProcessor,
    sync_points: FakeSyncPointStore, service_account_info: dict[str, Any],
) -> AsyncIterator[Callable[..., Selection]]:
    personal, shared = request.param.startswith("personal"), request.param.endswith("shared drive")
    harness = (PersonalDrive(google_http, records, sync_points) if personal
               else Workspace(google_http, records, sync_points, service_account_info))
    who = ME if personal else ALICE
    if shared:
        harness.world.add_drive(TEAM, "Team", {who: "organizer"})
    yield lambda *files: Selection(
        harness, TEAM if shared else f"root-{who.split('@')[0]}", None if shared else who, list(files))
    await harness.connector.cleanup()


@pytest.mark.parametrize("change", ["deleted", "moved"])
@pytest.mark.parametrize("answer", ["late", "current"])
async def test_a_file_that_left_the_folder_earlier_is_not_stored(
    selection: Callable[..., Selection], answer: str, change: str,
) -> None:
    drive = selection("left", "stays")
    await drive.harness.sync()
    if answer == "late":
        drive.lists_the_box_as_it_is_now()
    drive.world.delete("left") if change == "deleted" else drive.world.move("left", "elsewhere")
    await drive.harness.sync()

    drive.world.move("box", "picked")
    await drive.harness.sync()
    assert drive.stored("box", "stays", "left") == [True, True, False]
    assert drive.reads("stays") == 1, "one read by id for each item we did not hold"
    await drive.harness.sync()
    assert drive.stored("left") == [False] and drive.reads("stays") == 1


@pytest.mark.parametrize("then", ["there", "gone", "moved"])
@pytest.mark.parametrize("fault", ["not read by id", "not read by id, and the feed stops"])
async def test_a_file_that_could_not_be_read_is_read_again_until_drive_answers(
    selection: Callable[..., Selection], fault: str, then: str,
) -> None:
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.lists_the_box_as_it_is_now()
    drive.world.move("box", "picked")
    drive.http.fail("GET", "/drive/v3/files/f", 503, "backendError")
    if "stops" in fault:
        drive.world.change_page_size = 1      # the change after the folder's is on a page of its own, which Drive refuses
        drive.world.rename("picked", "Picked")
        drive.harness.connector.batch_size = 1
        drive.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda _: drive.stored("box")[0])
        with contextlib.suppress(Exception):
            await drive.harness.sync()
    else:
        await drive.harness.sync()
        assert drive.harness.incomplete, "an item that could not be read leaves the run incomplete"
    assert drive.stored("box", "f") == [True, False]

    if then == "gone":
        drive.world.delete("f")
    elif then == "moved":
        drive.world.move("f", "elsewhere")
    drive.http.clear_faults()
    await drive.harness.sync()
    await drive.harness.sync()
    assert drive.stored("f", "g") == [then == "there", True]
    assert not drive.harness.incomplete
    before = drive.reads("f")
    await drive.harness.sync()
    assert drive.reads("f") == before, "answered, so it is not read again"


async def test_more_unread_files_than_a_run_reads_again_are_read_in_turn(
    selection: Callable[..., Selection], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.connectors.sources.google.drive.individual.connector as individual
    import app.connectors.sources.google.drive.team.connector as team

    monkeypatch.setattr(individual, "MAX_CHILDREN_READ_AGAIN", 2)
    monkeypatch.setattr(team, "MAX_FAILED_ITEMS", 2)
    files = [f"f{n}" for n in range(7)]
    drive = selection(*files)
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", r"/drive/v3/files/f\d", 503, "backendError")
    for _ in range(3):
        await drive.harness.sync()
    assert drive.stored("box") == [True] and not any(drive.stored(*files))

    drive.http.clear_faults()
    drive.world.delete("f6")
    counts, listed_again = [], []
    for _ in range(5):
        before = len(drive.http.calls("GET", "/drive/v3/files"))
        await drive.harness.sync()
        counts.append(sum(drive.stored(*files)))
        queries = [r.query.get("q", "") for r in drive.http.calls("GET", "/drive/v3/files")[before:]]
        listed_again.append(any("'box' in parents" in q and "mimeType" not in q for q in queries))
        assert not drive.harness.incomplete, "leaving some for the next run is no failure"
    assert counts[-1] == 6 and not drive.stored("f6")[0], f"all but the deleted one, in turn: {counts}"
    if drive.owner == ALICE:
        # The held feed of a Workspace user's My Drive is read again, and the changed folder's contents with it, each by its id.
        assert (counts, listed_again) == ([6] * 5, [True, *[False] * 4])
        return
    assert all(b - a <= 2 for a, b in zip([0, *counts], counts, strict=False)), f"at most two a run: {counts}"
    assert not any(listed_again), "the folder's contents are not listed again"


@pytest.mark.parametrize("reason", ["insufficientFilePermissions", "someNewReason"])
async def test_a_file_drive_refuses_five_runs_in_a_row_is_not_asked_for_again(
    selection: Callable[..., Selection], reason: str,
) -> None:
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", "/drive/v3/files/f", 403, reason)
    await drive.harness.sync()
    for _ in range(4):
        await drive.harness.sync()
        assert drive.harness.incomplete, "still waiting"
    await drive.harness.sync()
    await drive.harness.sync()
    assert not drive.harness.incomplete
    asked = drive.reads("f")
    await drive.harness.sync()
    assert drive.reads("f") == asked and drive.stored("f", "g") == [False, True]

    drive.http.clear_faults()
    drive.world.rename("f", "f2.txt")
    await drive.harness.sync()
    assert drive.stored("f") == [True], "its next change brings it"


@pytest.mark.parametrize(("status", "reason"), [(503, "backendError"), (429, "rateLimitExceeded"), (403, "userRateLimitExceeded")])
async def test_an_outage_or_a_rate_limit_never_ends_the_waiting(
    selection: Callable[..., Selection], status: int, reason: str,
) -> None:
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", "/drive/v3/files/f", status, reason)
    for _ in range(8):
        await drive.harness.sync()
        assert drive.harness.incomplete and drive.stored("f") == [False]
    drive.http.clear_faults()
    await drive.harness.sync()
    assert drive.stored("f") == [True] and not drive.harness.incomplete


@pytest.mark.parametrize(("status", "reason"), [(503, "backendError"), (403, "userRateLimitExceeded")])
async def test_refusals_with_other_failures_between_them_are_not_in_a_row(
    selection: Callable[..., Selection], status: int, reason: str,
) -> None:
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    for run in range(16):
        drive.http.clear_faults()
        drive.http.fail("GET", "/drive/v3/files/f", *((status, reason) if run % 2 else (403, "insufficientFilePermissions")))
        await drive.harness.sync()
        assert drive.harness.incomplete and drive.stored("f") == [False], run
    drive.http.clear_faults()
    await drive.harness.sync()
    assert drive.stored("f") == [True] and not drive.harness.incomplete


@pytest.mark.parametrize("between", ["nothing", "a timeout", "read, but not written"])
async def test_only_five_refusals_in_a_row_end_the_waiting(selection: Callable[..., Selection], between: str) -> None:
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    answer = {"now": "refused"}

    def read(request: ApiRequest) -> object:
        if answer["now"] == "no answer":
            raise TimeoutError("timed out")
        if answer["now"] == "refused":
            return google_error(403, "insufficientFilePermissions")
        return drive.world._files_get(request)

    async def run(now: str) -> None:
        answer["now"] = now
        drive.harness.connector = None      # as after a restart: only what was saved counts
        with contextlib.suppress(Exception):
            await drive.harness.sync()

    drive.http.route("GET", "/drive/v3/files/f", read)
    for _ in range(5):      # the first one finds it, the next four are counted
        await run("refused")
    if between == "a timeout":
        await run("no answer")
    elif between == "read, but not written":
        drive.harness.records.fail_writes_for.add("f")
        await run("read")
        drive.harness.records.fail_writes_for.clear()
    await run("refused")
    assert drive.stored("f") == [False]
    await run("read")
    await run("read")
    assert drive.stored("f") == [between != "nothing"]


async def test_a_file_that_never_answers_does_not_keep_other_changes_waiting(selection: Callable[..., Selection]) -> None:
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    never = {"on": True}

    def read(request: ApiRequest) -> object:
        if never["on"]:
            raise TimeoutError("timed out")
        return drive.world._files_get(request)

    drive.http.route("GET", "/drive/v3/files/f", read)
    for run in range(4):
        drive.world.add_item(f"n{run}", f"n{run}.txt", parent="picked", owner=drive.owner)
        await drive.harness.sync()
        assert drive.harness.incomplete and drive.stored("f", "g", f"n{run}") == [False, True, True], run
    never["on"] = False
    await drive.harness.sync()
    await drive.harness.sync()
    assert drive.stored("f") == [True] and not drive.harness.incomplete


@pytest.mark.parametrize("selection", [h for h in HOMES if h.startswith("Workspace")], indirect=True)
async def test_files_that_never_answer_do_not_stand_before_the_others(selection: Callable[..., Selection]) -> None:
    """Three of them come first; the fourth file only waits."""
    hang, files = {"f0", "f1", "f2"}, ["f0", "f1", "f2", "f3"]
    drive = selection(*files)
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", r"/drive/v3/files/f\d", 503, "backendError")
    await drive.harness.sync()
    assert drive.stored("box", *files) == [True] + [False] * 4
    drive.http.clear_faults()
    asked: list[str] = []

    def read(request: ApiRequest) -> object:
        asked.append(request.path.rsplit("/", 1)[-1])
        if asked[-1] in hang:
            raise TimeoutError("timed out")
        return drive.world._files_get(request)

    drive.http.route("GET", r"/drive/v3/files/f\d", read)
    for run in range(2):
        drive.world.add_item(f"n{run}", f"n{run}.txt", parent="picked", owner=drive.owner)
        await drive.harness.sync()
        assert drive.stored(f"n{run}") == [True] and drive.harness.incomplete, run
    assert drive.stored(*files) == [False, False, False, True]
    hang.clear()
    await drive.harness.sync()
    await drive.harness.sync()
    assert all(drive.stored(*files)) and not drive.harness.incomplete


@pytest.mark.parametrize("selection", [h for h in HOMES if h.startswith("Workspace")], indirect=True)
async def test_a_file_that_gave_no_answer_once_is_asked_for_again(
    selection: Callable[..., Selection], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three other files never answer."""
    import app.connectors.sources.google.drive.team.connector as team

    files = ["f0", "f1", "f2", "f3"]
    drive = selection(*files)
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", r"/drive/v3/files/f\d", 503, "backendError")
    await drive.harness.sync()
    drive.http.clear_faults()
    hang = {*files}

    def read(request: ApiRequest) -> object:
        if request.path.rsplit("/", 1)[-1] in hang:
            raise TimeoutError("timed out")
        return drive.world._files_get(request)

    drive.http.route("GET", r"/drive/v3/files/f\d", read)
    for _ in range(2):
        await drive.harness.sync()
    assert set(drive.harness.connector._ids_without_answer) == {*files}
    hang.remove("f3")
    for _ in range(2):
        await drive.harness.sync()
    assert drive.stored(*files) == [False, False, False, True]
    assert set(drive.harness.connector._ids_without_answer) == hang

    monkeypatch.setattr(team, "MAX_FAILED_ITEMS", 2)
    await drive.harness.sync()
    assert len(drive.harness.connector._ids_without_answer) == 2, "no more than that are remembered"


@pytest.mark.parametrize("selection", [h for h in HOMES if h.startswith("Workspace")], indirect=True)
async def test_a_sign_in_that_fails_still_ends_the_run(selection: Callable[..., Selection]) -> None:
    from google.auth.exceptions import RefreshError

    drive = selection("f0", "f1")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", r"/drive/v3/files/f\d", 503, "backendError")
    await drive.harness.sync()
    drive.http.clear_faults()
    asked: list[str] = []

    def read(request: ApiRequest) -> object:
        asked.append(request.path)
        raise RefreshError("invalid_grant")

    drive.http.route("GET", r"/drive/v3/files/f\d", read)
    drive.world.add_item("new", "new.txt", parent="picked", owner=drive.owner)
    with contextlib.suppress(Exception):
        await drive.harness.sync()
    assert len(set(asked)) == 1 and drive.stored("new", "f0", "f1") == [False] * 3
    drive.http.route("GET", r"/drive/v3/files/f\d", drive.world._files_get)
    for _ in range(3):
        await drive.harness.sync()
    assert all(drive.stored("new", "f0", "f1")) and not drive.harness.incomplete


@pytest.mark.parametrize("meanwhile", ["nothing", "the folder is renamed"])
async def test_a_file_that_could_not_be_read_is_read_again_after_a_later_write_failed(
    selection: Callable[..., Selection], meanwhile: str,
) -> None:
    """The folder is stored by then, so its contents are not listed again: in a Workspace My Drive not once it is renamed."""
    drive = selection("f", "g", "h")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", "/drive/v3/files/f", 503, "backendError")
    last = isinstance(drive.harness, Workspace) and drive.owner is None      # there the last batch fails, else one within the page
    drive.harness.connector.batch_size = 2 if last else 1
    drive.harness.records.fail_writes_for.add("h" if last else "g")
    with contextlib.suppress(Exception):
        await drive.harness.sync()
    assert drive.stored("box", "f", "h") == [True, False, False]
    drive.harness.connector = None      # as after a restart: only what was saved counts
    drive.harness.records.fail_writes_for.clear()
    drive.http.clear_faults()
    if meanwhile != "nothing":
        drive.world.rename("box", "Box")
    await drive.harness.sync()
    await drive.harness.sync()
    assert drive.stored("f") == [True]


@pytest.mark.parametrize("meanwhile", ["nothing", "the folder is renamed"])
@pytest.mark.parametrize("stopped", ["on the same page", "on a later page"])
async def test_a_file_that_could_not_be_read_is_read_again_after_a_stopped_sync(
    selection: Callable[..., Selection], stopped: str, meanwhile: str,
) -> None:
    drive = selection("f", "g", "h")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.world.change_page_size = 1
    drive.world.rename("picked", "Picked")
    drive.harness.connector.batch_size = 1
    drive.http.fail("GET", "/drive/v3/files/f", 503, "backendError")
    at = "/files/h" if stopped == "on the same page" else "/changes"
    await stopped_sync(drive.harness, lambda r: bool(drive.reads("f")) and drive.stored("box")[0] and r.path.endswith(at))
    assert drive.stored("box", "f") == [True, False]
    if meanwhile != "nothing":
        drive.world.rename("box", "Box")
    await drive.harness.sync()
    await drive.harness.sync()
    assert drive.stored("f") == [True]


class _Queue:
    """A sync point store of one queue; ``held`` keeps a write waiting."""

    def __init__(self, ids: list[str], error: Exception | None = None) -> None:
        self.point, self.error, self.held = {"ids": ids, "parts": 2, "gen": 3}, error, asyncio.Event()
        self.writing, self.done = asyncio.Event(), asyncio.Event()

    async def rewrite_sync_point(self, key: str, change: Callable[[dict], dict]) -> dict:
        assert key == "queue"
        self.writing.set()
        await self.held.wait()
        try:
            if self.error:
                raise self.error
            self.point = {**self.point, **change(self.point)}
            return self.point
        finally:
            self.done.set()


@pytest.mark.parametrize("meanwhile", ["another run writes the list", "a second stop", "the write fails", "the write hangs"])
async def test_what_a_stopped_sync_saves_joins_the_list_and_never_holds_the_stop(
    monkeypatch: pytest.MonkeyPatch, meanwhile: str,
) -> None:
    monkeypatch.setattr(id_queue, "SAVE_WHEN_STOPPED_SECONDS", 0.05 if meanwhile == "the write hangs" else 5)
    store, logger = _Queue(["old"], RuntimeError("no database") if meanwhile == "the write fails" else None), Mock()

    async def sync() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await id_queue.save_when_stopped(store, "queue", {"b", "a", "old"}, logger)
            raise

    run = asyncio.ensure_future(sync())
    await asyncio.sleep(0)
    run.cancel()
    await store.writing.wait()
    if meanwhile == "another run writes the list":
        store.point = {"ids": ["newer"], "parts": 1, "gen": 4}
    elif meanwhile == "a second stop":
        run.cancel()
    if meanwhile != "the write hangs":
        store.held.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 3)
    if meanwhile == "the write hangs":
        assert not store.done.is_set(), "the stop did not wait for it"
        store.held.set()
    await asyncio.wait_for(store.done.wait(), 3)
    joined = {"ids": ["old", "a", "b"], "parts": 2, "gen": 3}
    assert store.point == {
        "another run writes the list": {"ids": ["newer", "a", "b", "old"], "parts": 1, "gen": 4},
        "the write fails": {"ids": ["old"], "parts": 2, "gen": 3},
    }.get(meanwhile, joined)
    assert logger.warning.called == (meanwhile in ("the write fails", "the write hangs"))


@pytest.mark.parametrize("selection", [h for h in HOMES if not h.startswith("Workspace")], indirect=True)
async def test_an_id_saved_late_stays_on_the_list_a_personal_drives_next_run_replaces(
    selection: Callable[..., Selection], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.connectors.sources.google.drive.individual.connector as individual

    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", "/drive/v3/files/f", 503, "backendError")
    await drive.harness.sync()
    drive.http.clear_faults()
    read, late = id_queue.read_id_queue, []

    async def read_then_a_stopped_syncs_save_ends(sync_point: object, key: str) -> list[str]:
        waiting = await read(sync_point, key)
        if waiting and not late:
            late.append(key)
            await id_queue.save_when_stopped(sync_point, key, {"late"}, Mock())
        return waiting

    monkeypatch.setattr(individual, "read_id_queue", read_then_a_stopped_syncs_save_ends)
    await drive.harness.sync()
    assert drive.stored("f") == [True]
    assert late and await read(drive.harness.connector.drive_delta_sync_point, late[0]) == ["late"]


async def test_a_file_drive_showed_in_between_is_not_given_up_though_that_sync_was_stopped(
    selection: Callable[..., Selection],
) -> None:
    """Five refusals in a row end the asking. Four, one reading that worked in a sync stopped after it, and one more
    are not in a row."""
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    points = drive.harness.sync_points

    def refusals() -> str:
        return str([v["refused_reads"] for v in points.sync_points.values() if v.get("refused_reads")])

    drive.http.fail("GET", "/drive/v3/files/g", 503, "backendError")
    drive.http.fail("GET", "/drive/v3/files/f", 403, "someNewReason")
    for _ in range(8):
        await drive.harness.sync()
        if ":4'" in refusals():
            break
    assert ":4'" in refusals() and drive.stored("f", "g") == [False, False]
    drive.http.clear_faults()
    asked = drive.reads("f")
    await stopped_sync(drive.harness, lambda r: drive.reads("f") > asked and r.path.endswith("/files/g"))
    assert drive.stored("f") == [False]
    drive.http.fail("GET", "/drive/v3/files/f", 403, "someNewReason")
    await drive.harness.sync()
    drive.http.clear_faults()
    await drive.harness.sync()
    await drive.harness.sync()
    assert drive.stored("f") == [True]


@pytest.mark.parametrize("reason", ["insufficientFilePermissions", "someNewReason"])
async def test_a_listed_file_drive_refuses_once_comes_with_the_next_sync(
    selection: Callable[..., Selection], reason: str,
) -> None:
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", "/drive/v3/files/f", 403, reason)
    await drive.harness.sync()
    assert drive.stored("f", "g") == [False, True]
    drive.http.clear_faults()
    await drive.harness.sync()
    assert drive.stored("f") == [True]


async def test_the_waiting_files_get_fewer_while_one_keeps_failing(
    selection: Callable[..., Selection], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.connectors.sources.google.drive.individual.connector as individual
    import app.connectors.sources.google.drive.team.connector as team

    monkeypatch.setattr(individual, "MAX_CHILDREN_READ_AGAIN", 2)
    monkeypatch.setattr(team, "MAX_FAILED_ITEMS", 2)
    files = [f"f{n}" for n in range(7)]
    drive = selection(*files)
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", r"/drive/v3/files/f\d", 503, "backendError")
    await drive.harness.sync()
    drive.http.clear_faults()
    drive.http.fail("GET", "/drive/v3/files/f0", 503, "backendError")
    for n in range(12):      # and in every run another change fails for the first time
        drive.world.add_item(f"n{n}", f"n{n}.txt", parent="picked", owner=drive.owner)
        drive.http.fail("GET", f"/drive/v3/files/n{n}/permissions", 503, "backendError")
        drive.http.fail("GET", f"/drive/v3/files/n{n}", 503, "backendError")
        await drive.harness.sync()
    drive.http.clear_faults()
    drive.http.fail("GET", "/drive/v3/files/f0", 503, "backendError")
    for _ in range(12):
        await drive.harness.sync()
    # So many other changes failed that a Workspace shared drive was listed in full, which names f0 where it is.
    relisted = drive.owner is None and isinstance(drive.harness, Workspace)
    assert drive.stored(*files) == [relisted, *[True] * 6]
    waiting = {
        str(i).split(":")[0]
        for point in drive.harness.sync_points.sync_points.values()
        for field in ("ids", "failed_items", "feed_failed_items") for i in point.get(field) or []
    }
    assert waiting == {"f0"}, "an answered file leaves the list"


@pytest.mark.parametrize("selection", ["personal, shared drive"], indirect=True)
async def test_a_file_whose_sharing_drive_refuses_does_not_leave_every_run_incomplete(
    selection: Callable[..., Selection],
) -> None:
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", "/drive/v3/files/f/permissions", 403, "someNewReason")
    await drive.harness.sync()
    assert drive.harness.incomplete and drive.stored("f", "g") == [False, True]
    for _ in range(6):
        await drive.harness.sync()
    assert not drive.harness.incomplete and drive.stored("f") == [False]


@pytest.mark.parametrize("between", ["nothing", "an outage", "a failed write"])
@pytest.mark.parametrize("selection", ["personal, shared drive"], indirect=True)
async def test_only_five_runs_in_a_row_with_the_sharing_refused_end_the_waiting(
    selection: Callable[..., Selection], between: str,
) -> None:
    """The file itself is read by its id each time."""
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")

    async def run(*fault: int | str) -> None:
        drive.http.clear_faults()
        if fault:
            drive.http.fail("GET", "/drive/v3/files/f/permissions", *fault)
        drive.harness.connector = None      # as after a restart: only what was saved counts
        with contextlib.suppress(Exception):
            await drive.harness.sync()

    for _ in range(5):      # the first one finds it, the next four are counted
        await run(403, "someNewReason")
        assert drive.harness.incomplete, "still waiting"
    if between == "an outage":
        await run(503, "backendError")
    elif between == "a failed write":
        drive.harness.records.fail_writes_for.add("f")
        await run()
        drive.harness.records.fail_writes_for.clear()
    await run(403, "someNewReason")
    assert drive.stored("f") == [False]
    await run()
    await run()
    assert drive.stored("f") == [between != "nothing"]


@pytest.mark.parametrize("selection", [h for h in HOMES if h.startswith("Workspace")], indirect=True)
async def test_a_file_whose_sharing_drive_refuses_does_not_wait_in_a_workspace(selection: Callable[..., Selection]) -> None:
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", "/drive/v3/files/f/permissions", 403, "someNewReason")
    await drive.harness.sync()
    assert drive.stored("f", "g") == [True, True] and not drive.harness.incomplete


@pytest.mark.parametrize("selection", ["Workspace, shared drive"], indirect=True)
async def test_files_that_only_wait_on_the_queue_are_read_though_nothing_changed(
    selection: Callable[..., Selection],
) -> None:
    """After the drive was listed again: no file failed in this run, and the feed has no news."""
    drive = selection("f", "g")
    await drive.harness.sync()
    drive.world.move("box", "picked")
    drive.http.fail("GET", "/drive/v3/files/f", 503, "backendError")
    await drive.harness.sync()
    await drive.harness.sync()
    points = drive.harness.sync_points.sync_points
    [key] = [k for k in points if k.endswith(TEAM) and points[k].get("failed_items") == ["f"]]
    points[key]["failed_items"] = []
    connector, user_id = drive.harness.connector, drive.world.users[ALICE].user_id
    await connector._write_id_queue(f"feed_failed_queue_{user_id}_{TEAM}", ["f"], read=[])
    drive.http.clear_faults()
    await drive.harness.sync()
    await drive.harness.sync()
    assert drive.stored("f") == [True]


@pytest.mark.parametrize("failure", [(403, "insufficientFilePermissions"), (429, "rateLimitExceeded"), (500, "backendError")])
@pytest.mark.parametrize("folder", ["moved into the selection", "behind a shortcut"])
async def test_a_folder_that_cannot_be_listed_keeps_no_later_change_waiting(
    selection: Callable[..., Selection], folder: str, failure: tuple[int, str],
) -> None:
    drive = selection("f")
    drive.world.add_item("beside", "beside.txt", parent="picked", owner=drive.owner)
    drive.world.add_item("later", "later.txt", parent="picked", owner=drive.owner)
    if folder == "behind a shortcut":
        drive.harness.filters()
        drive.world.add_shortcut("link", "Link", parent="picked", owner=drive.owner, target_id="box")
    await drive.harness.sync()
    assert not drive.harness.incomplete and drive.stored("beside", "later") == [True, True]

    drive.http.fail("GET", "/drive/v3/files", *failure, when=lambda r: "'box' in parents" in str(r.query.get("q")))
    if folder == "behind a shortcut":
        drive.world.rename("link", "Link 2")
    else:
        drive.world.move("box", "picked")
    await drive.harness.sync()
    assert drive.harness.incomplete
    drive.world.delete("later")
    for n in range(6):
        drive.world.add_item(f"new-{n}", f"new-{n}.txt", parent="picked", owner=drive.owner)
        await drive.harness.sync()
        assert drive.harness.incomplete, "asked for on every run"
        assert drive.stored(f"new-{n}", "later", "beside", "picked", "box") == [True, False, True, True, True]
    if folder == "moved into the selection":
        assert drive.stored("f") == [False], "nothing is stored that was not read"

    drive.http.clear_faults()
    await drive.harness.sync()
    await drive.harness.sync()
    assert drive.stored("box", "f", "beside", "later") == [True, True, True, False] and not drive.harness.incomplete


def unlisted(drive: Selection, folder: str, failure: tuple[int, str]) -> None:
    drive.http.fail("GET", "/drive/v3/files", *failure, when=lambda r: f"'{folder}' in parents" in str(r.query.get("q")))


@pytest.mark.parametrize("failure", [(403, "insufficientFilePermissions"), (429, "rateLimitExceeded"), (500, "backendError")])
async def test_what_changes_below_a_folder_that_cannot_be_listed_is_placed_by_the_folders_above_it(
    selection: Callable[..., Selection], failure: tuple[int, str],
) -> None:
    drive = selection()
    new = {"owner": drive.owner}
    drive.world.folder("inner", "inner", parent="picked", **new)
    for folder in ("deep", "leaves"):
        drive.world.folder(folder, folder, parent="inner", **new)
        drive.world.add_item(f"{folder}-f", f"{folder}-f.txt", parent=folder, **new)
    drive.world.add_item("goes", "goes.txt", parent="deep", **new)
    drive.world.add_item("stays", "stays.txt", parent="deep", **new)
    await drive.harness.sync()
    assert all(drive.stored("deep-f", "leaves-f", "goes", "stays")) and not drive.harness.incomplete

    unlisted(drive, "inner", failure)
    drive.world.add_item("early", "early.txt", parent="elsewhere", **new)      # its change comes before its folder's
    drive.world.folder("below", "below", parent="elsewhere", **new)
    drive.world.folder("new", "new", parent="deep", **new)
    drive.world.move("below", "new")
    drive.world.move("early", "below")
    drive.world.add_item("outside", "outside.txt", parent="elsewhere", **new)
    drive.world.move("stays", "new")
    drive.world.move("goes", "elsewhere")
    drive.world.move("leaves", "elsewhere")
    for _ in range(3):
        await drive.harness.sync()
        assert drive.harness.incomplete, "what is below the folder is not known in full"
        assert drive.stored("inner", "deep", "deep-f", "new", "below", "early", "stays") == [True] * 7
        assert drive.stored("goes", "leaves", "leaves-f", "outside") == [False] * 4
    drive.world.rename("leaves-f", "Renamed")
    await drive.harness.sync()
    assert drive.stored("leaves-f") == [False], "a folder that left is no longer taken for selected"

    drive.http.clear_faults()
    await drive.harness.sync()
    assert not drive.harness.incomplete
    assert drive.stored("inner", "deep", "deep-f", "new", "below", "early", "stays") == [True] * 7
    assert drive.stored("goes", "leaves", "leaves-f", "outside") == [False] * 4


@pytest.mark.parametrize("then", ["left", "stayed"])
async def test_an_item_whose_folder_cannot_be_read_waits_while_the_selection_is_not_known(
    selection: Callable[..., Selection], then: str,
) -> None:
    drive = selection()
    drive.world.folder("inner", "inner", parent="picked", owner=drive.owner)
    drive.world.add_item("f", "f.txt", parent="inner", owner=drive.owner)
    await drive.harness.sync()

    unlisted(drive, "inner", (500, "backendError"))
    unlisted(drive, "picked", (500, "backendError"))
    drive.world.folder("new", "new", parent="inner" if then == "stayed" else "elsewhere", owner=drive.owner)
    drive.http.fail("GET", "/drive/v3/files/new", 500, "backendError")
    drive.world.move("f", "new")
    for _ in range(3):
        await drive.harness.sync()
        assert drive.harness.incomplete and drive.stored("f") == [True], "nobody can tell, so it is not removed"

    drive.http.clear_faults()
    await drive.harness.sync()
    await drive.harness.sync()
    assert drive.stored("f") == [then == "stayed"] and not drive.harness.incomplete


async def test_an_item_that_waits_is_kept_when_its_page_brings_nothing_to_store(selection: Callable[..., Selection]) -> None:
    """It is all that changed, and the feed moves on after five runs, so only the list of waiting items still names it."""
    drive = selection()
    drive.world.folder("inner", "inner", parent="picked", owner=drive.owner)
    drive.world.add_item("f", "f.txt", parent="inner", owner=drive.owner)
    await drive.harness.sync()
    assert drive.stored("f") == [True]

    unlisted(drive, "inner", (500, "backendError"))
    drive.http.fail("GET", "/drive/v3/files/box", 500, "backendError")
    drive.world.move("f", "box")
    for _ in range(7):
        await drive.harness.sync()
        assert drive.harness.incomplete and drive.stored("f") == [True], "nobody can tell where it is"
        await restart(drive.harness)
    drive.http.clear_faults()
    for _ in range(2):
        await drive.harness.sync()
    assert drive.stored("f") == [False] and not drive.harness.incomplete


@pytest.mark.parametrize("then", ["stays", "leaves"])
async def test_a_folder_owed_a_listing_is_listed_though_the_folder_above_it_could_not_be(
    selection: Callable[..., Selection], then: str,
) -> None:
    drive = selection("f")
    await drive.harness.sync()
    unlisted(drive, "box", (500, "backendError"))
    drive.world.move("box", "picked")
    await drive.harness.sync()
    assert drive.stored("box", "f") == [True, False] and drive.harness.incomplete

    drive.http.clear_faults()
    unlisted(drive, "picked", (500, "backendError"))
    if then == "leaves":
        drive.world.move("box", "elsewhere")
    for _ in range(2):
        await drive.harness.sync()
        assert drive.harness.incomplete and drive.stored("box", "f") == [then == "stays"] * 2
    drive.http.clear_faults()
    await drive.harness.sync()
    assert not drive.harness.incomplete and drive.stored("box", "f") == [then == "stays"] * 2


async def test_the_first_sync_waits_until_every_selected_folder_can_be_listed(selection: Callable[..., Selection]) -> None:
    drive = selection()
    drive.world.folder("inner", "inner", parent="picked", owner=drive.owner)
    drive.world.folder("deep", "deep", parent="inner", owner=drive.owner)
    drive.world.add_item("f", "f.txt", parent="deep", owner=drive.owner)
    unlisted(drive, "inner", (403, "insufficientFilePermissions"))
    for _ in range(2):
        with contextlib.suppress(Exception):
            await drive.harness.sync()
        assert drive.stored("f") == [False]

    drive.http.clear_faults()
    await drive.harness.sync()
    assert drive.stored("inner", "deep", "f") == [True] * 3, "listed in full, though its folder was not known at first"


def below_a_folder(drive: Selection, parent: str) -> None:
    drive.harness.filters()
    drive.world.folder("dir", "dir", parent=parent, owner=drive.owner)
    drive.world.add_item("doc", "doc.txt", parent="dir", owner=drive.owner)
    drive.world.folder("sub", "sub", parent="dir", owner=drive.owner)
    drive.world.add_item("deep", "deep.txt", parent="sub", owner=drive.owner)


async def test_what_is_below_a_folder_back_from_the_trash_is_back_too(selection: Callable[..., Selection]) -> None:
    """Drive reports the folder alone, when it goes and when it returns."""
    drive = selection()
    below_a_folder(drive, "picked")
    await drive.harness.sync()
    for item in ("doc", "sub", "deep"):     # in the trash with their folder, which alone is reported
        drive.world.files[item].meta["trashed"] = True
    drive.world.trash("dir")
    await drive.harness.sync()
    assert not any(drive.live(i) for i in ("dir", "doc", "sub", "deep"))

    for item in ("sub", "deep"):            # "doc" stays there
        drive.world.files[item].meta["trashed"] = False
    drive.world.untrash("dir")
    await drive.harness.sync()
    await drive.harness.sync()
    assert [drive.live(i) for i in ("dir", "sub", "deep", "doc")] == [True, True, True, False]
    assert not drive.harness.incomplete
    before = len(drive.http.calls("GET", "/drive/v3/files"))
    await drive.harness.sync()
    listed = [r for r in drive.http.calls("GET", "/drive/v3/files")[before:] if "in parents" in str(r.query.get("q"))]
    assert not listed, "listed once"


async def test_what_is_below_a_folder_that_moved_into_a_shared_drive_comes_with_it(
    selection: Callable[..., Selection],
) -> None:
    """From My Drive or from another shared drive, whose feed reports it as well."""
    drive = selection()
    drive.world.add_drive("0ATWO", "Two", {drive.owner or next(iter(drive.world.drives[TEAM]["members"])): "organizer"})
    below_a_folder(drive, "picked")
    await drive.harness.sync()
    before = drive.world.files["dir"].meta.get("driveId")
    for item in ("dir", "doc", "sub", "deep"):
        drive.world.files[item].meta["driveId"] = "0ATWO"
        drive.world.files[item].meta.pop("owners", None)
    drive.world.move("dir", "0ATWO")
    if before:
        moved = drive.world.log[-1]
        drive.world.log.append(type(moved)(len(drive.world.log) + 1, "dir", before, moved.affected))
    for _ in range(3):
        await drive.harness.sync()
    records = drive.harness.records.records
    assert {i: i in records and records[i].external_record_group_id for i in ("dir", "doc", "sub", "deep")} == dict.fromkeys(
        ("dir", "doc", "sub", "deep"), "0ATWO")
    assert not drive.harness.incomplete


async def test_the_connector_shows_a_run_that_could_not_list_a_folder_as_failed(selection: Callable[..., Selection]) -> None:
    drive = selection()
    drive.world.folder("inner", "inner", parent="picked", owner=drive.owner)
    await drive.harness.sync()
    store = AsyncMock()
    store.get_document.return_value = {"id": "c1", "status": AppStatus.SYNCING.value}

    async def shown() -> tuple[str, str]:
        store.update_node.reset_mock()
        with contextlib.suppress(DriveSyncIncomplete):  # recorded first, then passed on
            await run_sync_task(drive.harness.connector, "c1", store, logging.getLogger("test"), start_status=AppStatus.SYNCING.value)
        [ended] = [c.args[2] for c in store.update_node.await_args_list if c.args[2].get("status") == AppStatus.IDLE.value]
        return ended[ConnectorStateKeys.LAST_SYNC_OUTCOME], json.dumps(ended, default=str)

    unlisted(drive, "inner", (500, "backendError"))
    drive.world.add_item("f", "f.txt", parent="inner", owner=drive.owner)
    outcome, text = await shown()
    assert outcome == "failed" and "could not be" in text, text
    drive.http.clear_faults()
    assert (await shown())[0] == "succeeded"

"""The line a minute that says what a running Drupal Wiki sync is doing (``drupal_wiki.progress``)."""

import asyncio
import logging
import pathlib
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.connectors.sources.drupal_wiki import progress
from app.connectors.sources.drupal_wiki.progress import SyncWatch
from app.sources.client.http.http_response import HTTPResponse

TEAM = "the pages of the space 12 'Team' (4 of 35)"
MEMORY = ". This process holds 943 MB"


class Clock:
    """Moves only when a test moves it, and then lets the watch write the report that is due."""

    def __init__(self, caplog: pytest.LogCaptureFixture) -> None:
        self.now = 1000.0
        self._caplog = caplog

    def report(self, watch: SyncWatch, after: float = 60.0) -> tuple[int, str]:
        self.now += after
        timer = watch._timer
        report, args = timer._callback, timer._args
        timer.cancel()
        report(*args)
        record = self._caplog.records[-1]
        return record.levelno, record.getMessage()


@pytest.fixture
def clock(caplog: pytest.LogCaptureFixture) -> Iterator[Clock]:
    caplog.set_level(logging.INFO)
    clock = Clock(caplog)
    with patch.object(progress, "time", SimpleNamespace(monotonic=lambda: clock.now)), \
            patch.object(progress, "_memory", lambda: MEMORY):
        yield clock


@pytest.fixture
def watch() -> SyncWatch:
    return SyncWatch(logging.getLogger("test.drupal_wiki.progress"))


def answer(seconds: float) -> HTTPResponse:
    response = httpx.Response(200)
    response.elapsed = timedelta(seconds=seconds)
    return HTTPResponse(response)


@pytest.mark.asyncio
async def test_a_sync_that_gets_on_says_how_far(watch: SyncWatch, clock: Clock) -> None:
    watch.start()
    watch.enter(TEAM)
    for page in (1, 2):
        watch.begin(f"page {page}")
        watch.answered(f"reading the attachments of page {page}", answer(0.25 * page))
    watch.saved += 7

    assert clock.report(watch) == (logging.INFO, (
        f"Drupal Wiki sync, minute 1, in {TEAM}: 2 done, 7 record(s) saved, 2 answer(s) from the wiki, 0.38 s each with our "
        f"own waits, in the last 60 s{MEMORY}"
    ))
    # Only what is new since the last report
    watch.saved += 1
    assert clock.report(watch) == (logging.INFO, (
        f"Drupal Wiki sync, minute 2, in {TEAM}: 0 done, 1 record(s) saved, 0 answer(s) from the wiki, in the last 60 s{MEMORY}"
    ))


@pytest.mark.asyncio
async def test_the_same_answer_for_ever_becomes_a_warning_that_names_the_page(watch: SyncWatch, clock: Clock) -> None:
    async def list_page_attachments() -> None:
        await asyncio.Event().wait()

    async def fetch_pages() -> AsyncIterator[int]:
        await list_page_attachments()
        yield 1

    async def sync() -> None:
        watch.start()
        watch.enter(TEAM)
        watch.begin("page 733")
        async for _ in fetch_pages():
            pass

    def report() -> tuple[int, str]:
        for _ in range(500):
            watch.answered("reading the attachments of page 733", answer(0.1))
        return clock.report(watch)

    run = asyncio.create_task(sync())
    await asyncio.sleep(0)
    try:
        # The page begins in the first minute, so the count of minutes without progress starts after it.
        assert [report()[0] for _ in range(2)] == [logging.INFO] * 2
        for minute, still in ((3, 120), (4, 180)):
            assert report() == (logging.WARNING, (
                f"Drupal Wiki sync, minute {minute}, in {TEAM} (last begun: page 733): nothing done for {still} s, because "
                "reading the attachments of page 733 does not come to an end: the wiki answered 500 time(s) in the last 60 s, "
                f"0.10 s each with our own waits. Where: sync > fetch_pages > list_page_attachments > wait{MEMORY}"
            ))
        watch.begin("page 734")
        assert [report()[0] for _ in range(3)] == [logging.INFO, logging.INFO, logging.WARNING]
    finally:
        run.cancel()


@pytest.mark.asyncio
async def test_a_wiki_that_says_nothing_is_a_warning_too(watch: SyncWatch, clock: Clock) -> None:
    watch.start()
    watch.enter(TEAM)
    assert [clock.report(watch)[0] for _ in range(2)] == [logging.INFO] * 2
    assert clock.report(watch)[1].startswith(
        f"Drupal Wiki sync, minute 3, in {TEAM}: nothing done for 120 s, because it waits for the last call named here. The wiki "
        "has not answered yet. Where: "
    )
    watch.answered("reading the list of people", answer(1))
    assert [clock.report(watch)[0] for _ in range(2)] == [logging.INFO] * 2
    assert "The wiki's last answer was to reading the list of people. Where: " in clock.report(watch)[1]
    watch.stop()


# The calls as a running instance logged them, shortened
@pytest.mark.parametrize(("calls", "waits_for"), [
    ("_list_page_attachments > execute > send > _send_single_request > handle_async_request > _receive_response_headers",
     "the wiki"),
    ("_fetch_pages > list_pages > execute > send > aread > aiter_bytes > aiter_raw > _receive_response_body", "the wiki"),
    ("_list_page_attachments > execute > send > _send_single_request > handle_async_request > acquire > acquire",
     "its turn, since PipesHub limits its own requests to the wiki"),
    ("_list_page_attachments > execute > send > _send_single_request > handle_async_request > sleep",
     "the next try, since the wiki failed or asked PipesHub to slow down (a line above names that answer)"),
    ("_build_page_records > get_record_by_external_id > transaction > begin_transaction > _open_transaction > _connect > recv",
     "PipesHub's own database"),
    ("_save_records > on_new_records > _bump_epochs > bump > execute_command > get_connection > connect", "Redis"),
    ("_sync_pages > something_new > wait", "the last call named here"),
])
def test_the_warning_says_for_whom_it_waits(calls: str, waits_for: str) -> None:
    assert progress._waits_for(calls.split(" > ")) == waits_for


def test_the_calls_are_told_without_what_says_nothing() -> None:
    assert progress._shortened(
        "_run_sync_alone > run_sync > _run_phases > _run_phase > _sync_pages > execute > execute > send > wait".split(" > ")
    ) == "_sync_pages > execute > send > wait"
    assert progress._shortened([]) == "an unknown call"


def test_the_build_is_named_where_the_image_knows_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_VERSION", raising=False)
    monkeypatch.setenv("GIT_COMMIT", "744b832ca8c189c69489bb9b5cc7a9e48231189f")
    assert progress.build() == " (744b832ca8c)"
    monkeypatch.delenv("GIT_COMMIT")  # run from source
    assert progress.build() == ""


@pytest.mark.asyncio
async def test_a_wiki_that_answers_slowly_is_not_taken_for_one_that_stands_still(watch: SyncWatch, clock: Clock) -> None:
    watch.start()
    for page in range(4):
        # Nothing is finished or saved, but each answer is about another page.
        watch.answered(f"reading the attachments of page {page}", answer(20))
        level, line = clock.report(watch)
        assert level == logging.INFO and "1 answer(s) from the wiki, 20.00 s each with our own waits" in line


@pytest.mark.asyncio
async def test_a_report_that_comes_late_says_the_time_it_covers(watch: SyncWatch, clock: Clock) -> None:
    # A blocked event loop holds the timer up too.
    watch.start()
    assert "in the last 200 s" in clock.report(watch, after=200)[1]
    assert "nothing done for 260 s, because" in clock.report(watch)[1]


@pytest.mark.asyncio
async def test_an_error_in_one_report_does_not_end_the_reports(watch: SyncWatch, clock: Clock) -> None:
    watch.start()
    with patch.object(progress, "_memory", side_effect=RuntimeError("broken")), pytest.raises(RuntimeError):
        clock.report(watch)
    assert clock.report(watch)[1].startswith("Drupal Wiki sync, minute 2")


@pytest.mark.asyncio
async def test_the_timer_reports_until_the_run_is_over(watch: SyncWatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    with patch.object(progress, "REPORT_EVERY_S", 0.01):
        watch.start()
        for _ in range(1000):
            if len(caplog.records) >= 2:
                break
            await asyncio.sleep(0.01)
        watch.stop()
        assert len(caplog.records) >= 2
        caplog.clear()
        await asyncio.sleep(0.1)
    assert caplog.records == []


def test_the_memory_counts_what_is_swapped_out(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    status = "Name:\tpython\nVmPeak:\t 9000000 kB\nVmRSS:\t  800000 kB\nRssAnon:\t  102400 kB\nVmSwap:\t  204800 kB\n"
    path = MagicMock()
    monkeypatch.setattr(progress, "Path", MagicMock(return_value=path))
    monkeypatch.setattr(progress, "CGROUP", tmp_path)
    path.read_text.return_value = status
    assert progress._memory() == ". This process holds 300 MB"
    # What the container's memory limit counts, without the files it only keeps at hand
    (tmp_path / "memory.stat").write_text("anon 2147483648\nfile 999999999999\n")
    (tmp_path / "memory.max").write_text("3221225472\n")
    assert progress._memory() == ". This process holds 300 MB, all programs in its container 2048 of 3072 MB"
    (tmp_path / "memory.max").write_text("max\n")  # no limit
    assert progress._memory() == ". This process holds 300 MB"
    path.read_text.side_effect = FileNotFoundError  # not Linux
    assert progress._memory() == ""


def test_an_answer_without_a_measured_time_still_counts(watch: SyncWatch) -> None:
    # httpx raises when asked for the time of an answer nobody read. A log line must never end a sync.
    watch.answered("reading the list of spaces", HTTPResponse(httpx.Response(200)))
    watch.answered("a GraphQL query")
    assert (watch.answers, watch.answers_s) == (2, 0.0)


@pytest.mark.asyncio
async def test_a_second_run_starts_from_zero(watch: SyncWatch) -> None:
    watch.start()
    watch.enter("groups")
    watch.begin("group 5")
    watch.answered("reading the members of group 5")
    watch.start()
    assert (watch.where, watch.item, watch.answer, watch.done, watch.answers) == ("the start", "", "", 0, 0)
    watch.stop()

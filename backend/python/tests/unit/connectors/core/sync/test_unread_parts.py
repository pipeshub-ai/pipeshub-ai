"""A run that went past a part of the source it could not read ends ``partial``, incremental runs included.

``full_sync_coverage`` cannot say so for an incremental run: it answers what a full sync may unlink, and a run that reads
only changes is never complete by it. The connectors count what they left unread instead (``note_unread_parts``).
"""

import contextlib
import logging
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import AppStatus
from app.connectors.core.constants import ConnectorStateKeys as Keys
from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    log_sync_finished,
    note_unread_parts,
    reset_run_stats,
    unread_parts,
)
from app.connectors.core.sync.sync_progress import parse_run_history
from app.connectors.core.sync.sync_runner import run_sync_task
from app.utils.logger import log_record_fields

_LOG = logging.getLogger("test.unread_parts")


async def _run(run_sync: Callable[[], Awaitable[None]], caplog: pytest.LogCaptureFixture, *, status: str = AppStatus.SYNCING.value) -> tuple[dict, dict]:
    """The app document's end write and the fields of the ``sync_run.end`` line."""
    caplog.clear()
    caplog.set_level(logging.INFO, logger=_LOG.name)
    graph = AsyncMock()
    graph.get_document.return_value = {"id": "c1", "status": status}
    connector = MagicMock()
    connector.run_sync = run_sync
    with contextlib.suppress(RuntimeError):
        await run_sync_task(connector, "c1", graph, _LOG, start_status=status)
    (idle,) = [c.args[2] for c in graph.update_node.await_args_list if c.args[2].get("status") == AppStatus.IDLE.value]
    (end,) = [log_record_fields(r) for r in caplog.records if r.getMessage() == "sync_run.end"]
    return idle, end


@pytest.mark.parametrize("status", [AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value])
async def test_a_run_that_left_parts_unread_is_partial_and_the_next_clean_one_succeeds(caplog: pytest.LogCaptureFixture, status: str) -> None:
    async def skips_two() -> None:
        note_unread_parts()
        note_unread_parts()

    idle, end = await _run(skips_two, caplog, status=status)

    assert (idle[Keys.LAST_SYNC_OUTCOME], end["outcome"], end["parts_unread"]) == ("partial", "partial", 2)
    # It is a result, not a request: no full sync or other run is owed, and it is no failure in a row.
    assert not idle.get(Keys.PENDING_FULL_SYNC) and not idle.get(Keys.PENDING_RESYNC)
    assert idle[Keys.FAILED_SYNCS_IN_A_ROW] == 0

    async def reads_all() -> None:
        return None

    idle, end = await _run(reads_all, caplog, status=status)

    assert (idle[Keys.LAST_SYNC_OUTCOME], end["outcome"], end.get("parts_unread")) == ("succeeded", "success", None)


@pytest.mark.parametrize(("skipped", "error"), [
    ("library Plans at https://contoso.example/Plans?web=1 is unreadable",
     {"code": "incomplete", "detail": "library Plans at https://contoso.example/Plans?… is unreadable"}),
    (3, None),
    ("", None),
], ids=["a text", "a count", "nothing"])
async def test_the_connectors_card_names_what_a_partial_run_left_out(skipped: object, error: dict | None) -> None:
    async def skips_one() -> None:
        note_unread_parts()
        connector.last_sync_summary = {"skipped": skipped}

    connector, graph = MagicMock(run_sync=skips_one), AsyncMock()
    graph.get_document.return_value = {"id": "c1", "status": AppStatus.SYNCING.value}

    await run_sync_task(connector, "c1", graph, _LOG, start_status=AppStatus.SYNCING.value)

    (idle,) = [c.args[2] for c in graph.update_node.await_args_list if c.args[2].get("status") == AppStatus.IDLE.value]
    (run,) = parse_run_history(idle[Keys.SYNC_RUNS])
    assert (run["outcome"], run.get("error")) == ("partial", error)


async def test_a_run_that_failed_stays_failed(caplog: pytest.LogCaptureFixture) -> None:
    async def fails() -> None:
        note_unread_parts()
        raise RuntimeError("everything failed")

    idle, _ = await _run(fails, caplog)

    assert idle[Keys.LAST_SYNC_OUTCOME] == "failed"


def test_the_last_line_is_a_success_only_when_nothing_was_left_out(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOG.name)
    token = bind_run_stats(SyncRunStats())

    log_sync_finished(_LOG, "Files")
    log_sync_finished(_LOG, "Files", items_to_retry=3)
    note_unread_parts(2)
    log_sync_finished(_LOG, "Files", items_to_retry=3)
    reset_run_stats(token)

    assert caplog.messages == [
        "Files sync completed successfully",
        "Files sync finished in part: items to retry 3",
        "Files sync finished in part: parts not read 2, items to retry 3",
    ]


def test_outside_a_run_nothing_is_counted() -> None:
    note_unread_parts()
    assert unread_parts() == 0

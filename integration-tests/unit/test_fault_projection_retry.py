"""The fault worker's journal projection waits out a Node restart (OPS1.1 graceful stop, one Node).

The CI failure: the Node finished the run, stopped, and took ~12 s to come back on its port; the worker's projection
(ten tries, a second apart) gave up first with ``JournalUnavailable: journal unreachable: ReadError`` or
``RemoteProtocolError``. These tests drive the wait with a fake clock and a journal that is away for a set time,
so they need no Node and no real sleeping. They also pin what must stay true around that wait: only an unavailable
journal is waited for, the checker waits longer than the projection does, every worker stop budget outlasts it,
and the worker really projects through the helper.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import re
import sys
from pathlib import Path

import httpx
import pytest
from harness_core.journal.types import JournalUnavailable

FAULT = Path(__file__).resolve().parents[1] / "harness" / "fault"
sys.path.insert(0, str(FAULT))
retry = importlib.import_module("projection_retry")

RESTART_S = 12.0  # observed on a loaded runner: SIGTERM drain, stop, start-up


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


def journal_away_for(seconds: float, time: FakeTime, error: Exception):
    calls: list[float] = []

    async def read() -> str:
        calls.append(time.now)
        if time.now < seconds:
            raise error
        return "projection"

    return read, calls


def wait(read, time: FakeTime):
    return asyncio.run(retry.read_when_journal_returns(read, clock=time.clock, sleep=time.sleep))


AWAY = [
    JournalUnavailable("journal unreachable: ReadError"),
    JournalUnavailable("journal unreachable: RemoteProtocolError"),
    httpx.ReadError("closed"),
]


@pytest.mark.parametrize("error", AWAY, ids=["read-error", "protocol-error", "httpx"])
def test_a_node_restart_longer_than_ten_seconds_is_waited_out(error: Exception) -> None:
    time = FakeTime()
    read, _ = journal_away_for(RESTART_S, time, error)
    assert wait(read, time) == "projection"
    assert RESTART_S <= time.now < RESTART_S + 1  # returns at the first answer, no padding after it


def test_a_journal_that_never_returns_fails_at_the_deadline_with_its_last_error() -> None:
    time = FakeTime()
    read, _ = journal_away_for(float("inf"), time, JournalUnavailable("journal unreachable: ReadError"))
    with pytest.raises(JournalUnavailable, match="ReadError"):
        wait(read, time)
    assert retry.JOURNAL_RETURN_DEADLINE_S - 1 <= time.now <= retry.JOURNAL_RETURN_DEADLINE_S


def test_a_journal_that_answers_is_read_once() -> None:
    time = FakeTime()
    read, calls = journal_away_for(0, time, JournalUnavailable("x"))
    assert wait(read, time) == "projection"
    assert calls == [0.0]


@pytest.mark.parametrize("error", [KeyError("turn"), ValueError("bad event"), AssertionError("shape")])
def test_an_error_that_is_not_the_journal_being_away_is_raised_at_once(error: Exception) -> None:
    time = FakeTime()
    read, calls = journal_away_for(float("inf"), time, error)
    with pytest.raises(type(error)):
        wait(read, time)
    assert calls == [0.0] and time.now == 0.0


def test_a_permanent_outage_surfaces_the_journals_own_error() -> None:
    time = FakeTime()
    read, _ = journal_away_for(float("inf"), time, JournalUnavailable("journal unreachable: ReadError"))
    with pytest.raises(JournalUnavailable) as raised:
        wait(read, time)
    assert str(raised.value) == "journal unreachable: ReadError"  # what the worker records as projectionError


def test_the_checker_waits_for_the_disposition_longer_than_the_projection_waits_for_the_journal() -> None:
    assert retry.DISPOSITION_WAIT_S > retry.JOURNAL_RETURN_DEADLINE_S
    source = (FAULT / "test_crash_points.py").read_text()
    wait_call = re.search(r"def wait_for_final_disposition.*?\n\n\n", source, re.DOTALL)
    assert wait_call and "DISPOSITION_WAIT_S" in wait_call.group(0), "the checker's wait is not the shared constant"


def test_every_worker_stop_budget_outlasts_the_projection_deadline() -> None:
    source = (FAULT / "test_upgrades.py").read_text()
    assert re.search(r"^WORKER_STOP_S = JOURNAL_RETURN_DEADLINE_S \+ \d+$", source, re.MULTILINE), "stop budget not above the deadline"
    assert not re.search(r"\b(worker|newer|older)\.term\(\d", source), "a worker stop budget is a bare number"


def test_the_worker_projects_the_journal_through_the_helper() -> None:
    tree = ast.parse((FAULT / "worker.py").read_text())
    finished = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_claimed")
    helper_calls = [
        c for c in ast.walk(finished)
        if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "read_when_journal_returns"
    ]
    assert len(helper_calls) == 1
    loops = [n for n in ast.walk(finished) if isinstance(n, (ast.For, ast.While))]
    assert loops == [], "run_claimed retries the projection itself instead of through the helper"
    assert "projectionError" in ast.unparse(finished)


def test_a_read_that_hangs_is_cut_off_at_the_deadline_and_reported_as_the_journal_being_away() -> None:
    async def hangs() -> str:
        await asyncio.sleep(30)
        return "never"

    started = __import__("time").monotonic()
    with pytest.raises(JournalUnavailable, match="did not answer"):
        asyncio.run(retry.read_when_journal_returns(hangs, deadline_s=0.3, interval_s=0.05))
    assert __import__("time").monotonic() - started < 2


def test_a_hanging_read_after_an_away_one_raises_the_away_error() -> None:
    calls: list[int] = []

    async def read() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise JournalUnavailable("journal unreachable: ReadError")
        await asyncio.sleep(30)
        return "never"

    with pytest.raises(JournalUnavailable, match="ReadError"):
        asyncio.run(retry.read_when_journal_returns(read, deadline_s=0.3, interval_s=0.05))


def test_a_drain_that_cancels_the_projection_still_records_a_disposition() -> None:
    tree = ast.parse((FAULT / "worker.py").read_text())
    run_claimed = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_claimed")
    handlers = [h for h in ast.walk(run_claimed) if isinstance(h, ast.ExceptHandler) and "CancelledError" in ast.unparse(h.type)]
    assert len(handlers) == 1
    body = ast.unparse(ast.Module(handlers[0].body, []))
    assert "fsync_append" in body and "projectionError" in body and isinstance(handlers[0].body[-1], ast.Raise)


def test_a_timeout_the_projection_raises_itself_is_not_reported_as_the_journal_being_away() -> None:
    calls: list[int] = []

    async def read() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise JournalUnavailable("journal unreachable: ReadError")
        raise TimeoutError("projection bug")

    with pytest.raises(TimeoutError, match="projection bug"):
        asyncio.run(retry.read_when_journal_returns(read, deadline_s=5, interval_s=0.01))
    assert len(calls) == 2

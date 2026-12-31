"""What a running Drupal Wiki sync is doing, as one log line a minute.

A sync that hangs, one the wiki sends the same rows for ever, one whose wiki answers slowly and one that only has a lot to
read all looked the same in the log: silent. Each line here says "Drupal Wiki", so one search shows the whole run.
"""

import asyncio
import gc
import logging
import os
import re
import time
from contextlib import suppress
from itertools import groupby
from pathlib import Path

from app.connectors.core.sync.sync_coordinator import get_coordinator
from app.connectors.sources.drupal_wiki.causes import explained
from app.sources.client.drupal_wiki.drupal_wiki import describe_exception
from app.sources.client.http.http_response import HTTPResponse

REPORT_EVERY_S = 60.0
# Reports in a row in which nothing got done, before the line becomes a warning that says what the sync waits for.
STILL_REPORTS = 2
CGROUP = Path("/sys/fs/cgroup")
# When neither a Stop nor a shutdown is known here. True for whatever else ends a run.
_ENDED_FROM_OUTSIDE = (
    "PipesHub ended it from outside the connector, the wiki is not the reason. The sync_run.end line after this one says by what. "
    "With reason=lease_lost PipesHub lost its claim on this sync: its Redis did not answer (then lines above say 'Lease renewal ... "
    "failed' or 'Timeout reading from', for this connector or another one) or was emptied, or this service stood still. What to do: "
    "Check PipesHub's Redis and the load of the server. If PipesHub goes on showing a running sync, press Stop and then Sync"
)


class SyncWatch:
    """Where one run stands. The connector keeps it up to date while it works; a timer writes it to the log."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._timer: asyncio.TimerHandle | None = None
        self._task: asyncio.Task | None = None
        self._began = self._moved = 0.0  # the start, and the last report that saw something done
        self.where = ""  # the phase, and in the pages phase the space
        self.item = ""  # what of it was begun last, for example "page 733"
        self.answer = ""  # what the wiki answered last
        self.answers = self.done = self.saved = 0
        self.answers_s = 0.0  # how long those answers took

    def start(self) -> None:
        self.stop()
        self.where, self.item, self.answer = "the start", "", ""
        self.answers = self.done = self.saved = 0
        self.answers_s = 0.0
        self._began = self._moved = time.monotonic()
        self._task = asyncio.current_task()
        self._plan(still=0)

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self._task = None

    def enter(self, where: str) -> None:
        self.where, self.item = where, ""

    def begin(self, item: str) -> None:
        """The next one of the phase's items is started, so the one before it is done."""
        self.item = item
        self.done += 1

    def answered(self, what: str, response: HTTPResponse | None = None) -> None:
        self.answers += 1
        self.answer = what
        # With our own rate limit and retries, which httpx measures too. It refuses on an answer nobody read.
        with suppress(AttributeError, RuntimeError, TypeError):
            self.answers_s += float(response.response.elapsed.total_seconds())

    @property
    def took(self) -> str:
        seconds = time.monotonic() - self._began
        return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"

    def ended_early(self, error: BaseException, connector_id: str) -> None:
        """A stop and a rejected token leave the run wherever it is. Without this line the log only falls silent."""
        stopped = isinstance(error, asyncio.CancelledError)
        why = _stopped_by(connector_id) if stopped else explained(describe_exception(error))
        self._logger.warning(
            "Drupal Wiki sync%s ended early, after %s, in %s%s. The next sync goes on from there. Why: %s",
            build(), self.took, self.where, self._last_begun(), why,
        )

    def _last_begun(self) -> str:
        return f" (last begun: {self.item})" if self.item else ""

    def _plan(self, still: int) -> None:
        counts = (self.answers, self.done, self.saved, self.answers_s)
        self._timer = asyncio.get_running_loop().call_later(
            REPORT_EVERY_S, self._report, time.monotonic(), counts, (self.where, self.answer), still
        )

    def _report(self, since: float, before: tuple[int, int, int, float], spot: tuple[str, str], still: int) -> None:
        # Measured, not REPORT_EVERY_S: a blocked event loop reports late.
        now = time.monotonic()
        minute = (now - self._began) / 60
        answers, done, saved = self.answers - before[0], self.done - before[1], self.saved - before[2]
        each = f", {(self.answers_s - before[3]) / answers:.2f} s each with our own waits" if answers else ""
        # Answers alone do not count as getting on: the same rows can come for ever.
        if done or saved or (self.where, self.answer) != spot:
            still, self._moved = 0, now
        else:
            still += 1
        try:
            if still < STILL_REPORTS:
                self._logger.info(
                    "Drupal Wiki sync, minute %.0f, in %s: %d done, %d record(s) saved, %d answer(s) from the wiki%s, in "
                    "the last %.0f s%s", minute, self.where, done, saved, answers, each, now - since, _memory(),
                )
            else:
                calls = _waiting_in(self._task)
                if answers:
                    why = (
                        f"{self.answer} does not come to an end: the wiki answered {answers} time(s) in the last "
                        f"{now - since:.0f} s{each}"
                    )
                else:
                    last = f"The wiki's last answer was to {self.answer}" if self.answer else "The wiki has not answered yet"
                    why = f"it waits for {_waits_for(calls)}. {last}"
                self._logger.warning(
                    "Drupal Wiki sync, minute %.0f, in %s%s: nothing done for %.0f s, because %s. Where: %s%s", minute,
                    self.where, self._last_begun(), now - self._moved, why, _shortened(calls), _memory(),
                )
        finally:
            self._plan(still)


def _stopped_by(connector_id: str) -> str:
    """The run is only cancelled, without a reason, so its coordinator is asked for the two it can tell."""
    coordinator = get_coordinator()
    stopped_at_ms = getattr(coordinator, "stopped_at_ms", None)
    if callable(stopped_at_ms) and stopped_at_ms(connector_id) is not None:
        return "somebody pressed Stop, switched the connector off or deleted it"
    if getattr(coordinator, "shutting_down", False) is True:
        return "the service was shutting down"
    return _ENDED_FROM_OUTSIDE


def build() -> str:
    """Which PipesHub this is, as its image says. A log without it leaves open whether a fix is in it."""
    parts = (os.getenv("APP_VERSION", ""), os.getenv("GIT_COMMIT", "")[:11])
    return f" ({' '.join(p for p in parts if p)})" if any(parts) else ""


def _memory() -> str:
    """What this process holds, swapped out or not, and how full its container is: one killed for that cannot say so itself."""
    try:
        status = Path("/proc/self/status").read_text()
    except OSError:
        return ""
    held = sum(int(kb) for kb in re.findall(r"^(?:RssAnon|VmSwap):\s+(\d+) kB", status, re.MULTILINE))
    return f". This process holds {held // 1024} MB{_container()}"


def _container() -> str:
    try:
        limit = (CGROUP / "memory.max").read_text().strip()
        used = re.search(r"^anon (\d+)$", (CGROUP / "memory.stat").read_text(), re.MULTILINE)
    except OSError:
        return ""
    if used is None or not limit.isdecimal():
        return ""
    return f", all programs in its container {int(used.group(1)) >> 20} of {int(limit) >> 20} MB"


# What a suspended coroutine, and a suspended async generator, says it is waiting for
_AWAITED_BY = ("cr_await", "ag_await")
# Whom a call belongs to; the first that has one among them
_CALLS_OF = (
    ("Redis", {"execute_command"}),
    ("PipesHub's own database", {"begin_transaction", "commit_transaction", "execute_query"}),
    ("the wiki", {"_send_single_request", "aiter_raw"}),
)
# While a request to the wiki is on, and nothing of it is with the wiki
_OUR_OWN_WAITS = {
    "acquire": "its turn, since PipesHub limits its own requests to the wiki",
    "sleep": "the next try, since the wiki failed or asked PipesHub to slow down (a line above names that answer)",
}


def _waits_for(calls: list[str]) -> str:
    who = next((who for who, theirs in _CALLS_OF if theirs.intersection(calls)), None)
    if who == "the wiki":
        who = _OUR_OWN_WAITS.get(calls[-1], who)
    return who or "the last call named here"


def _shortened(calls: list[str]) -> str:
    """Without what every sync goes through first, and each call once where it hands on to its like."""
    start = calls.index("_run_phase") + 1 if "_run_phase" in calls else 0
    return " > ".join(name for name, _ in groupby(calls[start:])) or "an unknown call"


def _waiting_in(task: asyncio.Task | None) -> list[str]:
    """The calls a task is suspended in, outermost first. Read from the coroutines, because compiled code shows no stack
    frames."""
    names: list[str] = []
    waiting = task.get_coro() if task is not None else None
    while waiting is not None and len(names) < 40:
        link = next((a for a in _AWAITED_BY if hasattr(waiting, a)), None)
        if link is None:
            # An async generator, and a compiled coroutine awaited by plain Python, sit behind a wrapper without a name.
            waiting = next((r for r in gc.get_referents(waiting) if any(hasattr(r, a) for a in _AWAITED_BY)), None)
            continue
        names.append(waiting.__name__)
        waiting = getattr(waiting, link)
    return names

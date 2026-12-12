"""The parse worker process on its own: what it does between jobs and when its parent dies."""
from __future__ import annotations

import contextlib
import os
import pickle
import select
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from app.modules.parsers import parse_worker


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):  # reaped before the open, or between the open and the read
        return False


def _exited_within(pid: int, timeout_s: float) -> bool:
    """Wait for ``pid`` to exit, up to ``timeout_s``: its pidfd turns readable at the exit."""
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return True  # already exited and reaped
    try:
        return bool(select.select([fd], [], [], timeout_s)[0])
    finally:
        os.close(fd)


def test_trims_the_heap_after_each_job() -> None:
    request_r, request_w = os.pipe()
    reply_r, reply_w = os.pipe()
    with os.fdopen(request_w, "wb") as requests:
        parse_worker.write_frame(requests, (sum, ([1, 2],)))
        parse_worker.write_frame(requests, (sum, ([3, 4],)))
    # main() ignores SIGINT for good; pytest's own handler must survive it. Nor may it rank this process for the OOM
    # killer (raised for good: later tests compare a worker's rank with this process's) or set up its logging.
    with patch.object(parse_worker, "release_freed_memory") as trim, \
            patch.object(parse_worker.threading, "Thread"), \
            patch.object(parse_worker.signal, "signal"), \
            patch.object(parse_worker, "_rank_for_the_oom_killer"), \
            patch.object(parse_worker, "_log_like_the_service"), \
            patch.object(parse_worker, "mark_process_non_dumpable", return_value=False), \
            patch.object(parse_worker.resource, "setrlimit"):
        parse_worker.main(request_r, reply_w)

    with os.fdopen(reply_r, "rb") as replies:
        parse_worker.read_frame(replies)  # the worker's pid
        assert [pickle.loads(parse_worker.read_frame(replies))[1] for _ in range(2)] == [3, 7]
    assert trim.call_count == 2


def test_exits_once_its_parent_is_gone() -> None:
    with patch.object(parse_worker.os, "getppid", side_effect=[10, 10, 1]), \
            patch.object(parse_worker.time, "sleep"), \
            patch.object(parse_worker.os, "getpgrp", return_value=-1), \
            patch.object(parse_worker.os, "_exit") as exit_:
        parse_worker._exit_with_parent(10)
    exit_.assert_called_once_with(0)


def test_takes_its_process_group_along_when_it_leads_one() -> None:
    with patch.object(parse_worker.os, "getppid", side_effect=[10, 1]), \
            patch.object(parse_worker.time, "sleep"), \
            patch.object(parse_worker.os, "getpgrp", return_value=4242), \
            patch.object(parse_worker.os, "getpid", return_value=4242), \
            patch.object(parse_worker.os, "killpg") as killpg, \
            patch.object(parse_worker.os, "_exit"):
        parse_worker._exit_with_parent(10)
    killpg.assert_called_once_with(4242, parse_worker.signal.SIGKILL)


def test_leaves_a_group_it_does_not_lead_alone() -> None:
    with patch.object(parse_worker.os, "getppid", side_effect=[10, 1]), \
            patch.object(parse_worker.time, "sleep"), \
            patch.object(parse_worker.os, "getpgrp", return_value=1), \
            patch.object(parse_worker.os, "killpg") as killpg, \
            patch.object(parse_worker.os, "_exit"):
        parse_worker._exit_with_parent(10)
    killpg.assert_not_called()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_worker_mid_job_exits_when_its_parent_is_killed() -> None:
    # The parent starts a worker, hands it a job that would run for ten
    # minutes, and is SIGKILLed while the worker is busy with it.
    code = (
        "import os, pickle, subprocess, sys, time\n"
        "from app.modules.parsers.parse_worker import read_frame, write_frame\n"
        "req_r, req_w = os.pipe(); rep_r, rep_w = os.pipe()\n"
        "subprocess.Popen([sys.executable, '-m', 'app.modules.parsers.parse_worker',"
        " str(req_r), str(rep_w)], pass_fds=(req_r, rep_w))\n"
        "replies = os.fdopen(rep_r, 'rb')\n"
        "print(pickle.loads(read_frame(replies)), flush=True)\n"
        "write_frame(os.fdopen(req_w, 'wb'), (time.sleep, (600,)))\n"
        "time.sleep(600)\n"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=Path(parse_worker.__file__).parents[3],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        ready, _, _ = select.select([parent.stdout], [], [], 20)
        assert ready, "the worker never reported its pid"
        worker_pid = int(parent.stdout.readline())
        assert _alive(worker_pid)
    finally:
        parent.kill()
        parent.wait()
        parent.stdout.close()

    try:
        assert _exited_within(worker_pid, 10), "the worker outlived its parent"
    finally:
        if _alive(worker_pid):  # a regression must not leave it sleeping for ten minutes
            with contextlib.suppress(ProcessLookupError):  # it may exit between the check and the kill
                os.kill(worker_pid, signal.SIGKILL)


def test_a_frame_is_written_as_its_header_then_its_pickle_never_joined() -> None:
    """Joining the 8-byte header to a large job's pickle (a PDF) copied it whole once more: they are written apart."""
    import pickle

    written: list[bytes] = []

    class Stream:
        def write(self, data: bytes) -> int:
            written.append(data)
            return len(data)

        def flush(self) -> None:
            return None

    parse_worker.write_frame(Stream(), b"%PDF" * 1000)  # type: ignore[arg-type]

    header, payload = written
    assert parse_worker._LENGTH.unpack(header) == (len(payload),)
    assert pickle.loads(payload) == b"%PDF" * 1000


def test_a_worker_says_it_is_up_before_it_sets_up_its_logging() -> None:
    """Setting up the service's logging takes a worker a tenth of a second or more: it is done after the worker has
    said it is up, so a worker's start, which is held to a time limit, does not wait for it."""
    request_r, request_w = os.pipe()
    reply_r, reply_w = os.pipe()
    os.close(request_w)  # no job: the worker ends once it is up
    order: list[str] = []
    real_write = parse_worker.write_frame

    def write(stream: object, obj: object) -> None:
        order.append("up")
        real_write(stream, obj)  # type: ignore[arg-type]

    with patch.object(parse_worker, "write_frame", write), \
            patch.object(parse_worker, "_log_like_the_service", lambda: order.append("logging")), \
            patch.object(parse_worker, "_rank_for_the_oom_killer"), \
            patch.object(parse_worker, "mark_process_non_dumpable", return_value=False), \
            patch.object(parse_worker.resource, "setrlimit"), \
            patch.object(parse_worker.threading, "Thread"), \
            patch.object(parse_worker.signal, "signal"):
        parse_worker.main(request_r, reply_w)
    os.close(reply_r)

    assert order == ["up", "logging"]


@pytest.mark.parametrize(("inherited", "rank"), [(0, 500), (500, 501), (998, 999), (999, 999), (1000, 999)])
def test_a_worker_ranks_above_its_service_and_below_the_pdfium_process(inherited: int, rank: int) -> None:
    """A CI runner starts its jobs at 500: a worker level with its service would leave the kernel to pick the
    larger, the service."""
    assert parse_worker._worker_rank(inherited) == rank

"""Entry point and wire format of a parse worker process.

``parse_pool`` starts it as ``python -m app.modules.parsers.parse_worker
<request fd> <reply fd>``. It has a main module of its own on purpose: a
``multiprocessing`` worker re-imports its parent's main module, which for the
indexing service costs 1.3 GB and fifteen to twenty seconds before the first byte is
parsed. This one imports only what the functions it is sent need, so keep this
file's own imports to the standard library and modules as light as it.

Each message is an 8-byte length and then a pickle, so a request that fails to
unpickle (a module that will not import) is answered instead of leaving the
stream out of step.
"""
from __future__ import annotations

import contextlib
import os
import pickle
import signal
import struct
import sys
import threading
import time
import traceback
from typing import BinaryIO

from app.utils.memory_release import release_freed_memory
from app.utils.process_hardening import mark_process_non_dumpable

try:
    import resource
except ImportError:  # not POSIX
    resource = None

_LENGTH = struct.Struct("!Q")
_PARENT_POLL_SECONDS = 2.0
_IN_WORKER_ENV = "PIPESHUB_PARSE_WORKER"


def allow_cpu_limit(*, non_dumpable: bool) -> None:
    """Let the Excel load's CPU limit end this worker, only when it is non-dumpable: SIGXCPU's default action dumps core,
    and RLIMIT_CORE does not stop a ``core_pattern`` that pipes dumps to a collector, which would receive the worker's memory
    (the environment's secrets, the file). Otherwise only the pool's wall-clock timeout (SIGKILL, no dump) ends a load."""
    if non_dumpable:
        os.environ[_IN_WORKER_ENV] = str(os.getpid())


def in_worker() -> bool:
    """True in a parse worker the Excel CPU limit may end (``allow_cpu_limit``): the one process a job may end without harm."""
    return os.environ.get(_IN_WORKER_ENV) == str(os.getpid())  # not its children, which inherit it


def encode_frame(obj: object) -> tuple[bytes, bytes]:
    """``obj`` as one frame, its length header and its pickle, written one after the other: joined, a large job's
    pickle (a PDF) would be copied whole once more. Raises when ``obj`` cannot be pickled, before anything is written."""
    payload = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
    return _LENGTH.pack(len(payload)), payload


def write_frame(stream: BinaryIO, obj: object) -> None:
    header, payload = encode_frame(obj)
    stream.write(header)
    stream.write(payload)
    stream.flush()


def _read_exactly(stream: BinaryIO, size: int) -> bytearray:
    data = bytearray(size)
    view = memoryview(data)
    filled = 0
    while filled < size:
        count = stream.readinto(view[filled:])
        if not count:
            raise EOFError("the other end of the parse pipe closed")
        filled += count
    return data


def read_frame(stream: BinaryIO) -> bytearray:
    """The next message, still pickled. ``EOFError`` when the other end is gone."""
    (size,) = _LENGTH.unpack(_read_exactly(stream, _LENGTH.size))
    return _read_exactly(stream, size)


def _portable(exc: BaseException) -> BaseException:
    """*exc*, or a stand-in when it would not survive the trip to the parent."""
    try:
        pickle.loads(pickle.dumps(exc))
    except Exception:
        return RuntimeError(f"{type(exc).__name__}: {exc}")
    return exc


def _answer(request: bytearray) -> tuple[bool, object, str]:
    try:
        fn, args = pickle.loads(request)
        return True, fn(*args), ""
    except Exception as exc:  # re-raised in the parent
        return False, _portable(exc), traceback.format_exc()


# Between the service (0) and the OCR pdfium process (1000): in a 1.5 GB container a 0.8 GB worker then scores
# 0.8 + 0.75 GB against 0.55 + 1.5 GB for its pdfium process, so the kernel picks the pdfium process.
WORKER_OOM_SCORE_ADJ = 500


def _exit_with_parent(parent_pid: int) -> None:
    """Exit once the parent is gone. A worker mid-parse never reads its pipe,
    so it would not see an OOM-killed service go, and would keep parsing,
    holding its memory, beside the restarted service's worker for the same record."""
    while os.getppid() == parent_pid:
        time.sleep(_PARENT_POLL_SECONDS)
    # parse_pool starts each worker in a session of its own, and the pools a
    # parse starts (Docling's) live in it: take them along, as stop() would.
    # Never the group of a worker started some other way, which is its parent's.
    if os.getpgrp() == os.getpid():
        with contextlib.suppress(OSError):
            os.killpg(os.getpid(), signal.SIGKILL)
    os._exit(0)


def _log_like_the_service() -> None:
    """Lines a job logs here (an OCR pre-flight's warnings) reach the service's output with its level, time, fields
    and redaction, not as bare text through ``logging.lastResort``."""
    try:
        from app.utils.logger import create_logger

        create_logger("parse_worker")
    except Exception:  # never stop a worker over its logging
        pass


def _rank_for_the_oom_killer() -> None:
    """When memory runs out the kernel should kill the worker, which fails one file, not the service beside it; and
    before the worker, the pdfium process an OCR job starts (1000, ocr/render.py), which fails one page. The worker
    starts at its service's rank (inherited: a CI runner starts its jobs at 500), so it goes above that, never
    level with it, and below the pdfium process. Raised only: lowering it needs a privilege."""
    try:
        with open("/proc/self/oom_score_adj") as adj:
            inherited = int(adj.read().strip() or 0)
        with open("/proc/self/oom_score_adj", "w") as adj:
            adj.write(str(_worker_rank(inherited)))
    except (OSError, ValueError):
        pass


def _worker_rank(inherited: int) -> int:
    """Above the service's ``inherited`` rank and below the pdfium process's 1000 (at most 999)."""
    return min(999, max(WORKER_OOM_SCORE_ADJ, inherited + 1))


def main(request_fd: int, reply_fd: int) -> None:
    # Before the non-dumpable mark, which hands /proc/self to root.
    _rank_for_the_oom_killer()
    # This process was handed the service's environment, secrets included, and
    # exec reset the non-dumpable mark the service set on itself. Without it a
    # same-uid process (a tool the service runs) can read /proc/<pid>/environ.
    non_dumpable = mark_process_non_dumpable()
    if resource is not None:
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Ctrl-C in a terminal reaches the whole process group; the parent decides
    # when a worker stops.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    allow_cpu_limit(non_dumpable=non_dumpable)
    threading.Thread(
        target=_exit_with_parent, args=(os.getppid(),), name="exit-with-parent", daemon=True
    ).start()
    requests = os.fdopen(request_fd, "rb")
    replies = os.fdopen(reply_fd, "wb")
    write_frame(replies, os.getpid())
    # After the worker says it is up (a start is held to a time limit), before its first job.
    _log_like_the_service()
    while True:
        try:
            request = read_frame(requests)
        except EOFError:
            return
        reply = _answer(request)
        try:
            write_frame(replies, reply)
        except BrokenPipeError:
            return
        except Exception as exc:  # a result that will not pickle
            failure = RuntimeError(f"The parse result could not be sent back: {exc}")
            write_frame(replies, (False, failure, traceback.format_exc()))
        request = reply = None
        # Workers stay up between jobs: inspecting a 300 MB PDF left three of
        # them holding 3.3 GB freed heap while a fourth parsed it (OOM kill).
        release_freed_memory()


if __name__ == "__main__":
    main(int(sys.argv[1]), int(sys.argv[2]))

"""Parent-owned scratch files for a push's body and stored bytes.

The body is written here by the connectors process and read by the worker; the
worker writes the stored bytes here and the upload reads them. A 16 MiB body then
never crosses a pipe, and the files of a dead worker are still owned (and
removed) by the parent. Each process run uses its own directory.

A run directory is created under a ``.new-`` name, its ``.alive`` file is locked
(``flock``, held for the life of the process), and only then is it renamed to
``run-``. The sweeper removes a ``run-`` directory only when it can take that lock
(its owner is gone) and the directory is older than a floor, so a live process is
never swept, whatever the interleaving. A lock error other than "held" means skip, at
any age: a failed probe says nothing about the owner, and an mtime does not prove it died.
A descriptor inherited by a forked child keeps a directory alive after its owner
died (a leak, never an early delete).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import shutil
import tempfile
import time
import uuid
from typing import TYPE_CHECKING

from app.utils import spool as shared
from app.utils.spool import (  # noqa: F401 - re-exported: the push code and its tests import these from here
    ALIVE,
    NEW_PREFIX,
    RUN_PREFIX,
    TRASH_PREFIX,
    RunDirs,
    fcntl,
    spool_report,
)

from .contract import DISK_FULL, spool_full

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

#: A dead owner's directory younger than this stays (it may still be being created or read).
FLOOR_S = 900.0
#: A directory without a lock file (a crash between creating it and locking it).
NO_LOCK_AGE_S = 1800.0
#: Leftovers of an interrupted creation or removal.
LEFTOVER_AGE_S = 3600.0
#: Work directories and files inside a live run that are older than this belong to a push that is long gone.
LIVE_TRIM_AGE_S = 1800.0
#: Without flock on the platform, a run directory goes by this age alone.
UNLOCKABLE_AGE_S = 86400.0
SWEEP_INTERVAL_S = 300.0


def default_root() -> str:
    return os.environ.get("PUSH_SPOOL_DIR") or os.path.join(tempfile.gettempdir(), "pipeshub-push-spool")


_age = shared._age
_owner_state = shared.owner_state


def sweep(root: str, floor_s: float = FLOOR_S, max_age_s: float = NO_LOCK_AGE_S, now: float | None = None,
          leftover_age_s: float = LEFTOVER_AGE_S) -> int:
    """Remove the directories of runs that ended; returns how many. Blocking: call it in a thread from the loop."""
    return shared.sweep_runs(
        root, floor_s=floor_s, no_lock_age_s=max_age_s, unlockable_age_s=UNLOCKABLE_AGE_S,
        leftover_age_s=leftover_age_s, label="push spool", now=now,
    )


class Spool(RunDirs):
    def __init__(self, root: str | None = None) -> None:
        super().__init__(root or default_root(), disk_full=spool_full)

    def new_path(self, suffix: str) -> str:
        return os.path.join(self.dir, f"{uuid.uuid4().hex}.{suffix}")

    def write(self, data: bytes) -> str:
        path = self.new_path("in")
        try:
            # Another process's sweep may have removed this idle process's directory.
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        except OSError as e:
            self.remove(path)
            if e.errno in DISK_FULL:
                raise spool_full() from e
            raise
        return path

    def touch(self) -> None:
        with contextlib.suppress(OSError):
            os.utime(self.dir)

    @staticmethod
    def remove(*paths: str | None) -> None:
        for p in paths:
            if p:
                with contextlib.suppress(OSError):
                    os.unlink(p)

    def trim(self, max_age_s: float = LIVE_TRIM_AGE_S, now: float | None = None) -> int:
        """Remove work directories and files of this run that no live push can still own (a push is far shorter).

        Each is renamed to a ``.trash-`` name first, so a half-removed directory is never seen by a push."""
        now = time.time() if now is None else now
        removed = 0
        try:
            entries = list(os.scandir(self.dir))
        except OSError:
            return 0
        for entry in entries:
            if entry.name == ALIVE:
                continue
            age = _age(entry.path, now)
            if age is None or age <= max_age_s:
                continue
            trash = os.path.join(self.root, f"{TRASH_PREFIX}{uuid.uuid4().hex}")
            try:
                os.rename(entry.path, trash)
            except OSError:
                continue
            if os.path.isdir(trash) and not os.path.islink(trash):
                shutil.rmtree(trash, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    os.unlink(trash)
            removed += 1
        return removed


async def sweep_loop(spool: Spool, interval_s: float = SWEEP_INTERVAL_S, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, **kwargs: float) -> None:
    """Sweep other runs' directories and trim this run's, at once and then forever, always in a thread. One failed
    round never ends it. ``spool`` holds its lock before this task exists, so no pass can see its run as dead."""
    while True:
        try:
            removed = await asyncio.to_thread(sweep, spool.root, **kwargs)
            removed += await asyncio.to_thread(spool.trim)
            if removed:
                logger.info("the push spool sweep removed %d leftover entries", removed)
        except Exception as e:  # the timer must outlive any one failure
            logger.warning("the push spool sweep failed: %s", e)
        await sleep(interval_s * random.uniform(0.9, 1.1))

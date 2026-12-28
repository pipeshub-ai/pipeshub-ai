"""Open file descriptors of this process that point under one folder.

A test that checks it leaves no descriptor open counts only those under its own folder: the whole process's count
moves while it runs, as threads of earlier tests and of the runner open and close files of their own."""

from __future__ import annotations

import os


def open_under(folder: str | os.PathLike[str]) -> int:
    """How many of this process's open descriptors point at a path inside ``folder`` (Linux ``/proc``)."""
    root = os.path.realpath(folder)
    count = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            continue  # closed since it was listed (or the listing's own descriptor)
        if target == root or target.startswith(root + os.sep):
            count += 1
    return count


__all__ = ["open_under"]

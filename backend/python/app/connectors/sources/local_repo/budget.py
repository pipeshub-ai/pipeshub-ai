"""What a push may still take from the volume: derived from the volume and what is really held, with no factor and no fixed reserve.

``available`` is ``f_bavail`` (the file system's own root reserve is already out of it). ``held`` is what every repository of the store holds on disk,
counted physically (blocks, not logical sizes), kept in a small summary file that is only a cache of the repositories' databases (it is rebuilt from
them when it is missing or does not match its checksum). The reserve is what other writers of the same volume are seen to need:

    reserve = max(swing(others), growth(others) x remaining_time) + largest_step

``others`` is what the volume uses beyond what the store holds. ``swing`` is its range over the sampling window (co-located stores grow in bursts),
``growth`` its rate, ``remaining_time`` the push's pending bytes over its measured ingest rate, and ``largest_step`` the one step that must not fail
(the largest file, a generation's folders and a database checkpoint). Every term is reported with its source.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import sqlite3
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harness_core.contracts import canonical_digest

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

BLOCK = 4096
SAMPLE_WINDOW_SECONDS = 3600
SAMPLE_EVERY_SECONDS = 5
CHECKPOINT_BYTES = 4 * 1024 * 1024  # sqlite's default WAL checkpoint is 1000 pages
SUMMARY = ".summary.json"
SAMPLES = ".others.json"
STORE_LOCK = ".store.lock"


def physical(size: int) -> int:
    """What a file of ``size`` bytes takes on disk (whole blocks)."""
    return -(-max(size, 0) // BLOCK) * BLOCK


@dataclass
class Budget:
    available: int
    held: int
    reserve: int
    budget: int
    terms: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def statvfs(path: Path) -> tuple[int, int, int]:
    """(available bytes, used bytes, total bytes) of the file system holding ``path``. A seam: tests replace it."""
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize, (st.f_blocks - st.f_bfree) * st.f_frsize, st.f_blocks * st.f_frsize


@contextlib.contextmanager
def store_lock(base: Path, wait_seconds: float = 60.0) -> Iterator[None]:
    """The store-wide lock: admission and the summary change under it, so two pushes cannot spend the same free bytes."""
    base.mkdir(parents=True, exist_ok=True)
    fd = os.open(base / STORE_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` through a temporary file of its own: two writers (a registration's sample and an upload's) never share one."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---- the summary: a cache of the repositories' physical bytes
def _checksum(repos: dict[str, int]) -> str:
    return canonical_digest(repos)


def write_summary(base: Path, repos: dict[str, int]) -> None:
    _atomic_write(base / SUMMARY, json.dumps({"repos": repos, "total": sum(repos.values()), "sum": _checksum(repos)}))


def rebuild_summary(base: Path, physical_of: Callable[[Path], int]) -> dict[str, int]:
    """The summary from the repositories themselves (``physical_of`` reads one repository's counter from its database)."""
    repos: dict[str, int] = {}
    for db in base.glob("*/*/*/manifest.db"):
        with contextlib.suppress(OSError, ValueError, sqlite3.Error):  # a manifest that cannot be read is left out of the summary, not replaced
            repos[str(db.parent.relative_to(base))] = physical_of(db)
    write_summary(base, repos)
    return repos


def read_summary(base: Path, physical_of: Callable[[Path], int]) -> dict[str, int]:
    try:
        data = json.loads((base / SUMMARY).read_text("utf-8"))
        repos = {str(k): int(v) for k, v in data["repos"].items()}
        if data.get("sum") == _checksum(repos) and data.get("total") == sum(repos.values()):
            return repos
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):  # a count that is not a number (1e999) is a summary that cannot be trusted
        pass
    return rebuild_summary(base, physical_of)


def set_repo_bytes(base: Path, name: str, value: int, physical_of: Callable[[Path], int]) -> None:
    repos = read_summary(base, physical_of)
    repos[name] = value
    write_summary(base, repos)


def forget_repo(base: Path, name: str, physical_of: Callable[[Path], int]) -> None:
    repos = read_summary(base, physical_of)
    if repos.pop(name, None) is not None:
        write_summary(base, repos)


# ---- the other writers of the volume
def sample_others(base: Path, others: int, now: float) -> list[tuple[float, int]]:
    """Record ``others`` (at most every few seconds) and return the samples of the window."""
    try:
        samples = [(float(t), int(v)) for t, v in json.loads((base / SAMPLES).read_text("utf-8"))]
        if not all(math.isfinite(t) for t, _ in samples):
            raise ValueError("non-finite sample time")
    except (OSError, ValueError, TypeError, OverflowError):  # a cache with a value that cannot be a count is rebuilt, like malformed JSON
        samples = []
    samples = [(t, v) for t, v in samples if now - t <= SAMPLE_WINDOW_SECONDS]
    if not samples or now - samples[-1][0] >= SAMPLE_EVERY_SECONDS:
        samples.append((now, others))
        _atomic_write(base / SAMPLES, json.dumps(samples))
    return samples


def compute(*, base: Path, repo_dir_name: str, own_physical: int, pending_bytes: int, ingest_rate: float, largest_file: int, dir_count: int,
            physical_of: Callable[[Path], int], now: float | None = None) -> Budget:
    now = time.time() if now is None else now
    available, used, _total = statvfs(base)
    repos = read_summary(base, physical_of)
    held = sum(repos.values())
    others = max(used - held, 0)
    samples = sample_others(base, others, now)
    if len(samples) >= 2 and samples[-1][0] > samples[0][0]:
        values = [v for _, v in samples]
        swing = max(values) - min(values)
        growth = max((samples[-1][1] - samples[0][1]) / (samples[-1][0] - samples[0][0]), 0.0)
        source = "observed"
    else:
        swing, growth, source = 0, 0.0, "bootstrap"  # fewer than two samples: nothing is known about the other writers yet
    remaining_time = pending_bytes / ingest_rate if ingest_rate > 0 else 0.0
    largest_step = largest_file + dir_count * BLOCK + CHECKPOINT_BYTES
    reserve = int(max(swing, growth * remaining_time) + largest_step)
    return Budget(
        available=available, held=held, reserve=reserve, budget=max(available + own_physical - reserve, 0),
        terms={"others": others, "swing": swing, "growthBytesPerSecond": round(growth, 3), "remainingSeconds": round(remaining_time, 1),
               "largestStep": largest_step, "source": source, "ownHeld": own_physical})


# ---- reservations: what the batches running now have been promised, so that two of them cannot spend the same free bytes
RESERVATIONS = ".reservations.json"
RESERVATION_TTL_SECONDS = 300  # a batch that died leaves its reservation; it stops counting after this


class LedgerUnreadable(OSError):
    """The ledger of the grants cannot be read: an admission that went on without it could spend a grant another batch still holds."""


def _read_reservations(base: Path, now: float) -> dict[str, list[float]]:
    """The grants still in force. A ledger that does not exist is empty; one that cannot be read or decoded is not: ``LedgerUnreadable``, so no
    batch is admitted until it can be read (or is replaced by the next write, which only a batch that was admitted can make)."""
    try:
        data = json.loads((base / RESERVATIONS).read_text("utf-8"))
        grants = {str(k): [float(v[0]), float(v[1])] for k, v in data.items()}
        if not all(math.isfinite(a) and math.isfinite(t) and a >= 0 for a, t in grants.values()):
            raise ValueError("a grant that is not a finite amount at a finite time")  # decided before the expiry: it is damage, not a grant that ran out
        return {k: v for k, v in grants.items() if now - v[1] <= RESERVATION_TTL_SECONDS}
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError, IndexError, KeyError, AttributeError, OverflowError) as exc:  # damaged content (a record that is not a pair included)
        try:
            if now - (base / RESERVATIONS).stat().st_mtime > RESERVATION_TTL_SECONDS:
                return {}  # every grant it ever held has expired: it is safe to start again
        except OSError:
            pass
        raise LedgerUnreadable(str(exc)) from exc
    except OSError as exc:
        raise LedgerUnreadable(str(exc)) from exc


def reserved_by_others(base: Path, name: str, now: float | None = None) -> int:
    now = time.time() if now is None else now
    return int(sum(v[0] for k, v in _read_reservations(base, now).items() if k != name))


def write_reservation(base: Path, name: str, amount: int, now: float | None = None) -> None:
    now = time.time() if now is None else now
    held = _read_reservations(base, now)
    held[name] = [float(amount), now]
    _atomic_write(base / RESERVATIONS, json.dumps(held))


def renew_reservation(base: Path, name: str, now: float | None = None) -> None:
    """Keep a grant alive while its batch is still working: its expiry is for a batch that died, not for one that is slow."""
    now = time.time() if now is None else now
    held = _read_reservations(base, now)
    if name in held:
        held[name][1] = now
        _atomic_write(base / RESERVATIONS, json.dumps(held))


def clear_reservation(base: Path, name: str) -> None:
    held = _read_reservations(base, time.time())
    if held.pop(name, None) is not None:
        _atomic_write(base / RESERVATIONS, json.dumps(held))

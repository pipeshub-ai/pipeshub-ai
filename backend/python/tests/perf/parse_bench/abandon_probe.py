"""How long work keeps running after its caller stopped waiting, per stage mechanism (main, as is).

Each trial starts work that would run long, gives the caller a short deadline, and measures
``abandoned_work_s``: seconds the work kept running after the deadline passed (a heartbeat file
for the pool worker and the thread, the server's view of the socket for the HTTP clients), plus
how late the caller returned. Mechanisms: parse-pool worker, ``asyncio.to_thread`` under
``wait_for``, aiohttp and httpx with a total timeout. Only runs when started by hand::

    python -m tests.perf.parse_bench.abandon_probe --n 20 --out run.json
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from tests.perf.parse_bench import spool_sampler

DEADLINE_S = 2.0
WORK_S = 12.0


def spin_with_heartbeat(path: str, seconds: float) -> int:
    """Runs in a pool worker or a thread: busy for *seconds*, stamping *path* every 50 ms."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        Path(path).write_text(f"{time.time():.3f} {os.getpid()}")
        t = time.monotonic() + 0.05
        while time.monotonic() < t:
            pass
    return os.getpid()


def last_heartbeat(path: str) -> float:
    return heartbeat(path)[0]


def heartbeat(path: str) -> tuple[float, int | None]:
    """The last stamp and the pid that wrote it (0.0 and None before any)."""
    try:
        stamp, _, pid = Path(path).read_text().partition(" ")
        return float(stamp), int(pid) if pid.strip().isdigit() else None
    except (OSError, ValueError):
        return 0.0, None


async def pool_trial(tmp: str, i: int) -> dict[str, float]:
    from app.modules.parsers import parse_pool

    # By its module name, not __main__: the worker unpickles the function by name.
    from tests.perf.parse_bench.abandon_probe import spin_with_heartbeat as work

    hb = f"{tmp}/pool{i}"
    t0 = time.time()
    try:
        await parse_pool.submit(work, hb, WORK_S, label="probe", timeout=DEADLINE_S)
    except parse_pool.ParseWorkerError as exc:
        if exc.cause != "timed_out":
            raise RuntimeError(f"pool trial ended by {exc.cause}, not the deadline") from exc
    returned = time.time()
    await asyncio.sleep(0.6)
    return pool_row(t0, returned, *heartbeat(hb))


def pool_row(t0: float, returned: float, last: float, pid: int | None) -> dict[str, Any]:
    """One pool trial: the worker's figures, or why it has none."""
    late = returned - t0 - DEADLINE_S
    if pid == os.getpid():
        # The pool fell back to a thread in this process (no worker): reported apart from the worker's figures.
        return {"caller_late_s": late, "in_thread": True}
    if pid is None or last <= 0.0:
        # No valid heartbeat (stopped before its first, or mid-write): nothing was observed, not zero work.
        return {"caller_late_s": late, "unobserved": True}
    return {"caller_late_s": late, "abandoned_work_s": max(0.0, last - (t0 + DEADLINE_S))}


def pool_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The worker's figures from worker trials only, and any thread fallback under its own key."""
    out = {"pool_worker": stats([r for r in rows if not r.get("in_thread")])}
    fallback = [r for r in rows if r.get("in_thread")]
    if fallback:
        out["pool_fallback_thread"] = stats(fallback)
    return out


async def thread_trial(tmp: str, i: int) -> dict[str, float]:
    hb = f"{tmp}/thr{i}"
    t0 = time.time()
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.to_thread(spin_with_heartbeat, hb, WORK_S), DEADLINE_S)
    returned = time.time()
    await asyncio.sleep(WORK_S)  # the thread cannot be stopped: wait for it to finish
    return {"caller_late_s": returned - t0 - DEADLINE_S, "abandoned_work_s": max(0.0, last_heartbeat(hb) - (t0 + DEADLINE_S))}


class SlowServer:
    """Answers after WORK_S seconds; records when each client's socket closed."""

    def __init__(self) -> None:
        self.closed_at: list[float] = []

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        with contextlib.suppress(asyncio.TimeoutError):
            data = await asyncio.wait_for(reader.read(1), WORK_S)  # EOF arrives when the client closes
            if data == b"":
                self.closed_at.append(time.time())
        writer.close()


async def http_trials(n: int) -> dict[str, list[dict[str, float]]]:
    import aiohttp
    import httpx

    srv = SlowServer()
    server = await asyncio.start_server(srv.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    out: dict[str, list[dict[str, float]]] = {"aiohttp": [], "httpx": []}
    for name in out:
        for _ in range(n):
            srv.closed_at.clear()
            t0 = time.time()
            try:
                if name == "aiohttp":
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=DEADLINE_S)) as s:
                        async with s.get(f"http://127.0.0.1:{port}/") as r:
                            await r.read()
                else:
                    # trust_env off: a proxy from the environment must not stand between the client and the loopback server
                    async with httpx.AsyncClient(timeout=DEADLINE_S, trust_env=False) as c:
                        await c.get(f"http://127.0.0.1:{port}/")
            except Exception:  # the timeout is the expected outcome
                pass
            returned = time.time()
            await asyncio.sleep(0.5)
            if not srv.closed_at:
                # The server never saw this client close (the request did not reach it): not a measured duration.
                out[name].append({"caller_late_s": returned - t0 - DEADLINE_S, "unobserved": True})
                continue
            out[name].append({"caller_late_s": returned - t0 - DEADLINE_S,
                              "abandoned_work_s": max(0.0, srv.closed_at[0] - (t0 + DEADLINE_S))})
    server.close()
    return out


def stats(rows: list[dict[str, float]]) -> dict[str, Any]:
    """Median and range per figure over the trials that measured it; unobserved trials are counted, not averaged."""
    out: dict[str, Any] = {"trials": len(rows), "unobserved": sum(1 for r in rows if r.get("unobserved")),
                           "in_thread": sum(1 for r in rows if r.get("in_thread"))}
    for key in ("caller_late_s", "abandoned_work_s"):
        values = [r[key] for r in rows if key in r]
        if values:
            out[key] = spool_sampler.median_range(values)
    return out


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


async def main_async(args: argparse.Namespace) -> dict[str, Any]:
    from tests.perf.parse_bench import one_file

    governor, task = one_file.start_governor()
    result: dict[str, Any] = {"deadline_s": DEADLINE_S, "work_s": WORK_S}
    with tempfile.TemporaryDirectory() as tmp:
        result.update(pool_stats([await pool_trial(tmp, i) for i in range(args.n)]))
        result["thread"] = stats([await thread_trial(tmp, i) for i in range(min(args.n, args.thread_n))])
    http = await http_trials(args.n)
    result.update({k: stats(v) for k, v in http.items()})
    task.cancel()
    governor.stop()
    from app.modules.parsers import parse_pool

    parse_pool.shutdown_parse_pool()
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--n", type=_positive, default=20)
    ap.add_argument("--thread-n", type=_positive, default=3, help="a thread runs its whole WORK_S, so fewer trials")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    Path(args.out).write_text(json.dumps(asyncio.run(main_async(args)), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

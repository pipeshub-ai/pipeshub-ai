"""``retire_idle``: the pool gives back idle workers on demand and never touches one that holds a job."""
from __future__ import annotations

import threading
from concurrent.futures import Future
from types import SimpleNamespace

from app.modules.parsers import parse_pool


class _Worker:
    def __init__(self) -> None:
        self.stops = 0

    def stop(self) -> None:
        self.stops += 1


def _lane() -> parse_pool._Lane:
    return parse_pool._Lane(SimpleNamespace(jobs=None))  # type: ignore[arg-type]


def test_an_idle_workers_is_stopped_and_forgotten() -> None:
    lane, worker = _lane(), _Worker()
    lane._worker = worker  # type: ignore[assignment]
    assert lane.retire_idle() == 1
    assert worker.stops == 1 and lane._worker is None
    assert lane.retire_idle() == 0


def test_a_lane_with_no_worker_has_nothing_to_give() -> None:
    assert _lane().retire_idle() == 0


def test_a_lane_that_holds_a_job_is_skipped_at_once() -> None:
    lane, worker = _lane(), _Worker()
    lane._worker = worker  # type: ignore[assignment]
    started, release = threading.Event(), threading.Event()

    def run(_job: object) -> object:
        started.set()
        release.wait(5)
        return "done"

    lane._run = run  # type: ignore[method-assign]
    jobs: list[object] = []
    import queue

    q: queue.Queue = queue.Queue()
    lane._pool = SimpleNamespace(jobs=q)  # type: ignore[assignment]
    job = SimpleNamespace(future=Future())
    q.put(job)
    q.put(None)
    thread = threading.Thread(target=lane.serve, daemon=True)
    thread.start()
    assert started.wait(5)
    # the lane holds its lock from the dequeue through the run: retire_idle neither waits nor stops its worker
    assert lane.retire_idle() == 0
    assert worker.stops == 0
    release.set()
    thread.join(5)
    assert job.future.result(timeout=5) == "done"
    jobs.append(job)


def test_the_idle_timeout_and_retire_idle_stop_a_worker_once() -> None:
    lane, worker = _lane(), _Worker()
    lane._worker = worker  # type: ignore[assignment]
    assert lane.retire_idle() == 1
    with lane._lock:
        lane._drop_worker()  # the timer's own drop, afterwards
    assert worker.stops == 1


def test_the_pool_keeps_its_lanes_and_sums_them() -> None:
    pool = parse_pool._ParsePool(2)
    try:
        assert len(pool._lanes) == 2
        workers = [_Worker(), _Worker()]
        for lane, worker in zip(pool._lanes, workers, strict=True):
            lane._worker = worker  # type: ignore[assignment]
        assert pool.retire_idle() == 2
        assert [w.stops for w in workers] == [1, 1]
    finally:
        pool.shutdown()


def test_the_module_function_reaches_the_default_pools_only(monkeypatch) -> None:
    pool = parse_pool._ParsePool(1)
    try:
        worker = _Worker()
        pool._lanes[0]._worker = worker  # type: ignore[assignment]
        monkeypatch.setattr(parse_pool._State, "pool", pool)
        monkeypatch.setattr(parse_pool._State, "interactive_pool", SimpleNamespace(retire_idle=lambda: 99))
        assert parse_pool.retire_idle_parse_workers() == 1
        assert worker.stops == 1
    finally:
        pool.shutdown()

"""The ledger's baseline: what the running services already hold, read from the container, minus what the ledger's units hold."""

from __future__ import annotations

import contextlib
import logging
import time
from typing import TYPE_CHECKING

import pytest

from app.capacity import cgroup
from app.capacity.baseline import (
    REFRESH_S,
    STATE_KEY,
    BaselineTracker,
    compute_baseline,
)
from app.capacity.budget_policy import AdmissionPolicy, Demand, Family, plan_floors
from app.capacity.controller import ElectedController
from app.capacity.member_budget import MemberBudget
from tests.support.log_capture import logged_line

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

GIB = 1 << 30
MIB = 1 << 20
POLICY = AdmissionPolicy()


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    d = tmp_path / "ledger"
    d.mkdir(mode=0o700)
    return d


def open_budget(ledger: Path, mem: int = 10 * GIB, service: str = "t") -> MemberBudget:
    return MemberBudget(ledger, cpu_tokens=18, mem_bytes=mem, floors=plan_floors(16, 18, None, 1.0, POLICY),
                        llm_cap=24, service=service)


class Container:
    """A container whose services hold ``services`` bytes and whose running units use what they are told."""

    def __init__(self, services: int) -> None:
        self.services = services
        self.permits: list = []
        self.used: list[int] = []

    def resident(self) -> int:
        return self.services + sum(self.used)

    def start(self, budget: MemberBudget, estimate: int, uses: int | None, observed: bool = True) -> None:
        permit = budget.try_reserve(Demand(Family.PARSE, 1, estimate, "small"))
        assert permit is not None
        self.permits.append(permit)
        self.used.append(estimate if uses is None else uses)
        if observed:
            permit.observe_rss(self.used[-1])
        budget.refresh_memory()


@pytest.fixture
def other_process(ledger: Path):  # noqa: ANN201
    """Start a process that holds a unit of the ledger; always killed and joined, also when the test fails."""
    import multiprocessing as mp

    from tests.support import ledger_procs as lp

    ctx = mp.get_context("spawn")
    started: list = []

    def start(target: Callable[..., object] = lp.hold_and_wait, args: tuple = ()) -> object:
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=target, args=args or (str(ledger), "docling", 2, child), daemon=True)
        try:
            proc.start()
            started.append((proc, parent))
            child.close()  # only the child holds its end now: if it dies before it reports, the read below ends instead of hanging
            if not parent.poll(60):
                raise TimeoutError("the child did not report")
            assert parent.recv() is True
        except BaseException:
            child.close()
            parent.close()
            raise
        return proc

    yield start
    for proc, parent in started:
        if proc.is_alive():
            proc.kill()
        proc.join(10)
        parent.close()


def test_a_child_that_exits_before_it_reports_ends_the_wait_instead_of_hanging(other_process) -> None:
    import os

    with pytest.raises(EOFError):
        other_process(os._exit, (0,))


def tick(controller: ElectedController) -> None:
    controller.tick(lambda s, d: {})


def controller_for(budget: MemberBudget, reader: Callable[[], int | None]) -> ElectedController:
    return ElectedController(budget, 15, BaselineTracker(budget, reader))


# ---- the reader -----------------------------------------------------------------------------------


def write_v2(root: Path, stat: str | None, *, memory_max: bool = True, current: int = 99 * GIB) -> None:
    root.mkdir(parents=True, exist_ok=True)
    if stat is not None:
        (root / "memory.stat").write_text(stat)
    if memory_max:
        (root / "memory.max").write_text("max\n")
    (root / "memory.current").write_text(f"{current}\n")


@pytest.fixture
def cgroup_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "cgroup"
    monkeypatch.setattr(cgroup, "CGROUP_ROOT", root)
    monkeypatch.setattr(cgroup, "PROC_SELF_CGROUP", tmp_path / "no-proc-cgroup")
    return root


def test_the_reader_is_anon_plus_shmem_and_never_memory_current(cgroup_root: Path) -> None:
    write_v2(cgroup_root, f"anon {5 * GIB}\nfile {3 * GIB}\nshmem {GIB // 2}\nkernel 1\n", current=9 * GIB)
    assert cgroup.memory_resident_v2() == 5 * GIB + GIB // 2


@pytest.mark.parametrize("stat", [None, "", "file 100\n", "anon notanumber\n", "anon\n"])
def test_the_reader_gives_none_for_a_missing_empty_or_malformed_memory_stat(cgroup_root: Path, stat: str | None) -> None:
    write_v2(cgroup_root, stat)
    assert cgroup.memory_resident_v2() is None


def test_the_reader_gives_none_on_cgroup_v1(cgroup_root: Path) -> None:
    v1 = cgroup_root / "memory"
    write_v2(v1, f"total_rss {GIB}\nrss {GIB}\n", memory_max=False)
    (v1 / "memory.limit_in_bytes").write_text("max\n")
    assert cgroup.memory_resident_v2() is None


# ---- the ledger knows what the services hold ------------------------------------------------------


def test_the_ledger_refuses_what_fits_the_pod_but_not_the_pod_less_the_baseline(ledger: Path) -> None:
    budget = open_budget(ledger, mem=10 * GIB)
    ask = Demand(Family.PARSE, 1, 6 * GIB, "small")
    # Without a baseline the whole pod is on offer, as the ledger behaved while nothing set one.
    probe = budget.try_reserve(ask)
    assert probe is not None
    probe.release()

    world = Container(services=int(5.4 * GIB))
    controller = controller_for(budget, world.resident)
    tick(controller)  # idle: the services alone
    held = budget.try_reserve(Demand(Family.PARSE, 1, GIB, "small"))  # a lone unit is always admitted, so something must be held
    assert held is not None
    world.used.append(GIB)
    tick(controller)
    assert budget.snapshot()["baseline_ws"] == int(5.4 * GIB)
    assert budget.try_reserve(ask) is None  # 10 - 5.4 - 1 = 3.6 GiB is free
    assert budget.try_reserve(Demand(Family.PARSE, 1, 3 * GIB, "small")) is not None


# ---- no ratchet ----------------------------------------------------------------------------------


def test_running_work_is_not_counted_twice_and_the_baseline_does_not_ratchet(ledger: Path) -> None:
    budget = open_budget(ledger, mem=32 * GIB)
    world = Container(services=int(5.4 * GIB))
    controller = controller_for(budget, world.resident)
    tick(controller)  # idle: the floor
    idle = budget.snapshot()["baseline_ws"]
    assert idle == int(5.4 * GIB)

    for _ in range(4):  # four cuts reserve 1.25 GiB and use 0.2 GiB
        world.start(budget, int(1.25 * GIB), int(0.2 * GIB), observed=False)
    for _ in range(5):  # steady work, many ticks
        tick(controller)
        assert budget.snapshot()["baseline_ws"] == idle
    naive = world.resident()
    assert naive > idle + GIB // 2  # reading anon + shmem alone would have added the work to the baseline

    for permit in world.permits:  # the work grows to what it estimated, and is measured
        permit.observe_rss(int(1.25 * GIB))
    world.used = [int(1.25 * GIB)] * 4
    budget.refresh_memory()
    for _ in range(5):
        tick(controller)
        assert budget.snapshot()["baseline_ws"] == idle

    for permit in world.permits:
        permit.release()
    world.used = []
    tick(controller)
    assert budget.snapshot()["baseline_ws"] == idle


def test_a_unit_using_less_than_it_estimated_does_not_lower_the_baseline_under_the_idle_reading(ledger: Path) -> None:
    budget = open_budget(ledger, mem=32 * GIB)
    world = Container(services=5 * GIB)
    controller = controller_for(budget, world.resident)
    tick(controller)
    world.start(budget, 2 * GIB, GIB // 4, observed=False)  # held is taken as the 2 GiB estimate; resident is 5.25 GiB
    tick(controller)
    assert budget.snapshot()["baseline_ws"] == 5 * GIB


def test_the_baseline_follows_the_services_when_they_grow_while_work_runs(ledger: Path) -> None:
    budget = open_budget(ledger, mem=32 * GIB)
    world = Container(services=5 * GIB)
    controller = controller_for(budget, world.resident)
    tick(controller)
    world.start(budget, GIB, GIB)
    world.services = 7 * GIB  # a service loads a model after the work started
    tick(controller)
    assert budget.snapshot()["baseline_ws"] == 7 * GIB


def test_held_memory_is_summed_over_every_process_of_the_ledger(ledger: Path) -> None:
    a, b = open_budget(ledger, service="a"), open_budget(ledger, service="b")
    pa = a.try_reserve(Demand(Family.PARSE, 1, GIB, "small"))
    pb = b.try_reserve(Demand(Family.PARSE, 1, 2 * GIB, "small"))
    assert pa is not None and pb is not None
    assert a.held_bytes() == b.held_bytes() == 3 * GIB
    pb.observe_rss(int(2.5 * GIB))
    b.refresh_memory()
    assert a.held_bytes() == int(3.5 * GIB)
    pa.release()
    assert b.held_bytes() == int(2.5 * GIB)
    pb.release()
    assert a.held_bytes() == 0


def test_compute_baseline_is_the_larger_of_resident_less_held_and_the_floor() -> None:
    assert compute_baseline(9 * GIB, 4 * GIB, 5 * GIB) == 5 * GIB
    assert compute_baseline(9 * GIB, 3 * GIB, 5 * GIB) == 6 * GIB
    assert compute_baseline(GIB, 4 * GIB, 0) == 0


def test_a_small_change_does_not_wake_the_ledger_again(ledger: Path) -> None:
    budget = open_budget(ledger)
    world = Container(services=5 * GIB)
    writes: list[int] = []
    real = budget.set_baseline
    budget.set_baseline = lambda v, **kw: (writes.append(v), real(v, **kw))[1]  # type: ignore[method-assign]
    controller = controller_for(budget, world.resident)
    for _ in range(3):
        tick(controller)
    world.services += MIB
    tick(controller)
    assert writes == [5 * GIB]


# ---- no cgroup v2 -----------------------------------------------------------------------------------


def test_without_a_cgroup_v2_file_the_ledger_keeps_no_baseline_and_logs_once(ledger: Path, cgroup_root: Path,
                                                                           caplog: pytest.LogCaptureFixture) -> None:
    budget = open_budget(ledger, mem=10 * GIB)
    controller = ElectedController(budget, 15)  # the default reader, on a tree with no memory.stat
    with caplog.at_level(logging.WARNING, logger="app.capacity.baseline"):
        for _ in range(4):
            tick(controller)
    assert budget.snapshot()["baseline_ws"] == 0
    assert budget.try_reserve(Demand(Family.PARSE, 1, 9 * GIB, "small")) is not None  # today's behaviour
    assert len(caplog.records) == 1
    logged_line(caplog.records, logging.WARNING, "no cgroup v2 memory.stat")


def test_a_reading_that_fails_later_keeps_the_last_baseline(ledger: Path) -> None:
    budget = open_budget(ledger)
    readings: list[int | None] = [5 * GIB, None, None]
    controller = controller_for(budget, lambda: readings.pop(0))
    for _ in range(3):
        tick(controller)
    assert budget.snapshot()["baseline_ws"] == 5 * GIB


def test_a_failing_baseline_does_not_stop_the_controller(ledger: Path) -> None:
    def boom() -> int:
        raise OSError("gone")

    controller = controller_for(open_budget(ledger), boom)
    assert controller.tick(lambda s, d: {}).role == "controller"


# ---- a new controller keeps the floor ---------------------------------------------------------------


def test_a_new_controller_keeps_the_floor_of_the_one_before(ledger: Path) -> None:
    a, b, worker = (open_budget(ledger, mem=32 * GIB, service=n) for n in "abw")
    services = int(5.4 * GIB)
    used = [0]
    now = int(time.time() * 1000)
    first = ElectedController(a, 15, BaselineTracker(a, lambda: services + used[0]))
    first.tick(lambda s, d: {}, now_ms=now)
    assert first.is_controller and a.snapshot()["baseline_ws"] == services
    for _ in range(4):  # work in another process, each unit using a fifth of its estimate
        assert worker.try_reserve(Demand(Family.PARSE, 1, int(1.5 * GIB), "small")) is not None
    used[0] = 4 * int(0.3 * GIB)
    first.tick(lambda s, d: {}, now_ms=now + 15_000)
    assert a.snapshot()["baseline_ws"] == services

    a.close()  # the controller's process goes away; another process is elected with a tracker that has seen nothing
    second = ElectedController(b, 15, BaselineTracker(b, lambda: services + used[0]))
    second.tick(lambda s, d: {}, now_ms=now + 60_000)
    assert second.is_controller
    assert b.snapshot()["baseline_ws"] == services


def test_a_fresh_container_has_no_floor_to_resume_and_takes_its_first_reading(ledger: Path) -> None:
    budget = open_budget(ledger)
    assert budget.controller()["state"] is None
    controller = controller_for(budget, lambda: 5 * GIB)
    tick(controller)
    assert controller.baseline.floor == 5 * GIB
    assert budget.controller()["state"][STATE_KEY][0] == 5 * GIB


@pytest.mark.parametrize("raw", [None, "x", [], [0, 1], ["a", "b"], {"k": 1}, [5 * GIB]])
def test_a_garbled_persisted_floor_is_ignored(raw: object) -> None:
    tracker = BaselineTracker(None, lambda: None)  # type: ignore[arg-type]
    tracker.seed({STATE_KEY: raw})
    assert tracker.floor == 0


# ---- a floor that no idle reading renews ----------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def test_a_floor_below_what_the_services_grew_to_is_refreshed_while_work_never_stops(ledger: Path) -> None:
    budget = open_budget(ledger, mem=32 * GIB)
    clock = Clock()
    world = Container(services=2 * GIB)
    tracker = BaselineTracker(budget, world.resident, clock)
    controller = ElectedController(budget, 15, tracker)
    tick(controller)  # idle at boot: floor 2 GiB
    world.start(budget, GIB, GIB)  # work from now on, the ledger never idles again
    world.services = int(5.4 * GIB)  # a service loaded its model
    for _ in range(10):
        clock.now += 15
        tick(controller)
    assert tracker.floor == 2 * GIB  # inside the window the floor is the boot one
    clock.now += REFRESH_S
    tick(controller)
    assert tracker.floor == int(5.4 * GIB)
    assert budget.controller()["state"][STATE_KEY][0] == int(5.4 * GIB)


def test_a_refresh_never_lowers_the_floor(ledger: Path) -> None:
    budget = open_budget(ledger, mem=32 * GIB)
    clock = Clock()
    world = Container(services=5 * GIB)
    tracker = BaselineTracker(budget, world.resident, clock)
    controller = ElectedController(budget, 15, tracker)
    tick(controller)
    for _ in range(4):  # units far under their estimate: resident - held is 4 GiB under the services
        world.start(budget, 2 * GIB, GIB // 8, observed=False)
    clock.now += REFRESH_S + 1
    tick(controller)
    assert tracker.floor == 5 * GIB
    assert budget.snapshot()["baseline_ws"] == 5 * GIB


def test_an_idle_reading_still_lowers_the_floor(ledger: Path) -> None:
    budget = open_budget(ledger)
    world = Container(services=5 * GIB)
    controller = controller_for(budget, world.resident)
    tick(controller)
    world.services = 3 * GIB
    tick(controller)
    assert budget.snapshot()["baseline_ws"] == 3 * GIB


def test_a_seeded_old_floor_is_not_refreshed_from_one_tick(ledger: Path) -> None:
    budget = open_budget(ledger)
    clock = Clock()
    held = budget.try_reserve(Demand(Family.PARSE, 1, GIB, "small"))
    assert held is not None
    tracker = BaselineTracker(budget, lambda: 9 * GIB, clock)
    tracker.seed({STATE_KEY: [5 * GIB, int((clock.now - 3600) * 1000)]})  # a floor an hour old
    tracker.update()  # one tick with a transient 9 - 1 = 8 GiB
    assert tracker.floor == 5 * GIB
    clock.now += REFRESH_S
    tracker.update()  # a whole window of readings later it may rise
    assert tracker.floor == 8 * GIB


# ---- a restart into a queue: no idle reading has ever been taken -----------------------------------


def test_a_restart_into_a_queue_does_not_read_the_estimates_as_memory_below_the_services(ledger: Path) -> None:
    budget = open_budget(ledger, mem=12 * GIB)
    clock = Clock()
    world = Container(services=int(5.4 * GIB))
    for _ in range(4):  # consumers reserve during start-up, before the first sample; each unit has used a fraction of its estimate
        world.start(budget, int(1.5 * GIB), int(0.2 * GIB), observed=False)
    tracker = BaselineTracker(budget, world.resident, clock)
    controller = ElectedController(budget, 15, tracker)
    for _ in range(3):
        tick(controller)
    clock.now += REFRESH_S + 1  # the window passes with the queue still full
    tick(controller)
    assert tracker.floor == 0  # nothing idle was ever seen: no floor is invented from a reading that holds estimates
    assert budget.snapshot()["baseline_ws"] >= int(5.4 * GIB), "the services' memory is never read as less than it is"
    # 12 GiB, 5.4 held by the services, 4 x 1.5 reserved: the pod is full, a fifth unit must wait
    assert budget.try_reserve(Demand(Family.PARSE, 1, int(1.5 * GIB), "small")) is None


# ---- leadership: the first value of every epoch, and a fenced write ---------------------------------


def test_a_regained_leadership_writes_its_first_baseline_whatever_the_last_epoch_wrote(ledger: Path) -> None:
    budget = open_budget(ledger)
    world = Container(services=5 * GIB)
    tracker = BaselineTracker(budget, world.resident)
    controller = ElectedController(budget, 15, tracker)
    now = int(time.time() * 1000)
    controller.tick(lambda s, d: {}, now_ms=now)
    assert budget.snapshot()["baseline_ws"] == 5 * GIB
    budget.set_baseline(0)  # another controller's epoch left something else in the ledger
    controller.epoch = None  # this process lost the role and wins it again with no persisted floor
    budget.controller_beat(1, {}, now)  # (a persisted state without a floor)
    budget.resign_controller(1)
    controller.tick(lambda s, d: {}, now_ms=now + 15_000)
    assert budget.snapshot()["baseline_ws"] == 5 * GIB


def test_a_stale_controller_does_not_write_the_baseline(ledger: Path) -> None:
    a, b = open_budget(ledger, service="a"), open_budget(ledger, service="b")
    now = int(time.time() * 1000)
    first = ElectedController(a, 15, BaselineTracker(a, lambda: 5 * GIB))
    first.tick(lambda s, d: {}, now_ms=now)
    assert a.snapshot()["baseline_ws"] == 5 * GIB
    second = ElectedController(b, 15, BaselineTracker(b, lambda: 7 * GIB))
    second.tick(lambda s, d: {}, now_ms=now + 31_000)  # a missed two ticks: b replaces it
    assert second.is_controller and b.snapshot()["baseline_ws"] == 7 * GIB

    stale = first.baseline  # a resumes with its old epoch and a new reading
    stale._reader = lambda: 3 * GIB
    assert stale.update(epoch=1) is not None
    assert b.snapshot()["baseline_ws"] == 7 * GIB  # the fenced write changed nothing
    assert stale.baseline == 5 * GIB  # and is not cached as published
    assert a.set_baseline(1, epoch=1) is False


def test_a_unit_that_reserves_while_the_memory_is_read_cannot_make_the_reading_idle(ledger: Path) -> None:
    """The held bytes and the memory are taken under one ledger lock: a reservation made meanwhile waits until the sample is out."""
    import threading

    budget = open_budget(ledger, mem=32 * GIB)
    services, burst = 5 * GIB, 3 * GIB
    started = threading.Event()
    state = {"work": 0, "blocked": True}

    def worker() -> None:
        started.set()
        permit = budget.try_reserve(Demand(Family.PARSE, 1, burst, "small"))  # reserve, allocate, release
        state["work"] = burst
        permit.release()  # type: ignore[union-attr]
        state["work"] = 0

    thread = threading.Thread(target=worker, daemon=True)

    def read() -> int:
        thread.start()
        started.wait(5)
        thread.join(0.3)  # free to run unless the ledger lock holds it back
        state["blocked"] = thread.is_alive()
        return services + (burst if not state["blocked"] else 0)  # the work's memory is in the reading only if it ran meanwhile

    tracker = BaselineTracker(budget, read)
    tracker.update()
    thread.join(5)
    assert state["blocked"], "a reservation ran while the idle sample was being taken"
    assert tracker.floor == services


def test_held_bytes_does_not_count_a_process_that_died(ledger: Path, other_process) -> None:
    import os
    import signal

    budget = open_budget(ledger, mem=10 * GIB)
    proc = other_process()
    assert budget.held_bytes() > 0
    os.kill(proc.pid, signal.SIGKILL)
    proc.join(10)
    assert budget.held_bytes() == 0  # its slot is returned, not subtracted from the baseline until a reservation fails


def test_a_container_restart_onto_a_surviving_ledger_starts_clean_and_keeps_the_floor(ledger: Path, other_process) -> None:
    """The ledger directory is an emptyDir: it outlives a container restart, not a pod replacement."""
    import os
    import signal

    first = open_budget(ledger, mem=10 * GIB, service="old")
    now = int(time.time() * 1000)
    old = ElectedController(first, 15, BaselineTracker(first, lambda: 5 * GIB))
    old.tick(lambda s, d: {}, now_ms=now)
    proc = other_process()
    os.kill(proc.pid, signal.SIGKILL)  # the container dies: every process of the old incarnation is gone
    proc.join(10)
    first.close()

    reborn = open_budget(ledger, mem=10 * GIB, service="new")  # the new container attaches to the same directory
    assert reborn.snapshot()["mem_charged"] == 0 and reborn.held_bytes() == 0  # no stuck charges
    control = ElectedController(reborn, 15, BaselineTracker(reborn, lambda: 5 * GIB))
    control.tick(lambda s, d: {}, now_ms=now + 60_000)  # the old controller's beat is stale: this one takes the role
    assert control.is_controller and control.epoch is not None and control.epoch > 1
    assert control.baseline.floor == 5 * GIB and reborn.snapshot()["baseline_ws"] == 5 * GIB


# ---- warm parse workers: a parse worker stays resident after its job, with no charge in the ledger ----------------------


class _World:
    """Services hold ``services`` bytes; ``warm`` is a retired-but-resident worker; ``units`` are running units that use ``used`` each."""

    def __init__(self, services: int, used: int) -> None:
        self.services, self.used, self.warm, self.workers, self.units = services, used, 0, 0, 0
        self.now = 1_000_000.0

    def resident(self) -> int:
        return self.services + self.warm + self.units * self.used

    def clock(self) -> float:
        return self.now


def test_a_reading_with_a_warm_worker_resident_is_not_an_idle_reading(ledger: Path) -> None:
    budget = open_budget(ledger)
    world = _World(5 * GIB, 0)
    tracker = BaselineTracker(budget, world.resident, world.clock, lambda: world.workers)
    tracker.update()
    assert tracker.floor == 5 * GIB
    world.warm, world.workers = int(1.2 * GIB), 1  # a job ended; its worker stays warm and the ledger holds nothing
    tracker.update()
    assert tracker.floor == 5 * GIB, "the warm worker's memory was taken into the floor"
    assert tracker.persist({})[STATE_KEY][0] == 5 * GIB


def test_a_warm_worker_is_not_withheld_from_admission_after_it_exits(ledger: Path) -> None:
    services, est = 5 * GIB, int(1.5 * GIB)
    budget = open_budget(ledger, mem=10 * GIB)
    world = _World(services, int(1.2 * GIB))
    tracker = BaselineTracker(budget, world.resident, world.clock, lambda: world.workers)
    tracker.update()
    world.warm, world.workers = int(1.2 * GIB), 1
    tracker.update()
    world.warm, world.workers = 0, 0  # the worker exits; work resumes before the next idle reading
    world.now += 61
    permits = []
    for _ in range(10):
        permit = budget.try_reserve(Demand(Family.PARSE, 1, est, "small"))
        if permit is None:
            break
        permits.append(permit)
        world.units += 1
        tracker.update()
        world.now += 10
    for _ in range(200):  # a backlog that never idles: three refresh windows
        tracker.update()
        world.now += 10
    assert len(permits) == 3  # (10 - 5) / 1.5


def test_the_floor_follows_an_idle_reading_once_the_workers_have_exited(ledger: Path) -> None:
    budget = open_budget(ledger)
    world = _World(5 * GIB, 0)
    world.warm, world.workers = int(1.2 * GIB), 1
    tracker = BaselineTracker(budget, world.resident, world.clock, lambda: world.workers)
    tracker.update()
    assert tracker.floor == 0  # never an idle reading while the worker is resident
    world.warm, world.workers = 0, 0
    tracker.update()
    assert tracker.floor == 5 * GIB and budget.snapshot()["baseline_ws"] == 5 * GIB


def test_the_governor_counts_the_resident_lane_workers_of_its_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from app.services.resource_governor.controller import ResourceGovernor

    count = ResourceGovernor._resident_lane_workers
    domain = SimpleNamespace(lanes=SimpleNamespace(held_count=lambda budget=1.0: (3, 2)))
    monkeypatch.setenv("PARSE_LANES", "off")
    assert count(domain) == 0  # no lanes: no worker is counted, and the lanes are not even opened
    monkeypatch.setenv("PARSE_LANES", "on")
    assert count(domain) == 2  # resident tokens, running or warm
    assert count(SimpleNamespace(lanes=None)) == 0


def test_the_container_link_hands_the_worker_count_to_its_baseline(ledger: Path) -> None:
    from app.services.resource_governor.container_link import AutoInputs
    from app.services.resource_governor.models import Ceilings

    def workers() -> int:
        return 1

    auto = AutoInputs(resolve_kwargs={}, heavy_cap=None, budget=open_budget(ledger), tick_s=15)
    fleet = Ceilings(**dict.fromkeys(Ceilings.__dataclass_fields__, 4))
    link = auto.link(fleet, fleet, logging.getLogger("t"), resident_workers=workers)
    assert link is not None and link.controller.baseline._resident_workers is workers


def test_the_worker_count_is_taken_outside_the_ledger_lock(ledger: Path) -> None:
    budget = open_budget(ledger)
    locked = {"now": False, "workers_called_inside": False}

    class Spy:
        """The ledger, noting while ``held_while`` (the ledger lock) is held."""

        def held_while(self, read: Callable[[], object]) -> tuple[int, object]:
            locked["now"] = True
            try:
                return budget.held_while(read)
            finally:
                locked["now"] = False

        def set_baseline(self, value: int, *, epoch: int | None = None) -> bool:
            return budget.set_baseline(value, epoch=epoch)

    def workers() -> int:
        locked["workers_called_inside"] |= locked["now"]
        return 0

    tracker = BaselineTracker(Spy(), lambda: 5 * GIB, resident_workers=workers)
    assert tracker.update() == 5 * GIB
    assert not locked["workers_called_inside"], "the worker count ran while the ledger lock was held"


@pytest.mark.parametrize("error", [TimeoutError("busy"), OSError("gone")])
def test_a_worker_count_that_cannot_be_had_is_not_an_idle_sample_and_does_not_stop_the_tick(ledger: Path, error: Exception) -> None:
    budget = open_budget(ledger)

    def workers() -> int:
        raise error

    tracker = BaselineTracker(budget, lambda: 5 * GIB, resident_workers=workers)
    assert tracker.update() == 5 * GIB  # published whole (no floor yet), no exception
    assert tracker.floor == 0


def test_a_worker_that_appears_during_the_locked_read_makes_the_sample_not_idle(ledger: Path) -> None:
    budget = open_budget(ledger)
    seen = {"calls": 0}

    def workers() -> int:
        seen["calls"] += 1
        return 0 if seen["calls"] == 1 else 1  # none before the read, one after

    tracker = BaselineTracker(budget, lambda: 5 * GIB, resident_workers=workers)
    tracker.update()
    assert tracker.floor == 0


def test_the_lane_budget_counts_with_one_try_at_each_mutex_when_asked() -> None:
    from types import SimpleNamespace

    from app.services.resource_governor.lanes import LaneBudget

    budgets: list[float] = []

    def slots(n: int) -> SimpleNamespace:
        return SimpleNamespace(held_count=lambda budget=1.0: budgets.append(budget) or n)

    fake = SimpleNamespace(_guard=__import__("threading").RLock(), _closed=False, _run=slots(3), _resident=slots(2))
    assert LaneBudget.held_count(fake, 0.0) == (3, 2) and budgets == [0.0, 0.0]


def test_a_controller_that_loses_the_role_mid_tick_is_fenced(ledger: Path) -> None:
    """The controller passes its epoch to the baseline write: a write from a controller that has just lost the role does not land."""
    a, b = open_budget(ledger, service="a"), open_budget(ledger, service="b")
    now = int(time.time() * 1000)
    successor = ElectedController(b, 15, BaselineTracker(b, lambda: 7 * GIB))

    class StallingTracker(BaselineTracker):
        stall = False

        def update(self, epoch: int | None = None) -> int | None:
            if self.stall:  # ``a`` stalls after its election: ``b`` takes the role before ``a`` writes
                successor.tick(lambda s, d: {}, now_ms=now + 62_000)
            return super().update(epoch)

    tracker = StallingTracker(a, lambda: 5 * GIB)
    first = ElectedController(a, 15, tracker)
    first.tick(lambda s, d: {}, now_ms=now)
    assert a.snapshot()["baseline_ws"] == 5 * GIB
    tracker.stall = True
    tracker._reader = lambda: 3 * GIB
    first.tick(lambda s, d: {}, now_ms=now + 31_000)
    assert successor.is_controller
    assert b.snapshot()["baseline_ws"] == 7 * GIB, "a write from a controller that had lost the role landed"
    assert not first.is_controller


@pytest.mark.parametrize("call", ["held_bytes", "held_while"])
def test_a_forked_child_may_read_the_held_bytes_before_anything_else(ledger: Path, call: str) -> None:
    """A forked child's first call into the ledger is a read that looks for dead holders before it takes the ledger lock."""
    import os

    budget = open_budget(ledger)
    pid = os.fork()
    if pid == 0:  # the child: no assertion framework here, the exit code is the answer
        code = 1
        try:
            if call == "held_while":
                budget.held_while(lambda: None)
            else:
                budget.held_bytes()
            code = 0
        finally:
            os._exit(code)
    try:
        _, status = os.waitpid(pid, 0)
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, 9)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0

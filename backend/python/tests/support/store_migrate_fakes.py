"""Fake stages, a fake run row and a rig for the store move's orchestrator (``app.migrations.store_migrate.orchestrator``).

The fake document store behaves as the cut-over's hold does (``docstore-migrate cutover --hold-before-flip``): online, a freeze takes
the hold and makes MongoDB read-only; a refused flip unfreezes MongoDB and then lets the hold go; offline, nothing is held.
"""
from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any, Protocol

from app.migrations.store_migrate.machine import DocsTruth, Mode, Position, State
from app.migrations.store_migrate.orchestrator import (
    FREEZE_MARGIN_S,
    Orchestrator,
    load_position,
    save_position,
)
from app.migrations.store_migrate.run import Run

EPOCH = 5                      # the store epoch the run's online docs flip sets
WINDOW_S = 60.0
VERBS = ("preflight", "arm", "bulk", "follow", "verify_pre", "freeze", "fence", "drain", "verify_final", "probe", "thaw", "reverse",
         "retire")
ALL = {"confirm_rolled": True, "confirm_retire": True}

Fault = BaseException | Callable[[], None]


class _Row(Protocol):
    def entering(self) -> str | None: ...


class Crash(BaseException):
    """The leader's process dies: nothing in the orchestrator may catch it."""


class FakeStore:
    """The run row: every save keeps a copy, as the jobs row would."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.finished: str | None = None

    async def attach(self, scope_id: str, *, start: dict[str, Any] | None = None) -> Run:
        raise NotImplementedError

    async def save(self, run: Run) -> None:
        self.rows.append(copy.deepcopy(run.progress))

    async def finish(self, run: Run, status: str) -> None:
        self.finished = status

    async def load(self, run: Run) -> dict[str, Any]:
        return copy.deepcopy(self.rows[-1])

    async def close(self) -> None:
        pass

    def entering(self) -> str | None:
        e = self.rows[-1].get("entering") if self.rows else None
        return e["state"] if e else None


class World:
    """What every fake stage shares: the call log, the faults to inject, and the document store's state."""

    def __init__(self, store: _Row, *, online: bool = True) -> None:
        self.store, self.online = store, online
        self.calls: list[tuple[str, str]] = []
        self.entered: list[str | None] = []             # the step saved as entering when each act ran
        self.faults: dict[tuple[str, str], list[Fault]] = {}
        self.after: dict[tuple[str, str], list[Fault]] = {}               # after the act took effect
        self.always: dict[tuple[str, str], Callable[[], None]] = {}       # on every call
        self.docs = {"backend": "mongo", "epoch": EPOCH - 1, "fence": "active", "hold": False}
        self.truths: list[DocsTruth] = []               # given in order before falling back to the state above
        self.flips_done = 0                             # flips that took effect, not flip lines sent

    def fault(self, stage: str, verb: str, *what: Fault) -> None:
        self.faults.setdefault((stage, verb), []).extend(what)

    def refuse_flip(self) -> None:
        """What the cut-over does with a flip it will not make (another generation, its budget spent): unfreeze, let go, exit 1."""
        self.docs.update(fence="active", hold=False)
        raise RuntimeError("the cut-over refused the flip and unfroze the document store")

    def act(self, stage: str, verb: str) -> None:
        self.calls.append((stage, verb))
        self.entered.append(self.store.entering())
        if (stage, verb) in self.always:
            self.always[(stage, verb)]()
        self.pop(self.faults, stage, verb)

    def done(self, stage: str, verb: str) -> None:
        self.pop(self.after, stage, verb)

    @staticmethod
    def pop(table: dict[tuple[str, str], list[Fault]], stage: str, verb: str) -> None:
        pending = table.get((stage, verb))
        if pending:
            f = pending.pop(0)
            if isinstance(f, BaseException):
                raise f
            f()


class FakeStage:
    def __init__(self, name: str, world: World) -> None:
        self.name, self.w = name, world

    def __getattr__(self, verb: str) -> Callable[..., Any]:
        if verb not in VERBS:
            raise AttributeError(verb)

        async def call(*_: object) -> None:
            if verb == "preflight":                    # checks the store answers; acts on nothing
                self.w.pop(self.w.faults, self.name, verb)
                return
            self.w.act(self.name, verb)
            self._effect(verb)
            self.w.done(self.name, verb)
        return call

    def _effect(self, verb: str) -> None:
        pass


class FakeDocs(FakeStage):
    def __init__(self, name: str, world: World, *, max_freeze_s: float = WINDOW_S + FREEZE_MARGIN_S) -> None:
        super().__init__(name, world)
        self.max_freeze_s = max_freeze_s

    def _effect(self, verb: str) -> None:
        d = self.w.docs
        if verb == "freeze" and self.w.online:          # the held cut-over; offline the writers are stopped and nothing is held
            d.update(fence="readonly", hold=True)
        elif verb == "thaw":
            d.update(fence="active", hold=False)

    async def truth(self) -> DocsTruth:
        if self.w.truths:
            return self.w.truths.pop(0)
        d = self.w.docs
        return DocsTruth(d["backend"], d["epoch"], d["fence"], hold_held=d["hold"])

    async def flip(self, job: int, gen: int) -> None:
        self.w.calls.append(("docs", f"flip {job} {gen}"))
        self.w.entered.append(self.w.store.entering())
        self.w.pop(self.w.faults, "docs", "flip")
        self.w.docs.update(backend="postgres", epoch=EPOCH, fence="retired", hold=False)
        self.w.flips_done += 1
        self.w.done("docs", "flip")

    async def finish_retire(self) -> None:
        self.w.calls.append(("docs", "finish_retire"))
        self.w.docs.update(fence="retired", hold=False)


def start_progress(mode: Mode, job: int = 7) -> dict[str, Any]:
    run = Run(job, {"version": 1, "scope": "install", "mode": str(mode), "gen": 1,
                    "docs_epoch": EPOCH if mode is Mode.ONLINE else None})
    save_position(run, Position(mode, State.PLANNED))
    return run.progress


class Rig:
    """One run over a fake row and fake stages (docs, graph, and kv when asked), on a fake clock that only sleeps move."""

    def __init__(self, mode: Mode = Mode.ONLINE, *, kv: bool = False) -> None:
        self.store = FakeStore()
        self.w = World(self.store, online=mode is Mode.ONLINE)
        self.stages: list[FakeStage] = [FakeDocs("docs", self.w), FakeStage("graph", self.w)]
        if kv:
            self.stages.append(FakeStage("kv", self.w))
        self.run = Run(7, start_progress(mode))
        self.switches = 0
        self.switch_faults: list[BaseException] = []
        self.switch_after: list[BaseException] = []
        self.clock = [1000.0]
        self.slept = 0.0

    async def switch_graph(self, run: Run) -> None:
        self.w.calls.append(("graph", "switch"))
        self.w.entered.append(self.store.entering())
        if self.switch_faults:
            raise self.switch_faults.pop(0)
        self.switches += 1
        await self.store.save(run)                      # the switch and the save commit together
        if self.switch_after:
            raise self.switch_after.pop(0)

    async def sleep(self, s: float) -> None:
        self.slept += s
        self.clock[0] += s

    def orch(self, run: Run | None = None, **kw: object) -> Orchestrator:
        kw = {"window_s": WINDOW_S, "retry_every": 5.0, "now": lambda: self.clock[0], "sleep": self.sleep, **kw}
        return Orchestrator(self.store, run or self.run, self.stages, switch_graph=self.switch_graph, **kw)  # type: ignore[arg-type]

    def resumed(self) -> Run:
        """The next leader's view after a crash: the last saved row, one generation up."""
        progress = copy.deepcopy(self.store.rows[-1])
        progress["gen"] += 1
        self.run = Run(7, progress)
        return self.run

    def verbs(self, stage: str | None = None) -> list[str]:
        return [f"{s}.{v}" if stage is None else v for s, v in self.w.calls if stage in (None, s)]

    def row(self) -> Position:
        return load_position(Run(7, self.store.rows[-1]))

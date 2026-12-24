"""The store move driven step by step over fake stages: every step saved before its act, failures thawed or re-fenced, a resumed run
reconciled with what the document store says, and the operator's gates and stop honoured."""
import copy
from collections.abc import Callable
from typing import Any

import pytest

from app.migrations.store_migrate.machine import DocsTruth, Mode, Position, State
from app.migrations.store_migrate.orchestrator import (
    MAX_TRIES,
    Orchestrator,
    Outcome,
    Retryable,
    RunCorrupt,
    UsageError,
    load_position,
    save_position,
)
from app.migrations.store_migrate.run import Run

S = State
EPOCH = 5                      # the store epoch the run's online docs flip sets


class Crash(BaseException):
    pass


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

    async def close(self) -> None:
        pass

    def entering(self) -> str | None:
        e = self.rows[-1].get("entering") if self.rows else None
        return e["state"] if e else None


class World:
    """What every fake stage shares: the call log, the faults to inject, and the document store's state."""

    def __init__(self, store: FakeStore) -> None:
        self.store = store
        self.calls: list[tuple[str, str]] = []
        self.entered: list[str | None] = []             # the step saved as entering when each act ran
        self.faults: dict[tuple[str, str], list[BaseException | Callable[[], None]]] = {}
        self.after: dict[tuple[str, str], list[BaseException | Callable[[], None]]] = {}   # after the act took effect
        self.always: dict[tuple[str, str], Callable[[], None]] = {}                       # on every call
        self.docs = {"backend": "mongo", "epoch": EPOCH - 1, "fence": "active", "hold": False}
        self.truths: list[DocsTruth] = []               # given in order before falling back to the state above

    def fault(self, stage: str, verb: str, *what: BaseException | Callable[[], None]) -> None:
        self.faults.setdefault((stage, verb), []).extend(what)

    def act(self, stage: str, verb: str) -> None:
        self.calls.append((stage, verb))
        self.entered.append(self.store.entering())
        if (stage, verb) in self.always:
            self.always[(stage, verb)]()
        self._pop(self.faults, stage, verb)

    def done(self, stage: str, verb: str) -> None:
        self._pop(self.after, stage, verb)

    @staticmethod
    def _pop(table: dict[tuple[str, str], list[BaseException | Callable[[], None]]], stage: str, verb: str) -> None:
        pending = table.get((stage, verb))
        if pending:
            f = pending.pop(0)
            if isinstance(f, BaseException):
                raise f
            f()


VERBS = ("preflight", "arm", "bulk", "follow", "verify_pre", "freeze", "fence", "drain", "verify_final", "probe", "thaw", "reverse",
         "retire")


class FakeStage:
    def __init__(self, name: str, world: World) -> None:
        self.name, self.w = name, world

    def __getattr__(self, verb: str) -> Callable[..., Any]:
        if verb not in VERBS:
            raise AttributeError(verb)

        async def call(*_: object) -> None:
            if verb == "preflight":
                return
            self.w.act(self.name, verb)
            self._effect(verb)
            self.w.done(self.name, verb)
        return call

    def _effect(self, verb: str) -> None:
        pass


class FakeDocs(FakeStage):
    def _effect(self, verb: str) -> None:
        d = self.w.docs
        if verb == "freeze":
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
        self.w._pop(self.w.faults, "docs", "flip")
        self.w.docs.update(backend="postgres", epoch=EPOCH, fence="retired", hold=False)
        self.w.done("docs", "flip")

    async def finish_retire(self) -> None:
        self.w.calls.append(("docs", "finish_retire"))
        self.w.docs.update(fence="retired", hold=False)


def _start(mode: Mode) -> dict[str, Any]:
    run = Run(7, {"version": 1, "scope": "install", "mode": str(mode), "gen": 1, "docs_epoch": EPOCH if mode is Mode.ONLINE else None})
    save_position(run, Position(mode, S.PLANNED))
    return run.progress


class Rig:
    def __init__(self, mode: Mode = Mode.ONLINE, *, kv: bool = False, now: list[float] | None = None) -> None:
        self.store = FakeStore()
        self.w = World(self.store)
        self.stages = [FakeDocs("docs", self.w), FakeStage("graph", self.w)] + ([FakeStage("kv", self.w)] if kv else [])
        self.run = Run(7, _start(mode))
        self.switches = 0
        self.switch_faults: list[BaseException] = []
        self.switch_after: list[BaseException] = []
        self.clock = now if now is not None else [1000.0]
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

    def orch(self, run: Run | None = None) -> Orchestrator:
        return Orchestrator(self.store, run or self.run, self.stages, switch_graph=self.switch_graph, window_s=60.0,
                            retry_every=5.0, now=lambda: self.clock[0], sleep=self.sleep)

    def resumed(self) -> Run:
        """The next leader's view after a crash: the last saved row, one generation up."""
        progress = copy.deepcopy(self.store.rows[-1])
        progress["gen"] += 1
        self.run = Run(7, progress)
        return self.run

    def verbs(self, stage: str | None = None) -> list[str]:
        return [f"{s}.{v}" if stage is None else v for s, v in self.w.calls if stage in (None, s)]


ALL = {"confirm_rolled": True, "confirm_retire": True}

ONLINE_VERBS = [
    "docs.arm", "graph.arm", "docs.bulk", "graph.bulk", "docs.follow", "graph.follow", "docs.verify_pre", "graph.verify_pre",
    "docs.freeze", "graph.freeze", "docs.fence", "graph.fence", "docs.drain", "graph.drain", "docs.verify_final", "graph.verify_final",
    "docs.probe", "graph.probe", "docs.flip 7 1", "graph.switch", "docs.reverse", "graph.reverse", "docs.retire", "graph.retire"]


async def test_an_online_run_walks_its_path_saving_each_step_before_its_act() -> None:
    r = Rig()
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    assert r.verbs() == ONLINE_VERBS
    assert r.store.finished == "done"
    entered = dict(zip(r.verbs(), r.w.entered, strict=True))
    assert entered["graph.fence"] == "fenced" and entered["graph.switch"] == "flipped" and entered["docs.flip 7 1"] == "verified_final"
    last = load_position(Run(7, r.store.rows[-1]))
    assert last == Position(Mode.ONLINE, S.RETIRED, docs_flipped=True, graph_switched=True)
    assert r.store.rows[-1]["entering"] is None


async def test_an_offline_run_walks_its_path_and_may_move_the_key_value_store() -> None:
    r = Rig(Mode.OFFLINE, kv=True)
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    assert r.verbs() == [f"{s}.{v}" for v in ("freeze", "fence", "bulk", "verify_final", "probe") for s in ("docs", "graph", "kv")] + [
        "docs.flip 7 1", "graph.switch"] + [f"{s}.retire" for s in ("docs", "graph", "kv")]


async def test_the_key_value_store_is_refused_in_an_online_run_before_anything_acts() -> None:
    r = Rig(kv=True)
    with pytest.raises(UsageError, match="offline"):
        await r.orch().drive(**ALL)
    assert r.w.calls == [] and r.store.rows == []


async def test_the_operator_gates_the_rollover_and_the_retire() -> None:
    r = Rig()
    assert await r.orch().drive() is Outcome.PAUSED
    assert load_position(Run(7, r.store.rows[-1])).state is S.FLIPPED
    assert await r.orch().drive(confirm_rolled=True) is Outcome.PAUSED
    assert load_position(Run(7, r.store.rows[-1])).state is S.REVERSE_FOLLOWING
    assert await r.orch().drive(confirm_retire=True) is Outcome.RETIRED


async def test_a_failure_in_the_window_thaws_the_document_store_first_then_goes_round_again() -> None:
    r = Rig()
    r.w.fault("graph", "fence", RuntimeError("the source would not go read-only"))
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    i = v.index("graph.fence")
    assert v[i + 1:i + 5] == ["docs.thaw", "graph.thaw", "docs.follow", "graph.follow"]
    assert v.count("docs.flip 7 1") == 1 and not r.store.rows[-1].get("tries")


async def test_a_fence_lost_at_the_last_probe_sends_no_flip_and_thaws() -> None:
    r = Rig()
    r.w.fault("graph", "probe", RuntimeError("the source restarted: not read-only any more"))
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    first_probe = v.index("graph.probe")
    assert v[first_probe + 1] == "docs.thaw"                     # no flip line between the lost probe and the thaw
    assert v.count("docs.flip 7 1") == 1 and v.index("docs.flip 7 1") > v.index("docs.thaw")


async def test_a_switch_that_fails_after_the_docs_flip_re_fences_the_graph_only() -> None:
    r = Rig()
    r.switch_faults.append(RuntimeError("lock timeout"))
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    after = v[v.index("docs.flip 7 1") + 1:]
    assert after[:5] == ["graph.switch", "graph.fence", "graph.drain", "graph.verify_final", "graph.switch"]
    assert not any(c.startswith("docs.") for c in after if c not in ("docs.reverse", "docs.retire"))


async def test_a_re_verify_that_stays_red_after_the_docs_flip_blocks_the_run_with_nothing_switched() -> None:
    r = Rig()
    r.switch_faults.append(RuntimeError("lock timeout"))
    r.w.fault("graph", "verify_final", *[RuntimeError("red")] * 10)
    r.w.faults[("graph", "verify_final")].insert(0, lambda: None)     # the first, before the docs flip, is green
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    p = load_position(Run(7, r.store.rows[-1]))
    assert (p.state, p.blocked_at, p.docs_flipped, p.graph_switched) == (S.NEEDS_OPERATOR, S.DRAINED, True, False)
    assert r.switches == 0 and r.verbs().count("graph.verify_final") == 1 + MAX_TRIES
    assert "docs.thaw" not in r.verbs()


async def test_a_graph_switch_that_keeps_failing_blocks_the_run_after_the_docs_flip() -> None:
    r = Rig()
    r.switch_faults.extend(RuntimeError("lock timeout") for _ in range(10))
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    p = load_position(Run(7, r.store.rows[-1]))
    assert (p.blocked_at, p.docs_flipped, p.graph_switched) == (S.VERIFIED_FINAL, True, False)
    assert r.verbs().count("graph.switch") == MAX_TRIES and r.switches == 0


async def test_an_offline_failure_is_retried_in_place_then_blocks_and_resumes_only_when_asked() -> None:
    r = Rig(Mode.OFFLINE)
    r.w.fault("graph", "bulk", *[RuntimeError("copy failed")] * (MAX_TRIES + 1))
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    assert r.verbs("graph").count("bulk") == MAX_TRIES
    assert load_position(Run(7, r.store.rows[-1])).blocked_at is S.FENCED
    calls = len(r.w.calls)
    assert await r.orch(r.resumed()).drive(**ALL) is Outcome.NEEDS_OPERATOR
    assert len(r.w.calls) == calls                               # blocked: nothing acts until resumed
    assert await r.orch(r.resumed()).drive(resume=True, **ALL) is Outcome.RETIRED   # a resumed step gets its tries afresh
    assert r.verbs("graph").count("bulk") == MAX_TRIES + 2


async def test_a_held_back_feed_is_retried_until_the_window_deadline_then_thaws() -> None:
    r = Rig()
    thawed = []

    def held_back() -> None:
        if not thawed:
            raise Retryable("the feed is held back by an open transaction")
    r.w.always[("graph", "drain")] = held_back
    r.w.always[("docs", "thaw")] = lambda: thawed.append(True)
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    first_thaw = v.index("docs.thaw")
    assert set(v[v.index("graph.drain"):first_thaw]) == {"graph.drain"}
    assert 55.0 <= r.slept <= 65.0                               # retried every 5 s until the 60 s window was used up
    assert "docs.flip 7 1" not in v[:first_thaw] and not r.store.rows[-1].get("tries")


async def test_a_flip_whose_report_was_lost_is_taken_from_the_document_store_and_never_thawed() -> None:
    r = Rig()
    r.w.after[("docs", "flip")] = [RuntimeError("the cut-over's report was lost after the flip committed")]
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    assert "docs.thaw" not in v and v.count("docs.flip 7 1") == 1 and r.switches == 1


async def test_stop_in_the_window_thaws_then_stops_before_the_flip() -> None:
    r = Rig()
    o = r.orch()
    r.w.fault("graph", "fence", o.stop)
    assert await o.drive(**ALL) is Outcome.STOPPED
    v = r.verbs()
    assert v[-2:] == ["docs.thaw", "graph.thaw"] and not any("flip" in c for c in v)
    assert load_position(Run(7, r.store.rows[-1])).state is S.THAWING


async def test_stop_asked_at_the_last_probe_sends_no_flip() -> None:
    r = Rig()
    o = r.orch()
    r.w.fault("graph", "probe", o.stop)
    assert await o.drive(**ALL) is Outcome.STOPPED
    assert not any("flip" in c for c in r.verbs()) and r.verbs()[-2:] == ["docs.thaw", "graph.thaw"]


async def test_stop_after_the_docs_flip_goes_on_to_the_switch_then_stops() -> None:
    r = Rig()
    o = r.orch()
    r.w.after[("docs", "flip")] = [o.stop]
    assert await o.drive(**ALL) is Outcome.STOPPED
    p = load_position(Run(7, r.store.rows[-1]))
    assert (p.state, p.graph_switched) == (S.FLIPPED, True) and "docs.thaw" not in r.verbs()


async def test_stop_before_the_window_stops_after_the_step_in_hand() -> None:
    r = Rig()
    o = r.orch()
    r.w.fault("graph", "bulk", o.stop)
    assert await o.drive(**ALL) is Outcome.STOPPED
    assert load_position(Run(7, r.store.rows[-1])).state is S.BULK and r.verbs()[-1] == "graph.bulk"


ONLINE_STEPS = [("docs", "arm"), ("docs", "bulk"), ("docs", "follow"), ("docs", "verify_pre"), ("graph", "freeze"), ("graph", "fence"),
                ("graph", "drain"), ("graph", "verify_final"), ("docs", "flip"), ("graph", "switch"), ("docs", "reverse"),
                ("graph", "retire")]


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("stage,verb", ONLINE_STEPS)
async def test_a_leader_that_dies_in_any_step_is_resumed_by_the_next(stage, verb, when) -> None:
    """Killed before the act took effect, or after it and before the save: the next leader finishes the run, re-running at most
    that act; a flip that took effect is never sent again."""
    r = Rig()
    if verb == "switch":
        (r.switch_faults if when == "before" else r.switch_after).append(Crash())
    elif when == "before":
        r.w.fault(stage, verb, Crash())
    else:
        r.w.after[(stage, verb)] = [Crash()]
    with pytest.raises(Crash):
        await r.orch().drive(**ALL)
    r.w.docs["hold"] = False                                  # the hold went with the dead leader's child
    assert await r.orch(r.resumed()).drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    flips = [c for c in v if c.startswith("docs.flip")]
    assert len(flips) == (2 if verb == "flip" and when == "before" else 1)
    assert r.switches == 1 and r.store.finished == "done"
    if (stage, verb) in (("graph", "freeze"), ("graph", "fence"), ("graph", "drain"), ("graph", "verify_final")) or (
            verb == "flip" and when == "before"):
        assert "docs.thaw" in v                               # resumed in the window with no hold: thawed, then round again


@pytest.mark.parametrize("truth,expect", [
    (DocsTruth("postgres", EPOCH, "retired", hold_held=False), "switch_forward"),
    (DocsTruth("postgres", EPOCH, "readonly", hold_held=False), "finish_retire"),
    (DocsTruth("mongo", EPOCH - 1, "readonly", hold_held=False), "thaw"),
    (DocsTruth("mongo", EPOCH - 1, "readonly", hold_held=True), "wait"),
    (DocsTruth("mongo", EPOCH - 1, "active", hold_held=False), "none"),
    (DocsTruth("postgres", EPOCH + 3, "retired", hold_held=False), "operator"),
])
async def test_a_run_resumed_at_verified_final_does_what_the_document_store_says(truth, expect) -> None:
    r = Rig()
    r.w.fault("docs", "flip", Crash())
    with pytest.raises(Crash):
        await r.orch().drive(**ALL)
    r.w.truths = [truth]
    if truth.fence == "retired" or truth.fence == "readonly" and truth.backend == "postgres":
        r.w.docs.update(backend="postgres", epoch=truth.epoch, fence=truth.fence, hold=False)
    else:
        r.w.docs.update(fence=truth.fence, hold=False)
    before = len(r.w.calls)
    out = await r.orch(r.resumed()).drive(**ALL)
    v = r.verbs()[before:]
    flips = [c for c in v if c.startswith("docs.flip")]
    if expect == "operator":
        assert out is Outcome.NEEDS_OPERATOR and v == [] and r.switches == 0
        return
    assert out is Outcome.RETIRED
    if expect in ("switch_forward", "finish_retire"):
        assert flips == [] and v[0] == ("docs.finish_retire" if expect == "finish_retire" else "graph.switch")
    else:
        assert v[:2] == ["docs.thaw", "graph.thaw"] and len(flips) == 1
    if expect == "wait":
        assert r.slept >= 5.0


def test_a_saved_position_comes_back_with_its_flags_and_where_it_stopped() -> None:
    run = Run(9, {"gen": 1})
    p = Position(Mode.ONLINE, S.NEEDS_OPERATOR, docs_flipped=True, blocked_at=S.FENCED)
    save_position(run, p)
    assert load_position(Run(9, copy.deepcopy(run.progress))) == p


@pytest.mark.parametrize("bad", [
    {"state": "needs_operator"},                                       # blocked, but not where
    {"state": "bulk", "docs_flipped": True},
    {"state": "flying"},
    {"state": "verified_final", "docs_flipped": "false"},              # a string is not a flag (it would read as true)
    {},
])
def test_a_row_no_run_can_be_in_is_reported_with_its_job_and_what_to_do(bad) -> None:
    progress = {"mode": "online", "gen": 3, **bad}
    with pytest.raises(RunCorrupt) as e:
        load_position(Run(42, progress))
    assert "job 42" in str(e.value) and "status" in str(e.value)

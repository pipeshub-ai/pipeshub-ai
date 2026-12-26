"""The store move driven step by step over fake stages: every step saved before its act, failures thawed or re-fenced, a resumed run
reconciled with what the document store says, and the operator's gates and stop honoured."""
import asyncio
import copy
import time

import pytest

from app.migrations.store_migrate.machine import DocsTruth, Mode, Position, State
from app.migrations.store_migrate.orchestrator import (
    FREEZE_MARGIN_S,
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
from tests.support.store_migrate_fakes import (
    ALL,
    EPOCH,
    WINDOW_S,
    Crash,
    FakeDocs,
    FakeStage,
    FakeStore,
    Rig,
    World,
)

S = State

# Probes: after the final verify (before verified_final is saved), before the flip line, and before the graph switch.
ONLINE_VERBS = [
    "docs.arm", "graph.arm", "docs.bulk", "graph.bulk", "docs.follow", "graph.follow", "docs.verify_pre", "graph.verify_pre",
    "docs.freeze", "graph.freeze", "docs.fence", "graph.fence", "docs.drain", "graph.drain", "docs.verify_final", "graph.verify_final",
    "docs.probe", "graph.probe", "docs.probe", "graph.probe", "docs.flip 7 1", "graph.probe", "graph.switch", "docs.reverse",
    "graph.reverse", "docs.retire", "graph.retire"]


async def test_an_online_run_walks_its_path_saving_each_step_before_its_act() -> None:
    r = Rig()
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    assert r.verbs() == ONLINE_VERBS
    assert r.store.finished == "done"
    entered = dict(zip(r.verbs(), r.w.entered, strict=False))
    assert entered["graph.fence"] == "fenced" and entered["graph.switch"] == "flipped" and entered["docs.flip 7 1"] == "verified_final"
    last = r.row()
    assert last == Position(Mode.ONLINE, S.RETIRED, docs_flipped=True, graph_switched=True)
    assert r.store.rows[-1]["entering"] is None


async def test_an_offline_run_walks_its_path_and_may_move_the_key_value_store() -> None:
    r = Rig(Mode.OFFLINE, kv=True)
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    assert r.verbs() == [f"{s}.{v}" for v in ("freeze", "fence", "bulk", "verify_final", "probe", "probe") for s in ("docs", "graph", "kv")
                         ] + ["docs.flip 7 1", "graph.probe", "kv.probe", "graph.switch"] + [f"{s}.retire" for s in ("docs", "graph", "kv")]
    assert r.w.docs["hold"] is False and r.w.flips_done == 1         # offline nothing is held


async def test_the_key_value_store_is_refused_in_an_online_run_before_anything_acts() -> None:
    r = Rig(kv=True)
    with pytest.raises(UsageError, match="offline"):
        await r.orch().drive(**ALL)
    assert r.w.calls == [] and r.store.rows == []


async def test_the_operator_gates_the_rollover_and_the_retire() -> None:
    r = Rig()
    assert await r.orch().drive() is Outcome.PAUSED
    assert r.row().state is S.FLIPPED
    assert await r.orch().drive(confirm_rolled=True) is Outcome.PAUSED
    assert r.row().state is S.REVERSE_FOLLOWING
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
    r.w.fault("graph", "probe", lambda: None, RuntimeError("the source restarted: not read-only any more"))   # the one before the line
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    lost = [i for i, c in enumerate(v) if c == "graph.probe"][1]
    assert v[lost + 1] == "docs.thaw"                            # no flip line between the lost probe and the thaw
    assert v.count("docs.flip 7 1") == 1 and v.index("docs.flip 7 1") > v.index("docs.thaw")


async def test_a_switch_that_fails_after_the_docs_flip_re_fences_the_graph_only() -> None:
    r = Rig()
    r.switch_faults.append(RuntimeError("lock timeout"))
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    after = v[v.index("docs.flip 7 1") + 1:]
    assert after[:8] == ["graph.probe", "graph.switch", "graph.fence", "graph.drain", "graph.verify_final", "graph.probe", "graph.probe",
                         "graph.switch"]                     # the re-fence round probes before verified_final and before the switch
    assert not any(c.startswith("docs.") for c in after if c not in ("docs.reverse", "docs.retire"))


async def test_a_re_verify_that_stays_red_after_the_docs_flip_blocks_the_run_with_nothing_switched() -> None:
    r = Rig()
    r.switch_faults.append(RuntimeError("lock timeout"))
    r.w.fault("graph", "verify_final", *[RuntimeError("red")] * 10)
    r.w.faults[("graph", "verify_final")].insert(0, lambda: None)     # the first, before the docs flip, is green
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    p = r.row()
    # The third red re-verify still re-fences the graph first: the run blocks fenced, the document store on PostgreSQL.
    assert (p.state, p.blocked_at, p.docs_flipped, p.graph_switched) == (S.NEEDS_OPERATOR, S.FENCED, True, False)
    assert r.switches == 0 and r.verbs().count("graph.verify_final") == 1 + MAX_TRIES and r.verbs()[-1] == "graph.fence"
    assert "docs.thaw" not in r.verbs()


async def test_a_graph_switch_that_keeps_failing_blocks_the_run_after_the_docs_flip() -> None:
    r = Rig()
    r.switch_faults.extend(RuntimeError("lock timeout") for _ in range(10))
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    p = r.row()
    assert (p.blocked_at, p.docs_flipped, p.graph_switched) == (S.FENCED, True, False)
    assert r.verbs().count("graph.switch") == MAX_TRIES and r.switches == 0


async def test_a_window_step_that_keeps_failing_thaws_before_it_blocks() -> None:
    """The third failure still runs the failure's target: the run blocks thawed and unfenced, never held read-only."""
    r = Rig()
    r.w.fault("graph", "drain", *[RuntimeError("the follower cannot catch up")] * 10)
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    p = r.row()
    assert (p.blocked_at, r.w.docs["fence"], r.w.docs["hold"]) == (S.THAWING, "active", False)
    assert r.verbs().count("docs.freeze") == r.verbs().count("docs.thaw") == MAX_TRIES
    assert r.verbs("graph").count("drain") == MAX_TRIES and r.verbs()[-2:] == ["docs.thaw", "graph.thaw"]


async def test_a_thaw_that_keeps_failing_blocks_after_its_tries() -> None:
    r = Rig()
    r.w.fault("graph", "drain", RuntimeError("the follower cannot catch up"))
    r.w.fault("graph", "thaw", *[RuntimeError("the source will not take writes")] * 10)
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    assert r.verbs("graph").count("thaw") == MAX_TRIES and r.row().blocked_at is S.FENCED


async def test_a_flip_the_cut_over_keeps_refusing_counts_against_the_tries_and_blocks_thawed() -> None:
    r = Rig()
    r.w.fault("docs", "flip", *[r.w.refuse_flip] * 10)
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    v = r.verbs()
    assert sum(c.startswith("docs.flip") for c in v) == MAX_TRIES and v.count("docs.freeze") == MAX_TRIES
    assert (r.row().blocked_at, r.w.docs["fence"], r.w.docs["hold"], r.switches) == (S.THAWING, "active", False, 0)


async def test_an_offline_flip_that_keeps_failing_stops_at_the_tries() -> None:
    r = Rig(Mode.OFFLINE)
    r.w.fault("docs", "flip", *[r.w.refuse_flip] * 10)
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    assert sum(c.startswith("docs.flip") for c in r.verbs()) == MAX_TRIES
    assert (r.row().blocked_at, r.row().docs_flipped, r.switches) == (S.VERIFIED_FINAL, False, 0)


async def test_a_probe_lost_before_the_graph_switch_re_fences_instead_of_switching() -> None:
    r = Rig()
    r.w.fault("graph", "probe", lambda: None, lambda: None, RuntimeError("the source restarted after the docs flip"))
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    after = v[v.index("docs.flip 7 1") + 1:]
    assert after[:3] == ["graph.probe", "graph.fence", "graph.drain"] and r.switches == 1 and after.count("graph.switch") == 1


def test_the_window_must_end_before_the_cut_overs_freeze_budget() -> None:
    w = World(FakeStore())
    for budget, ok in ((WINDOW_S + FREEZE_MARGIN_S, True), (WINDOW_S + FREEZE_MARGIN_S - 1, False), (WINDOW_S, False)):
        stages = [FakeDocs("docs", w, max_freeze_s=budget), FakeStage("graph", w)]

        def build(stages=stages) -> Orchestrator:
            return Orchestrator(FakeStore(), Run(7, {}), stages, switch_graph=FakeStore().save, window_s=WINDOW_S)
        if ok:
            build()
        else:
            with pytest.raises(ValueError, match="freeze budget"):
                build()


async def test_the_window_defaults_to_the_cut_overs_budget_less_the_margin() -> None:
    r = Rig()
    r.stages[0].max_freeze_s = 600.0                     # the cut-over's own default
    o = Orchestrator(r.store, r.run, r.stages, switch_graph=r.switch_graph, now=lambda: r.clock[0], sleep=r.sleep)
    assert await o.drive(**ALL) is Outcome.RETIRED
    assert {row.get("window_until") for row in r.store.rows} - {None} == {1000.0 + 600.0 - FREEZE_MARGIN_S}


async def test_a_last_probe_that_ends_past_the_deadline_sends_no_flip_line() -> None:
    """The act's timeout runs on the loop's clock and the deadline is wall-clock time: a probe it did not cut can still end late."""
    r = Rig()

    def late() -> None:
        r.clock[0] = r.run.progress["window_until"] + 1.0
    r.w.fault("graph", "probe", lambda: None, late)          # the verify's closing probe, then the one right before the line
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    lines = [i for i, c in enumerate(v) if c.startswith("docs.flip")]
    late_probe = [i for i, c in enumerate(v) if c == "graph.probe"][1]
    assert v[late_probe + 1:late_probe + 3] == ["docs.thaw", "graph.thaw"] and len(lines) == 1 and lines[0] > late_probe


async def test_a_verify_that_outlasts_the_window_thaws_and_sends_no_flip() -> None:
    r = Rig()

    def slow() -> None:
        r.clock[0] += WINDOW_S + 1                       # the final verify took longer than the whole window
    r.w.fault("graph", "verify_final", slow)
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    first_flip = next(i for i, c in enumerate(v) if c.startswith("docs.flip"))
    assert v.index("docs.thaw") < first_flip and v.index("docs.thaw") == v.index("graph.verify_final") + 1
    states = [(row["state"], row["entering"]) for row in r.store.rows]
    thawing = states.index(("thawing", None))
    assert ("verified_final", None) not in states[:thawing]       # a verify that ended past the deadline is never saved


async def test_an_act_is_cut_short_at_the_window_deadline() -> None:
    r = Rig()
    hung = asyncio.Event()
    cut: list[bool] = []

    class Hangs(FakeStage):
        async def drain(self) -> None:
            self.w.act(self.name, "drain")
            if not hung.is_set():
                hung.set()
                try:
                    await asyncio.sleep(30)              # far past the window: the deadline must cut it
                except asyncio.CancelledError:
                    cut.append(True)
                    raise
    r.stages[1] = Hangs("graph", r.w)
    out = await r.orch(window_s=0.3, now=time.time, sleep=asyncio.sleep, retry_every=0.01).drive(**ALL)
    assert out is Outcome.RETIRED and cut == [True]
    v = r.verbs()
    assert v.index("docs.thaw") == v.index("graph.drain") + 1


async def test_a_freeze_that_fails_unfreezes_what_it_froze_before_trying_again() -> None:
    r = Rig()
    r.w.fault("graph", "freeze", RuntimeError("capture would not freeze"))
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    i = v.index("graph.freeze")
    assert v[i + 1:i + 5] == ["docs.thaw", "graph.thaw", "docs.freeze", "graph.freeze"]


async def test_a_thaw_that_fails_after_a_failed_freeze_is_counted_and_replayed_before_any_freeze() -> None:
    r = Rig()
    r.w.fault("graph", "freeze", RuntimeError("capture would not freeze"))
    r.w.fault("graph", "thaw", RuntimeError("the source will not take writes"), Crash())     # then the leader dies retrying it
    with pytest.raises(Crash):
        await r.orch().drive(**ALL)
    v = r.verbs()
    assert v[v.index("graph.freeze") + 1:] == ["docs.thaw", "graph.thaw", "graph.thaw"]      # no freeze while the graph is frozen
    row = r.store.rows[-1]
    assert (row["state"], row["entering"], row["to_thaw"]) == ("verified_pre", None, ["graph"])
    assert row["tries"] == {"verified_pre>frozen": 1, "thaw": 1}
    before = len(r.w.calls)
    assert await r.orch(r.resumed()).drive(**ALL) is Outcome.RETIRED
    v = r.verbs()[before:]
    assert v[:2] == ["graph.thaw", "docs.freeze"] and "to_thaw" not in r.store.rows[-1]


async def test_a_thaw_that_keeps_failing_after_a_failed_freeze_blocks_and_is_replayed_on_resume() -> None:
    r = Rig()
    r.w.fault("graph", "freeze", RuntimeError("capture would not freeze"))
    r.w.fault("graph", "thaw", *[RuntimeError("the source will not take writes")] * MAX_TRIES)
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    p, row = r.row(), r.store.rows[-1]
    assert (p.blocked_at, row["to_thaw"], row["tries"]["thaw"]) == (S.VERIFIED_PRE, ["graph"], MAX_TRIES)
    assert r.verbs().count("docs.freeze") == 1 and r.verbs("graph").count("thaw") == MAX_TRIES
    before = len(r.w.calls)
    assert await r.orch(r.resumed()).drive(resume=True, **ALL) is Outcome.RETIRED
    assert r.verbs()[before:before + 2] == ["graph.thaw", "docs.freeze"]


async def test_a_thaw_that_fails_each_time_its_leader_dies_in_the_retry_wait_still_blocks_at_its_tries() -> None:
    async def dies(_s: float) -> None:
        raise Crash()
    r = Rig()
    r.w.fault("graph", "freeze", RuntimeError("capture would not freeze"))
    r.w.fault("graph", "thaw", *[RuntimeError("the source will not take writes")] * 10)
    out, run = None, r.run
    for _ in range(MAX_TRIES + 2):
        try:
            out = await r.orch(run, sleep=dies).drive(**ALL)
            break
        except Crash:
            assert r.store.rows[-1]["tries"].get("thaw", 0) == r.verbs("graph").count("thaw")   # saved before the wait
            run = r.resumed()
    assert out is Outcome.NEEDS_OPERATOR and r.verbs("graph").count("thaw") == MAX_TRIES
    assert r.verbs().count("docs.freeze") == 1


@pytest.mark.parametrize("failing", ["drain", "freeze"])
async def test_a_step_that_failed_its_last_try_blocks_after_an_undo_a_new_leader_finished(failing) -> None:
    """The third failure's undo (the thaw) is cut short by the leader's death: the next leader finishes the undo, then blocks,
    and never runs the step a fourth time."""
    r = Rig()
    r.w.fault("graph", failing, *[RuntimeError("no")] * 10)
    stage = "docs" if failing == "drain" else "graph"           # the thaw that dies: the thawing step's first, or the listed graph's
    r.w.fault(stage, "thaw", lambda: None, lambda: None, Crash())
    with pytest.raises(Crash):
        await r.orch().drive(**ALL)
    r.w.docs["hold"] = False
    assert await r.orch(r.resumed()).drive(**ALL) is Outcome.NEEDS_OPERATOR
    p = r.row()
    assert r.verbs("graph").count(failing) == MAX_TRIES and p.blocked_at is (S.THAWING if failing == "drain" else S.VERIFIED_PRE)
    assert (r.w.docs["fence"], r.w.docs["hold"]) == ("active", False) and r.verbs()[-1] == "graph.thaw"
    assert "block_after" not in r.store.rows[-1]


async def test_a_run_stopped_as_it_resumes_into_a_freeze_its_leader_died_in_thaws_first() -> None:
    r = Rig()
    r.w.after[("graph", "freeze")] = [Crash()]
    with pytest.raises(Crash):
        await r.orch().drive(**ALL)
    r.w.docs.update(fence="active", hold=False)                # the dead leader's cut-over unfroze the document store
    o = r.orch(r.resumed())
    o.stop()
    before = len(r.w.calls)
    assert await o.drive(**ALL) is Outcome.STOPPED
    assert r.verbs()[before:] == ["docs.thaw", "graph.thaw"] and "to_thaw" not in r.store.rows[-1]
    assert r.row().state is S.VERIFIED_PRE


@pytest.mark.parametrize("blocked_at", ["verified_final", "drained"])
async def test_a_run_blocked_after_the_docs_flip_re_fences_drains_and_verifies_when_resumed(blocked_at) -> None:
    """The re-fence after a failed switch (or after a red re-verify) keeps failing and blocks the run. When the operator resumes
    it, the graph is fenced, drained and verified again before the switch, never switched on the verify from before the block."""
    r = Rig()
    r.switch_faults.append(RuntimeError("lock timeout"))
    fence_ok = 1 if blocked_at == "verified_final" else 2
    if blocked_at == "drained":
        r.w.fault("graph", "verify_final", lambda: None, RuntimeError("red"))
    r.w.fault("graph", "fence", *[lambda: None] * fence_ok, *[RuntimeError("the source will not go read-only")] * MAX_TRIES)
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    p = r.row()
    assert (p.blocked_at, p.docs_flipped, p.graph_switched) == (S(blocked_at), True, False)
    before = len(r.w.calls)
    assert await r.orch(r.resumed()).drive(resume=True, **ALL) is Outcome.RETIRED
    assert r.verbs()[before:before + 6] == ["graph.fence", "graph.drain", "graph.verify_final", "graph.probe", "graph.probe",
                                            "graph.switch"]


async def test_the_re_fence_a_resumed_block_needs_is_saved_with_the_resume() -> None:
    """The leader that resumes a block after the docs flip dies right after its first save: the next one still re-fences."""
    r = Rig()
    r.switch_faults.append(RuntimeError("lock timeout"))
    r.w.fault("graph", "fence", lambda: None, *[RuntimeError("the source will not go read-only")] * MAX_TRIES)
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    saves, real = [], r.store.save

    async def dies_after_the_first(run: Run) -> None:
        saves.append(1)
        if len(saves) == 2:
            raise Crash()
        await real(run)
    r.store.save = dies_after_the_first                          # type: ignore[method-assign]
    with pytest.raises(Crash):
        await r.orch(r.resumed()).drive(resume=True, **ALL)
    r.store.save = real                                          # type: ignore[method-assign]
    before = len(r.w.calls)
    assert await r.orch(r.resumed()).drive(**ALL) is Outcome.RETIRED
    assert r.verbs()[before:before + 3] == ["graph.fence", "graph.drain", "graph.verify_final"]


async def test_a_switch_that_committed_but_reported_an_error_is_taken_from_the_row_not_undone() -> None:
    r = Rig()
    r.switch_after.append(RuntimeError("the commit's answer was lost"))
    assert await r.orch().drive(**ALL) is Outcome.RETIRED
    assert r.switches == 1 and r.verbs().count("graph.switch") == 1 and "graph.fence" not in r.verbs()[r.verbs().index("graph.switch"):]
    switched = next(i for i, g in enumerate(r.store.rows) if g.get("graph_switched"))
    assert all(g.get("graph_switched") for g in r.store.rows[switched:])     # nothing saved over the committed switch


@pytest.mark.parametrize("crash", ["in_the_re_fence", "before_it_was_entered"])
@pytest.mark.parametrize("failed", ["switch", "re_verify"])
async def test_a_re_fence_after_the_docs_flip_is_replayed_on_resume_before_the_switch(failed, crash) -> None:
    """The graph's switch fails after the flip (or its re-verify goes red), the run enters its re-fence, and the leader dies: the next
    leader re-fences, drains and re-verifies before it switches, never switching on the old verify."""
    r = Rig()
    r.switch_faults.append(RuntimeError("lock timeout"))
    if failed == "re_verify":                           # green before the flip, then red in the first re-fence round
        r.w.fault("graph", "verify_final", lambda: None, RuntimeError("red"))
    r.w.fault("graph", "fence", *[lambda: None] * (1 if failed == "switch" else 2), Crash())
    with pytest.raises(Crash):
        await r.orch().drive(**ALL)
    row = r.store.rows[-1]
    assert (row["state"], row["docs_flipped"], row["entering"]["state"]) == (
        "verified_final" if failed == "switch" else "drained", True, "fenced")
    if crash == "before_it_was_entered":                # died right after saving the failure, before the re-fence's own save
        last_failure = max(i for i, g in enumerate(r.store.rows) if g.get("failures") != r.store.rows[i - 1].get("failures"))
        del r.store.rows[last_failure + 1:]
    before = len(r.w.calls)
    assert await r.orch(r.resumed()).drive(**ALL) is Outcome.RETIRED
    assert r.verbs()[before:before + 6] == ["graph.fence", "graph.drain", "graph.verify_final", "graph.probe", "graph.probe",
                                            "graph.switch"]
    assert r.switches == 1 and r.w.flips_done == 1


async def test_an_offline_failure_is_retried_in_place_then_blocks_and_resumes_only_when_asked() -> None:
    r = Rig(Mode.OFFLINE)
    r.w.fault("graph", "bulk", *[RuntimeError("copy failed")] * (MAX_TRIES + 1))
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    assert r.verbs("graph").count("bulk") == MAX_TRIES
    assert r.row().blocked_at is S.FENCED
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
    assert await r.orch(retry_every=7.0).drive(**ALL) is Outcome.RETIRED
    v = r.verbs()
    first_thaw = v.index("docs.thaw")
    assert set(v[v.index("graph.drain"):first_thaw]) == {"graph.drain"}
    assert WINDOW_S - 7.0 < r.slept <= WINDOW_S                  # retried every 7 s, never sleeping past the 60 s deadline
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
    assert r.row().state is S.THAWING


async def test_stop_asked_at_the_last_probe_sends_no_flip() -> None:
    r = Rig()
    o = r.orch()
    r.w.fault("graph", "probe", lambda: None, o.stop)              # the probe right before the flip line, not the verify's
    assert await o.drive(**ALL) is Outcome.STOPPED
    assert not any("flip" in c for c in r.verbs()) and r.verbs()[-2:] == ["docs.thaw", "graph.thaw"]
    assert r.verbs().count("graph.probe") == 2


async def test_stop_after_the_docs_flip_goes_on_to_the_switch_then_stops() -> None:
    r = Rig()
    o = r.orch()
    r.w.after[("docs", "flip")] = [o.stop]
    assert await o.drive(**ALL) is Outcome.STOPPED
    p = r.row()
    assert (p.state, p.graph_switched) == (S.FLIPPED, True) and "docs.thaw" not in r.verbs()


async def test_stop_before_the_window_stops_after_the_step_in_hand() -> None:
    r = Rig()
    o = r.orch()
    r.w.fault("graph", "bulk", o.stop)
    assert await o.drive(**ALL) is Outcome.STOPPED
    assert r.row().state is S.BULK and r.verbs()[-1] == "graph.bulk"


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


OFFLINE_STEPS = [("graph", "freeze"), ("graph", "fence"), ("graph", "bulk"), ("graph", "verify_final"), ("docs", "flip"),
                 ("graph", "switch"), ("graph", "retire")]


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("stage,verb", OFFLINE_STEPS)
async def test_an_offline_leader_that_dies_in_any_step_is_resumed_by_the_next(stage, verb, when) -> None:
    """Offline too: a flip that took effect is never made again, and a second flip line goes out only when the first never took
    effect."""
    r = Rig(Mode.OFFLINE)
    if verb == "switch":
        (r.switch_faults if when == "before" else r.switch_after).append(Crash())
    elif when == "before":
        r.w.fault(stage, verb, Crash())
    else:
        r.w.after[(stage, verb)] = [Crash()]
    with pytest.raises(Crash):
        await r.orch().drive(**ALL)
    assert await r.orch(r.resumed()).drive(**ALL) is Outcome.RETIRED
    lines = sum(c.startswith("docs.flip") for c in r.verbs())
    assert r.w.flips_done == 1 and lines == (2 if verb == "flip" and when == "before" else 1)
    assert r.switches == 1 and "docs.thaw" not in r.verbs()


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
    if expect in ("switch_forward", "finish_retire"):     # a retired fence does not prove the retire's cleanup ran: it runs again
        assert flips == [] and v[:3] == ["docs.finish_retire", "graph.probe", "graph.switch"]
    else:
        assert v[:2] == ["docs.thaw", "graph.thaw"] and len(flips) == 1
    if expect == "wait":
        assert r.slept >= 5.0


async def test_a_hold_still_held_is_waited_on_only_until_the_cut_overs_budget_has_run_out() -> None:
    r = Rig()
    r.w.fault("docs", "flip", Crash())
    with pytest.raises(Crash):
        await r.orch().drive(**ALL)
    run = r.resumed()
    r.clock[0] = run.progress["window_until"] + FREEZE_MARGIN_S - 10    # its budget ends in 10 s; the hold is still held
    assert await r.orch(run).drive(**ALL) is Outcome.NEEDS_OPERATOR
    assert 10.0 <= r.slept < 15.0 and r.switches == 0


async def test_a_blocked_run_reports_blocked_without_reaching_its_stores() -> None:
    r = Rig(Mode.OFFLINE)
    r.w.fault("graph", "bulk", *[RuntimeError("copy failed")] * MAX_TRIES)
    assert await r.orch().drive(**ALL) is Outcome.NEEDS_OPERATOR
    r.w.fault("graph", "preflight", RuntimeError("the graph store is down"))
    assert await r.orch(r.resumed()).drive(**ALL) is Outcome.NEEDS_OPERATOR   # status of a blocked run needs no store


def test_a_saved_position_comes_back_with_its_flags_and_where_it_stopped() -> None:
    run = Run(9, {"gen": 1, "docs_epoch": EPOCH})
    p = Position(Mode.ONLINE, S.NEEDS_OPERATOR, docs_flipped=True, blocked_at=S.FENCED)
    save_position(run, p)
    assert load_position(Run(9, copy.deepcopy(run.progress))) == p
    mid_step = {"mode": "online", "docs_epoch": EPOCH, "state": "fenced", "window_until": 1060.0, "tries": {"fenced>drained": 2},
                "entering": {"state": "drained", "docs_flipped": False, "graph_switched": False}}
    assert load_position(Run(9, mid_step)) == Position(Mode.ONLINE, S.FENCED)


@pytest.mark.parametrize("bad", [
    {"state": "needs_operator"},                                       # blocked, but not where
    {"state": "bulk", "docs_flipped": True},
    {"state": "flying"},
    {"state": "verified_final", "docs_flipped": "false"},              # a string is not a flag (it would read as true)
    {},
    {"state": "verified_final", "docs_epoch": None},                   # online, it would follow anyone's flip
    {"state": "verified_final", "docs_epoch": "5"},
    {"state": "verified_final", "docs_epoch": True},
    {"state": "fenced", "entering": {"state": "flying"}},
    {"state": "fenced", "entering": {"state": "drained", "docs_flipped": "no", "graph_switched": False}},
    {"state": "fenced", "entering": {"state": "bulk", "docs_flipped": True, "graph_switched": False}},
    {"state": "fenced", "entering": "drained"},
    {"state": "fenced", "tries": {"fenced>drained": "2"}},
    {"state": "fenced", "tries": [2]},
    {"state": "fenced", "window_until": "soon"},
    {"state": "verified_pre", "to_thaw": "graph"},
    {"state": "verified_pre", "to_thaw": [1]},
    {"state": "fenced", "block_after": True},
    {"state": "planned", "block_after": "garbage"},                    # not a step
    {"state": "fenced", "block_after": "fenced>drained", "tries": {"fenced>drained": 1}},   # a step with tries left
    {"state": "fenced", "docs_flipped": True,                         # blocking is saved at once, never entered as a step
     "entering": {"state": "needs_operator", "docs_flipped": True, "graph_switched": False}},
    {"state": "following", "entering": {"state": "drained", "docs_flipped": False, "graph_switched": False}},  # not a step from it
])
def test_a_row_no_run_can_be_in_is_reported_with_its_job_and_what_to_do(bad) -> None:
    progress = {"mode": "online", "gen": 3, "docs_epoch": EPOCH, **bad}
    with pytest.raises(RunCorrupt) as e:
        load_position(Run(42, progress))
    assert "job 42" in str(e.value) and "status" in str(e.value)

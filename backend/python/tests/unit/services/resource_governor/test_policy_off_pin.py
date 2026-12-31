"""``PARSE_LANES`` off (or unset) leaves the memory gates exactly as they were, with one stated exception.

The exception (by design, also in the default mode; docs/parse-memory-estimate.md): a record whose body is a spool file (a download at
or above ``INDEXING_SPOOL_THRESHOLD_BYTES``) reserves the measured shaped figure of its reader instead of ``size x 4``.
Every record below the spool threshold, and every record when no governor runs, reserves exactly as before. The
trace below is unchanged: it calls the helpers without a ``shape``, which is the old path.

``fixtures/policy_off_trace.json`` was recorded by ``policy_off_trace`` from the sources before the
per-kind charges existed: the working-set and cap functions over an environment grid,
``record_memory_cost`` and ``parse_cost``, the calls ``reserve_record_memory`` and
``acquire_parsing_slot`` make, and what a governor's limits and ``stats()`` show over a few
samples. The functions that 2e had to edit are pinned by those behaviours; every other top-level
statement, function and method of the four modules is pinned by a hash of its source tree.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.resource_governor.kinds import ParseKind
from tests.unit.services.resource_governor import policy_off_trace as trace

RECORDED = json.loads(trace.FIXTURE.read_text())
ROOT = Path(__file__).resolve().parents[4]

# Entries that differ from the recorded source, and why. Each one's behaviour is pinned below.
EDITED = {
    "policy.py": {
        "heavy_memory_cap", "cgroup_heavy_parse_limit", "_target_for", "_next_pool_limit", "next_limits",  # an optional figure, None = legacy
        "docling_working_set_gb", "resolve_heavy_working_set", "class HeavyWorkingSet", "HeavyWorkingSet.gb",  # new
        "HeavyWorkingSet.source", "HeavyWorkingSet.as_dict",
        "assign:PDF_PARENT_WORKING_SET_GB", "assign:DOCLING_WORKING_SET_DEFAULT_GB",
        # The code sandbox yield: only acts with host_yield=True, which the grid never passes.
        "assign:YIELD_INDEX_SHRINK_FACTOR", "assign:YIELD_GROW_CONFIRM_SAMPLES", "assign:YIELD_POOLS",
        "_yield_shrink_target", "_yield_holdoff",
        "assign:YIELD_REPEAT_WINDOW_SAMPLES", "assign:YIELD_HEAVY_MAX_HOLDOFF_SAMPLES",
        # Read-only admission explain: a rule tag on the returned state, no change to any limit.
        "_with_rule", "_feedback_services", "assign:_GROWTH_HOLDS", "assign:_SHRINK_CAUSE",
        "_feedback_for", "assign:SERVICE_POOL",  # a Docling-only report brakes INDEX_HEAVY only; no memory gate reads feedback
        "_downstream_shrink_target",  # timeouts take at least one off (TestDownstreamBrake); no memory gate reads feedback
        "_scaled_shrink",  # new; the index shrink step the downstream and yield brakes share, yield's result unchanged
        # Record concurrency: pure readers of the same figures (``memory_target``, ``growth_hold``); ``next_limits`` takes the pools another
        # controller raises and answers throttles for (none by default).
        "memory_target", "growth_hold", "assign:GROW_HOLD_RULES", "if:TYPE_CHECKING",
        # Where a process starts when it already reads the soft memory line: `start_limits` is `warm_start_limits` below it (test_start_limits.py
        # pins the equality), and `startup_brake` is the memory rules alone, run before the first full sample. The two recorded governor scenarios
        # that start at 75 % (4/3 and 2/1.5) now record index_heavy 2 where the recorded sources had 7 and 5; nothing else in the trace moves.
        "start_limits", "start_state", "startup_brake",
        "resolve_ceilings",  # two keyword arguments (cells, profile); profile="legacy" (the default) runs the old body, so the capacity-profile test pins the equality
    },
    "memory_budget.py": {
        "kind_reservation_cost",  # new; record_memory_cost itself is unchanged
        # Shape-aware reservation of a spooled record: the one stated exception to "off changes nothing". It is
        # reached only with a `shape` argument, which the indexing consumers pass for every record; a record below the spool
        # threshold gets the flat figure back from shaped_cost (test_shaped_reservation.py::test_below_the_spool_threshold_...).
        # stats() lists the estimates only while something is reserved, so an idle budget reports what it did.
        "shaped_cost", "_assumed_bytes", "MemoryBudget.track", "MemoryBudget.untrack", "MemoryBudget.try_reserve", "MemoryBudget.stats", "assign:_MAX_TRACKED_SHOWN",
        "MemoryBudget._enqueue", "MemoryBudget.reserve", "MemoryBudget.__init__", "MemoryBudget:Expr",
        # Exclusivity of a shaped reservation above half the budget: `exclusive` defaults to False and only shaped_cost
        # sets it, so an unshaped reservation fits and releases as before (the consumer trace below).
        "MemoryBudget._fits", "MemoryBudget._take", "MemoryBudget.release",  # __init__: the set of ahead waiters (empty unless ahead is passed)
        # PARSE_ADMISSION=classes: one keyword (ahead, default False); without it the queue order is unchanged (test_memory_ahead_off_is_unchanged)
    },
    "consumer_concurrency.py": {
        "reserve_record_memory", "acquire_parsing_slot",  # optional kind; no kind or no excess = the old path
        "record_parse_kind",
        # Shape-aware reservation (intended in every mode): every new name is reached through reserve_record_memory's
        # `shape` argument. The consumers always pass one, and shaped_cost answers the flat figure for a record below the spool
        # threshold or not spooled; without a shape reserve_record_memory runs the old path
        # (test_shaped_reservation.py::test_without_a_shape_nothing_changes, ::test_below_the_spool_threshold_...).
        "class MemoryAdmission", "MemoryAdmission.exclusive", "MemoryAdmission:Expr",  # a shaped reservation's exclusivity
        "record_shape", "_refusal_memory", "_reservation_info", "_bind_reservation", "_bind_reservation_info", "_resize_reservation",
        "wait_out_held_service",  # new; waits out a held service's pause before the parse permit and reserves nothing (test_docling_hold_recheck)
        "parse_ceiling", "parse_lease_pool",  # one heavy lease for both tiers, only with USE_PARSING_SERVICE and PARSING_SERVICE_CONCURRENCY set; otherwise unchanged
        "RequeueWithoutAttempt.pauses_consumer",  # read only by the PostgreSQL consumer's stage admission, not by a memory gate
        "RequeueWithoutAttempt.queued_reason",  # the reason shown while queued; read by no gate
        "RequeueWithoutAttempt.keeps_delivery_count",  # class default read only by the consumers' hand-back arm; no gate, permit or memory charge
        "RequeueWithoutAttempt.requeue_payload",  # fields a hand-back adds to the re-published message; read only by first_admission_kwargs, no gate
        "RequeueWithoutAttempt.__init__",  # adds the level the consumer logs the hand-back at; reserves nothing
        "RequeueWithoutAttempt.queued_reason",  # the reason a handed-back record shows while queued; reserves nothing
        "ParseAdmissionTimeout.__init__",  # sets that text on the instance after the unchanged super().__init__; the wait and its accounting are as before (test_queued_reason_pins)
        "class ProgressRequeue", "ProgressRequeue.__init__", "ProgressRequeue.counts_toward_backstop",  # new exception, raised after the handler has unwound and its memory is released
        "class LeaseLost", "LeaseLost.give_up_label", "LeaseLost.pauses_consumer", "LeaseLost:Expr",  # new exception, raised after the handler is cancelled; reserves nothing
        "lease_guard_error",  # returns a LeaseLost (still a RuntimeError) instead of a bare RuntimeError
        "ProgressRequeue:Expr", "requeue_after_productive_cut",  # new; runs in the consumers' timeout handler and reserves nothing
        "if:TYPE_CHECKING",  # one more type-only import
        # Read-only admission explain: counters and a tag, no change to any admission decision.
        "class AdmissionBacklog", "AdmissionBacklog.__slots__", "AdmissionBacklog.__init__", "AdmissionBacklog.add", "AdmissionBacklog._observed",
        "AdmissionBacklog.remove", "AdmissionBacklog.totals", "AdmissionBacklog.lease_waiting",
        "AdmissionBacklog.reset", "AdmissionBacklog:Expr",
        "class LocalPermits", "LocalPermits.__slots__", "LocalPermits.__init__", "LocalPermits:Expr",
        "assign:PHASE_GATE", "assign:PHASE_LEASE", "assign:PHASE_DOWNLOAD", "assign:PHASE_PARSE",
        "assign:_PHASES", "assign:_SLOT", "assign:_SUM",
        "Admission.permit", "class HostLeaseWait", "HostLeaseWait.__init__", "HostLeaseWait.snapshot", "HostLeaseWait:Expr",  # read-only view of a host's lease meter
        "in_phase", "lease_meter_of", "_counted", "at_gate", "_read_paused_for_admission", "consumer_id", "_lease_pools", "_local_permits_name", "admission_explain",
        "GateWaiterToken.__slots__", "GateWaiterToken.__init__", "GateWaiterToken._backlog",
        "GateWaiterToken.enter_gate", "GateWaiterToken._leave_gate", "GateWaiterToken.admit",
        "GateWaiterToken.release",
        # The waiter counter also tells admitted records from waiting ones; the pool a parse waits on has one decision.
        "GateWaiters.__slots__", "GateWaiters.__init__", "GateWaiters.reset", "GateWaiters.retain",
        "GateWaiters.unretain", "GateWaiters.retained_snapshot", "GateWaiters.view", "admission_parse_lease_pool",
        "acquire_index_slot",  # the legacy semaphore path counts its holders and waiters
        # INDEXING_LLM_AUTO_CONCURRENCY=on: a stage consumer (which has no governor and takes no memory gate) may follow a live size.
        # `live_limit` is None unless it is on, and then `permits` is `limit` and the semaphore is the old asyncio.Semaphore
        # (tests/unit/services/llm_gateway/test_llm_window.py::test_a_stage_consumer_admits_more_jobs_when_its_size_grows).
        "StageAdmission.live_limit", "StageAdmission.permits", "StageAdmission.lease_limit", "index_semaphore",
        "local_index_permits", "slot_pool_limit",
        "acquire_distributed_slot",  # a stage pool with a live size asks for that size at every try; any other pool, for the limit it was given
        "_wait_for_heavy_parse_slots",  # counts a caller that has to wait for the shared slots
        # PARSE_ADMISSION=classes. Every edit below is behind `wiring.classes_enabled()` or an argument only the class path
        # passes (`ctx`, a CostClass level, `ahead`), so with the flag off each runs its old body (the recorded trace above, and
        # tests/unit/services/messaging/test_class_admission_off.py, which compares the off path against a copy of the old bodies).
        "effective_index_tier",  # a CostClass level (never produced with the flag off) routes to the heavy pool
        "dispatch_tier", "_payload_size",  # the class branch is first and guarded; the old body follows unchanged
        "GateWaiters.__init__", "GateWaiters.count", "GateWaiters.snapshot",  # a defaultdict seeded with the same two tiers; same counts
        "DispatchBudget.allows", "DispatchBudget.tiers",  # type widening only
        "_tier_ceiling", "_class_ceiling", "dispatch_budget",  # class levels only with the flag on; `waiters.get(tier, 0)` equals `waiters[tier]` for both tiers
        "acquire_index_slot", "acquire_download_slot", "acquire_parsing_slot",  # keyword `ctx` (None = the old body); a CostClass tier takes the class gate first
        "_acquire_parsing_slot_by_class", "_acquire_remote_by_class", "_backlog_tier", "class_context", "class_kwargs", "reclass_index_slot", "reclass_download_slot",  # new; reached only with a `ctx`
        "class BigAdmissionTimeout", "BigAdmissionTimeout.__init__", "BigAdmissionTimeout.counts_toward_backstop",  # new exception, raised only by the class path
        "BigAdmissionTimeout.pauses_consumer", "BigAdmissionTimeout:Expr",
        # Inspection and the requeue: `first_admission_kwargs` is new and returns {} for anything but a BigAdmissionTimeout
        # (so the consumers' requeue call is unchanged with the flag off); `spaced` on acquire_parsing_slot defaults to True and only
        # the class path passes False (test_policy_off_pin's recorded acquire_parsing_slot calls and test_class_admission_off cover it).
        "first_admission_kwargs",
        # The backstop's give-up reason: `give_up_label` is None for every hand-back but a same-bytes update, and
        # `backstop_give_up_reason` then returns the old admission wording unchanged (tests/unit/events/
        # test_update_coalescing.py::test_the_give_up_reason_names_a_same_bytes_hand_back_and_only_that).
        "RequeueWithoutAttempt.give_up_label", "backstop_give_up_reason",
        # Logging only: a failed clear is one structured WARNING (index.retry_clear_failed) instead of a plain ERROR, and is
        # still swallowed; it runs after settlement and reserves nothing (tests/unit/services/messaging/test_indexing_end.py::
        # test_redis_retry_tracker_failure_after_the_ack_is_a_second_line).
        "clear_retry_tracking",
        # A Docling 429 holds only the records that call Docling (F57f): read and dispatch decisions, no gate or memory charge.
        "downstream_read_pause", "read_pausing_services", "held_pools", "held_downstream",
        # A planned stop releases the records its drain cut short and lets their attempts finish (TS2-1B): crash
        # bookkeeping in a consumer's stop and a record's way out; no gate, permit or memory charge.
        "finish_attempt", "assign:RELEASE_TIMEOUT_S", "class RecordTasks", "RecordTasks:Expr",
        "RecordTasks.__init__", "RecordTasks.track", "RecordTasks._cancel_and_wait", "RecordTasks.release",
        # Crash bookkeeping, no gate, permit or memory charge: an attempt's unfinished count is read and written through its process's
        # epoch (``unfinished_score``, ``start_charged_attempt``, ``finish_charged_attempt``) in place of the three plain wrappers
        # (``unfinished_attempts``, ``start_attempt``, ``finish_attempt``), and a crash is charged by the records that process was running.
        "start_attempt", "unfinished_score", "new_attempt_token", "start_charged_attempt", "finish_charged_attempt", "_finish_charged_attempt",
        "process_epoch", "class _Epoch", "_Epoch.pid", "_Epoch.name", "_Epoch:Expr", "assign:UNFINISHED_LIMIT",
        # A wait for capacity wrapped by a reader's own error is found again at the handler boundary and handed back,
        # not failed as a bad file: a read of an exception's cause chain, and the existing wording as a name. No gate,
        # permit or memory charge.
        "admission_wait_in", "assign:NOT_ADMITTED", "ParseAdmissionTimeout.waits_for_capacity",
        # The dispatch budget only: a light backlog leaves heavy its share of the room. No memory gate, permit or charge
        # (test_fair_scheduling_limits.py::test_light_backlog_queued_first_leaves_room_for_heavy).
        "_reserve_bounded_share",
    },
    "controller.py": {
        "ResourceGovernor.__init__", "ResourceGovernor._sample_once", "ResourceGovernor.stats",
        # The memory-only look before the first full sample (policy.startup_brake): reads the probe and writes the registry, drains nothing.
        "ResourceGovernor._startup_brake_once", "assign:STARTUP_BRAKE_STEPS",
        # Committed memory: each reading goes to the ledger, and the gates are woken to read it (reads and a wake, nothing drained).
        "ResourceGovernor._observe_committed",
        # Adaptive record concurrency: all of it is behind ``record_sources`` (None = static, today's limits; the golden test pins the
        # limits), and ``stats`` gains one read-only section, ``records``.
        "ResourceGovernor.run", "ResourceGovernor._run_record_ticks", "ResourceGovernor.record_tick", "ResourceGovernor.record_mode",
        "ResourceGovernor.watch_lease_wait", "ResourceGovernor._apply_record_policy", "ResourceGovernor._publish_policy",
        "ResourceGovernor._record_stats", "ResourceGovernor._warm_start", "ResourceGovernor.gate",
        "ResourceGovernor._resident_lane_workers",  # new; returns 0 with PARSE_LANES off and opens no lanes (test_the_resident_lane_workers_count_is_zero_with_lanes_off)
        "ResourceGovernor._record_active",  # whether the record tick answers throttles; false without record_sources, so the shared ramp keeps them
        "ResourceGovernor.try_acquire_heavy_parse_slots", "ResourceGovernor.heavy_working_set",
        # PIPESHUB_CAPACITY_PROFILE=auto only: __init__ (inputs and the container link), _sample_once (one step on the shared limits), stats (one extra key). Flag off: the branches are not taken.
        "ResourceGovernor._policy_working_set", "ResourceGovernor._measured_base_applies",
        "ResourceGovernor._resolve_heavy_working_set",
        # The code sandbox yield signal: without one (every governor but indexing's) none of it runs.
        "ResourceGovernor._read_yield", "ResourceGovernor._after_yield_read", "ResourceGovernor._yield_stats",
        "ResourceGovernor.close",
        # The lowest working set sampled, read only by a shape-aware refusal (reserve_record_memory's `shape`): no limit or admission changes.
        # run() also tells shape_scan that a governor is running, so a spooled record's density is only counted where it is read.
        "ResourceGovernor._note_idle", "ResourceGovernor.refusal_memory", "ResourceGovernor.run",
        # Read-only admission explain.
        "ResourceGovernor.admission_explain", "ResourceGovernor.slot_wait", "ResourceGovernor.report_memory_incident",
        "if:TYPE_CHECKING",  # Iterator, for slot_wait; YieldSignal, for the yield signal
        # A monotonic count of brake entries per pool and reason, incremented where the decision is made
        # (_sample_once, report_memory_incident) and shown in admission_explain: no limit, state or
        # admission outcome changes. Reason: load notifications must not miss an entry a delayed read skipped.
        "ResourceGovernor._count_brake_entries",
        # The pod memory guard's view of the probe this governor already owns: a read, no limit or admission change.
        "ResourceGovernor.memory_view",
        # Read-only: how long the oldest queued event has waited, registered by a consumer and shown as stats()["waiting"] (absent until
        # a source registers). No limit, state or admission outcome changes.
        "ResourceGovernor.add_waiting_source", "ResourceGovernor._waiting_stats",
    },
}


def _changed(name: str) -> set[str]:
    current = trace.unedited_hashes(ROOT / trace.MODULES[name])
    recorded = RECORDED["hashes"][name]
    return {k for k in recorded.keys() | current.keys() if recorded.get(k) != current.get(k)}


@pytest.mark.parametrize("name", sorted(trace.MODULES))
def test_off_pin_covers_whole_module_except_allowlist(name: str) -> None:
    unexpected = {k for k in _changed(name) if not k.startswith("import:")} - EDITED[name]
    assert not unexpected, f"{name} changed outside the allowlist: {sorted(unexpected)}"


@pytest.mark.parametrize("name", sorted(trace.MODULES))
def test_off_pin_allowlist_is_not_padded(name: str) -> None:
    padded = EDITED[name] - _changed(name)
    assert not padded, f"{name}: entries that did not change: {sorted(padded)}"


def test_record_memory_cost_and_parse_cost_are_unchanged() -> None:
    assert trace.cost_grid() == RECORDED["cost"]


def test_policy_functions_give_main_s_answers_over_the_environment_grid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PARSE_LANES", raising=False)
    now = trace.policy_grid()
    recorded = RECORDED["policy"]
    assert now.keys() == recorded.keys()
    differing = {k: (now[k], recorded[k]) for k in now if now[k] != recorded[k]}
    assert not differing, dict(list(differing.items())[:5])
    assert len(now) > 400, "the grid is not a handful of points"


@pytest.mark.parametrize("mode", ["off", "", "junk", "yes"])
def test_the_policy_grid_does_not_depend_on_the_mode_value(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("PARSE_LANES", mode)
    assert trace.policy_grid() == RECORDED["policy"]


def test_consumer_helpers_make_the_same_calls_and_admissions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PARSE_LANES", raising=False)
    import asyncio

    now = asyncio.run(trace._consumer_trace())
    recorded = RECORDED["consumer"]
    assert now.keys() == recorded.keys()
    assert not {k for k in now if json.loads(json.dumps(now[k], default=str)) != recorded[k]}


@pytest.mark.parametrize("kind", [k.value for k in ParseKind])
def test_consumer_trace_with_a_kind_is_the_same_in_off(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """A kind passed in off changes no call and no Admission field: the excess is zero and nothing is reserved."""
    import asyncio
    import logging
    from types import SimpleNamespace

    from app.services.messaging import consumer_concurrency as cc
    from app.services.resource_governor.models import ParseTier
    from tests.unit.services.messaging.governor_test_helpers import make_test_governor

    monkeypatch.delenv("PARSE_LANES", raising=False)

    async def run(kind: ParseKind | None) -> list[object]:
        governor = make_test_governor(logger_name="test.off.kind")
        host = SimpleNamespace(governor=governor, logger=logging.getLogger("test.off.kind"))
        calls: list[object] = []
        real = governor.memory_budget.reserve

        async def reserve(n, timeout=None, *, held=0):  # noqa: ANN202
            calls.append(("reserve", n, held))
            return await real(n, timeout, held=held)

        governor.memory_budget.reserve = reserve  # type: ignore[method-assign]
        out: list[object] = []
        for size in (None, 10 * 2**20, 100 * 2**20):
            for tier in (ParseTier.HEAVY, ParseTier.LIGHT):
                memory = await cc.reserve_record_memory(host, tier, size, kind=kind)
                slot = await cc.acquire_parsing_slot(host, tier, size, kind=kind)
                out.append((None if memory is None else memory.cost, slot.cost, sorted(slot.__dict__)))
                cc.release_admission(slot)
                cc.release_admission(memory)
        governor.close()
        return [out, calls]

    assert asyncio.run(run(ParseKind(kind))) == asyncio.run(run(None))


def test_governor_limits_and_health_fields_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PARSE_LANES", raising=False)
    now = json.loads(json.dumps(trace.governor_trace(), default=str))
    for value in (*now.values(), *RECORDED["governor"].values()):
        value["lanes"] = {"mode": value["lanes"]["mode"]}  # the plan reads this host's CPU count
        value["keys"] = [k for k in value["keys"] if k not in {"admission", "records"}]  # the read-only explain section
    assert now == RECORDED["governor"]
    for value in now.values():
        assert "heavy_working_set" not in value["keys"]


def test_off_creates_no_ledger_v3_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("PARSE_LANES", raising=False)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    from app.services.resource_governor import lanes as lanes_module
    from tests.unit.services.resource_governor.test_heavy_working_set import (
        make,
        sample,
    )

    governor = make()
    sample(governor)
    assert governor.lanes is None
    governor.close()
    assert not [p for p in tmp_path.iterdir() if "cpu-lanes" in p.name]
    assert lanes_module.open_lane_budget(
        lanes_module.plan_lanes(cpus=4, heavy=4), local_share=1, environ={"PARSE_LANES": "off"}
    ) is None


def test_off_never_asks_the_memory_budget_for_an_excess_on_the_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.resource_governor.kinds import ParseKind, permit_excess_bytes
    from app.services.resource_governor.policy import resolve_heavy_working_set

    monkeypatch.delenv("PARSE_LANES", raising=False)
    ws = resolve_heavy_working_set()
    for kind in ParseKind:
        assert permit_excess_bytes(kind, ws.gb, ws.source) == 0


def test_governor_trace_ignores_downstream_feedback_left_by_other_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Throttles reported to the process-wide feedback by an earlier test must not narrow the trace."""
    from app.services.resource_governor.feedback import (
        DownstreamFeedback,
        set_default_downstream_feedback,
    )

    monkeypatch.delenv("PARSE_LANES", raising=False)
    left_over = DownstreamFeedback()
    for _ in range(50):
        left_over.report_throttle("embedding")
        left_over.report_timeout("vector_db")
    set_default_downstream_feedback(left_over)
    try:
        now = json.loads(json.dumps(trace.governor_trace(), default=str))
    finally:
        set_default_downstream_feedback(None)
    for value in (*now.values(), *RECORDED["governor"].values()):
        value["lanes"] = {"mode": value["lanes"]["mode"]}
        value["keys"] = [k for k in value["keys"] if k not in {"admission", "records"}]
    assert now == RECORDED["governor"]


def test_queued_reason_pins() -> None:
    """The two allow-listed additions only label a hand-back: the exception's wait, message and accounting are unchanged."""
    from app.services.messaging.consumer_concurrency import (
        BigAdmissionTimeout,
        ParseAdmissionTimeout,
        RequeueWithoutAttempt,
    )
    from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY

    assert RequeueWithoutAttempt.queued_reason is None
    assert RequeueWithoutAttempt("x").queued_reason is None
    plain = RequeueWithoutAttempt("no parsing parse slot within 30s")
    timeout = ParseAdmissionTimeout("parsing", 30.0)
    assert timeout.queued_reason == WAITING_FOR_PARSING_CAPACITY
    assert (timeout.pool, timeout.waited, str(timeout)) == ("parsing", 30.0, "no parsing parse slot within 30s")
    assert (timeout.counts_toward_backstop, timeout.pauses_consumer, timeout.delay_s) == (
        plain.counts_toward_backstop, plain.pauses_consumer, plain.delay_s,
    )
    big = BigAdmissionTimeout("big", 30.0)
    assert big.queued_reason == WAITING_FOR_PARSING_CAPACITY and big.counts_toward_backstop is False


@pytest.mark.parametrize("value", [None, "off", "", "yes"])
def test_the_resident_lane_workers_count_is_zero_with_lanes_off(value: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The allowlisted ``_resident_lane_workers`` adds nothing with the lanes off: zero, and the lane budget is not even touched."""
    from types import SimpleNamespace

    from app.services.resource_governor.controller import ResourceGovernor

    if value is None:
        monkeypatch.delenv("PARSE_LANES", raising=False)
    else:
        monkeypatch.setenv("PARSE_LANES", value)

    class Untouched(SimpleNamespace):
        @property
        def lanes(self) -> object:
            raise AssertionError("the lane budget was opened with PARSE_LANES off")

    assert ResourceGovernor._resident_lane_workers(Untouched()) == 0

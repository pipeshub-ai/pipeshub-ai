"""The extent seam (`app/agents/chat_modes/extent.py`, `setup._settle_extent`): judges with fake verdicts, on generated
Private turns (`extent_worlds.py`). A verdict changes the turn exactly as its table says; anything else leaves
today's turn; nothing outlives the seam or stays in the state; the logs carry ids, enums, counts and ms only."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import statistics
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops import fetch
from app.agents.chat_modes import extent, setup
from app.modules.agents.qna import chat_state
from tests.support.cpu_budget import thread_cpu
from tests.support.eventually import until
from tests.support.log_capture import assert_text_free
from tests.support.loop_clock import virtual_loop_time
from tests.unit.agents.chat_modes import extent_worlds as worlds

READ_SEED = 56  # a cpu turn that needs whole documents, whose target is shown in part and read
ORDINARY_SEED = 2  # a cpu turn that does not need whole documents and has no target
ENV = (extent.APPLIED_ENV, extent.SHADOW_ENV, extent.AB_ENV)
RUN_ID = "11111111-2222-4333-8444-555555555555"
USER_ID = "66f0000000000000000000a1"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(extent, "JUDGES", {})
    # `run_world` sets these; patched here so the test puts them back.
    monkeypatch.setattr(chat_state, "note_shown", chat_state.note_shown)
    monkeypatch.setattr(fetch, "execute_fetch_record", fetch.execute_fetch_record)


def _spec(seed: int, **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    return {**worlds.world(seed), **changes}


class Judge:
    """A fake judge: answers ``verdict`` after ``delay`` s, or raises ``raises``; counts its calls and cancellations."""

    def __init__(self, verdict: extent.Verdict = extent.KEEP, *, delay: float = 0.0, raises: BaseException | None = None) -> None:
        self.verdict, self.delay, self.raises = verdict, delay, raises
        self.calls: list[extent.ExtentRequest] = []
        self.cancelled = 0

    async def __call__(self, request: extent.ExtentRequest) -> extent.Verdict:
        self.calls.append(request)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.raises is not None:
            raise self.raises
        return self.verdict


def _judges(monkeypatch: pytest.MonkeyPatch, applied: dict[str, Judge], shadow: dict[str, Judge] | None = None,
            *, ab: bool = False) -> None:
    monkeypatch.setattr(extent, "JUDGES", {**applied, **(shadow or {})})
    monkeypatch.setenv(extent.APPLIED_ENV, ",".join(applied))
    monkeypatch.setenv(extent.SHADOW_ENV, ",".join(shadow or {}))
    if ab:
        monkeypatch.setenv(extent.AB_ENV, "1")


async def _today(spec: dict[str, Any]) -> dict[str, Any]:
    """The turn with no judge: what main does."""
    with pytest.MonkeyPatch.context() as patch:
        for name in ENV:
            patch.delenv(name, raising=False)
        return await worlds.run_world(spec)


async def _judged(spec: dict[str, Any], deadline: float = 0.3) -> dict[str, Any]:
    return await worlds.run_world(spec, deadline=deadline)


def _without_extent_flag(turn: dict[str, Any]) -> dict[str, Any]:
    return turn["turn"]


# -- TC-2 ---------------------------------------------------------------------------------------------------------

async def test_no_judges_compute_no_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object) -> None:
        raise AssertionError("no judge enabled: the turn is decided and placed as today, in one step")

    monkeypatch.setattr(setup, "_decide_extent", refuse)
    turn = await _today(_spec(READ_SEED))
    assert setup.EXTENT_PENDING_STATE_KEY not in turn["turn"]["state"]
    assert turn["judged"] == []


# -- TC-3 / TC-4 / TC-5 -------------------------------------------------------------------------------------------

async def test_an_applied_no_read_reads_nothing_and_restores_the_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(READ_SEED)
    _judges(monkeypatch, {"veto": Judge(extent.NO_READ_PART)})
    vetoed = await _judged(spec)
    ordinary = await _today({**spec, "needs_whole": False})
    assert vetoed["turn"]["fetched"] == [] and vetoed["turn"] == ordinary["turn"]
    assert setup.WHOLE_DOCUMENT_HINT not in (vetoed["turn"]["attachment_text"] or "")
    assert [line["final_reason"] for line in vetoed["extent"]] == ["veto.no_read_part"]
    assert vetoed["extent"][0]["read"] is False


async def test_a_veto_for_several_documents_keeps_the_hint_and_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(READ_SEED)
    _judges(monkeypatch, {"veto": Judge(extent.NO_READ_SEVERAL)})
    vetoed = await _judged(spec)
    assert vetoed["turn"]["fetched"] == []
    assert setup.WHOLE_DOCUMENT_HINT in vetoed["turn"]["attachment_text"]
    assert vetoed["turn"]["needs_whole_document"] is True
    target = [line["fields"] for line in vetoed["turn"]["logs"] if line["message"] == "private.whole_read_target"]
    assert len(target) == 1 and target[0]["read"] is False and target[0]["target_record_id"]
    assert vetoed["extent"][0]["final_reason"] == "veto.no_read_several"


async def test_a_promoted_candidate_reads_as_a_lexically_whole_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(READ_SEED, needs_whole=False)
    _judges(monkeypatch, {"promote": Judge(extent.READ)})
    promoted = await _judged(spec)
    whole = await _today({**spec, "needs_whole": True})
    assert promoted["turn"] == whole["turn"]
    assert promoted["turn"]["fetched"] and promoted["turn"]["state"]["needs_whole_document"] is True
    assert promoted["extent"][0]["kind"] == "candidate" and promoted["extent"][0]["read"] is True


JUDGE_KINDS = {
    "keep": lambda: Judge(extent.KEEP), "error": lambda: Judge(raises=RuntimeError("x")),
    "busy": lambda: Judge(raises=extent.JudgeBusy()), "timeout": lambda: Judge(delay=5),
    # A verdict for the other kind of turn changes nothing.
    "read": lambda: Judge(extent.READ), "no_read": lambda: Judge(extent.NO_READ_PART),
    # Not a verdict: an abstention, never trusted.
    "wrong_type": lambda: Judge("read"),  # type: ignore[arg-type]
    "cancelled": lambda: Judge(raises=asyncio.CancelledError()),  # type: ignore[arg-type]
}


@pytest.mark.parametrize(("kind", "needs_whole"), [
    (kind, whole) for kind in JUDGE_KINDS for whole in (True, False)
    # These two apply (the tests above).
    if (kind, whole) not in (("read", False), ("no_read", True))
])
async def test_keep_and_abstain_change_nothing(monkeypatch: pytest.MonkeyPatch, needs_whole: bool, kind: str) -> None:
    judge = JUDGE_KINDS[kind]()
    spec = _spec(READ_SEED, needs_whole=needs_whole)
    _judges(monkeypatch, {"j": judge})
    assert (await _judged(spec, deadline=0.05))["turn"] == (await _today(spec))["turn"]
    assert len(judge.calls) == 1


# -- TC-6 / TC-7 / TC-8 / TC-22 -----------------------------------------------------------------------------------

async def test_one_failing_judge_does_not_leave_another_running(monkeypatch: pytest.MonkeyPatch) -> None:
    failing, sleeper = Judge(raises=RuntimeError("x"), delay=0.01), Judge(delay=0.5)
    _judges(monkeypatch, {"failing": failing, "sleeper": sleeper})
    before = asyncio.all_tasks()
    loop = _virtual_clock(monkeypatch)
    started = loop.time()
    turn = await _judged(_spec(READ_SEED), deadline=0.2)
    assert loop.time() - started < 0.5, "the sleeper is cut at the deadline, not left to finish"
    assert sleeper.cancelled == 1 and asyncio.all_tasks() == before
    assert [v.split("/")[3] for v in turn["extent"][0]["verdicts"].split(",")] == ["error", "timeout"]


async def test_a_judge_past_the_deadline_leaves_today(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(READ_SEED)
    _judges(monkeypatch, {"slow": Judge(extent.NO_READ_PART, delay=0.4)})
    loop = _virtual_clock(monkeypatch)
    started = loop.time()
    turn = await _judged(spec, deadline=0.2)
    assert loop.time() - started < 0.4
    assert turn["turn"] == (await _today(spec))["turn"]


async def test_a_returned_verdict_stands_when_another_judge_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(READ_SEED)
    fast, slow = Judge(extent.NO_READ_PART, delay=0.5), Judge(extent.KEEP, delay=5)
    _judges(monkeypatch, {"fast": fast, "slow": slow})
    _virtual_clock(monkeypatch)
    turn = await _judged(spec, deadline=0.6)
    _, slow_ms = _judge_ms(turn)
    # Measured by the seam per judge, so the rest of the turn on a loaded host does not blur it: the slow judge gets
    # what is left of the one deadline (about 0.1 s), not a deadline of its own (0.6 s).
    assert slow_ms < 350, slow_ms
    assert slow.cancelled == 1 and turn["turn"]["fetched"] == []
    assert turn["extent"][0]["final_reason"] == "fast.no_read_part"


def _virtual_clock(monkeypatch: pytest.MonkeyPatch) -> asyncio.AbstractEventLoop:
    """The test loop's clock moves only by the waits the code makes (`virtual_loop_time`): the judges' sleeps, the
    deadline and the ms the seam logs are exact, whatever else the host is doing."""
    virtual_loop_time(monkeypatch)
    return asyncio.get_running_loop()


def _judge_ms(turn: dict[str, Any]) -> list[int]:
    return [int(entry.split("/")[4]) for entry in turn["extent"][0]["verdicts"].split(",")]


async def test_the_deadline_is_absolute(monkeypatch: pytest.MonkeyPatch) -> None:
    """One deadline from the seam's start: a 0.3 s judge, then a hanging one, under 0.4 s: the second gets about
    0.1 s, not 0.4 s (a fresh timeout per judge would let N judges take N deadlines)."""
    _judges(monkeypatch, {"a": Judge(extent.KEEP, delay=0.3), "b": Judge(delay=5)})
    _virtual_clock(monkeypatch)
    turn = await _judged(_spec(READ_SEED), deadline=0.4)
    first_ms, second_ms = _judge_ms(turn)
    assert second_ms < 250 and first_ms + second_ms < 600, (first_ms, second_ms)


@pytest.mark.parametrize("needs_whole", [True, False], ids=["decided", "candidate"])
async def test_shadow_verdicts_are_only_logged(monkeypatch: pytest.MonkeyPatch, needs_whole: bool) -> None:
    """Shadow judges answering the verdict that would apply (read on a candidate, no_read on a decided turn): the
    turn is the no-judge turn, and the verdicts are in the extent line."""
    spec = _spec(READ_SEED, needs_whole=needs_whole)
    verdict = extent.NO_READ_PART if needs_whole else extent.READ
    _judges(monkeypatch, {"a": Judge(extent.KEEP)}, {"s1": Judge(verdict), "s2": Judge(extent.NO_READ_SEVERAL)})
    turn = await _judged(spec)
    assert turn["turn"] == (await _today(spec))["turn"]
    line = turn["extent"][0]
    assert f"s1/shadow/{verdict.kind}/" in line["verdicts"] and "s2/shadow/no_read/several/" in line["verdicts"]
    assert not str(line.get("final_reason")).startswith(("s1.", "s2."))


async def test_a_cancelled_error_from_inside_a_judge_is_an_abstention(monkeypatch: pytest.MonkeyPatch) -> None:
    """A judge whose own client raises CancelledError while the turn is not being cancelled: abstain(error), and
    today's turn goes ahead."""
    spec = _spec(READ_SEED)
    _judges(monkeypatch, {"c": Judge(raises=asyncio.CancelledError())})
    turn = await _judged(spec)
    assert turn["extent"][0]["verdicts"].split("/")[2:4] == ["abstain", "error"]
    assert turn["turn"] == (await _today(spec))["turn"]


async def test_a_cancelled_error_from_inside_the_store_is_an_unreadable_arm() -> None:
    class Cancelling(Store):
        async def get_config(self, key: str, default: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401
            raise asyncio.CancelledError

    assert await extent.read_arm(Cancelling(), USER_ID, RUN_ID) == ("none", "error")


async def test_cancelling_the_turn_during_the_arm_read_still_cancels_it(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(hangs=True)
    context, goal = _contexts()
    context.config_service, context.run_id, context.user_id = store, RUN_ID, USER_ID
    _judges(monkeypatch, {"j": Judge()}, ab=True)
    before = asyncio.all_tasks()
    task = asyncio.ensure_future(setup.apply_and_read_prefetch(
        context, goal, worlds._prefetch(_spec(READ_SEED)), registry=None, log=logging.getLogger("t"),
    ))
    assert await until(lambda: bool(store.reads))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert setup.EXTENT_PENDING_STATE_KEY not in context.tool_state and asyncio.all_tasks() == before


async def test_no_judge_starts_once_the_deadline_has_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first judge uses the whole deadline; the next would answer without suspending, before a cancel lands."""
    late = Judge(extent.NO_READ_PART)
    _judges(monkeypatch, {"a": Judge(delay=5), "b": late})
    spec = _spec(READ_SEED)
    turn = await _judged(spec, deadline=0.05)
    assert late.calls == [] and turn["turn"] == (await _today(spec))["turn"]
    assert [v.split("/")[2:4] for v in turn["extent"][0]["verdicts"].split(",")] == [["abstain", "timeout"]] * 2


async def test_an_arm_is_only_its_owners(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run id is the client's choice: another person's turn that reuses it reads no arm."""
    store = Store({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": "B"})
    assert await extent.read_arm(store, USER_ID, RUN_ID) == ("B", "registered")
    assert await extent.read_arm(store, "66f0000000000000000000b2", RUN_ID) == ("none", "missing")
    reads = len(store.reads)
    for user_id in (None, "", "../x", "a/b"):
        assert await extent.read_arm(store, user_id, RUN_ID) == ("none", "missing")
    assert len(store.reads) == reads


async def test_no_task_outlives_the_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    _judges(monkeypatch, {"a": Judge(delay=5)}, {"b": Judge(delay=5)})
    before = asyncio.all_tasks()
    await _judged(_spec(READ_SEED), deadline=0.05)
    assert asyncio.all_tasks() == before


# -- TC-13 / TC-14 / TC-15 ----------------------------------------------------------------------------------------

SENTINELS = ("Zanzibar", "Quixote-Ledger")


async def test_the_seam_logs_no_content(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """With an arm-B store, so the judges really run: one raises with the request's words and a title in its error
    text, one times out, one is never reached. No log line of the turn carries those words, a title or error text."""
    spec = _spec(READ_SEED, request=f"Summarize the {SENTINELS[0]} security standard")
    for unit in spec["units"]:
        unit["metadata"]["recordName"] = SENTINELS[1]
    for record in spec["records"].values():
        record["record_name"] = SENTINELS[1]
    failing = Judge(raises=RuntimeError(f"{SENTINELS[0]} {SENTINELS[1]} failed"))
    slow, shadow = Judge(delay=5), Judge(extent.NO_READ_PART)
    _judges(monkeypatch, {"a": failing, "b": slow}, {"c": shadow}, ab=True)
    monkeypatch.setenv(extent.APPLIED_ENV, f"a,b,{SENTINELS[0]}")
    _with_store(monkeypatch, Store({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": "B"}))
    with caplog.at_level(logging.DEBUG):
        turn = await worlds.run_world(spec, deadline=0.1)
    assert failing.calls and slow.cancelled == 1 and not shadow.calls, "nothing starts after the deadline"
    assert [v.split("/")[2:4] for v in turn["extent"][0]["verdicts"].split(",")] == [
        ["abstain", "error"], ["abstain", "timeout"], ["abstain", "timeout"]]
    assert {r.getMessage() for r in caplog.records} >= {"private.extent", "private.extent_unknown_judges"}
    assert_text_free(caplog.records, *SENTINELS)


def _contexts(spec: dict[str, Any] | None = None) -> tuple[SimpleNamespace, SimpleNamespace]:
    spec = spec or _spec(READ_SEED)
    from app.agent_loop_lib.core.types import Goal

    context = worlds._context(spec, worlds._budget(spec, 0.1))
    return context, Goal(description=spec["request"], user_message=spec["request"])


@pytest.mark.parametrize("branch", ["none", "error", "promote", "veto", "cancel"])
async def test_no_decision_is_left_in_state(monkeypatch: pytest.MonkeyPatch, branch: str) -> None:
    monkeypatch.setattr(fetch, "execute_fetch_record", worlds._fake_fetch(_spec(READ_SEED), []))
    judge = {"none": Judge(), "error": Judge(raises=RuntimeError("x")), "promote": Judge(extent.READ),
             "veto": Judge(extent.NO_READ_PART), "cancel": Judge(delay=5)}[branch]
    _judges(monkeypatch, {"j": judge})
    spec = _spec(READ_SEED) if branch not in ("none", "promote") else _spec(
        ORDINARY_SEED if branch == "none" else READ_SEED, needs_whole=False)
    context, goal = _contexts(spec)
    entry = setup.apply_and_read_prefetch(
        context, goal, worlds._prefetch(spec), registry=None, log=logging.getLogger(worlds.LOG_NAME),
    )
    if branch == "cancel":
        task = asyncio.ensure_future(entry)
        assert await until(lambda: bool(judge.calls))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await entry
    assert setup.EXTENT_PENDING_STATE_KEY not in context.tool_state
    kinds = [request.kind for request in judge.calls]
    assert kinds == {"none": [], "promote": ["candidate"]}.get(branch, ["decided"]), "the branch the case is named for"


async def test_cancelling_the_turn_cancels_every_judge(monkeypatch: pytest.MonkeyPatch) -> None:
    for running in ("applied", "shadow"):
        applied, shadow = Judge(delay=5 if running == "applied" else 0), Judge(delay=5)
        _judges(monkeypatch, {"a": applied}, {"s": shadow})
        context, goal = _contexts()
        before = asyncio.all_tasks()
        task = asyncio.ensure_future(setup.apply_and_read_prefetch(
            context, goal, worlds._prefetch(_spec(READ_SEED)), registry=None, log=logging.getLogger("t"),
        ))
        waiting = applied if running == "applied" else shadow
        assert await until(lambda waiting=waiting: bool(waiting.calls))
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert waiting.cancelled == 1, running
        assert shadow.calls == ([] if running == "applied" else shadow.calls)
        assert asyncio.all_tasks() == before


# -- TC-16 --------------------------------------------------------------------------------------------------------

def test_flags_and_deadline(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from app.ai_mode import budget as budget_module
    from app.utils import logging_fields

    context, _ = _contexts()
    assert not extent.enabled(context), "empty lists: no seam"
    monkeypatch.setattr(extent, "JUDGES", {"a": Judge(), "b": Judge()})
    monkeypatch.setenv(extent.APPLIED_ENV, " a , ")
    assert extent.flags() == extent.Flags(("a",), ()) and extent.enabled(context)
    # The registry's order is the run order, whatever the list says.
    monkeypatch.setenv(extent.APPLIED_ENV, "b,a")
    assert extent.flags().applied == ("a", "b")
    with caplog.at_level(logging.DEBUG, logger="app.agents.chat_modes.extent"):
        monkeypatch.setenv(extent.SHADOW_ENV, "a,secret-name")
        assert extent.flags() == extent.Flags() and extent.flags() == extent.Flags()
        monkeypatch.setenv(extent.APPLIED_ENV, "a,unknown-one")
        monkeypatch.setenv(extent.SHADOW_ENV, "unknown-two")
        assert extent.flags() == extent.Flags(("a",), ()) and extent.flags().applied == ("a",)
    lines = [r for r in caplog.records if r.name == "app.agents.chat_modes.extent"]
    assert [r.getMessage() for r in lines] == ["private.extent_misconfigured", "private.extent_unknown_judges"]
    assert lines[0].levelno == logging.ERROR and lines[0].names_in_both == 1 and lines[1].unknown == 2
    assert_text_free(lines, "secret-name", "unknown-one", "unknown-two")
    # A deadline of None turns the seam off; a cloud turn has none.
    cloud = SimpleNamespace(tool_state={})
    assert extent.deadline_s(cloud) is None and not extent.enabled(cloud)
    assert budget_module.STARTING_BUDGETS["cpu"].extent_deadline_s == 1.5
    assert budget_module.STARTING_BUDGETS["gpu_small"].extent_deadline_s == 1.0
    assert budget_module.STARTING_BUDGETS["gpu_large"].extent_deadline_s == 1.0
    assert budget_module.STARTING_BUDGETS["cloud"].extent_deadline_s is None
    start = budget_module.STARTING_BUDGETS["cpu"]
    assert start.lowered_to(budget_module.EndpointBudget(None, None, None, None, None, extent_deadline_s=0.4)) == \
        __import__("dataclasses").replace(start, extent_deadline_s=0.4)
    monkeypatch.setenv(budget_module.TUNING_ENV, '{"cpu": {"extent_deadline_s": 0.8}}')
    assert budget_module._tuned("cpu", start) == __import__("dataclasses").replace(start, extent_deadline_s=0.8)
    logging_fields._log_once_last.clear()


# -- TC-17 / TC-21 ------------------------------------------------------------------------------------------------

class Store:
    """A configuration service holding the arms the bench registered."""

    def __init__(self, arms: dict[str, Any] | None = None, *, fails: bool = False, hangs: bool = False) -> None:
        self.arms, self.fails, self.hangs = arms or {}, fails, hangs
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def get_config(self, key: str, default: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401
        self.reads.append((key, kwargs))
        if self.hangs:
            await asyncio.sleep(30)
        if self.fails:
            raise ConnectionError("store down")
        return self.arms.get(key, default)


def _with_store(monkeypatch: pytest.MonkeyPatch, store: Store | None, run_id: str = RUN_ID) -> None:
    real = worlds._context

    def with_store(spec: dict[str, Any], budget: Any) -> SimpleNamespace:  # noqa: ANN401
        context = real(spec, budget)
        context.config_service, context.run_id, context.user_id = store, run_id, USER_ID
        return context

    monkeypatch.setattr(worlds, "_context", with_store)


async def _ab_turn(monkeypatch: pytest.MonkeyPatch, store: Store | None, seed: int = READ_SEED,
                   run_id: str = RUN_ID, *, extent_in_shadow: bool = False,
                   deadline: float = 0.2) -> tuple[dict[str, Any], dict[str, Judge]]:
    judges = {"extent": Judge(extent.NO_READ_PART), "title": Judge()}
    if extent_in_shadow:
        _judges(monkeypatch, {}, judges, ab=True)
    else:
        _judges(monkeypatch, {"extent": judges["extent"]}, {"title": judges["title"]}, ab=True)
    _with_store(monkeypatch, store, run_id)
    return await worlds.run_world(_spec(seed), deadline=deadline), judges


@pytest.mark.parametrize(("arms", "arm", "source"), [
    ({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": "A"}, "A", "registered"),
    ({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": "B"}, "B", "registered"),
    ({}, "none", "missing"),
    ({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": "C"}, "none", "error"),
    ({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": {"arm": "B"}}, "none", "error"),
])
async def test_ab_arm_from_the_store(monkeypatch: pytest.MonkeyPatch, arms: dict[str, Any], arm: str, source: str) -> None:
    store = Store(arms)
    turn, judges = await _ab_turn(monkeypatch, store)
    assert store.reads == [(f"/services/extentAb/arms/{USER_ID}/{RUN_ID}",
                            {"use_cache": False, "raise_on_error": True, "keep_in_cache": False})]
    line = turn["extent"][0]
    assert (line["arm"], line["arm_source"], line["run_id"], line["conversation_id"]) == (arm, source, RUN_ID, "conv-1")
    assert len(judges["extent"].calls) == (1 if arm == "B" else 0)
    assert len(judges["title"].calls) == (1 if arm in ("A", "B") else 0)
    if arm == "B":
        assert turn["turn"]["fetched"] == [], "arm B applies the side call's veto"
    else:
        assert turn["turn"] == (await _today(_spec(READ_SEED)))["turn"]


@pytest.mark.parametrize("store", [Store(fails=True), Store(hangs=True), None], ids=["fails", "hangs", "no-service"])
async def test_an_unreadable_arm_runs_no_judge_and_the_turn_goes_ahead(
    monkeypatch: pytest.MonkeyPatch, store: Store | None,
) -> None:
    assert extent.ARM_READ_TIMEOUT_S == 0.5
    loop = _virtual_clock(monkeypatch)
    started = loop.time()
    turn, judges = await _ab_turn(monkeypatch, store)
    assert loop.time() - started < 0.9, "a hanging store costs the turn at most the 0.5 s read"
    assert turn["extent"][0]["arm"] == "none" and turn["extent"][0]["arm_source"] == "error"
    assert not judges["extent"].calls and not judges["title"].calls
    assert turn["turn"]["fetched"], "the turn reads as today"


async def test_a_run_id_that_is_not_a_canonical_uuid_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store()
    turn, _ = await _ab_turn(monkeypatch, store, run_id="../../services/aiModels")
    assert store.reads == [] and turn["extent"][0]["arm_source"] == "missing"


async def test_the_flag_off_reads_no_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": "A"})
    turn, judges = await _ab_turn(monkeypatch, store)
    monkeypatch.delenv(extent.AB_ENV)
    turn = await worlds.run_world(_spec(READ_SEED), deadline=0.2)
    assert len(store.reads) == 1, "only the A/B turn read the store"
    assert turn["extent"][0]["arm"] == "none" and "arm_source" not in turn["extent"][0]


async def test_the_arm_read_is_outside_the_judges_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 0.3 s arm read, then a 0.05 s judge under a 0.3 s deadline: the deadline starts after the read."""
    class Slow(Store):
        async def get_config(self, key: str, default: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401
            await asyncio.sleep(0.3)
            return "B"

    real = Judge.__init__

    def slow_extent(self: Judge, verdict: extent.Verdict = extent.KEEP, **kwargs: Any) -> None:  # noqa: ANN401
        real(self, verdict, delay=0.05 if verdict == extent.NO_READ_PART else 0.0, **kwargs)

    monkeypatch.setattr(Judge, "__init__", slow_extent)
    _virtual_clock(monkeypatch)
    turn, judges = await _ab_turn(monkeypatch, Slow(), deadline=0.3)
    assert turn["extent"][0]["final_reason"] == "extent.no_read_part" and judges["extent"].cancelled == 0


@pytest.mark.parametrize("seed", [ORDINARY_SEED, READ_SEED])
async def test_every_ab_turn_logs_its_arm(monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    turn, _ = await _ab_turn(monkeypatch, Store({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": "A"}), seed=seed)
    assert len(turn["extent"]) == 1 and turn["extent"][0]["arm"] == "A"


@pytest.mark.parametrize("arm", ["A", "B"])
async def test_arm_a_runs_no_extent_judge(monkeypatch: pytest.MonkeyPatch, arm: str) -> None:
    _, judges = await _ab_turn(monkeypatch, Store({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": arm}))
    assert len(judges["extent"].calls) == (0 if arm == "A" else 1)
    assert len(judges["title"].calls) == 1, "the shadow list runs in both arms"


@pytest.mark.parametrize("arm", ["A", "B"])
async def test_arm_a_runs_no_extent_judge_from_the_shadow_list(monkeypatch: pytest.MonkeyPatch, arm: str) -> None:
    """The side call configured as a shadow judge: arm A still never calls it; arm B does."""
    _, judges = await _ab_turn(monkeypatch, Store({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": arm}), extent_in_shadow=True)
    assert len(judges["extent"].calls) == (0 if arm == "A" else 1)
    assert len(judges["title"].calls) == 1


async def test_running_the_applied_list_as_shadow_in_arm_a_is_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control for the test above: a lineup that keeps arm A's applied judges as shadow calls the side call."""
    real = extent.lineup
    monkeypatch.setattr(extent, "lineup", lambda flags, arm: ((), flags.applied + flags.shadow) if arm == "A"
                        else real(flags, arm))
    _, judges = await _ab_turn(monkeypatch, Store({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": "A"}))
    assert len(judges["extent"].calls) > 0


# -- TC-23 --------------------------------------------------------------------------------------------------------

async def test_one_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.agent_loop import retrieval_ledger, stream_bridge
    from app.harness.assembly import chat as harness_chat

    _judges(monkeypatch, {"j": Judge()})
    context, goal = _contexts()
    with pytest.raises(RuntimeError, match="apply_and_read_prefetch"):
        setup.apply_prefetch(context, goal, worlds._prefetch(_spec(READ_SEED)), registry=None, log=logging.getLogger("t"))
    calls: list[str] = []

    async def entry(*_: object, **__: object) -> None:
        calls.append("entry")

    async def emitted(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(stream_bridge, "apply_and_read_prefetch", entry)
    monkeypatch.setattr(retrieval_ledger, "emit_prefetch_retrieval_context", emitted)
    monkeypatch.setattr(stream_bridge, "emit_prefetch_retrieval_context", emitted)
    chat_prefetch = stream_bridge._ChatTurn
    turn = chat_prefetch.__new__(chat_prefetch)
    turn._prefetch, turn._log = None, logging.getLogger("t")
    await turn.apply(context, goal, SimpleNamespace(tool_registry=None))
    monkeypatch.setattr(setup, "apply_and_read_prefetch", entry)
    monkeypatch.setattr(setup, "start_prefetch", lambda *_, **__: None)
    log = SimpleNamespace(info=lambda *_, **__: None)
    harness_turn = SimpleNamespace(setup=SimpleNamespace(attachments=SimpleNamespace(virtual_record_ids=[])),
                                   policy=SimpleNamespace(name="quick"), retrieval_service=None, graph_provider=None,
                                   is_multimodal=False)
    await harness_chat.shape_chat_goal(harness_turn, context, goal, None, log)
    assert calls == ["entry", "entry"]


# -- TC-18 --------------------------------------------------------------------------------------------------------

async def test_the_seam_costs_nothing_without_judges(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """What the seam adds to a turn with no judge, measured alone (placement and the read stubbed out), as this
    thread's CPU time with the collector paused (`cpu_budget`): ≤ 1 ms p95. `_decide_extent`'s own cost on the same
    world is reported."""
    async def read(*_: object, **__: object) -> None:
        return None

    context, goal = _contexts()
    prefetched = worlds._prefetch(_spec(READ_SEED))
    with monkeypatch.context() as patch:
        patch.setattr(setup, "_apply_private_prefetch", lambda *_, **__: None)
        patch.setattr(setup, "read_whole_target", read)
        samples = []
        for _ in range(1000):
            with thread_cpu() as cpu:
                await setup.apply_and_read_prefetch(context, goal, prefetched, registry=None, log=logging.getLogger("t"))
            samples.append(cpu.seconds * 1000)
    p95 = statistics.quantiles(samples, n=20)[-1]
    decide = []
    for _ in range(200):
        with thread_cpu() as cpu:
            setup._decide_extent(context, goal, prefetched)
        decide.append(cpu.seconds * 1000)
    with capsys.disabled():
        print(f"\nextent seam without judges: p95 {p95:.3f} ms; _decide_extent p95 "
              f"{statistics.quantiles(decide, n=20)[-1]:.3f} ms")
    assert p95 <= 1.0


# -- TC-25 --------------------------------------------------------------------------------------------------------

async def test_the_client_run_id_reaches_the_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """The chat request's ``runId`` is the run id the seam keys the arm on, unchanged, on the classic path."""
    from app.agents.agent_loop import stream_bridge
    from app.api.routes.chatbot import ChatQuery

    query = ChatQuery(query="Summarize the security standard", runId=RUN_ID)
    run_id, _, _ = stream_bridge._run_registration(query.model_dump(), {"userId": USER_ID, "orgId": "o"}, None)
    chat_state_dict: dict[str, Any] = {"org_id": "o", "user_id": USER_ID}
    context, _, _ = stream_bridge._open_context(
        chat_state_dict, protocol="legacy", llm_provider="", context_length=None, is_reasoning_model=False,
        run_id=run_id, cancellation_token=None,
    )
    assert context.run_id == RUN_ID
    store = Store({f"/services/extentAb/arms/{USER_ID}/{RUN_ID}": "B"})
    monkeypatch.setenv(extent.AB_ENV, "1")
    settled = await extent.settle(extent.ExtentRequest(context, None, "none", None, None),
                                  SimpleNamespace(run_id=context.run_id, user_id=context.user_id, config_service=store, tool_state={}))
    assert store.reads[-1][0] == f"/services/extentAb/arms/{USER_ID}/{RUN_ID}" and settled.arm == "B"


# -- the extent thread slot -----------------------------------------------------------------------------------------

async def test_one_judge_thread_at_a_time_released_by_the_thread() -> None:
    import threading

    release = threading.Event()
    started = threading.Event()

    def work() -> str:
        started.set()
        release.wait(5)
        return "done"

    first = asyncio.ensure_future(extent.run_in_extent_thread(work))
    await asyncio.to_thread(started.wait, 5)
    with pytest.raises(extent.JudgeBusy):
        await extent.run_in_extent_thread(lambda: "second")
    first.cancel()  # the judge gave up at its deadline: the thread still runs and still holds the slot
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(extent.JudgeBusy):
        await extent.run_in_extent_thread(lambda: "third")
    release.set()
    assert await until(lambda: not extent._thread_slot.locked(), timeout=5)
    assert await extent.run_in_extent_thread(lambda: "fourth") == "fourth"


@pytest.mark.timeout(300)
def test_every_touched_entry_point_imports_unpatched() -> None:
    import subprocess
    import sys

    modules = ["app.agents.chat_modes.extent", "app.agents.chat_modes.setup", "app.agents.agent_loop.stream_bridge",
               "app.harness.assembly.chat", "app.ai_mode.local_wire", "app.ai_mode.runtime", "app.ai_mode.slots"]
    code = "import importlib, sys; [importlib.import_module(m) for m in sys.argv[1:]]; " \
           "from app.agents.chat_modes.setup import apply_and_read_prefetch; from app.ai_mode.runtime import judge_call"
    done = subprocess.run([sys.executable, "-c", code, *modules], cwd=worlds.__file__.rsplit("/tests/", 1)[0],
                          capture_output=True, text=True, timeout=300, check=False)
    assert done.returncode == 0, done.stderr[-3000:]


@pytest.mark.parametrize("notice", ["filter_notice", "failure_notice", "incomplete_notice"])
async def test_a_private_turn_keeps_its_search_notice(notice: str) -> None:
    """The notice a filtered, failed or cut search carries stays in the Private turn's message, read or not."""
    from app.agents.chat_modes.prefetch import (
        filter_notice_constraint,
        search_failure_constraint,
        search_incomplete_constraint,
    )

    words = f"the {notice.split('_')[0]} notice."
    expected = {
        "filter_notice": filter_notice_constraint(words),
        "failure_notice": search_failure_constraint(words, can_search=True),
        "incomplete_notice": search_incomplete_constraint(words, can_search=True),
    }[notice]
    for spec in (_spec(READ_SEED, notice=notice), _spec(ORDINARY_SEED, notice=notice)):
        turn = await _today(spec)
        assert expected.strip() in turn["turn"]["attachment_text"]
    assert setup._prefetch_notes(worlds._prefetch(_spec(READ_SEED, notice=notice))) == [expected]

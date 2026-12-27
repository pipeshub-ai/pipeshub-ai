"""a document is sent to the model at most 3 times per revision and stage, the 3rd after an exponential backoff.

The real stage worker, pause judge and store, gateway and fleet breaker, against a fake provider on a simulated clock
(``tests/support/gateway_world.py``). Every test asserts the exact number of wire requests the provider received for the
document; the gateway's synthetic health probes are counted apart (``PROBE_DOC``).
"""

import asyncio

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.models import Priority
from app.modules.pipeline.worker import (
    StageFailed,
    StageInBackoff,
    StagePaused,
    StageRetry,
)
from app.services.messaging.config import StreamMessage
from tests.support.gateway_world import PROBE_DOC, GatewayWorld, patch_gateway_ceiling
from tests.support.spend_world import SimClock as sim_clock_cls

pytestmark = pytest.mark.timeout(600)
HOUR = 3600.0


@pytest.fixture(autouse=True)
def _ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_gateway_ceiling(monkeypatch)


def _gaps_s(world: GatewayWorld, doc: str) -> list[float]:
    times = world.provider.request_times[doc]
    return [(b - a) / 1000.0 for a, b in zip(times, times[1:], strict=False)]


def _with_traffic(world: GatewayWorld, until_s: float = 8000.0) -> None:
    """Other requests on the same key succeed, so the poison document's failed sends are charged to it."""
    world.add_background(every_s=1.0, until_s=until_s)


@pytest.mark.parametrize("kind", ["503", "reset"])
async def test_poison_document_gets_exactly_three_wire_requests(fleet, sim_clock, kind: str) -> None:
    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"poison"}
    world.provider.poison_kind = kind
    _with_traffic(world)
    world.add_job("poison", arrive_s=100.0)
    outcomes = await world.run()
    assert world.provider.requests["poison"] == 3, "exactly 3 requests on the wire, whatever the failure looks like"
    assert outcomes["poison"].status == "FAILED"
    assert "3 times" in (outcomes["poison"].reason or "") and "Reindex failed" in (outcomes["poison"].reason or "")
    first, second = _gaps_s(world, "poison")
    latency = {"503": 2.0, "reset": 3.0}[kind]
    assert second > first, "the 3rd send waits exponentially longer than the 2nd"
    assert first >= 30.0 and second >= 120.0, (first, second)
    # the gaps are the backoff after the failed request (the request's own latency is part of each gap)
    assert first >= latency
    pause = await world.store.get(world.jobs["poison"].budget_key)
    assert pause is not None and pause.sends == 3 and pause.charged == 3 and pause.epochs == 0
    assert world.provider.requests[PROBE_DOC] == 0, "a closed breaker needs no probe"


async def test_429_retry_after_is_a_floor_for_the_next_send(fleet, sim_clock) -> None:
    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"limited"}
    world.provider.poison_kind = "429"
    world.provider.retry_after_s = 900.0
    _with_traffic(world, 4000.0)
    world.add_job("limited", arrive_s=100.0)
    outcomes = await world.run()
    assert world.provider.requests["limited"] == 3
    assert outcomes["limited"].status == "FAILED" and outcomes["limited"].reason
    assert all(gap >= 900.0 for gap in _gaps_s(world, "limited")), _gaps_s(world, "limited")


async def test_timeouts_are_sends_too(fleet, sim_clock) -> None:
    """A request that hangs until the gateway's ceiling is a failed send like any other: 3 requests, then FAILED with a
    reason. (The simulated clock runs one request at a time, so the key's success rate is unknown here and the document is
    parked rather than charged; with the recovery epoch off the bound is the literal 3.)"""
    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"slow"}
    world.provider.poison_kind = "hang"
    world.add_job("slow")
    outcomes = await world.run()
    assert world.provider.requests["slow"] == 3
    assert outcomes["slow"].status == "FAILED" and (outcomes["slow"].reason or "").strip()
    first, second = _gaps_s(world, "slow")
    # each gap is the request's 600 s on the simulated clock plus the backoff (the gateway measures its latency on the
    # real loop clock, which the simulation does not advance, so the base is the 30 s default here)
    assert first >= 600.0 + 30.0 and second >= 600.0 + 120.0 and second > first


async def test_a_lone_failing_document_gets_three_wire_requests_and_no_second_budget(fleet, sim_clock) -> None:
    """The strict default: no other traffic, so the failed sends are uncharged, and the document still ends FAILED with its
    reason after exactly 3 requests. Nothing re-drives it; only a user's Reindex failed does."""
    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"lone"}
    world.provider.poison_kind = "503"
    world.add_job("lone")
    outcomes = await world.run()
    assert world.provider.requests["lone"] == 3
    assert outcomes["lone"].status == "FAILED" and "3 times" in (outcomes["lone"].reason or "")
    pause = await world.store.get(world.jobs["lone"].budget_key)
    assert pause is not None and pause.epochs == 0 and pause.sends == 3


async def test_opt_in_a_provider_failed_document_is_parked_then_gets_one_recovery_epoch_and_no_more(fleet, sim_clock) -> None:
    """With ``recovery_epochs=1`` (off by default) the document is parked after 3, takes one fresh 3 and then ends FAILED:
    6 wire requests, the most it can ever cost."""
    world = GatewayWorld(fleet, sim_clock, recovery_epochs=1)
    world.provider.poison = {"lone"}
    world.provider.poison_kind = "503"
    world.add_job("lone")
    outcomes = await world.run()
    assert world.provider.requests["lone"] == 6
    assert outcomes["lone"].status == "FAILED" and "times" in (outcomes["lone"].reason or "")
    pause = await world.store.get(world.jobs["lone"].budget_key)
    assert pause is not None and pause.epochs == 1


@pytest.mark.parametrize("workers", [1, 3])
async def test_outage_then_recovery_sends_nothing_into_the_outage_and_completes_every_document(fleet, sim_clock, workers: int) -> None:
    world = GatewayWorld(fleet, sim_clock, workers=workers)
    world.provider.kind = "503"
    world.provider.outage_until_s = 2 * HOUR
    docs = [f"doc-{i}" for i in range(30)]
    for i, doc in enumerate(docs):
        world.add_job(doc, arrive_s=i * 2.0)
    outcomes = await world.run()
    assert [d for d in docs if outcomes[d].status != "OK"] == [], "no document is failed by an outage"
    counts = {d: world.provider.requests[d] for d in docs}
    assert max(counts.values()) <= 3, counts
    # the requests that fail are only those sent before the breaker opened (its 5th consecutive failure)
    failed_sends = sum(
        1 for d in docs for t in world.provider.request_times[d][:-1]
    )
    assert failed_sends <= 12, (failed_sends, counts)
    assert world.provider.requests[PROBE_DOC] >= 1, "the half-open breaker is decided by a synthetic request"
    assert all(o.finished_s is not None and o.finished_s >= 2 * HOUR for o in outcomes.values()), "nothing finished early"
    for d in docs:
        pause = await world.store.get(world.jobs[d].budget_key)
        assert pause is None or pause.sends <= 3


async def test_a_poison_document_among_a_healthy_fleet_fails_after_three_with_a_reason(fleet, sim_clock) -> None:
    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"poison"}
    world.provider.poison_kind = "503"
    _with_traffic(world)
    for i in range(10):
        world.add_job(f"ok-{i}", arrive_s=100.0 + i)
    world.add_job("poison", arrive_s=120.0)
    outcomes = await world.run()
    assert outcomes["poison"].status == "FAILED" and (outcomes["poison"].reason or "").strip()
    assert world.provider.requests["poison"] == 3
    assert all(outcomes[f"ok-{i}"].status == "OK" and world.provider.requests[f"ok-{i}"] == 1 for i in range(10))


def _message(world: GatewayWorld, doc: str) -> StreamMessage:
    return StreamMessage(eventType="stageJob", payload=world.jobs[doc].model_dump(mode="json", by_alias=True))


async def test_a_redelivery_or_restart_before_the_due_time_sends_nothing(fleet, sim_clock) -> None:
    """The due time is in Redis: a second process (a restart, a sweep, a duplicate delivery) that gets the job early
    waits the remainder, without claiming it or sending."""
    world = GatewayWorld(fleet, sim_clock, workers=2)
    world.provider.poison = {"p"}
    world.provider.poison_kind = "503"
    _with_traffic(world, 4000.0)
    world.add_job("p", arrive_s=100.0)
    # the traffic before the job
    await world.run(horizon_s=100.0)
    sim_clock.advance_s(max(0.0, 100.0 - world.now_s))
    with pytest.raises(StagePaused):
        _ = [e async for e in world.handlers[0](_message(world, "p"))]
    assert world.provider.requests["p"] == 1
    for handler in (world.handlers[1], world.handlers[0]):
        sim_clock.advance_s(5.0)
        with pytest.raises(StageInBackoff):
            _ = [e async for e in handler(_message(world, "p"))]
        assert world.provider.requests["p"] == 1, "no send before the due time"
    sim_clock.advance_s(120.0)
    with pytest.raises(StagePaused):
        _ = [e async for e in world.handlers[1](_message(world, "p"))]
    assert world.provider.requests["p"] == 2


async def test_concurrent_consumers_cannot_exceed_three_sends(fleet, sim_clock) -> None:
    world = GatewayWorld(fleet, sim_clock, workers=8)
    world.provider.poison = {"p"}
    world.provider.poison_kind = "503"
    _with_traffic(world, 4000.0)
    world.add_job("p", arrive_s=100.0)
    await world.run(horizon_s=99.0)
    sim_clock.advance_s(max(0.0, 100.0 - world.now_s))
    for _round in range(8):
        results = await asyncio.gather(
            *[_drain(world.handlers[i], _message(world, "p")) for i in range(8)], return_exceptions=True
        )
        assert not [r for r in results if isinstance(r, BaseException)], results
        sim_clock.advance_s(700.0)
    assert world.provider.requests["p"] == 3
    state = await world.states.get(world.jobs["p"].state_key)
    assert state is not None and state.status is ProgressStatus.FAILED and (state.reason or "").strip()


async def _drain(handler, message) -> str | None:
    try:
        _ = [e async for e in handler(message)]
    except StagePaused:
        return "paused"
    except StageFailed:
        return "failed"
    except StageRetry:
        return "retry"  # the claim was lost to a concurrent copy: the message is redelivered
    return None  # any other exception is a worker fault: it propagates and fails the test


async def test_reindex_failed_starts_a_fresh_budget_of_three(fleet, sim_clock) -> None:
    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"p"}
    world.provider.poison_kind = "503"
    _with_traffic(world, 4000.0)
    world.add_job("p", arrive_s=100.0)
    outcomes = await world.run()
    assert outcomes["p"].status == "FAILED" and world.provider.requests["p"] == 3
    # an automatic (non-forced) re-dispatch sends nothing
    sim_clock.advance_s(3600.0)
    _ = [e async for e in world.handlers[0](_message(world, "p"))]  # settled FAILED: ignored, nothing sent
    assert world.provider.requests["p"] == 3
    # the user's Reindex failed
    view = world.jobs["p"].view
    sent_before = len(world.producer.sent)
    assert await world.coordinators[0].redrive(view, "classify", priority=Priority.BULK, force=True)
    payload = world.producer.sent[sent_before][2]
    forced = StreamMessage(eventType="stageJob", payload=payload)
    with pytest.raises(StagePaused):
        _ = [e async for e in world.handlers[0](forced)]
    assert world.provider.requests["p"] == 4
    pause = await world.store.get(world.jobs["p"].budget_key)
    assert pause is not None and pause.sends == 1 and pause.epochs == 0, "a fresh budget"


async def test_the_half_open_probe_is_not_a_send_of_the_document(fleet, sim_clock) -> None:
    world = GatewayWorld(fleet, sim_clock)
    world.provider.kind = "503"
    world.provider.outage_until_s = 3 * HOUR
    docs = [f"doc-{i}" for i in range(8)]
    for i, doc in enumerate(docs):
        world.add_job(doc, arrive_s=i * 5.0)
    outcomes = await world.run()
    assert [d for d in docs if outcomes[d].status != "OK"] == []
    assert world.provider.requests[PROBE_DOC] >= 1
    assert max(world.provider.requests[d] for d in docs) <= 3
    for d in docs:
        pause = await world.store.get(world.jobs[d].budget_key)
        assert pause is None or pause.trials == 0, "no trial was a document's"


class _SdkRetryingProvider:
    """A model whose SDK repeats a failed request inside one call: two requests on the wire for one call."""

    def __init__(self, world: GatewayWorld) -> None:
        self.world = world

    async def ainvoke(self, value, /, **kwargs):  # noqa: ANN202
        from app.services.llm_gateway import wire

        for _ in range(2):
            wire.admit_request()  # the request hook of a real SDK client runs before each request it makes
            self.world.provider.requests["sdk-doc"] += 1
            wire.note_request_sent()
            wire.note_response(503)
        raise RuntimeError("503 after the SDK's own retry")


async def test_an_sdk_retry_inside_one_call_is_refused_and_the_request_counted(fleet, sim_clock) -> None:
    """A client that would repeat a failed request inside one call is refused its second request: a run may put one failed
    request on the wire, and it is counted as a send. Wire requests, not calls, are what the cap bounds."""
    from app.modules.pipeline.models import StageOutcome, StageResult
    from app.services.llm_gateway.gateway import LLMGateway
    from app.utils.llm import LLMUnavailableError

    holder: dict[str, GatewayWorld] = {}

    class SdkStage:
        name = "classify"
        version = 1
        requires = frozenset({"embed"})
        workload = __import__("app.modules.pipeline.models", fromlist=["Workload"]).Workload.LLM
        headline = __import__("app.modules.pipeline.models", fromlist=["HeadlineField"]).HeadlineField.EXTRACTION
        budget_s = 5.0

        def __init__(self, gateway: LLMGateway) -> None:
            self.gateway = gateway

        def applies(self, view, policy) -> bool:
            return True

        async def fingerprint(self, job, io):  # noqa: ANN202
            from app.modules.pipeline.models import StageFingerprint

            return StageFingerprint(stage="classify", stage_version=1, input_digest=job.text_digest, config_digest="cfg")

        async def run(self, job, io) -> StageResult:
            try:
                await self.gateway.invoke(_SdkRetryingProvider(holder["w"]), "x", provider="FakeChat:fake-model@host")
            except LLMUnavailableError as exc:
                return StageResult.paused_for(exc, f"Model provider unavailable: {exc}")
            return StageResult(outcome=StageOutcome.COMPLETED)

    world = GatewayWorld(fleet, sim_clock, stage_factory=SdkStage)
    holder["w"] = world
    world.provider.requests["sdk-doc"] = 0
    world.add_job("sdk-doc")
    await world.run(horizon_s=20.0)  # before the backoff is over
    pause = await world.store.get(world.jobs["sdk-doc"].budget_key)
    assert pause is not None and pause.sends == 1, "the one request that went out is a send"
    assert world.provider.requests["sdk-doc"] == 1, "the SDK's own retry never left"


@pytest.mark.parametrize("seed", [1, 9003, 9005, 31338])
async def test_nine_copies_of_a_poison_file_under_fresh_virtual_record_ids_cost_three_wire_requests(fleet, sim_clock, seed: int) -> None:
    """9 records of one
    content share one budget, so the provider sees exactly 3 requests in all and every record ends FAILED with its reason."""
    world = GatewayWorld(fleet, sim_clock, workers=4, seed=seed)
    docs = [f"copy-{i}" for i in range(9)]
    world.provider.poison = set(docs)
    world.provider.poison_kind = "503"
    for i, doc in enumerate(docs):
        world.add_job(doc, arrive_s=float(i), content="one-poison-file")
    outcomes = await world.run()
    assert sum(world.provider.requests[d] for d in docs) == 3, {d: world.provider.requests[d] for d in docs}
    assert all(outcomes[d].status == "FAILED" and (outcomes[d].reason or "").strip() for d in docs)


async def test_a_probe_the_client_refuses_before_the_wire_does_not_close_the_breaker(fleet, sim_clock) -> None:
    """some wrappers (google-genai, Ollama) refuse a provider-specific parameter before anything is sent. That says
    nothing about the provider: the breaker stays undecided and the document's own request is the trial. Before, such a probe
    closed the breaker on every half-open cycle and all 30 documents of a 2 h outage ended FAILED."""
    world = GatewayWorld(fleet, sim_clock)
    world.provider.refuse_probe = True
    world.provider.kind = "503"
    world.provider.outage_until_s = 2 * HOUR
    docs = [f"doc-{i}" for i in range(30)]
    for i, doc in enumerate(docs):
        world.add_job(doc, arrive_s=i * 2.0)
    outcomes = await world.run()
    assert [d for d in docs if outcomes[d].status != "OK"] == [], "no document is failed by the outage"
    assert max(world.provider.requests[d] for d in docs) <= 3
    sent_in_outage = sum(len([t for t in world.provider.request_times[d] if (t - world.t0) / 1000.0 < 2 * HOUR]) for d in docs)
    assert sent_in_outage <= 5 + 10, f"{sent_in_outage} document requests into a 2 h outage: only the opening failures and the trials"


async def test_the_probe_is_made_without_provider_specific_parameters(fleet, sim_clock) -> None:
    """the probe passes no ``max_tokens`` (its name differs by wrapper); only the caller's own ``config`` goes."""
    world = GatewayWorld(fleet, sim_clock)
    world.provider.kind = "503"
    world.provider.outage_until_s = HOUR
    for i in range(8):
        world.add_job(f"doc-{i}", arrive_s=i * 2.0)
    await world.run()
    assert world.provider.probe_kwargs, "a half-open breaker was probed"
    assert all(set(kwargs) <= {"config"} for kwargs in world.provider.probe_kwargs), world.provider.probe_kwargs


async def test_a_spent_budget_outlives_its_ttl_so_an_automatic_redrive_sends_nothing(fleet, sim_clock) -> None:
    """a FAILED-by-budget revision keeps its budget for good; a TTL that expired would give an automatic
    re-dispatch a fresh 3. The budget keeps a sliding 90-day TTL, which a refused delivery refreshes and an ordinary write does not shorten."""
    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"p"}
    world.provider.poison_kind = "503"
    _with_traffic(world, 4000.0)
    world.add_job("p", arrive_s=100.0)
    outcomes = await world.run()
    assert outcomes["p"].status == "FAILED" and world.provider.requests["p"] == 3
    key = world.store._key(world.jobs["p"].budget_key)  # type: ignore[attr-defined]
    client = fleet.client()
    assert await client.ttl(key) > 8 * 86400, "a spent budget outlives the ordinary TTL"
    sim_clock.advance_s(3600.0)
    message = _message(world, "p")
    _ = [e async for e in world.handlers[0](message)]  # an automatic re-dispatch of the FAILED revision: nothing is sent
    assert world.provider.requests["p"] == 3
    assert await client.ttl(key) > 8 * 86400, "a refused delivery does not put the short TTL back"


async def test_early_redeliveries_of_a_forced_job_keep_the_backoff(fleet, sim_clock) -> None:
    """after Reindex failed the forced message, delivered early and often, still waits its stored backoff."""
    world = GatewayWorld(fleet, sim_clock, workers=2)
    world.provider.poison = {"p"}
    world.provider.poison_kind = "503"
    _with_traffic(world, 8000.0)
    world.add_job("p", arrive_s=100.0)
    outcomes = await world.run()
    assert outcomes["p"].status == "FAILED" and world.provider.requests["p"] == 3
    view = world.jobs["p"].view
    before = len(world.producer.sent)
    assert await world.coordinators[0].redrive(view, "classify", priority=Priority.BULK, force=True)
    forced = StreamMessage(eventType="stageJob", payload=world.producer.sent[before][2])
    with pytest.raises(StagePaused):
        _ = [e async for e in world.handlers[0](forced)]
    assert world.provider.requests["p"] == 4
    for _round in range(6):
        sim_clock.advance_s(5.0)
        with pytest.raises(StageInBackoff):
            _ = [e async for e in world.handlers[1](forced)]
    assert world.provider.requests["p"] == 4, "the forced job's early redeliveries sent nothing"


async def test_identical_content_after_a_failure_is_refused_with_a_truthful_reason_and_a_reindex_lifts_it(fleet, sim_clock) -> None:
    """the budget is the content's. A later record with the same content is not sent (3 sends in all), is told
    why (it was never sent), and a user's reindex of it starts the content over."""
    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"orig", "copy"}
    world.provider.poison_kind = "503"
    _with_traffic(world, 8000.0)
    world.add_job("orig", arrive_s=100.0, content="shared")
    outcomes = await world.run()
    assert outcomes["orig"].status == "FAILED" and world.provider.requests["orig"] == 3
    world.add_job("copy", arrive_s=0.0, content="shared")
    message = _message(world, "copy")
    with pytest.raises(StageFailed) as refused:
        _ = [e async for e in world.handlers[0](message)]
    assert world.provider.requests["copy"] == 0, "refused without a send"
    reason = str(refused.value)
    assert "identical file" in reason and "was not sent" in reason and "3 times" not in reason, reason
    # the user's reindex of the copy resets the content's budget and sends again
    view = world.jobs["copy"].view
    before = len(world.producer.sent)
    assert await world.coordinators[0].redrive(view, "classify", priority=Priority.BULK, force=True)
    forced = StreamMessage(eventType="stageJob", payload=world.producer.sent[before][2])
    with pytest.raises(StagePaused):
        _ = [e async for e in world.handlers[0](forced)]
    assert world.provider.requests["copy"] == 1


async def test_a_failed_forced_reset_fails_the_reindex_and_releases_the_claim(fleet, sim_clock, monkeypatch) -> None:
    """if the budget cannot be reset the user's reindex errors (a spent budget has no short TTL, so letting it run
    would be FAILED again with no send and nothing to show the reindex did not take); the claim is released."""
    from app.modules.pipeline.coordinator import StageBudgetResetError
    from app.modules.pipeline.pause_store import PauseStore, PauseStoreUnavailable

    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"p"}
    world.provider.poison_kind = "503"
    _with_traffic(world, 8000.0)
    world.add_job("p", arrive_s=100.0)
    outcomes = await world.run()
    assert outcomes["p"].status == "FAILED"

    async def down(self, *args, **kwargs):  # noqa: ANN202
        raise PauseStoreUnavailable("redis blinked")

    monkeypatch.setattr(PauseStore, "reset", down)
    with pytest.raises(StageBudgetResetError):
        await world.coordinators[0].redrive(world.jobs["p"].view, "classify", priority=Priority.BULK, force=True)
    state = await world.states.get(world.jobs["p"].state_key)
    assert state is not None and state.status is ProgressStatus.FAILED, "the claim was released, not left QUEUED"
    assert state.reason and "3 times" in state.reason, "the earlier failure explanation is back, not cleared by the claim"
    monkeypatch.undo()
    assert await world.coordinators[0].redrive(world.jobs["p"].view, "classify", priority=Priority.BULK, force=True), "a retry works"


def test_the_simulated_clock_never_truncates_a_wait() -> None:
    """a wait under a millisecond moves the clock by one, never zero (a job waiting for it was delivered 8,585
    times at one instant, and the run hung until the test timeout, at 2 of 4 seeds)."""
    clock = sim_clock_cls()
    start = clock()
    clock.advance_s(0.0004)
    assert clock() == start + 1
    clock.advance_s(0.001)
    assert clock() == start + 2
    clock.advance(0.2)
    assert clock() == start + 3
    clock.advance_s(0.0)
    assert clock() == start + 3


async def test_nine_records_of_one_content_on_nine_consumers_in_concurrent_rounds_cost_three_wire_requests(fleet, sim_clock) -> None:
    """each record has its own consumer and they are delivered at the same instant, so every run is
    the same attempt number. With reservations keyed on the budget alone (not per run) the runs share one reservation field and
    each is granted a full send: 9 wire requests for a cap of 3. Per-run ids keep it at 3."""
    world = GatewayWorld(fleet, sim_clock, workers=9)
    docs = [f"twin-{i}" for i in range(9)]
    world.provider.poison = set(docs)
    world.provider.poison_kind = "503"
    for doc in docs:
        world.add_job(doc, content="one-content")
    for _round in range(10):
        await asyncio.gather(*[_drain(world.handlers[i], _message(world, doc)) for i, doc in enumerate(docs)])
        sim_clock.advance_s(700.0)
    assert sum(world.provider.requests[d] for d in docs) == 3, {d: world.provider.requests[d] for d in docs}


async def test_turning_the_recovery_epoch_on_does_not_revive_a_spent_budget(fleet, sim_clock) -> None:
    """content that ended FAILED under the strict default stays spent when ``recoveryEpochs`` is later set to 1: an
    identical record is refused without a send; only a user's reindex starts it over."""
    from app.modules.pipeline.pause_budget import PauseLimits

    world = GatewayWorld(fleet, sim_clock)
    world.provider.poison = {"orig", "copy"}
    world.provider.poison_kind = "503"
    world.add_job("orig", arrive_s=100.0, content="shared")
    outcomes = await world.run()
    assert outcomes["orig"].status == "FAILED" and world.provider.requests["orig"] == 3
    for handler in world.handlers:
        handler._pause._limits = PauseLimits(recovery_epochs=1)
    world.add_job("copy", arrive_s=0.0, content="shared")
    with pytest.raises(StageFailed):
        _ = [e async for e in world.handlers[0](_message(world, "copy"))]
    assert world.provider.requests["copy"] == 0

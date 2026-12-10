"""A half-open trial whose caller our own code cuts off still decides the breaker.

After an outage the fleet breaker lets one trial through. A caller that runs a record's calls side by side (VLM OCR's
pages) has the sibling of the trial refused at once, because the trial is in flight, and its fail-fast gather then
cancels the trial. The trial's request runs on and its answer settles the breaker; the caller is still cancelled at once.

Real gateway and fleet-breaker Lua on fakeredis (the ``fleet`` fixture), a simulated clock, and a provider that answers
only when the test lets it, so the trial is always in flight when its sibling asks to be admitted.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, call

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.exceptions.non_retryable import NonRetryableError
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from app.services.llm_gateway import gateway as gateway_module
from app.services.llm_gateway import wire
from app.services.llm_gateway.fleet_breaker import (
    BASE_COOLDOWN_MS,
    LARGE,
    REFUSE,
    FleetBreaker,
    FleetBreakerUnavailable,
    provider_pk,
    size_class,
)
from app.services.llm_gateway.gateway import (
    LLMGateway,
    ProviderUnavailableError,
    estimate_tokens,
    llm_job,
    provider_key,
)
from tests.support.eventually import until
from tests.support.platform_event_capture import replace_event_listener

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.llm_gateway.fleet_redis import FleetRedis
    from tests.support.spend_world import SimClock

PROVIDER = "Chat:vlm@host"
BIG = "word " * 3000  # over 2k estimated tokens: the large size class, as an OCR page call


def _answer(_value: object) -> AIMessage:
    return AIMessage(content="page text")


def _fails_after_sending(_value: object) -> AIMessage:
    wire._request_hook(httpx.Request("POST", "http://host/v1/chat"))
    wire.note_response(503)
    raise RuntimeError("status 503")


class _Recovered:
    """A provider whose answer to each request (``reply``) comes once ``release`` is set. ``model_name`` and ``base_url``
    give it the ``provider_key`` the OCR strategy derives."""

    model_name = "vlm"
    base_url = "host"

    def __init__(self, reply: Callable[[object], AIMessage] = _answer) -> None:
        self.reply = reply
        self.release = asyncio.Event()
        self.waiting = 0
        self.answered = 0
        self.cut_off = 0

    async def ainvoke(self, value: object, /, **kwargs: object) -> AIMessage:
        self.waiting += 1
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cut_off += 1
            raise
        finally:
            self.waiting -= 1
        self.answered += 1
        return self.reply(value)


async def _until(condition: Callable[[], bool]) -> None:
    assert await until(condition), "the condition never held"


def _orphans(gateway: LLMGateway) -> list[asyncio.Task[None]]:
    """The trials still running after their caller was cut off (none on a gateway that keeps none: the tests that pin
    behaviour unchanged by the fix also run against the code before it)."""
    return list(getattr(gateway, "_orphan_trials", ()))


async def _orphans_settled(gateway: LLMGateway) -> None:
    await asyncio.gather(*_orphans(gateway))
    assert not _orphans(gateway), "a settled trial is not kept"


async def _open_after_outage(fleet: FleetRedis, sim_clock: SimClock, provider: str = PROVIDER) -> str:
    """Five failed sends opened the large-class breaker and its 30 s cooldown has passed: the next admission is the trial."""
    breaker = FleetBreaker(fleet)
    pk = provider_pk(provider, "")
    for _ in range(5):
        await breaker.admit(pk, LARGE)
        await breaker.settle(pk, LARGE, "fail")
    sim_clock.advance(BASE_COOLDOWN_MS + 1000)
    return pk


async def _state(fleet: FleetRedis, pk: str) -> dict[str, str]:
    return await fleet.client().hgetall(fleet.key(f"sg:{{p:{pk}:{LARGE}}}:br"))


async def _fail_fast(*calls: Awaitable[object]) -> list[object]:
    """The OCR page gather's shape (``_preprocess_document``): the first error cancels the rest."""
    tasks = [asyncio.ensure_future(c) for c in calls]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _deliver(run: Callable[[], Awaitable[Any]], provider: _Recovered, calls: int) -> Any:  # noqa: ANN401
    """One delivery: start it, and let the provider answer once ``calls`` requests wait on it or the delivery has ended."""
    provider.release.clear()
    task = asyncio.ensure_future(run())
    await _until(lambda: task.done() or provider.waiting >= calls)
    provider.release.set()
    return await task


def _two_calls(gateway: LLMGateway, provider: _Recovered, **kwargs: Any) -> Callable[[], Awaitable[list[object]]]:  # noqa: ANN401
    return lambda: _fail_fast(*(gateway.invoke(provider, BIG, provider=PROVIDER, **kwargs) for _ in range(2)))


async def _cut_off_trial(gateway: LLMGateway, provider: _Recovered, **kwargs: Any) -> None:  # noqa: ANN401
    """The trial is in flight, its sibling refused, and the gather has cancelled the trial's caller; not yet answered."""
    task = asyncio.ensure_future(_two_calls(gateway, provider, **kwargs)())
    with pytest.raises(ProviderUnavailableError) as refused:
        await task
    assert refused.value.sent is False, "the sibling was refused before anything was sent"


class _Renewer:
    """The process's lease renewer, recording what it holds."""

    running = True

    def __init__(self) -> None:
        self.held: set[str] = set()
        self.ended: list[str] = []

    def register(self, pk: str, cls: str, token: str) -> None:
        self.held.add(token)

    def unregister(self, token: str) -> None:
        self.held.discard(token)
        self.ended.append(token)


@pytest.fixture
def renewer(monkeypatch: pytest.MonkeyPatch) -> _Renewer:
    fake = _Renewer()
    monkeypatch.setattr(gateway_module, "get_trial_renewer", lambda: fake)
    return fake


# ---- the fleet trial of a call ------------------------------------------------------------------------------------


async def test_a_trial_cut_off_by_a_refused_sibling_closes_the_breaker_when_the_provider_answers(
    fleet: FleetRedis, sim_clock: SimClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    circuit = MagicMock()
    replace_event_listener(monkeypatch, "llm.circuit.changed", circuit, "provider", "open")
    pk = await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()
    gateway = LLMGateway(4)

    await _cut_off_trial(gateway, provider)
    assert provider.waiting == 1, "the caller was cancelled at once; the trial's request runs on"
    provider.release.set()
    await _orphans_settled(gateway)

    assert (provider.answered, provider.cut_off) == (1, 0)
    state = await _state(fleet, pk)
    assert (state["state"], state["trial_holder"]) == ("closed", "")
    assert circuit.call_args_list[-1] == call(PROVIDER, False), "the breaker is reported closed"


async def test_a_cut_off_trial_the_provider_fails_reopens_the_breaker(fleet: FleetRedis, sim_clock: SimClock) -> None:
    pk = await _open_after_outage(fleet, sim_clock)
    provider = _Recovered(reply=_fails_after_sending)
    gateway = LLMGateway(4)

    await _cut_off_trial(gateway, provider)
    provider.release.set()
    await _orphans_settled(gateway)

    state = await _state(fleet, pk)
    assert (state["state"], state["cooldown_ms"]) == ("open", str(2 * BASE_COOLDOWN_MS)), "a failed trial doubles the cooldown"


async def test_a_cut_off_trial_the_provider_fails_does_not_report_the_breaker_closed(
    fleet: FleetRedis, sim_clock: SimClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    circuit = MagicMock()
    replace_event_listener(monkeypatch, "llm.circuit.changed", circuit, "provider", "open")
    await _open_after_outage(fleet, sim_clock)
    provider = _Recovered(reply=_fails_after_sending)
    gateway = LLMGateway(4)

    await _cut_off_trial(gateway, provider)
    circuit.reset_mock()
    provider.release.set()
    await _orphans_settled(gateway)
    assert call(PROVIDER, False) not in circuit.call_args_list


async def test_the_trial_stays_held_while_its_request_runs_on(fleet: FleetRedis, sim_clock: SimClock) -> None:
    """Released at the cancel, the trial would go to the next caller while the first request is still out."""
    pk = await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()
    gateway = LLMGateway(4)

    await _cut_off_trial(gateway, provider)
    holder = (await _state(fleet, pk))["trial_holder"]
    assert holder, "the cut-off trial still holds the half-open slot"
    assert (await FleetBreaker(fleet).admit(pk, LARGE)).code == REFUSE
    assert (await _state(fleet, pk))["trial_holder"] == holder

    provider.release.set()
    await _orphans_settled(gateway)


async def test_the_lease_ends_when_the_cut_off_trial_settles(
    fleet: FleetRedis, sim_clock: SimClock, renewer: _Renewer
) -> None:
    await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()
    gateway = LLMGateway(4)

    await _cut_off_trial(gateway, provider)
    assert len(renewer.held) == 1 and not renewer.ended, "renewed while the request runs on"
    provider.release.set()
    await _orphans_settled(gateway)
    assert not renewer.held and len(renewer.ended) == 1


async def test_the_lease_ends_even_when_the_settle_fails(
    fleet: FleetRedis, sim_clock: SimClock, renewer: _Renewer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A settle that raises leaves the holder to its lease, but the lease is not renewed for ever, and nothing escapes."""
    await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()
    gateway = LLMGateway(4)

    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("settle failed")

    await _cut_off_trial(gateway, provider)
    monkeypatch.setattr(gateway, "_settle_outcome", broken)
    provider.release.set()
    await _orphans_settled(gateway)  # would raise if the error escaped the orphan
    assert not renewer.held and len(renewer.ended) == 1


async def test_a_cut_off_trial_whose_caller_budget_runs_out_is_released_not_reopened(
    fleet: FleetRedis, sim_clock: SimClock
) -> None:
    """The caller's own ``timeout`` ending is a slow call, not the provider's failure, also after the caller was cut off."""
    pk = await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()  # never released: the budget runs out first
    gateway = LLMGateway(4)

    await _cut_off_trial(gateway, provider, timeout=0.05)
    await _orphans_settled(gateway)

    assert provider.cut_off == 1
    state = await _state(fleet, pk)
    assert (state["state"], state["trial_holder"], state["cooldown_ms"]) == ("open", "", str(BASE_COOLDOWN_MS))


async def test_a_cut_off_trial_that_hangs_to_the_ceiling_reopens_the_breaker(
    fleet: FleetRedis, sim_clock: SimClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No caller budget: the request runs to the gateway's hang ceiling, and that hang is the provider's failure, as for a
    trial nobody cut off."""
    monkeypatch.setattr(gateway_module, "CALL_TIMEOUT_S", 0.05)
    pk = await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()  # never answers
    gateway = LLMGateway(4)

    await _cut_off_trial(gateway, provider)
    await _orphans_settled(gateway)

    state = await _state(fleet, pk)
    assert (state["state"], state["trial_holder"], state["cooldown_ms"]) == ("open", "", str(2 * BASE_COOLDOWN_MS))


async def test_a_stop_releases_a_cut_off_trial_without_a_warning(
    fleet: FleetRedis, sim_clock: SimClock, renewer: _Renewer, caplog: pytest.LogCaptureFixture
) -> None:
    """A stop cancels what is still running, the cut-off trial too: it is released undecided."""
    pk = await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()
    gateway = LLMGateway(4)

    await _cut_off_trial(gateway, provider)
    for orphan in _orphans(gateway):
        orphan.cancel()
    with caplog.at_level(logging.DEBUG, logger=gateway_module.__name__):
        await asyncio.gather(*_orphans(gateway), return_exceptions=True)
    await _until(lambda: not _orphans(gateway))

    assert provider.cut_off == 1 and provider.answered == 0
    state = await _state(fleet, pk)
    assert (state["state"], state["trial_holder"]) == ("open", "")
    assert not renewer.held
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_stop_after_the_breaker_redis_closed_logs_no_warning(
    fleet: FleetRedis, sim_clock: SimClock, renewer: _Renewer, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Indexing closes the breaker's Redis before it tears down the worker loop: the release then fails quietly and the
    holder goes when its lease lapses."""
    await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()
    gateway = LLMGateway(4)

    await _cut_off_trial(gateway, provider)

    async def closed(*args: object, **kwargs: object) -> None:
        raise FleetBreakerUnavailable("ConnectionError: closed")

    monkeypatch.setattr(FleetBreaker, "settle", closed)
    for orphan in _orphans(gateway):
        orphan.cancel()
    with caplog.at_level(logging.DEBUG, logger=gateway_module.__name__):
        await asyncio.gather(*_orphans(gateway), return_exceptions=True)
    await _until(lambda: not _orphans(gateway))

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert not renewer.held


async def test_a_trial_answered_in_the_turn_its_caller_is_cancelled_closes_the_breaker(
    fleet: FleetRedis, sim_clock: SimClock
) -> None:
    pk = await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()
    gateway = LLMGateway(4)

    call = asyncio.ensure_future(gateway.invoke(provider, BIG, provider=PROVIDER))
    await _until(lambda: provider.waiting == 1)
    provider.release.set()
    call.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await call
    await _orphans_settled(gateway)
    assert (await _state(fleet, pk))["state"] == "closed"


async def test_a_cut_off_call_that_is_not_a_trial_is_still_cut_off(fleet: FleetRedis) -> None:
    provider = _Recovered()
    gateway = LLMGateway(4)

    with llm_job("job-1") as trace:
        call = asyncio.ensure_future(gateway.invoke(provider, BIG, provider=PROVIDER))
        await _until(lambda: provider.waiting == 1)
        call.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await call
    assert provider.cut_off == 1 and not _orphans(gateway)
    assert trace.abandoned == 0, "nothing was on the wire (no hook saw a request)"


async def test_the_next_delivery_of_the_same_work_is_served(fleet: FleetRedis, sim_clock: SimClock) -> None:
    """On main every delivery repeated trial, refusal and cancel, so the work was handed back until its wall time ran out."""
    await _open_after_outage(fleet, sim_clock)
    provider = _Recovered()
    gateway = LLMGateway(4)

    with pytest.raises(ProviderUnavailableError):
        await _deliver(_two_calls(gateway, provider), provider, 2)
    await _orphans_settled(gateway)
    sim_clock.advance(30_000)  # the hand-back's first backoff
    answers = await _deliver(_two_calls(gateway, provider), provider, 2)
    assert [a.content for a in answers] == ["page text", "page text"]


@pytest.mark.parametrize(
    ("seen", "exc", "outcome"),
    [
        (wire.WireOutcome(sent=True, status=503, requests=1, allowance_refused=True), RuntimeError("refused"), wire.NEUTRAL),
        (wire.WireOutcome(sent=True, status=200, requests=1, responses=1), NonRetryableError("refused"), wire.OK_UNRATED),
        (wire.WireOutcome(), NonRetryableError("refused"), wire.NEUTRAL),
    ],
    ids=["send-allowance-refused", "non-retryable-after-sending", "non-retryable-unsent"],
)
def test_a_cut_off_trial_call_settles_by_the_rules_of_a_call_that_was_not(
    seen: wire.WireOutcome, exc: BaseException, outcome: str
) -> None:
    """The same verdicts as ``call``: a trial refused by the job's send allowance never got its answer (released); a
    non-retryable refusal is the request's, not the provider's."""
    assert LLMGateway(1)._cut_off_call_outcome(seen, exc, started=0.0, call_timeout=1.0, caller_budget=False) == outcome


# ---- the half-open probe of a stage job ---------------------------------------------------------------------------


def _probe_reply(probe: Callable[[object], AIMessage]) -> Callable[[object], AIMessage]:
    """``probe`` answers the synthetic probe (``ping ...``); the document's own request gets a normal answer."""
    return lambda value: probe(value) if isinstance(value, str) and value.startswith("ping") else _answer(value)


def _refused_before_sending(_value: object) -> AIMessage:
    raise ValueError("the client does not take this parameter")


@pytest.mark.parametrize(
    ("reply", "state", "cooldown_ms"),
    [
        (_answer, "closed", BASE_COOLDOWN_MS),
        (_fails_after_sending, "open", 2 * BASE_COOLDOWN_MS),
        (_refused_before_sending, "open", BASE_COOLDOWN_MS),  # decides nothing: released
    ],
    ids=["answers", "fails", "refused-before-sending"],
)
async def test_a_stage_job_probe_cut_off_by_a_refused_sibling_decides_the_breaker(
    fleet: FleetRedis, sim_clock: SimClock, reply: Callable[[object], AIMessage], state: str, cooldown_ms: int
) -> None:
    pk = await _open_after_outage(fleet, sim_clock)
    provider = _Recovered(reply=_probe_reply(reply))
    gateway = LLMGateway(4)

    with llm_job("job-1"):
        await _cut_off_trial(gateway, provider)
    provider.release.set()
    await _orphans_settled(gateway)

    found = await _state(fleet, pk)
    assert (found["state"], found["trial_holder"], found["cooldown_ms"]) == (state, "", str(cooldown_ms))


async def test_a_cut_off_stage_job_probe_keeps_its_lease_until_it_settles(
    fleet: FleetRedis, sim_clock: SimClock, renewer: _Renewer
) -> None:
    await _open_after_outage(fleet, sim_clock)
    provider = _Recovered(reply=_probe_reply(_answer))
    gateway = LLMGateway(4)

    with llm_job("job-1"):
        await _cut_off_trial(gateway, provider)
    assert len(renewer.held) == 1 and not renewer.ended, "the probe's lease is renewed while it runs on"
    provider.release.set()
    await _orphans_settled(gateway)
    assert not renewer.held and len(renewer.ended) == 1


# ---- the per-process breaker (no fleet Redis bound) ---------------------------------------------------------------


async def test_a_per_process_probe_cut_off_by_a_refused_sibling_closes_the_breaker() -> None:
    gateway = LLMGateway(4, cooldown_seconds=0)
    breaker = gateway.breaker(PROVIDER)
    for _ in range(10):
        breaker.record_failure()
    provider = _Recovered()

    await _cut_off_trial(gateway, provider)
    provider.release.set()
    await _orphans_settled(gateway)
    assert not breaker.is_open


# ---- the live shape: a 2-page scanned PDF through the real OCR page gather -----------------------------------------


def _ocr(provider: _Recovered, pages: int) -> VLMOCRStrategy:
    """The OCR strategy with its real page gather and ``_send_page`` -> ``_ocr_page_with_model`` -> gateway; only the PDF
    rendering and the paid-result cache are left out."""
    strat = VLMOCRStrategy.__new__(VLMOCRStrategy)
    strat.logger = MagicMock()
    strat.llm = provider
    strat.llm_config = None
    strat.CONCURRENCY_LIMIT = 10
    strat.MAX_RETRY_ATTEMPTS = 2
    strat.PAGE_RENDER_BATCH_SIZE = 20
    strat.doc = MagicMock(pages=[MagicMock(width=1, height=1) for _ in range(pages)])
    strat._page_images = {}

    async def preload(numbers: list[int]) -> None:
        for n in numbers:
            strat._page_images[n] = "data:image/png;base64,iVBORw0KGgo="

    strat._preload_page_images = preload
    strat._call_llm_for_markdown = strat._send_page
    return strat


async def test_a_two_page_scan_after_an_outage_indexes_on_its_next_delivery(fleet: FleetRedis, sim_clock: SimClock) -> None:
    """Page 1 takes the trial, page 2 is refused and the gather cancels page 1: the record is handed back once, page 1's
    answer closes the breaker, and the next delivery reads both pages."""
    provider = _Recovered()
    pk = await _open_after_outage(fleet, sim_clock, provider_key(provider))
    strat = _ocr(provider, 2)

    with pytest.raises(ProviderUnavailableError):
        await _deliver(strat._preprocess_document, provider, 2)
    await _until(lambda: provider.answered == 1)
    await _until(lambda: not _orphans(gateway_module.get_llm_gateway()))
    assert (await _state(fleet, pk))["state"] == "closed"

    sim_clock.advance(30_000)
    result = await _deliver(strat._preprocess_document, provider, 2)
    assert [p["markdown"] for p in result["pages"]] == ["page text", "page text"]


async def test_a_one_page_scan_after_an_outage_closes_the_breaker(fleet: FleetRedis, sim_clock: SimClock) -> None:
    provider = _Recovered()
    pk = await _open_after_outage(fleet, sim_clock, provider_key(provider))
    result = await _deliver(_ocr(provider, 1)._preprocess_document, provider, 1)
    assert result["total_pages"] == 1
    assert (await _state(fleet, pk))["state"] == "closed"


def test_an_ocr_page_call_is_in_the_large_class() -> None:
    """The breaker these tests open (large) is the one an OCR page call and ``BIG`` use."""
    message = HumanMessage(content=[
        {"type": "text", "text": VLMOCRStrategy.DEFAULT_PROMPT},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
    ])
    assert size_class(estimate_tokens([message])) == LARGE
    assert size_class(estimate_tokens(BIG)) == LARGE

"""Reserve, admit, send: what one embedding batch does with the byte budget and the shared bucket under a rate limit."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import openai
import pytest

from app.modules.transformers import embed_admission
from app.modules.transformers.vector_budget import (
    batch_bytes,
    point_charge,
    reset_vector_budget_for_tests,
    text_reserve,
    vector_budget,
    wire_slots,
)
from app.services.llm_gateway.embed_window import reset_windows_for_tests
from app.services.llm_gateway.embedding_gateway import EmbeddingGateway
from app.services.llm_gateway.limiter import ReservationHold
from app.services.llm_gateway.rate_bucket import (
    BucketKey,
    Cost,
    RateLimits,
    RepackNeeded,
    Ticket,
)
from app.services.spend_guard.retry_policy import RetryBudget
from tests.support.eventually import until
from tests.support.settle import settle
from tests.support.vectorstore_world import make_vectorstore as _make_vectorstore
from tests.support.write_batch import write_batch

pytestmark = pytest.mark.usefixtures("bound_org")

DIMS = 4


@pytest.fixture(autouse=True)
def _budget() -> Any:  # noqa: ANN401
    reset_vector_budget_for_tests(64 * 1024 * 1024)
    reset_windows_for_tests()
    try:
        yield
        assert vector_budget().held == 0, "a reservation was left held"
        assert wire_slots().in_use == 0
    finally:
        reset_vector_budget_for_tests()
        reset_windows_for_tests()  # the window of key "k" keeps this module's fake limits and observations otherwise


class FakeBucket:
    """Records the order of budget and bucket calls; admits at once unless told otherwise."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.admit_error: BaseException | None = None
        self.admitted: list[Cost] = []
        self.settled: list[tuple[Cost | None, bool]] = []
        self.throttles: list[float | None] = []
        self.held_at_admit: list[int] = []
        self.pause_confirmed = True  # whether the store confirmed the fleet pause
        self.pause_s = 0.0  # the confirmed pause the next admission waits out, as the real bucket parks it
        self.left_at_admit: list[float] = []  # what each admission's allowance still let it spend on a pause

    async def admit(self, cost: Cost, *, allowance: Any = None) -> Ticket:  # noqa: ANN401
        self.events.append("admit")
        self.held_at_admit.append(vector_budget().held)
        if allowance is not None:
            self.left_at_admit.append(allowance.limit_s - allowance.slept_s)
            allowance.paused_s += self.pause_s
        self.pause_s = 0.0
        if self.admit_error is not None:
            raise self.admit_error
        self.admitted.append(cost)
        return Ticket(BucketKey("k"), 1, cost, 0.0)

    async def settle(self, ticket: Ticket, actual: Cost | None, *, ok: bool) -> None:
        self.events.append("settle")
        self.settled.append((actual, ok))

    async def throttled(self, ticket: Ticket | None, hint_s: float | None) -> bool:
        self.events.append("throttled")
        self.throttles.append(hint_s)
        if self.pause_confirmed:
            self.pause_s = max(self.pause_s, hint_s or 1.0)
        return self.pause_confirmed


class FakeAdapter:
    key = BucketKey("k")

    def __init__(self, bucket: FakeBucket, limits: RateLimits | None = RateLimits(tpm=1_000_000)) -> None:
        self.bucket = bucket
        self.limits = limits

    def expected_requests(self, n: int) -> int:
        return 1

    def cost(self, texts: list[str], exact: int | None = None) -> Cost:
        return Cost(requests=1, input_tokens=sum(len(t) for t in texts))


def _error(status: int, retry_after: str | None = None) -> openai.APIStatusError:
    headers = {"Retry-After": retry_after} if retry_after else {}
    response = httpx.Response(status, headers=headers, request=httpx.Request("POST", "http://x/v1/embeddings"))
    return (openai.RateLimitError if status == 429 else openai.InternalServerError)("failed", response=response, body=None)


def _store(events: list[str], *outcomes: object) -> Any:  # noqa: ANN401
    vs = _make_vectorstore()
    vs.embedding_provider = "openAI"
    vs.embedding_size = DIMS

    async def send(texts: list[str], **_kw: Any) -> list[list[float]]:  # noqa: ANN401
        events.append("send")
        outcome = outcomes[min(len(sends), len(outcomes) - 1)]
        sends.append(outcome)
        if isinstance(outcome, BaseException):
            raise outcome
        return [[0.1] * DIMS for _ in texts]

    sends: list[object] = []
    vs.dense_embeddings = AsyncMock()
    vs.dense_embeddings.aembed_documents = send
    return vs


def _run(vs: Any, adapter: Any, texts: list[str], **kw: Any) -> Any:  # noqa: ANN401
    gateway = EmbeddingGateway(retry_budget=RetryBudget())
    patches = (
        patch("app.modules.transformers.vectorstore.get_embedding_gateway", return_value=gateway),
        patch.object(embed_admission, "limiter_for", return_value=adapter),
        patch("app.modules.transformers.vectorstore.asyncio.sleep", AsyncMock()),
    )

    async def go() -> Any:  # noqa: ANN401
        for p in patches:
            p.start()
        try:
            return await vs._embed_documents_with_retry(texts, "rec-1", **kw)
        finally:
            for p in patches:
                p.stop()

    return go()


async def test_reserve_then_admit_then_send_and_the_reservation_goes_to_the_hold() -> None:
    events: list[str] = []
    bucket = FakeBucket(events)
    vs = _store(events, None)
    texts = ["héllo wörld", "中文 text", "plain"]
    hold = ReservationHold()
    await _run(vs, FakeAdapter(bucket), texts, hold=hold, extra_bytes=1234)
    assert events == ["admit", "send", "settle"]
    expected = batch_bytes(len(texts), DIMS, sum(text_reserve(t) for t in texts)) + 1234
    assert bucket.held_at_admit == [expected]  # reserved before admit, exactly this much
    reservation = hold.take()
    assert reservation is not None and reservation.nbytes == expected
    assert vector_budget().held == expected  # still held for the writer
    reservation.release()


async def test_no_limit_means_no_budget_call_and_no_bucket_call() -> None:
    events: list[str] = []
    vs = _store(events, None)
    with patch.object(vector_budget().__class__, "reserve", side_effect=AssertionError("reserved")):
        out = await _run(vs, None, ["a", "b"], hold=ReservationHold(), extra_bytes=99)
    assert len(out) == 2 and events == ["send"]


async def test_each_attempt_reserves_admits_and_settles_and_releases_before_the_next() -> None:
    events: list[str] = []
    bucket = FakeBucket(events)
    vs = _store(events, _error(503), _error(503), None)
    hold = ReservationHold()
    await _run(vs, FakeAdapter(bucket), ["abc"], hold=hold)
    assert events == ["admit", "send", "settle"] * 3
    # at each admit nothing else was held: one live reservation per batch, a retry never waits on its own earlier one
    one = batch_bytes(1, DIMS, text_reserve("abc"))
    assert bucket.held_at_admit == [one, one, one]
    # nothing reached the wire on either failed attempt (this fake never counts a send), so each refunds its whole charge
    assert bucket.settled[:2] == [(None, False), (None, False)]
    hold.release()


async def test_a_429_arms_the_fleet_pause_and_does_not_signal_the_local_coordinator() -> None:
    events: list[str] = []
    bucket = FakeBucket(events)
    vs = _store(events, _error(429, retry_after="3"), None)
    with patch("app.modules.transformers.vectorstore.signal_backpressure_if_rate_limited") as signal:
        hold = ReservationHold()
        await _run(vs, FakeAdapter(bucket), ["abc"], hold=hold)
        hold.release()
    assert bucket.throttles == [3.0]
    signal.assert_not_called()


async def test_admission_failure_releases_the_reservation_first() -> None:
    events: list[str] = []
    bucket = FakeBucket(events)
    bucket.admit_error = RepackNeeded(100, "tokens")
    vs = _store(events, None)
    with pytest.raises(RepackNeeded):
        await _run(vs, FakeAdapter(bucket), ["a", "b"], hold=ReservationHold())
    assert "send" not in events and vector_budget().held == 0


async def test_cancellation_while_waiting_for_admission_leaves_nothing_held() -> None:
    events: list[str] = []
    bucket = FakeBucket(events)
    gate, waiting = asyncio.Event(), asyncio.Event()

    async def slow_admit(cost: Cost, *, allowance: Any = None) -> Ticket:  # noqa: ANN401
        waiting.set()  # the attempt is in the key's queue
        await gate.wait()
        raise AssertionError("unreachable")

    bucket.admit = slow_admit  # type: ignore[method-assign]
    vs = _store(events, None)
    task = asyncio.create_task(_run(vs, FakeAdapter(bucket), ["abc"], hold=ReservationHold()))
    try:
        await settle(waiting.wait())
        assert vector_budget().held > 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert vector_budget().held == 0


async def test_a_failed_send_with_nothing_on_the_wire_refunds_the_whole_charge() -> None:
    events: list[str] = []
    bucket = FakeBucket(events)
    vs = _store(events, ValueError("bad request"))
    with pytest.raises(ValueError):
        await _run(vs, FakeAdapter(bucket), ["abc"], hold=ReservationHold())
    assert bucket.settled == [(None, False)]


def test_no_reservation_contextvar_and_no_top_up_anywhere_in_app() -> None:
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[4] / "app"
    pattern = re.compile(r"_RESERVATION\w*\s*[:=].*ContextVar|top_up_nowait", re.IGNORECASE)
    hits = [str(p) for p in root.rglob("*.py") if pattern.search(p.read_text(errors="ignore"))]
    assert hits == []


# -- re-packing and the record path ----------------------------------------------------------------------------------


async def test_a_batch_over_the_limit_is_repacked_into_sequential_parts_each_with_its_own_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langchain_core.documents import Document

    from app.modules.transformers import vectorstore as vsmod

    monkeypatch.setattr(vsmod, "_WRITE_LINGER_S", 0.0)  # no timer may flush between the parts: the one flush comes at the drain

    events: list[str] = []
    bucket = FakeBucket(events)
    state = {"first": True}
    real_admit = bucket.admit

    async def admit(cost: Cost, *, allowance: Any = None) -> Ticket:  # noqa: ANN401
        if state["first"] and cost.input_tokens > 0 and len(bucket.admitted) == 0:
            state["first"] = False
            events.append("admit")
            raise RepackNeeded(2, "requests")  # the whole batch is over the limit: at most 2 texts per part (the bucket reports its enforced size)
        return await real_admit(cost, allowance=allowance)

    bucket.admit = admit  # type: ignore[method-assign]
    vs = _store(events, None)
    sent_batches: list[int] = []
    held_at_upsert: list[int] = []

    async def upsert_points(collection_name: str, points: list[Any]) -> None:
        sent_batches.append(len(points))
        held_at_upsert.append(vector_budget().held)

    vs.vector_db_service.upsert_points = upsert_points
    docs = [Document(page_content=f"text {i}", metadata={"blockId": f"b{i}"}) for i in range(5)]
    gateway = EmbeddingGateway(retry_budget=RetryBudget())
    with patch("app.modules.transformers.vectorstore.get_embedding_gateway", return_value=gateway), \
            patch.object(embed_admission, "limiter_for", return_value=FakeAdapter(bucket)), \
            patch.object(type(vs), "_precision_guard"), \
            patch("app.modules.transformers.vectorstore._RecordPresence"):
        fence = type("F", (), {"token": "t", "point_id": staticmethod(lambda base: base)})()
        await write_batch(vs, docs, "rec-1", "col", _Present(), fence)
    # The three parts were embedded one after the other, each under its own reservation; their points leave in one flush.
    assert sent_batches == [5]
    assert max(held_at_upsert) <= batch_bytes(5, DIMS, sum(text_reserve(d.page_content) for d in docs)) + 1
    assert vector_budget().held == 0


class _Present:
    async def check(self) -> bool:
        return True


# -- waits, hand-backs and cancellation -------------------------------------------------------------------------------


async def test_a_long_admission_wait_does_not_spend_the_retry_allowance() -> None:
    from app.services.llm_gateway.embedding_gateway import (
        EmbeddingRateLimited,  # noqa: F401
    )

    events: list[str] = []
    bucket = FakeBucket(events)
    real = bucket.admit

    async def admit(cost: Cost, *, allowance: Any = None) -> Ticket:  # noqa: ANN401
        ticket = await real(cost, allowance=allowance)
        allowance.slept_s += 250.0  # queued for 250 s before the admission
        return ticket

    bucket.admit = admit  # type: ignore[method-assign]
    vs = _store(events, _error(429, retry_after="30"), None)
    hold = ReservationHold()
    out = await _run(vs, FakeAdapter(bucket), ["abc"], hold=hold)
    hold.release()
    assert len(out) == 1 and events.count("send") == 2  # one 429, then sent again: no hand-back


async def test_repeated_throttle_waits_past_the_allowance_hand_the_batch_back() -> None:
    from app.services.llm_gateway.embedding_gateway import EmbeddingRateLimited

    events: list[str] = []
    bucket = FakeBucket(events)
    vs = _store(events, _error(429, retry_after="40"), _error(429, retry_after="40"), None)
    with pytest.raises(EmbeddingRateLimited) as caught:
        await _run(vs, FakeAdapter(bucket), ["abc"], hold=ReservationHold())
    assert caught.value.retry_after == 40.0 and events.count("send") == 2


async def test_the_pause_each_admission_waited_out_is_charged_across_the_retries() -> None:
    """The fleet pause can be longer than the Retry-After this batch was given (another process's 429 set it): the second admission
    waits 30 s, the third 10 s, and each is spent from the call's allowance. Mutation: only the gateway's own delay (1 s a retry) is
    charged, so the admissions can wait far past the allowance between them."""
    from app.services.spend_guard.retry_policy import MAX_TOTAL_SLEEP_S

    events: list[str] = []
    bucket = FakeBucket(events)
    fleet = iter([0.0, 30.0, 10.0])
    real = bucket.admit

    async def admit(cost: Cost, *, allowance: Any = None) -> Ticket:  # noqa: ANN401
        bucket.pause_s = next(fleet)
        return await real(cost, allowance=allowance)

    bucket.admit = admit  # type: ignore[method-assign]
    vs = _store(events, _error(429, retry_after="1"), _error(429, retry_after="1"), None)
    hold = ReservationHold()
    await _run(vs, FakeAdapter(bucket), ["abc"], hold=hold)
    assert bucket.left_at_admit == [MAX_TOTAL_SLEEP_S, MAX_TOTAL_SLEEP_S, MAX_TOTAL_SLEEP_S - 30.0]
    hold.release()


async def test_an_admission_wait_longer_than_the_attempt_timeout_succeeds_and_the_stall_clock_is_paused() -> None:
    from unittest.mock import MagicMock

    events: list[str] = []
    bucket = FakeBucket(events)
    real = bucket.admit
    progress = MagicMock()
    progress.pause.side_effect = lambda: events.append("pause")
    progress.resume.side_effect = lambda: events.append("resume")

    async def admit(cost: Cost, *, allowance: Any = None) -> Ticket:  # noqa: ANN401
        await asyncio.sleep(0.2)
        return await real(cost, allowance=allowance)

    bucket.admit = admit  # type: ignore[method-assign]
    vs = _store(events, None)
    hold = ReservationHold()
    with patch("app.modules.transformers.vectorstore._REMOTE_EMBEDDING_BATCH_TIMEOUT_S", 0.05), \
            patch("app.modules.transformers.vectorstore.current_progress", return_value=progress):
        await _run(vs, FakeAdapter(bucket), ["abc"], hold=hold)
    hold.release()
    assert events.index("pause") < events.index("admit") < events.index("resume") < events.index("send")


@pytest.mark.parametrize("raised", ["rate_limited", "unavailable"])
async def test_hand_backs_from_admission_pass_through_with_nothing_held_and_nothing_sent(raised: str) -> None:
    from app.services.llm_gateway.embedding_gateway import EmbeddingRateLimited
    from app.services.llm_gateway.rate_bucket import RateBucketUnavailable

    events: list[str] = []
    bucket = FakeBucket(events)
    bucket.admit_error = (
        EmbeddingRateLimited("wait", retry_after=60) if raised == "rate_limited" else RateBucketUnavailable()
    )
    vs = _store(events, None)
    with pytest.raises(type(bucket.admit_error)) as caught:
        await _run(vs, FakeAdapter(bucket), ["abc"], hold=ReservationHold())
    assert events == ["admit"] and vector_budget().held == 0
    if raised == "unavailable":
        assert caught.value.sent is False and not getattr(caught.value, "rate_limited", False)
    else:
        assert caught.value.retry_after == 60.0


async def test_cancellation_while_reserving_leaves_nothing_held() -> None:
    reset_vector_budget_for_tests(1024)  # smaller than one batch's share: the first reservation is granted alone
    events: list[str] = []
    bucket = FakeBucket(events)
    blocker = await vector_budget().reserve(1024)
    vs = _store(events, None)
    task = asyncio.create_task(_run(vs, FakeAdapter(bucket), ["abc"], hold=ReservationHold()))
    try:
        assert await until(lambda: vector_budget().waiting == 1)  # it is in the budget's queue
        assert events == []  # still waiting for bytes, never reached the bucket
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        blocker.release()
    assert vector_budget().held == 0


async def test_cancellation_during_the_send_refunds_the_charge_and_releases() -> None:
    events: list[str] = []
    bucket = FakeBucket(events)
    started = asyncio.Event()
    vs = _store(events, None)

    async def hang(texts: list[str], **_kw: Any) -> list[list[float]]:  # noqa: ANN401
        events.append("send")
        started.set()
        await asyncio.Event().wait()  # (asyncio.sleep is patched in _run)
        return []

    vs.dense_embeddings.aembed_documents = hang
    task = asyncio.create_task(_run(vs, FakeAdapter(bucket), ["abc"], hold=ReservationHold()))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert bucket.settled == [(None, False)] and vector_budget().held == 0


async def test_an_attempt_reads_how_many_processes_admit_once_in_a_while_and_a_failed_read_changes_nothing() -> None:
    from app.services.llm_gateway.embed_window import window_for

    events: list[str] = []
    bucket = FakeBucket(events)
    asked: list[int] = []

    async def members() -> tuple[int, int]:
        asked.append(1)
        return 4, 6

    bucket.members = members  # type: ignore[attr-defined]
    adapter = FakeAdapter(bucket)
    vs = _store(events, None, None)
    for _ in range(2):
        hold = ReservationHold()
        await _run(vs, adapter, ["abc"], hold=hold)
        hold.release()
    assert asked == [1] and window_for(adapter.key)._live == 4

    async def broken() -> tuple[int, int]:
        raise RuntimeError("store down")

    bucket.members = broken  # type: ignore[attr-defined]
    window_for(adapter.key)._live_asked_at = float("-inf")
    hold = ReservationHold()
    await _run(vs, adapter, ["abc"], hold=hold)
    hold.release()
    assert window_for(adapter.key)._live == 4


def _written_points() -> tuple[Any, list[Any]]:
    from langchain_core.documents import Document

    vs = _store([], None)
    from tests.support.write_batch import with_write_path_defaults

    vs.vector_db_service = with_write_path_defaults(AsyncMock())
    docs = [Document(page_content="alpha beta", metadata={"virtualRecordId": "r"}), Document(page_content="gamma", metadata={"virtualRecordId": "r"})]
    return vs, docs


async def _write(vs: Any, docs: list[Any], reservation: Any) -> None:  # noqa: ANN401
    from app.services.vector_db.collection_epoch import Fence

    fence = Fence("c", "t0")
    async with vs._point_writer("c", fence) as writer:
        await vs._write_embedded_batch(docs, [None] * len(docs), [[0.1] * DIMS for _ in docs], [], reservation, "rec-1", fence, writer)
        await writer.drain()


async def test_the_hand_over_shrinks_the_reservation_to_exactly_what_the_points_hold() -> None:
    vs, docs = _written_points()
    held_at_write: list[int] = []

    charged: list[int] = []

    async def upsert(collection_name: str, points: list[Any]) -> None:
        held_at_write.append(vector_budget().held)
        charged.append(sum(point_charge(p) for p in points))

    vs.vector_db_service.upsert_points = upsert
    reservation = await vector_budget().reserve(1_000_000)
    await _write(vs, docs, reservation)
    # The writer owns the reservation from the push and holds exactly the points' charge until their flush ends, then gives it back.
    assert held_at_write == charged and charged[0] < 1_000_000
    assert reservation.released and vector_budget().held == 0


async def test_a_reservation_below_what_the_points_hold_is_refused_not_clamped() -> None:
    """The shrink-only check is the guard on the size functions: a hand-over larger than the reservation must raise, and nothing is written."""
    vs, docs = _written_points()
    reservation = await vector_budget().reserve(8)
    with pytest.raises(ValueError, match="only shrink"):
        await _write(vs, docs, reservation)
    vs.vector_db_service.upsert_points.assert_not_awaited()
    assert reservation.released and vector_budget().held == 0, "the batch gives back what it was handed when it cannot push it"


async def test_the_one_by_one_recovery_of_a_short_answer_is_admitted_and_settled_per_text() -> None:
    """A provider that answers a batch with too few vectors makes the store send each text alone. Every one of those requests
    reserves, is admitted by the shared bucket and settles, so the recovery cannot send past what the key allows."""
    events: list[str] = []
    bucket = FakeBucket(events)
    vs = _store(events, None)
    texts = ["alpha", "beta", "gamma"]
    gateway = EmbeddingGateway(retry_budget=RetryBudget())
    with (
        patch("app.modules.transformers.vectorstore.get_embedding_gateway", return_value=gateway),
        patch.object(embed_admission, "limiter_for", return_value=FakeAdapter(bucket)),
    ):
        batch = vs._capture_batch_embedding()
        vectors = await vs._recover_dense_count(texts, [[0.1] * DIMS], "rec-1", [], batch=batch)
    assert len(vectors) == len(texts)
    assert events == ["admit", "send", "settle"] * len(texts), events
    assert [ok for _actual, ok in bucket.settled] == [True] * len(texts)
    assert vector_budget().held == 0


async def test_the_discarded_short_answer_is_released_before_the_recovery_accumulates_replacements() -> None:
    """The short response is discarded, not kept alongside the replacements: while the first single text is sent the caller's
    list of vectors is already empty, so at most one batch of vector rows exists against the batch's reservation. Mutation: the
    short answer stays until the recovery returns, and both sets coexist."""
    events: list[str] = []
    vs = _store(events, None)
    texts = ["alpha", "beta", "gamma"]
    short = [[0.1] * DIMS, [0.2] * DIMS]
    seen: list[int] = []
    original = vs._embed_once

    async def spy(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
        seen.append(len(short))
        return await original(*args, **kw)

    vs._embed_once = spy  # type: ignore[method-assign]
    vectors = await vs._recover_dense_count(texts, short, "rec-1", [], batch=vs._capture_batch_embedding())
    assert len(vectors) == len(texts)
    assert seen and set(seen) == {0}, seen


async def test_a_retry_reserves_for_the_dimension_the_batch_was_captured_with() -> None:
    """The client is replaced while the batch backs off (another record published a client of another width): the retry still
    reserves for the vectors its own embedder returns. Mutation: the retry reads the store's current width."""
    events: list[str] = []
    bucket = FakeBucket(events)
    vs = _store(events)
    calls: list[int] = []

    async def send(texts: list[str], **_kw: Any) -> list[list[float]]:  # noqa: ANN401
        calls.append(1)
        if len(calls) == 1:
            vs.embedding_size = 4096  # a replacement client of another width was published meanwhile
            raise _error(429, retry_after="1")
        return [[0.1] * DIMS for _ in texts]

    vs.dense_embeddings.aembed_documents = send
    gateway = EmbeddingGateway(retry_budget=RetryBudget())
    with (
        patch("app.modules.transformers.vectorstore.get_embedding_gateway", return_value=gateway),
        patch.object(embed_admission, "limiter_for", return_value=FakeAdapter(bucket)),
        patch("app.modules.transformers.vectorstore.asyncio.sleep", AsyncMock()),
    ):
        hold = ReservationHold()
        await vs._embed_documents_with_retry(["abc"], "rec-1", hold=hold)
        hold.release()
    assert len(bucket.held_at_admit) == 2 and bucket.held_at_admit[0] == bucket.held_at_admit[1], bucket.held_at_admit


async def test_the_recovery_of_a_short_answer_runs_under_the_batch_reservation_on_a_full_budget() -> None:
    """The batch's bytes are held while its short answer is recovered one text at a time. Those requests reserve no new bytes, so
    they cannot wait for the bytes their own batch holds. Mutation: each single text reserves against the held batch, and with a
    budget the batch fills the recovery never ends."""
    reset_vector_budget_for_tests(1024)  # one batch fills it: a reservation larger than the share is granted alone
    events: list[str] = []
    bucket = FakeBucket(events)
    vs = _store(events, None)
    texts = ["alpha", "beta"]
    parent = await vector_budget().reserve(1024)  # the batch's own reservation, still held
    gateway = EmbeddingGateway(retry_budget=RetryBudget())
    with (
        patch("app.modules.transformers.vectorstore.get_embedding_gateway", return_value=gateway),
        patch.object(embed_admission, "limiter_for", return_value=FakeAdapter(bucket)),
    ):
        batch = vs._capture_batch_embedding()
        task = asyncio.create_task(vs._recover_dense_count(texts, [[0.1] * DIMS], "rec-1", [], batch=batch))
        try:
            assert await until(task.done), "the recovery waited for bytes its own batch holds"
            assert len(task.result()) == len(texts)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            parent.release()
    assert events == ["admit", "send", "settle"] * len(texts), events
    assert vector_budget().held == 0


async def _sleeps_after_a_429(pause_confirmed: bool) -> list[float]:
    events: list[str] = []
    bucket = FakeBucket(events)
    bucket.pause_confirmed = pause_confirmed
    vs = _store(events, _error(429, retry_after="3"), None)
    gateway = EmbeddingGateway(retry_budget=RetryBudget())
    sleep = AsyncMock()
    with (
        patch("app.modules.transformers.vectorstore.get_embedding_gateway", return_value=gateway),
        patch.object(embed_admission, "limiter_for", return_value=FakeAdapter(bucket)),
        patch("app.modules.transformers.vectorstore.asyncio.sleep", sleep),
    ):
        hold = ReservationHold()
        await vs._embed_documents_with_retry(["abc"], "rec-1", hold=hold)
        hold.release()
    return [c.args[0] for c in sleep.await_args_list]


async def test_the_local_retry_delay_is_skipped_only_when_the_shared_pause_was_written() -> None:
    """The next admission waits out a written pause, so the local delay would wait twice; when the pause write failed the local
    delay is all that holds the retry back."""
    assert await _sleeps_after_a_429(True) == [0.0]
    kept = await _sleeps_after_a_429(False)
    assert len(kept) == 1 and kept[0] > 0.0, kept

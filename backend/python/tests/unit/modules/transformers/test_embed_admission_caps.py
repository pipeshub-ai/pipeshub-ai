"""Request caps, image chunks and per-record slots under a rate limit."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from app.modules.transformers import embed_admission
from app.modules.transformers.embed_admission import (
    batch_caps,
    embed_images_admitted,
    image_chunk_size,
    split_under,
)
from app.services.embeddings.multimodal.interface import ImageEmbeddingResult
from app.services.llm_gateway.embed_window import reset_windows_for_tests
from app.services.llm_gateway.rate_bucket import (
    BucketKey,
    Cost,
    RateLimits,
    RepackNeeded,
    Ticket,
)
from tests.support.eventually import until
from tests.support.log_capture import failure_line
from tests.support.settle import settle


@pytest.fixture(autouse=True)
def _windows() -> Any:  # noqa: ANN401
    reset_windows_for_tests()
    yield
    reset_windows_for_tests()


class _Adapter:
    key = BucketKey("caps")

    def __init__(self, limits: RateLimits, per_text: bool = False) -> None:
        self.limits = limits
        self._per_text = per_text
        self.bucket = _Bucket()

    def expected_requests(self, n: int) -> int:
        return n if self._per_text else 1


class _Bucket:
    def __init__(self) -> None:
        self.costs: list[Cost] = []
        self.settled: list[bool] = []
        self.refuse_first: RepackNeeded | None = None

    async def admit(self, cost: Cost, *, allowance: Any = None) -> Ticket:  # noqa: ANN401
        if self.refuse_first is not None and len(cost.requests * [0]) > 1:
            err, self.refuse_first = self.refuse_first, None
            raise err
        self.costs.append(cost)
        return Ticket(BucketKey("caps"), 1, cost, 0.0)

    async def settle(self, ticket: Ticket, actual: Cost | None, *, ok: bool) -> None:
        self.settled.append(ok)

    async def throttled(self, *_a: Any) -> None:  # noqa: ANN401
        return None


def test_request_caps_are_half_a_second_of_the_target_rate() -> None:
    tokens, docs = batch_caps(_Adapter(RateLimits(tpm=200_000)))
    assert tokens == 1416 and docs is None  # 0.5 s of 0.85 x 200k tokens/min
    _tokens, docs = batch_caps(_Adapter(RateLimits(rpm=3000), per_text=True))
    assert docs == 21
    assert batch_caps(_Adapter(RateLimits(rpm=3000))) == (None, None)  # charged per request, not per text: no text cap


def test_image_chunk_leaves_an_unset_dimension_out() -> None:
    assert image_chunk_size(RateLimits(rpm=600)) == 4  # 0.5 * 0.85 * 600 / 60
    assert image_chunk_size(RateLimits(tpm=600_000)) == 4
    assert image_chunk_size(RateLimits(rpm=600, tpm=60_000)) == 1  # the tighter one decides, at least 1
    assert image_chunk_size(RateLimits(rpm=1)) == 1


class _Provider:
    def __init__(self) -> None:
        self.calls: list[int] = []

    async def embed_images(self, images: list[str]) -> list[ImageEmbeddingResult]:
        self.calls.append(len(images))
        return [ImageEmbeddingResult(index=i, embedding=[1.0]) for i in range(len(images))]


async def test_images_are_admitted_sent_and_settled_chunk_by_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext

    monkeypatch.setattr(embed_admission, "_rate_module", lambda: type("M", (), {"admission_scope": staticmethod(lambda t: nullcontext())}))
    adapter, provider = _Adapter(RateLimits(rpm=600)), _Provider()
    results = await embed_images_admitted(adapter, provider, [f"img{i}" for i in range(10)])
    assert provider.calls == [4, 4, 2]
    assert [r.index for r in results] == list(range(10))
    assert [c.requests for c in adapter.bucket.costs] == [4, 4, 2] and adapter.bucket.settled == [True] * 3


async def test_a_multi_image_chunk_over_the_limit_is_cut_again_and_never_repacks_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext

    monkeypatch.setattr(embed_admission, "_rate_module", lambda: type("M", (), {"admission_scope": staticmethod(lambda t: nullcontext())}))
    adapter, provider = _Adapter(RateLimits(rpm=600)), _Provider()
    adapter.bucket.refuse_first = RepackNeeded(2, "requests")
    results = await embed_images_admitted(adapter, provider, [f"img{i}" for i in range(5)])
    assert provider.calls == [2, 2, 1]  # the chunk of 4 is cut under the reply's limit of 2 and the rest goes on in that size
    assert [r.index for r in results] == list(range(5))


def test_split_under_cuts_by_tokens_and_keeps_an_oversized_item_alone() -> None:
    parts = split_under([3, 3, 3, 10, 1], 6, "tokens", tokens_of=lambda x: x)
    assert parts == [(0, [3, 3]), (2, [3]), (3, [10]), (4, [1])]
    assert split_under(list("abcde"), 2, "requests", tokens_of=lambda x: 99) == [(0, ["a", "b"]), (2, ["c", "d"]), (4, ["e"])]


async def test_record_slots_without_a_limit_are_five_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBEDDING_BATCH_CONCURRENCY", raising=False)
    running = peak = 0
    release = asyncio.Event()  # the holders stay in their slots until every other task has tried to enter

    async def work(slots: embed_admission.RecordSlots) -> None:
        nonlocal running, peak
        async with slots.slot():
            running += 1
            peak = max(peak, running)
            await release.wait()
            running -= 1

    with embed_admission.RecordSlots(None, 5) as slots:
        tasks = asyncio.gather(*[work(slots) for _ in range(20)])
        assert await until(lambda: running == 5)
        for _ in range(10):
            await asyncio.sleep(0)  # the other fifteen run up to the semaphore
        assert running == 5
        release.set()
        await settle(tasks)
    assert peak == 5


async def test_record_slots_under_a_limit_follow_the_window_and_the_env_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBEDDING_BATCH_CONCURRENCY", raising=False)
    adapter = _Adapter(RateLimits(tpm=1_000_000))
    with embed_admission.RecordSlots(adapter, 5) as slots:
        assert slots.limit == 1  # no floor of 5 under a limit
    monkeypatch.setenv("EMBEDDING_BATCH_CONCURRENCY", "3")
    with embed_admission.RecordSlots(adapter, 5) as slots:
        assert slots.limit == 3


async def test_a_fixed_record_count_never_lets_the_records_pass_the_process_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """``EMBEDDING_BATCH_CONCURRENCY=3`` fixes each record's own count; two records still share the process window (one slot at
    the start), so at most one batch runs at a time. Mutation: the fixed count bypasses the window (a semaphore of its own)."""
    monkeypatch.setenv("EMBEDDING_BATCH_CONCURRENCY", "3")
    adapter = _Adapter(RateLimits(tpm=1_000_000))
    running = peak = 0
    entered = asyncio.Event()

    async def work(slots: embed_admission.RecordSlots) -> None:
        nonlocal running, peak
        async with slots.slot():
            running += 1
            peak = max(peak, running)
            entered.set()
            await asyncio.sleep(0)  # yields: the others get their chance to enter if nothing stops them
            await asyncio.sleep(0)
            running -= 1

    with embed_admission.RecordSlots(adapter, 5) as one, embed_admission.RecordSlots(adapter, 5) as two:
        assert one.limit == 3 and two.limit == 3
        await asyncio.gather(*[work(one) for _ in range(3)], *[work(two) for _ in range(3)])
    assert peak == 1, peak


async def test_a_refusal_whose_limit_is_not_smaller_than_the_chunk_still_makes_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reply's limit can be at or above the chunk (the limit moved, or it names the raw limit): the chunk is cut anyway.
    Mutation: ``size = max(1, lo)`` never shrinks and the loop runs forever."""
    from contextlib import nullcontext

    monkeypatch.setattr(embed_admission, "_rate_module", lambda: type("M", (), {"admission_scope": staticmethod(lambda t: nullcontext())}))
    adapter, provider = _Adapter(RateLimits(rpm=600)), _Provider()
    adapter.bucket.refuse_first = RepackNeeded(50, "requests")  # far above the 4 images of a chunk
    results = await asyncio.wait_for(embed_images_admitted(adapter, provider, [f"img{i}" for i in range(6)]), 5)
    assert provider.calls[0] < 4 and sum(provider.calls) == 6 and [r.index for r in results] == list(range(6))


def test_under_a_tokens_limit_a_custom_endpoint_keeps_the_count_bound_and_the_providers_own_apis_pack_wide() -> None:
    """Another OpenAI-protocol server may cap the inputs of one request, so a token-packed batch there holds at most the
    plain count bound; OpenAI's own API and Azure's take the client's chunk size."""
    from app.modules.transformers.vectorstore import _TOKEN_BATCH_MAX_DOCUMENTS
    from tests.support.vectorstore_world import make_vectorstore

    vs = make_vectorstore()
    vs.embedding_provider = "openAI"
    vs.embedding_endpoint = "http://203.0.113.9/v1"  # not OpenAI's own API
    assert vs._documents_per_token_batch(50) == 50
    vs.embedding_endpoint = "https://api.openai.com/v1"
    assert vs._documents_per_token_batch(50) == _TOKEN_BATCH_MAX_DOCUMENTS
    vs.embedding_provider = "azureOpenAI"
    assert vs._documents_per_token_batch(50) == _TOKEN_BATCH_MAX_DOCUMENTS
    vs.embedding_provider = "awsBedrock"
    assert vs._documents_per_token_batch(50) == 50


def test_the_key_limits_are_read_once_when_choosing_the_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    # A refresh can remove the key's limit between two reads of the live property: the second read answers None.
    reads: list[int] = []

    class Adapter:
        @property
        def limits(self) -> RateLimits | None:
            reads.append(1)
            return RateLimits(rpm=60) if len(reads) == 1 else None

    adapter = Adapter()
    monkeypatch.setattr(embed_admission, "_rate_module", lambda: type("M", (), {"embed_limiter_of": staticmethod(lambda e: adapter)}))
    assert embed_admission.limiter_for(object()) is adapter
    assert len(reads) == 1


async def test_the_wait_the_window_learns_is_the_bucket_wait_without_the_byte_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two seconds waiting for local buffer bytes, a quarter of a second in the key's queue: the binding test reads the quarter. Mutation:
    the sample is the whole wait (2.25 s), and a local buffer wait keeps the window from growing while the bucket admits at once."""
    from app.services.llm_gateway.embed_window import EmbedWindow

    now = [100.0]
    window = EmbedWindow(clock=lambda: now[0], capacity=lambda: 1 << 30)

    class Budget:
        async def reserve(self, n: int) -> Any:  # noqa: ANN401 - the reservation stand-in
            now[0] += 2.0
            return type("R", (), {"release": lambda self: None})()

    class Bucket:
        async def admit(self, cost: Cost, *, allowance: Any) -> Ticket:  # noqa: ANN401
            now[0] += 0.25
            return Ticket(BucketKey("caps"), 1, cost, 0.0)

    adapter = type("A", (), {"key": BucketKey("caps"), "limits": RateLimits(rpm=60), "bucket": Bucket(), "cost": lambda self, t, e: Cost(1, 10)})()
    monkeypatch.setattr(embed_admission, "window_for", lambda key, limits=None: window)
    monkeypatch.setattr(embed_admission, "vector_budget", lambda: Budget())
    monkeypatch.setattr(window, "live_due", lambda: False)
    attempt = await embed_admission.begin_attempt(adapter, ["text"], dims=8, extra_bytes=0, slept_s=0.0)
    attempt.release()
    assert window._waits == [0.25]


def test_a_refresh_that_could_not_be_posted_is_logged_as_a_classified_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> Any:  # noqa: ANN401
        raise RuntimeError("the adapter module is gone")

    monkeypatch.setattr(embed_admission, "_rate_module", broken)
    with caplog.at_level("WARNING", logger=embed_admission.logger.name):
        embed_admission.post_limits_refresh()
    fields = failure_line(
        caplog.records, "embed_rate.limits_refresh_not_posted", "internal", logging.WARNING, "the adapter module is gone",
    )
    assert fields["error_type"] == "RuntimeError"

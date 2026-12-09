"""``begin_attempt`` tells the key's window how long a batch waited for bytes and for the bucket, and how many batches are at the bucket."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.modules.transformers import embed_admission as ea
from app.services.llm_gateway import embed_window as ew
from app.services.llm_gateway.rate_bucket import BucketKey, Cost, RateLimits, Ticket

if TYPE_CHECKING:
    from collections.abc import Iterator


class FakeBudget:
    def __init__(self, delay: float) -> None:
        self.delay = delay

    async def reserve(self, nbytes: int) -> object:
        await asyncio.sleep(self.delay)
        return SimpleNamespace(release=lambda: None)


class FakeBucket:
    def __init__(self, delay: float, window: ew.EmbedWindow) -> None:
        self.delay = delay
        self.window = window
        self.seen_waiting: list[int] = []

    async def admit(self, cost: Cost, *, allowance: object = None) -> object:
        self.seen_waiting.append(self.window.snapshot().waiting_batches)
        await asyncio.sleep(self.delay)
        return object()

    async def members(self) -> tuple[int, int]:
        return 1, 1


def _adapter(bucket: FakeBucket) -> SimpleNamespace:
    return SimpleNamespace(
        key="signals-key", limits=RateLimits(tpm=100_000), bucket=bucket, cost=lambda texts, exact: Cost(1, 10),
    )


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    ew.reset_windows_for_tests()
    yield
    ew.reset_windows_for_tests()


async def _attempt(byte_delay: float, bucket_delay: float) -> ew.Headroom:
    window = ew.window_for("signals-key", lambda: RateLimits(tpm=100_000))
    bucket = FakeBucket(bucket_delay, window)
    import app.modules.transformers.embed_admission as module

    original = module.vector_budget
    module.vector_budget = lambda: FakeBudget(byte_delay)  # type: ignore[assignment]
    try:
        await ea.begin_attempt(_adapter(bucket), ["a text"], dims=8, extra_bytes=0, slept_s=0.0)
    finally:
        module.vector_budget = original
    assert bucket.seen_waiting == [1]  # the batch counted as waiting at the bucket while it was in its queue
    return window.snapshot()


async def test_byte_wait_and_bucket_wait_are_measured_apart() -> None:
    h = await _attempt(byte_delay=0.12, bucket_delay=0.0)
    assert h.byte_wait_s >= 0.1 and h.bucket_wait_s < 0.05
    assert h.zero_wait_admissions == 1  # waited for bytes only: granted with no bucket wait
    assert h.waiting_batches == 0


async def test_a_bucket_wait_is_not_a_zero_wait_admission() -> None:
    h = await _attempt(byte_delay=0.0, bucket_delay=0.12)
    assert h.bucket_wait_s >= 0.1 and h.byte_wait_s < 0.05
    assert h.admissions == 1 and h.zero_wait_admissions == 0


# -- bytes taken back during a provider's pause -------------------------------------------------------------------------


class PausingBucket(FakeBucket):
    """A bucket that, as a provider's pause does, gives the batch's bytes back and has it take them again before it admits."""

    def __init__(self, window: ew.EmbedWindow) -> None:
        super().__init__(0.0, window)
        self.waiting_while_reacquiring: list[int] = []

    async def admit(self, cost: Cost, *, allowance: object = None) -> object:
        await allowance.release()  # type: ignore[union-attr]
        reacquire = allowance.reacquire  # type: ignore[union-attr]

        async def observed() -> None:
            self.waiting_while_reacquiring.append(self.window.snapshot().waiting_batches)

        await asyncio.gather(reacquire(), observed())
        return object()


async def test_bytes_taken_back_during_a_pause_are_a_byte_wait_not_a_bucket_wait() -> None:
    window = ew.window_for("signals-key", lambda: RateLimits(tpm=100_000))
    bucket = PausingBucket(window)
    import app.modules.transformers.embed_admission as module

    original = module.vector_budget
    module.vector_budget = lambda: FakeBudget(0.12)  # type: ignore[assignment]
    try:
        await ea.begin_attempt(_adapter(bucket), ["a text"], dims=8, extra_bytes=0, slept_s=0.0)
    finally:
        module.vector_budget = original
    h = window.snapshot()
    assert h.byte_waits == 2 and h.byte_wait_s >= 0.2  # the first reservation and the one taken back are both measured
    assert h.bucket_wait_s < 0.05  # the bucket itself granted at once
    assert h.zero_wait_admissions == 1
    assert bucket.waiting_while_reacquiring == [0]  # a batch waiting for bytes is not at the bucket
    assert h.waiting_batches == 0


# -- where a record's lead time ends --------------------------------------------------------------------------------------


@pytest.fixture
def lead_timeline() -> Iterator[object]:
    from app.services.resource_governor import signals
    from app.utils import indexing_timing as timing

    signals.set_default_lead_meter(signals.RecordLeadMeter())
    timeline = timing.RecordTimeline("r-lead", started=0.0)
    timeline.mark(timing.ADMITTED)
    token = timing._current.set(timeline)
    try:
        yield timeline
    finally:
        timing._current.reset(token)
        signals.set_default_lead_meter(None)


async def test_an_image_record_samples_its_lead_after_admission(
    monkeypatch: pytest.MonkeyPatch, lead_timeline: object
) -> None:
    from contextlib import nullcontext

    from app.services.embeddings.multimodal.interface import ImageEmbeddingResult
    from app.services.resource_governor import signals
    from app.utils import indexing_timing as timing

    marked_at_admission: list[bool] = []

    class Bucket:
        async def admit(self, cost: Cost, *, allowance: object = None) -> object:
            marked_at_admission.append(lead_timeline.has_mark(timing.EMBED_STARTED))  # type: ignore[attr-defined]
            return Ticket(BucketKey("img-key"), -1, cost, 0.0)  # no epoch: settling it is a no-op

        async def settle(self, *_a: object, **_k: object) -> None:
            return None

    class Provider:
        async def embed_images(self, images: list[str]) -> list[ImageEmbeddingResult]:
            return [ImageEmbeddingResult(index=i, embedding=[1.0]) for i in range(len(images))]

    monkeypatch.setattr(ea, "_rate_module", lambda: type("M", (), {"admission_scope": staticmethod(lambda t: nullcontext())}))
    adapter = SimpleNamespace(key="img-key", limits=RateLimits(rpm=600), bucket=Bucket())
    await ea.embed_images_admitted(adapter, Provider(), ["img0"])

    assert marked_at_admission == [False]
    assert lead_timeline.has_mark(timing.EMBED_STARTED)  # type: ignore[attr-defined]
    assert signals.get_default_lead_meter().snapshot().total == 1


@pytest.mark.usefixtures("bound_org")
async def test_a_dense_batch_samples_its_lead_after_admission_and_not_when_admission_fails(
    lead_timeline: object,
) -> None:
    from unittest.mock import patch

    import app.modules.transformers.vectorstore as vectorstore_module
    from app.services.llm_gateway.embedding_gateway import EmbeddingGateway
    from app.services.spend_guard.retry_policy import RetryBudget
    from app.utils import indexing_timing as timing
    from tests.support.vectorstore_world import make_vectorstore

    marked_at_admission: list[bool] = []

    async def refused_admission(*_a: object, **_k: object) -> object:
        marked_at_admission.append(lead_timeline.has_mark(timing.EMBED_STARTED))  # type: ignore[attr-defined]
        raise RuntimeError("admission refused")

    vs = make_vectorstore()
    vs.embedding_provider = "openAI"
    vs.dense_embeddings = SimpleNamespace()
    gateway = EmbeddingGateway(retry_budget=RetryBudget())
    with patch.object(vectorstore_module, "get_embedding_gateway", return_value=gateway), patch.object(
        vectorstore_module.embed_admission, "limiter_for", return_value=object()
    ), patch.object(vectorstore_module.embed_admission, "begin_attempt", refused_admission), pytest.raises(
        RuntimeError, match="admission refused"
    ):
        await vs._embed_documents_with_retry(["a text"], "r-lead")

    assert marked_at_admission == [False]
    assert not lead_timeline.has_mark(timing.EMBED_STARTED)  # type: ignore[attr-defined]  # nothing was sent

    async def admitted(*_a: object, **_k: object) -> None:
        marked_at_admission.append(lead_timeline.has_mark(timing.EMBED_STARTED))  # type: ignore[attr-defined]

    async def embed(texts: list[str], **_k: object) -> list[list[float]]:
        assert lead_timeline.has_mark(timing.EMBED_STARTED), "sampled before the request"  # type: ignore[attr-defined]
        return [[1.0, 2.0] for _ in texts]

    vs.dense_embeddings = SimpleNamespace(aembed_documents=embed)
    with patch.object(vectorstore_module, "get_embedding_gateway", return_value=gateway), patch.object(
        vectorstore_module.embed_admission, "limiter_for", return_value=object()
    ), patch.object(vectorstore_module.embed_admission, "begin_attempt", admitted):
        assert await vs._embed_documents_with_retry(["a text"], "r-lead") == [[1.0, 2.0]]
    assert marked_at_admission == [False, False]

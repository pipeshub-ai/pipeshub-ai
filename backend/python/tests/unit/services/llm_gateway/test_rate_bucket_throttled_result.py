"""``RateBucket.throttled`` says whether the store confirmed the fleet pause, so a caller that waits for the next admission
can skip its own delay only when the pause really was written."""

from __future__ import annotations

from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from tests.support.rate_bucket_fakes import FakeStore, make_bucket, run_virtual

LIMITS = rb.RateLimits(tpm=200_000)
BUSY = rb.Reply(ops.BUSY, (200_000,), False, 0, "", "")


def test_a_written_pause_is_confirmed() -> None:
    async def main() -> None:
        b = make_bucket(FakeStore(), "p0", LIMITS)
        assert await b.throttled(None, 3.0) is True

    run_virtual(main)


def test_a_pause_write_that_stays_busy_or_raises_is_not_confirmed() -> None:
    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        store.responses = [BUSY] * rb.WRITE_BUSY_TRIES
        assert await b.throttled(None, 3.0) is False
        store.responses = [ConnectionError("store down")]
        assert await b.throttled(None, 3.0) is False

    run_virtual(main)


def test_a_bucket_with_no_limit_confirms_nothing() -> None:
    async def main() -> None:
        b = make_bucket(FakeStore(), "p0", rb.RateLimits())
        assert await b.throttled(None, 3.0) is False

    run_virtual(main)


def test_a_pause_write_that_leaves_no_pause_running_is_not_confirmed() -> None:
    """A late 429 with a stale ticket and no Retry-After is applied but changes nothing: the reply's remaining pause is 0, so the
    caller keeps its own delay. Mutation: an applied write counts as a confirmed pause."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        store.responses = [rb.Reply(ops.OK, (0, 7), False, 0, "", "")]
        assert await b.throttled(None, None) is False

    run_virtual(main)

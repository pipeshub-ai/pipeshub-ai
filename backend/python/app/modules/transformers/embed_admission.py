"""What the indexing path does around one embedding batch when the provider key has a rate limit.

Each attempt of a batch runs ``reserve bytes -> admit -> send -> settle``. Admission is the last wait before the request, so an
admitted batch is sent at once. The reservation is given back before any backoff, pause or hand-back, and a retry reserves
again, so a batch never holds more than one reservation and never waits on its own earlier one.

``vectorstore.py`` calls into this module and keeps its own control flow; nothing here knows about records or points.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import math
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.modules.transformers.vector_budget import (
    batch_bytes,
    text_reserve,
    vector_budget,
)
from app.services.llm_gateway.embed_window import (
    EmbedWindow,
    RecordGate,
    Slot,
    window_for,
)
from app.services.llm_gateway.rate_bucket import AdmitAllowance, Cost, Ticket
from app.services.spend_guard.retry_policy import MAX_TOTAL_SLEEP_S
from app.utils.error_class import log_failure
from app.utils.indexing_timing import note_embed_started

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence

    from app.services.llm_gateway.limiter import Reservation

logger = logging.getLogger(__name__)

#: Seconds of rate one request may take (a request is capped at this much of the enforced target).
REQUEST_SECONDS_OF_RATE = 0.5
#: The share of the configured limit the bucket aims at (the bucket's own target).
TARGET_SHARE = 0.85
#: Tokens one image costs against a token limit.
EMBED_IMAGE_TOKEN_COST = 1000

#: The slot the current batch occupies, for ``Slot.admitted`` (not a reservation).
_SLOT: contextvars.ContextVar[Slot | None] = contextvars.ContextVar("embed_window_slot", default=None)


def _rate_module() -> Any:  # noqa: ANN401 - the adapter module
    from app.services.llm_gateway import embed_rate

    return embed_rate


def limiter_for(embedder: object) -> Any:  # noqa: ANN401 - an EmbeddingRateAdapter
    """The adapter of ``embedder`` when its key has a limit now, else None (no limit, a local client, or an unwrapped one)."""
    adapter = _rate_module().embed_limiter_of(embedder)
    if adapter is None:
        return None
    limits = adapter.limits  # read once: a refresh may remove the key's limit between two reads of the property
    if limits is None or limits.is_empty:
        return None
    return adapter


# -- one attempt ------------------------------------------------------------------------------------------------------


@dataclass
class Attempt:
    """An admitted attempt: the ticket to send under and the reservation it holds."""

    adapter: Any
    ticket: Ticket
    reservation: Reservation | None
    cost: Cost
    pause_written: bool = False  # the store confirmed the fleet pause this attempt's 429 asked for (see ``throttle``)
    paused_s: float = 0.0  # time its admission was parked on a provider pause: the retry owner charges it to the call's allowance

    async def throttle(self, retry_after_s: float | None) -> None:
        """The provider answered 429: pause the key for the fleet and remember whether the store confirmed it, so a caller
        that waits for the next admission skips its own delay only when the pause really was written."""
        self.pause_written = await self.adapter.bucket.throttled(self.ticket, retry_after_s)

    async def settle(self, *, ok: bool) -> None:
        """Square the ticket with the wire. A failure with 0 requests on the wire never left: its whole charge is given back.
        A failure never refunds a request that was sent (a concurrent send may still be in flight)."""
        ticket = self.ticket
        if ticket.epoch < 0:
            return
        sent = ticket.wire_requests
        actual: Cost | None
        if sent == 0 and not ok:
            actual = None
        elif sent == 0:
            actual = ticket.charged
        else:
            # The provider's own count of what it was sent, when it said (its tokenizer is not the estimate's); else the charge.
            reported = ticket.wire_tokens
            if reported is None:
                tokens = ticket.charged.input_tokens
            else:  # a response that gave no count keeps its share of the estimate: the reported part alone would refund it
                tokens = reported + round(ticket.charged.input_tokens * ticket.wire_unreported / max(1, sent))
            actual = Cost(requests=sent, input_tokens=tokens)
        await self.adapter.bucket.settle(ticket, actual, ok=ok)

    def release(self) -> None:
        if self.reservation is not None:
            self.reservation.release()
            self.reservation = None

    def send_scope(self) -> contextlib.AbstractContextManager[Any]:
        return _rate_module().admission_scope(self.ticket)


def text_bytes_of(texts: Sequence[str]) -> int:
    return sum(text_reserve(t) for t in texts)


async def begin_attempt(
    adapter: Any,  # noqa: ANN401 - an EmbeddingRateAdapter
    texts: Sequence[str],
    *,
    dims: int,
    extra_bytes: int,
    slept_s: float,
    exact_tokens: int | None = None,
    progress: Any = None,  # noqa: ANN401 - the record's progress (pause/resume the stall clock)
    bytes_held: bool = False,
) -> Attempt:
    """Reserve bytes, then wait in the key's queue for an admission. Raises what admission raises (hand-backs, ``RepackNeeded``,
    ``EmbeddingRequestTooLarge``) with nothing held. The stall clock is paused for the whole wait.

    ``bytes_held``: the caller's own reservation already covers what this attempt holds in memory (the recovery of a short answer
    sends single texts of a batch whose bytes are held), so the attempt reserves none and gives none back while it waits: a wait
    for new bytes could never end, because the bytes it waits for are the ones its own batch holds."""
    nbytes = batch_bytes(len(texts), dims, text_bytes_of(texts)) + max(0, extra_bytes)
    cost = adapter.cost(list(texts), exact_tokens)
    window = window_for(adapter.key, lambda: adapter.limits)
    if window.live_due():
        # One cheap read of the store every 30 s: how many processes of the fleet admit, so a process judges the key, not its own slice.
        with contextlib.suppress(Exception):
            window.note_live((await asyncio.wait_for(adapter.bucket.members(), 1.0))[0])
    holder: list[Reservation | None] = [None]

    async def take() -> None:
        if not bytes_held:
            holder[0] = await vector_budget().reserve(nbytes)

    async def give() -> None:
        if holder[0] is not None:
            holder[0].release()
            holder[0] = None

    if progress is not None:
        progress.pause()
    # The window's clock, not the loop's: the byte wait, the bucket wait and the total are then one measurement on one clock.
    clock = window.clock
    started = clock()
    try:
        await take()
        window.note_byte_wait(clock() - started)
        if not bytes_held:
            window.note_reserved(nbytes)
        try:
            with window.bucket_wait() as waiting:
                allowance = AdmitAllowance(
                    limit_s=max(0.0, MAX_TOTAL_SLEEP_S - slept_s), single=len(texts) == 1, release=give,
                    reacquire=lambda: waiting.bytes_again(take),
                )
                ticket = await adapter.bucket.admit(cost, allowance=allowance)
        except BaseException:
            await give()
            raise
    finally:
        if progress is not None:
            progress.resume()
    window.note_admitted(clock() - started, cost, bucket_wait_s=waiting.seconds)
    slot = _SLOT.get()
    if slot is not None:
        slot.admitted()
    return Attempt(adapter, ticket, holder[0], cost, paused_s=allowance.paused_s)


# -- the window ------------------------------------------------------------------------------------------------------


def configured_concurrency() -> int | None:
    """``EMBEDDING_BATCH_CONCURRENCY`` when the operator set it: it then fixes the per-record count under a limit too."""
    raw = os.getenv("EMBEDDING_BATCH_CONCURRENCY")
    if not raw:
        return None
    try:
        return max(1, int(raw))
    except ValueError:
        return None


class RecordSlots:
    """Per-record batch concurrency. Without a limit: ``default`` slots, as before. With one: the key's window decides, and an
    operator's ``EMBEDDING_BATCH_CONCURRENCY`` still fixes the record's own count; the process-wide window applies either way."""

    def __init__(self, adapter: Any, default: int) -> None:  # noqa: ANN401
        self._default = default
        self._window: EmbedWindow | None = window_for(adapter.key, lambda: adapter.limits) if adapter is not None else None
        self._fixed = configured_concurrency()
        self._plain = asyncio.Semaphore(self._fixed or default)
        self._stack = contextlib.ExitStack()
        self._gate: RecordGate | None = None

    def __enter__(self) -> RecordSlots:
        if self._window is not None:
            self._gate = self._stack.enter_context(self._window.record(fixed=self._fixed))
        return self

    def __exit__(self, *exc: object) -> None:
        self._stack.close()

    @property
    def limit(self) -> int:
        return self._gate.limit if self._gate is not None else (self._fixed or self._default)

    @contextlib.asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        if self._gate is None or self._window is None:
            async with self._plain:
                yield
            return
        async with self._window.slot(self._gate) as slot:
            token = _SLOT.set(slot)
            try:
                yield
            finally:
                _SLOT.reset(token)


# -- request caps ----------------------------------------------------------------------------------------------------


def request_cap(limits: Any, *, per: str) -> int | None:  # noqa: ANN401 - RateLimits
    """The most a single request may carry: 0.5 s of the enforced target rate, in tokens (``per="tokens"``) or in requests
    (``per="requests"``). None when the limit has no such dimension."""
    value = limits.tpm if per == "tokens" else limits.rpm
    if value is None:
        return None
    return max(1, math.floor(REQUEST_SECONDS_OF_RATE * TARGET_SHARE * value / 60))


def batch_caps(adapter: Any) -> tuple[int | None, int | None]:  # noqa: ANN401
    """``(max_tokens, max_documents)`` of one batch under the key's limit: tokens from the TPM, and for providers charged per
    text (Bedrock Titan and the like) documents from the RPM. ``(None, None)`` when nothing caps it."""
    limits = adapter.limits
    if limits is None:
        return None, None
    max_tokens = request_cap(limits, per="tokens")
    max_docs = None
    if adapter.expected_requests(1000) >= 1000:  # charged per text
        max_docs = request_cap(limits, per="requests")
    return max_tokens, max_docs


def image_chunk_size(limits: Any) -> int:  # noqa: ANN401
    """Images per request under a limit: 0.5 s of rate, over the dimensions that are set only (an unset one is never a 0)."""
    sizes: list[int] = []
    if limits.rpm is not None:
        sizes.append(math.floor(REQUEST_SECONDS_OF_RATE * TARGET_SHARE * limits.rpm / 60))
    if limits.tpm is not None:
        sizes.append(math.floor(REQUEST_SECONDS_OF_RATE * TARGET_SHARE * limits.tpm / 60 / EMBED_IMAGE_TOKEN_COST))
    return max(1, min(sizes)) if sizes else 1


def split_under(
    items: Sequence[Any], limit: int, dimension: str, *, tokens_of: Callable[[Any], int],
) -> list[tuple[int, list[Any]]]:
    """Cut ``items`` into ``(start, part)`` pairs each costing at most ``limit`` in ``dimension`` (``tokens`` or ``requests``);
    an item over the limit goes alone. ``requests`` counts texts (one request each)."""
    parts: list[tuple[int, list[Any]]] = []
    current: list[Any] = []
    start = 0
    used = 0
    for i, item in enumerate(items):
        cost = tokens_of(item) if dimension == "tokens" else 1
        if current and used + cost > limit:
            parts.append((start, current))
            current, start, used = [], i, 0
        current.append(item)
        used += cost
    if current:
        parts.append((start, current))
    return parts


# -- images ----------------------------------------------------------------------------------------------------------


async def embed_images_admitted(
    adapter: Any,  # noqa: ANN401 - an EmbeddingRateAdapter
    provider: Any,  # noqa: ANN401 - an IMultimodalEmbeddingProvider
    images: Sequence[str],
) -> list[Any]:
    """Embed ``images`` in chunks of half a second of rate, each admitted, sent and settled before the next (no reservation).

    A chunk of several images that is over 60 s of the enforced limit is cut again under the reply's limit (at least 1) and
    the rest goes on in that size; a single image follows the one-text rules. Results carry their index in ``images``."""
    from dataclasses import replace

    from app.services.llm_gateway.embedding_gateway import (
        EmbeddingGateway,
        retry_after_of,
    )
    from app.services.llm_gateway.rate_bucket import RepackNeeded
    from app.services.spend_guard.retry_policy import RetryKind

    rate = _rate_module()
    size = image_chunk_size(adapter.limits)
    results: list[Any] = []
    i = 0
    while i < len(images):
        part = list(images[i : i + size])
        cost = Cost(requests=len(part), input_tokens=len(part) * EMBED_IMAGE_TOKEN_COST)
        try:
            ticket = await adapter.bucket.admit(cost, allowance=AdmitAllowance(single=len(part) == 1))
        except RepackNeeded as r:
            lo = r.limit if r.dimension == "requests" else r.limit // EMBED_IMAGE_TOKEN_COST
            size = max(1, min(len(part) - 1, lo)) if len(part) > 1 else 1
            continue
        ok = False
        try:
            with rate.admission_scope(ticket):
                note_embed_started()
                out = await provider.embed_images(part)
            ok = True
        except Exception as e:
            if EmbeddingGateway.retry_kind(e) is RetryKind.THROTTLE:
                await adapter.bucket.throttled(ticket, retry_after_of(e))
            raise
        finally:
            await Attempt(adapter, ticket, None, cost).settle(ok=ok)
        results.extend(replace(r, index=r.index + i) for r in out)
        i += len(part)
    return results


# -- the key's limits in this process --------------------------------------------------------------------------------


def apply_limits(entry: Any, config_service: Any, reader: Any = None) -> None:  # noqa: ANN401 - an embedding entry (or None), the ConfigurationService, an optional reader
    """Set this process's limits for the key of ``entry`` and register its refresher (no I/O, never rebuilds a client). Called on
    every successful read of the AI-model settings, so the indexing service paces the key whether or not a client was rebuilt.
    ``reader`` (no arguments, returns the key's current entry or None, raises on a failed read) replaces the default one for a store
    that keeps the settings elsewhere."""
    if not isinstance(entry, dict):
        return
    rate = _rate_module()
    provider = entry.get("provider")
    if not isinstance(provider, str):
        return
    key = rate.bucket_key_for(provider, entry.get("configuration"))
    rate.apply_embedding_limits(entry, reader or rate.entry_reader(config_service, key))


def is_local_entry(entry: Any) -> bool | None:  # noqa: ANN401
    """Whether ``entry`` is classified as a local CPU embedding client, given its own rate limit (a limit makes a self-hosted
    server remote: it is paid for and paced like one) and its GPU switch. None for no entry."""
    if not isinstance(entry, dict):
        return None
    from app.utils.aimodels import (
        is_local_cpu_embedding_provider,
        rate_limit_of,
        served_on_gpu,
    )

    configuration = entry.get("configuration") or {}
    return is_local_cpu_embedding_provider(
        str(entry.get("provider") or ""), configuration.get("endpoint"), rate_limit=rate_limit_of(configuration),
        on_gpu=served_on_gpu(configuration),
    )


def post_limits_refresh() -> None:
    """From the configuration watch thread: re-read every registered key's limits on the home loop. Never raises, never blocks."""
    try:
        from app.services.llm_gateway.rate_bucket import home_loop, limits_registry

        rate = _rate_module()
        registry = limits_registry()
        # Only a process that paces some key has anything to refresh now; a key without a limit is looked at again by the next record.
        if not any(registry.get(key) is not None for key in list(rate._REFRESHERS)):
            return
        loop = home_loop()
        if loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(rate.refresh_all_limits(), loop)
    except Exception as e:  # a missed refresh is made good by the 60 s re-read
        log_failure(logger, "embed_rate.limits_refresh_not_posted", e, level=logging.WARNING, include_error_text=False)


def repack_parts(
    items: Sequence[Any], limit: int, dimension: str, *, tokens_of: Callable[[Any], int],
) -> list[tuple[int, list[Any]]]:
    """Cut a refused batch under ``limit``, which the bucket reports as the largest size it admits (its enforced share of the
    configured limit, applied once, there). A cut that leaves the batch whole is halved, so every round makes progress."""
    parts = split_under(items, max(1, limit), dimension, tokens_of=tokens_of)
    if len(parts) == 1 and len(items) > 1:
        half = len(items) // 2
        parts = [(0, list(items[:half])), (half, list(items[half:]))]
    return parts

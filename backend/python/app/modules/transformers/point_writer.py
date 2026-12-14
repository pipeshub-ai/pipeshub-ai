"""The writer of one record's vector points: it batches what the embedding batches produce into flushes of up to 500 points,
sends at most a few at a time and waits for each, and owns the memory each point holds until its flush is done.

What it guarantees:

* Each flush is one waited ``upsert_points`` call, so the store's backpressure still reaches the record that caused it.
* Memory: ``push`` takes over the byte reservation of the points it is given (or makes one), and every exit of ``push`` either
  puts it in the buffer or releases it. A flush releases what its points held when it ends, however it ends.
* The bytes a flush serialises are taken from the process-wide wire gate before the store is called, as many as
  ``vector_budget.wire_take`` counted when the flush was formed. The same integer is given back, never a recomputed one.
* Each flush (and the linger task) runs in its own copy of the record's context taken when the writer opened, so the store's
  traffic governor sees one call per flush and a ``ContextVar.set`` inside one flush is invisible to the others and to the record.
* After a flush failed no later flush writes; the next ``push`` and ``drain`` raise it.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

from app.core.org_context import spawn_in_request
from app.exceptions.indexing_exceptions import VectorStoreError
from app.exceptions.non_retryable import NonRetryableError
from app.modules.transformers.vector_budget import (
    PayloadSizer,
    PointSize,
    built_bytes,
    cut_flush,
    point_charge,
    vector_budget,
    wire_slots,
    wire_take,
)
from app.services.messaging.precision_flip import PrecisionFlip
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import VectorWriteNotCompleted
from app.services.vector_db.precision_guard import run_despite_cancellation
from app.telemetry.modules.vector_write_metrics import (
    VECTOR_WRITE_FLUSHES,
    VECTOR_WRITE_POINTS,
)
from app.utils.error_class import log_failure
from app.utils.threaded import settle_through_cancellation

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Sequence

    from langchain_core.documents import Document

    from app.services.llm_gateway.limiter import ByteBudget, Reservation, WireSlots
    from app.services.vector_db.models import VectorPoint

logger = logging.getLogger(__name__)

DEFAULT_BATCH_POINTS = 500
DEFAULT_INFLIGHT = 2
DEFAULT_LINGER_S = 1.0


@dataclass(frozen=True)
class PrecisionKey:
    """What one flush shares: the precision its points were embedded at, the epoch they are written under and whether the
    embedding server fell back. A change of any of them flushes what is buffered first."""

    precision: str | None
    epoch: str | None
    fallback: bool = False


@dataclass
class _Chunk:
    """The still-buffered rest of one ``push``: its points, documents, sizes and charges, and the reservation that pays for them."""

    points: list[VectorPoint]
    docs: list[Document]
    sizes: list[PointSize]
    charges: list[int]
    reservation: Reservation | None
    key: PrecisionKey


@dataclass
class _Flush:
    index: int
    key: PrecisionKey
    points: list[VectorPoint]
    docs: list[Document]
    reservations: list[Reservation]
    take: int  # the bytes taken from the wire gate, stored when the flush was formed and given back as they are


def _classify(failure: BaseException, index: int) -> BaseException:
    """The error as the record's write path raised it before the writer existed: a flip and a non-retryable error as they are, any other
    failure a ``VectorStoreError`` that names the flush."""
    if isinstance(failure, (NonRetryableError, PrecisionFlip, VectorStoreError)):
        return failure
    return VectorStoreError(f"Failed to store flush {index}", details={"error": str(failure), "flush_index": index})


class PointWriter:
    """Use as ``async with PointWriter(...) as writer``; ``await writer.push(points, docs, reservation, key)`` per embedded batch and
    ``await writer.drain()`` once the record has pushed its last batch.

    ``verify(key)`` runs once per flush before the write when the key carries a precision (the precision guard's batch check);
    ``confirm(key, docs)`` runs after it; ``on_ack(points)`` after both. All three run inside the flush's own context copy.
    """

    def __init__(
        self,
        store: IVectorDBService,
        collection: str,
        *,
        dims: int,
        budget: ByteBudget | None = None,
        wire: WireSlots | None = None,
        verify: Callable[[PrecisionKey], Awaitable[None]] | None = None,
        confirm: Callable[[PrecisionKey, list[Document]], Awaitable[None]] | None = None,
        on_ack: Callable[[list[VectorPoint]], Awaitable[None]] | None = None,
        on_unconfirmed: Callable[[PrecisionKey, list[Document]], Awaitable[None]] | None = None,
        batch_points: int = DEFAULT_BATCH_POINTS,
        inflight: int = DEFAULT_INFLIGHT,
        linger_s: float = DEFAULT_LINGER_S,
        passthrough: bool = False,
    ) -> None:
        self._store = store
        # only a store whose class builds something up front (Qdrant over gRPC) is asked to: the default hands the points back
        self._builds = getattr(type(store), "prepare_points", IVectorDBService.prepare_points) is not IVectorDBService.prepare_points
        self._collection = collection
        self._dims = dims
        self._budget = budget if budget is not None else vector_budget()
        self._wire = wire if wire is not None else wire_slots()
        self._verify = verify
        self._confirm = confirm
        self._on_ack = on_ack
        self._on_unconfirmed = on_unconfirmed
        self._batch_points = max(1, batch_points)
        self._inflight = max(1, inflight)
        self._linger_s = linger_s
        self._passthrough = passthrough
        self._chunks: list[_Chunk] = []
        self._buffered = 0
        self._in_flight = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self._flushes: list[_Flush] = []  # formed and not finished: their reservations are released even when the task never started
        self._linger: asyncio.Task[None] | None = None
        self._failure: BaseException | None = None
        self._failure_index = 0
        self._flush_count = 0
        self._sem = asyncio.Semaphore(self._inflight)
        self._space = asyncio.Event()
        self._sizer: PayloadSizer | None = None  # built at the first push: a writer that is never pushed to asks the store nothing
        self._ctx: contextvars.Context | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._remove_listener: Callable[[], None] | None = None
        self._closed = False

    # ------------------------------------------------------------------ life cycle

    async def __aenter__(self) -> PointWriter:
        from app.services.vector_db import traffic

        if traffic._in_call.get():
            raise RuntimeError("a point writer cannot be opened inside a governed vector-store call")
        self._ctx = contextvars.copy_context()
        self._loop = asyncio.get_running_loop()
        self._remove_listener = self._budget.add_pressure_listener(self._on_pressure)
        return self

    async def __aexit__(self, et: type[BaseException] | None, e: BaseException | None, tb: Any) -> None:  # noqa: ANN401
        self._closed = True
        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None
        pending = list(self._tasks)
        if self._linger is not None:
            pending.append(self._linger)
        for task in pending:
            task.cancel()
        try:
            await settle_through_cancellation(asyncio.gather(*pending, return_exceptions=True))
        finally:
            self._linger = None
            self._tasks.clear()
            for flush in self._flushes:
                for r in flush.reservations:
                    r.release()  # idempotent: a flush that ended has released its own
            self._flushes.clear()
            self._drop_buffered()
            self._in_flight = 0

    @property
    def failed(self) -> bool:
        return self._failure is not None

    def raise_if_failed(self) -> None:
        """Raise the stored flush failure, if any: a batch that has not been embedded yet does not start once the record has failed."""
        self._raise_failure()

    # ------------------------------------------------------------------ push and drain

    async def push(
        self, points: Sequence[VectorPoint], docs: Sequence[Document], reservation: Reservation | None, key: PrecisionKey,
    ) -> None:
        """Buffer one embedded batch. From this call the writer owns ``reservation`` (the caller never releases it): it is released on
        every exit that does not buffer it, and by the flush that writes the points once it does."""
        owned = reservation
        try:
            self._raise_failure()
            if len(points) != len(docs):
                raise ValueError("a batch pushes one document per point")
            if not points:
                return
            if self._chunks and self._chunks[-1].key != key:
                await self._flush_buffer()  # may raise: the failure is the record's
            if self._sizer is None:
                self._sizer = PayloadSizer(self._store.wire_costs())
            sizes = [self._sizer.measure(p) for p in points]
            charges = [point_charge(p) for p in points]
            total = sum(charges)
            if owned is None:
                owned = await self._budget.reserve(total)  # holds nothing else of the budget while it waits
            elif owned.nbytes > total:
                owned.resize_down(total)
            elif owned.nbytes < total:
                raise ValueError("the reservation passed to push holds less than the points' charge")
            limit = (self._inflight + 1) * self._batch_points
            while self._buffered + self._in_flight + len(points) > limit and (self._buffered or self._in_flight):
                # a flush must exist to wake this wait: full buffers go now, and with nothing in flight everything buffered does
                self._schedule(everything=not self._in_flight)
                self._space.clear()
                await self._space.wait()
                self._raise_failure()
            # A flush may have failed while this push waited for its reservation: its buffered tail was dropped then, and a chunk
            # added now would never be flushed, holding bytes another batch of the record may be waiting for.
            self._raise_failure()
            self._chunks.append(_Chunk(list(points), list(docs), sizes, charges, owned, key))
            owned = None
            self._buffered += len(points)
            if self._passthrough:
                await self._flush_buffer()
                return
            # A reservation that already waits got its pressure call before these points were here, and shrinking this batch's
            # reservation may not have been enough for it (no grant, so no second call): the partial buffer goes now. With nobody
            # waiting, only full batches go and the rest waits for the linger.
            self._schedule(everything=self._budget.waiting > 0)
            self._arm_linger()
        finally:
            if owned is not None:
                owned.release()

    async def drain(self) -> None:
        """Write what is buffered, wait for every flush and raise the first failure."""
        if self._failure is None:
            self._schedule(everything=True)
        await self._wait_tasks()
        self._raise_failure()

    # ------------------------------------------------------------------ flush formation

    def _raise_failure(self) -> None:
        if self._failure is not None:
            raise _classify(self._failure, self._failure_index) from self._failure

    def _next_flush(self, limit: int) -> _Flush | None:
        """Take the first points of the buffer (all of one key, at most ``limit``), cut to fit the wire gate."""
        if not self._chunks:
            return None
        key = self._chunks[0].key
        want: list[tuple[_Chunk, int]] = []
        n = 0
        for chunk in self._chunks:
            if chunk.key != key or n >= limit:
                break
            k = min(len(chunk.points), limit - n)
            want.append((chunk, k))
            n += k
        points = [p for c, k in want for p in c.points[:k]]
        sizes = [s for c, k in want for s in c.sizes[:k]]
        count = min(len(points), cut_flush(self._store, self._dims, points, self._wire.limit, sizes))
        points, sizes = points[:count], sizes[:count]
        docs: list[Document] = []
        reservations: list[Reservation] = []
        left = count
        while left:
            chunk = self._chunks[0]
            k = min(left, len(chunk.points))
            docs.extend(chunk.docs[:k])
            if k == len(chunk.points):
                if chunk.reservation is not None:
                    reservations.append(chunk.reservation)
                self._chunks.pop(0)
            else:
                if chunk.reservation is not None:
                    reservations.append(chunk.reservation.split(sum(chunk.charges[:k])))
                taken = chunk.points[:k]
                chunk.points, chunk.docs, chunk.sizes, chunk.charges = (
                    chunk.points[k:], chunk.docs[k:], chunk.sizes[k:], chunk.charges[k:],
                )
                for p in (*taken, *chunk.points):
                    row = p.dense_vector
                    if isinstance(row, np.ndarray) and row.base is not None:
                        # The rows of a batch are views of one matrix and each half is charged for its own rows only: whichever
                        # half kept views would hold all of the matrix after the other half gave its bytes back, so both halves
                        # get rows of their own.
                        p.dense_vector = row.copy()
            left -= k
        self._buffered -= count
        self._in_flight += count
        self._flush_count += 1
        take = wire_take(self._store, self._dims, points, sizes)
        take += built_bytes(self._store, points, sizes)  # the built messages are memory too (0 unless the store builds): held with the wire bytes, given back with them
        flush = _Flush(self._flush_count, key, points, docs, reservations, take)
        self._flushes.append(flush)
        return flush

    def _schedule(self, *, everything: bool) -> None:
        """Start a flush of every full batch buffered (and of the rest too when ``everything``)."""
        if self._failure is not None or self._closed:
            return
        while self._buffered and (everything or self._buffered >= self._batch_points):
            flush = self._next_flush(self._batch_points)
            if flush is None:
                return
            self._spawn(self._run_flush(flush))

    async def _flush_buffer(self) -> None:
        self._schedule(everything=True)
        await self._wait_tasks()
        self._raise_failure()

    async def _wait_tasks(self) -> None:
        while True:
            running = [t for t in self._tasks if not t.done()]  # a done task is dropped by its callback on the next turn: waiting on only done tasks never yields
            if not running:
                return
            await asyncio.gather(*running, return_exceptions=True)

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        assert self._loop is not None and self._ctx is not None, "the writer is not open"
        task = spawn_in_request(coro, context=self._ctx)  # the record's context, whoever triggers the flush
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _drop_buffered(self) -> None:
        """Give back the bytes of every buffered point. Once the record has failed (or the writer closes) they are never written, and
        a batch of the same record may be waiting for exactly those bytes: holding them until the writer closes would leave the
        record waiting on itself."""
        for chunk in self._chunks:
            if chunk.reservation is not None:
                chunk.reservation.release()
        self._chunks.clear()
        self._buffered = 0

    # ------------------------------------------------------------------ linger and pressure

    def _arm_linger(self) -> None:
        if self._linger is None and self._buffered and self._linger_s > 0 and not self._closed:
            assert self._loop is not None and self._ctx is not None
            self._linger = spawn_in_request(self._linger_then_flush(), context=self._ctx)

    async def _linger_then_flush(self) -> None:
        try:
            await asyncio.sleep(self._linger_s)
        finally:
            self._linger = None
        self._schedule(everything=True)

    def _on_pressure(self) -> None:
        """A reservation somewhere waits: points sitting in a partial buffer go now so their bytes come back. Any thread."""
        loop = self._loop
        if loop is None or self._closed:
            return
        try:
            loop.call_soon_threadsafe(self._flush_if_idle)
        except RuntimeError:  # the loop is closed
            return

    def _flush_if_idle(self) -> None:
        if self._buffered and not self._closed:
            self._schedule(everything=True)

    # ------------------------------------------------------------------ the flush

    async def _run_flush(self, flush: _Flush) -> None:
        started: float | None = None  # set once the flush holds its slot and its wire bytes: queueing is not the store's time
        outcome = "ok"
        try:
            async with self._sem:
                if self._failure is not None:
                    outcome = "skipped"  # an earlier flush failed: nothing more is written for this record
                    return
                async with self._wire.take(flush.take):
                    if self._failure is not None:
                        outcome = "skipped"  # a sibling failed while this flush waited for its wire bytes: nothing more is written
                        return
                    started = time.monotonic()
                    if flush.key.precision and self._verify is not None:
                        await self._verify(flush.key)
                    prepared = await self._store.prepare_points(flush.points) if self._builds else flush.points
                    try:
                        await self._store.upsert_points(collection_name=self._collection, points=prepared)
                    except VectorWriteNotCompleted:
                        # The store stopped waiting for the write, which it may still apply: it is as unconfirmed as a cancelled one.
                        if flush.key.precision and self._on_unconfirmed is not None:
                            await self._on_unconfirmed(flush.key, flush.docs)
                        raise
                    except asyncio.CancelledError:
                        # Cancelled while the write was in flight (a sibling flush failed and the record is leaving, or the record
                        # was cancelled): the store may still apply it, so its points are noted as unconfirmed, then the
                        # cancellation goes on. A cancellation during the confirm below is noted by the confirm itself.
                        if flush.key.precision and self._on_unconfirmed is not None:
                            with contextlib.suppress(Exception):  # the note logs its own failure; the cancellation must still be raised
                                await run_despite_cancellation(self._on_unconfirmed(flush.key, flush.docs))
                        raise
                    if flush.key.precision and self._confirm is not None:
                        await self._confirm(flush.key, flush.docs)
                    prepared = None  # the built messages go before the wire gate is given back: the gate bounds the memory they hold
            VECTOR_WRITE_POINTS.inc(value=float(len(flush.points)))
            if self._on_ack is not None:
                await self._on_ack(flush.points)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except BaseException as exc:
            outcome = "failed"
            if self._failure is None:
                # Without its traceback: the frames of the failed call hold the built messages, and the failure stays until the writer goes.
                # Not logged here: the next push or drain raises it (naming the flush) and the record's handler logs it once.
                self._failure, self._failure_index = exc.with_traceback(None), flush.index
                self._drop_buffered()  # nothing more is written for this record: its buffered tail's bytes go back now
            else:
                # Only the first failure reaches the record; a later one ends here.
                log_failure(
                    logger, "vector_write.flush_failed", exc, level=logging.DEBUG, include_error_text=False,
                    flush_index=flush.index, points=len(flush.points),
                    seconds=round(time.monotonic() - started, 3) if started is not None else None,
                )
        finally:
            for r in flush.reservations:
                r.release()
            self._in_flight -= len(flush.points)
            if flush in self._flushes:
                self._flushes.remove(flush)
            VECTOR_WRITE_FLUSHES.inc(outcome)
            self._space.set()

"""After the last write of a record's points, the record is read once: the orphan check and the membership resync share
the read. A failed read is never taken for a deletion: the check raises it, so the job fails as retryable and its retry
checks again.

The vector store, its write path and the in-memory vector service are real; the graph is a record node whose answers change
once the first point is written (the record still there, deleted meanwhile, or a graph that cannot be reached). An
unreachable graph answers ``None`` unless asked to raise, as the Neo4j and PostgreSQL providers do; asked to raise, it
raises the driver's own error, as the Neo4j provider does.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from neo4j.exceptions import ServiceUnavailable

from app.config.constants.arangodb import CollectionNames
from app.exceptions.indexing_exceptions import IndexingError
from app.modules.transformers import vectorstore as vs_mod
from app.modules.transformers.vectorstore import VectorStore
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from tests.support import graph_read_errors
from tests.support.log_capture import failure_line
from tests.unit.modules.transformers.test_vectorstore_resume import (
    ORG,
    RECORD,
    VRID,
    Chain,
    Graph,
    _bound_org,  # noqa: F401  (autouse fixture of the module under reuse)
)

RECORDS = CollectionNames.RECORDS.value


class PostWriteGraph(Graph):
    """``after``: present, gone, outage (every read after the first write fails), or blip_then_present / blip_then_gone
    (only the first read after it fails)."""

    def __init__(self, after: str) -> None:
        super().__init__()
        self.after = after
        self.events: list[str] = []
        self.post_write_reads = 0

    async def get_document(self, key: str, collection: str, transaction: Any = None, *, raise_on_error: bool = False) -> dict[str, Any] | None:  # noqa: ANN401
        if collection != RECORDS:
            return dict(self.node)
        self.events.append("read")
        if "upsert" not in self.events or self.after == "present":
            return dict(self.node)
        self.post_write_reads += 1
        failing = self.after == "outage" or (self.after.startswith("blip") and self.post_write_reads == 1)
        if failing:
            if raise_on_error:
                raise ServiceUnavailable("graph unreachable")
            return None
        return dict(self.node) if self.after == "blip_then_present" else None


async def _index(
    after: str, *, gone_from_start: bool = False, attempts: int = 1,
) -> tuple[Chain, PostWriteGraph, AsyncMock, AsyncMock, list[BaseException]]:
    """Index the record ``attempts`` times (a retry runs the same event again); the errors the attempts raised."""
    chain = await Chain(items=5).start()
    graph = PostWriteGraph(after)
    if gone_from_start:
        graph.events.append("upsert")  # every read answers as after a write: the record is gone before the first one
    store = chain.store
    store.graph_provider = graph
    store._cleanup_orphaned_embeddings_if_needed = VectorStore._cleanup_orphaned_embeddings_if_needed.__get__(store)  # type: ignore[method-assign]
    store._resync_membership_after_write = VectorStore._resync_membership_after_write.__get__(store)  # type: ignore[method-assign]
    release = AsyncMock()
    store.release_abandoned_virtual_record = release
    upsert = chain.db.upsert_points

    async def counted_upsert(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        graph.events.append("upsert")
        await upsert(*args, **kwargs)

    chain.db.upsert_points = counted_upsert  # type: ignore[method-assign]
    sync = AsyncMock()
    errors: list[BaseException] = []
    with patch.object(vs_mod, "sync_vector_membership", sync), patch.object(vs_mod, "_require_lease", AsyncMock()):
        container = await chain.parse()
        for _ in range(attempts):
            try:
                await store.index_documents(container, ORG, RECORD, VRID)
            except Exception as exc:
                errors.append(exc)
    return chain, graph, release, sync, errors


def _reads_after_last_upsert(graph: PostWriteGraph) -> int:
    last = len(graph.events) - 1 - graph.events[::-1].index("upsert")
    return graph.events[last + 1:].count("read")


@pytest.mark.asyncio
async def test_a_present_record_is_read_once_after_the_write_and_its_membership_resynced() -> None:
    # Main: the orphan check and the resync each read the record (2).
    chain, graph, release, sync, errors = await _index("present")
    assert not errors
    assert chain.db.collections["records"], "the points were written"
    assert _reads_after_last_upsert(graph) == 1
    sync.assert_awaited_once()
    assert sync.await_args.args[3] == VRID
    release.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_record_deleted_after_the_write_is_released_once_and_not_resynced() -> None:
    # Main: the orphan check releases, then the resync reads again and releases a second time.
    _, graph, release, sync, errors = await _index("gone")
    assert not errors
    release.assert_awaited_once_with(ORG, VRID)
    sync.assert_not_awaited()
    assert _reads_after_last_upsert(graph) == 1


@pytest.mark.asyncio
async def test_a_graph_outage_after_the_write_fails_the_job_as_retryable_and_releases_nothing() -> None:
    # The graph stays down from the check on. Main took the provider's None for a deletion and started a release (the
    # release owner is mocked here; the real one re-read, raised, and so failed the job). Now the check raises at once:
    # the same retryable failure, with no release attempt and nothing after it meeting the same outage.
    chain, graph, release, sync, errors = await _index("outage")
    assert len(errors) == 1
    assert MessageErrorClassifier.classify_by_exception(errors[0]) == MessageErrorType.TRANSIENT  # retried, never FAILED
    assert any(isinstance(e, ServiceUnavailable) for e in _chain(errors[0])), "the outage is the cause"
    release.assert_not_awaited()
    sync.assert_not_awaited()  # the resync runs on the retry
    assert chain.db.collections["records"], "the points just written are kept"
    assert _reads_after_last_upsert(graph) == 1


@pytest.mark.asyncio
async def test_after_a_failed_check_the_retry_completes_and_keeps_the_points() -> None:
    chain, _, release, sync, errors = await _index("blip_then_present", attempts=2)
    assert len(errors) == 1 and MessageErrorClassifier.classify_by_exception(errors[0]) == MessageErrorType.TRANSIENT
    release.assert_not_awaited()
    sync.assert_awaited_once()  # by the retry
    assert sync.await_args.args[3] == VRID
    assert chain.db.collections["records"], "the points are kept"


@pytest.mark.asyncio
async def test_a_record_deleted_then_briefly_unreadable_fails_retryably_and_is_not_taken_for_present() -> None:
    # The check's read fails while the record is in fact gone: the attempt fails as retryable and nothing takes the record
    # for present (no membership written for it). It is not released here either. A real redelivery reads the record
    # before the pipeline and ends with RecordDeletedError, so it never reaches this check again: the first attempt's
    # points are left to the orphan sweeps. That is a storage leak, not an exposure, and main had the same gap whenever
    # its release's own re-read also failed.
    _, _, release, sync, errors = await _index("blip_then_gone")
    assert len(errors) == 1 and MessageErrorClassifier.classify_by_exception(errors[0]) == MessageErrorType.TRANSIENT
    sync.assert_not_awaited()
    release.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_orphan_check_alone_raises_an_outage_and_releases_nothing() -> None:
    # The callers that check for orphans without a resync after it (no documents left to embed, a summary write).
    store = (await Chain().start()).store
    store._cleanup_orphaned_embeddings_if_needed = VectorStore._cleanup_orphaned_embeddings_if_needed.__get__(store)  # type: ignore[method-assign]
    release = AsyncMock()
    store.release_abandoned_virtual_record = release

    async def unreachable(*_args: Any, raise_on_error: bool = False, **_kwargs: Any) -> None:  # noqa: ANN401
        if raise_on_error:
            raise ServiceUnavailable("graph unreachable")

    store.graph_provider.get_document = unreachable  # type: ignore[method-assign]
    with patch.object(vs_mod, "_require_lease", AsyncMock()), pytest.raises(IndexingError) as raised:
        await store._cleanup_orphaned_embeddings_if_needed(RECORD, VRID, ORG)
    assert isinstance(raised.value.__cause__, ServiceUnavailable)
    assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TRANSIENT
    release.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_resync_read_answers_unknown_for_an_outage_and_logs_it_once(caplog: pytest.LogCaptureFixture) -> None:
    # The resync's own read (other callers of the resync): a failure is "not known", never "gone", logged without its text.
    store = (await Chain().start()).store
    store.logger = logging.getLogger("test.post_write_read")

    async def unreachable(*_args: Any, raise_on_error: bool = False, **_kwargs: Any) -> None:  # noqa: ANN401
        if raise_on_error:
            raise graph_read_errors.unmarked()

    store.graph_provider.get_document = unreachable  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        assert await store._record_is_gone(RECORD) is None
    fields = failure_line(caplog.records, "membership.record_check_failed", "unavailable", logging.WARNING, *graph_read_errors.SENTINELS)
    assert fields["record_id"] == RECORD


@pytest.mark.asyncio
async def test_a_record_gone_before_the_first_write_gets_no_points() -> None:
    # Guard: the presence check in front of the first upsert stays a fence of its own.
    chain, graph, _, sync, _ = await _index("gone", gone_from_start=True)
    assert graph.events.count("upsert") == 1  # only the marker this test put there: nothing was written
    assert not chain.db.collections["records"]
    sync.assert_not_awaited()


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        exc = exc.__cause__ or exc.__context__
    return seen

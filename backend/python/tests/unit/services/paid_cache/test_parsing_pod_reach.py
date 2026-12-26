"""A parsing pod runs no Node: its paid-result file transfers reach the app Service and stay out of the indexing brake."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from app.config.configuration_service import ConfigurationService
from app.modules.transformers import blob_storage as blob_storage_module
from app.modules.transformers.blob_storage import BlobStorage
from app.services.paid_cache import call_failures
from app.services.paid_cache.store import NodePaidResultStore
from app.services.parsing.load import render_metrics
from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    set_default_downstream_feedback,
)
from tests.support.log_capture import logged_line

if TYPE_CHECKING:
    from collections.abc import Iterator

APP = "http://rel-pipeshub-ai:3001"
URL = "http://127.0.0.1:1/api/v1/document/internal/paid-results/r1/files/a.json"


@pytest.fixture(autouse=True)
def _feedback(monkeypatch: pytest.MonkeyPatch) -> Iterator[DownstreamFeedback]:
    feedback = DownstreamFeedback()
    set_default_downstream_feedback(feedback)
    monkeypatch.setattr(blob_storage_module.asyncio, "sleep", AsyncMock())
    call_failures.reset()
    yield feedback
    set_default_downstream_feedback(None)
    call_failures.reset()


def _store() -> NodePaidResultStore:
    blob = BlobStorage(logger=MagicMock(), config_service=MagicMock(), graph_provider=MagicMock())
    return NodePaidResultStore(blob, logging.getLogger("parsing-pod-reach"))


def _entry(method: str) -> MagicMock:
    return MagicMock(method=method, url=URL, headers={})


@pytest.mark.parametrize("call", ["put_to", "bump_to", "get_versioned_if_present", "get_if_present"])
async def test_a_refused_file_transfer_does_not_feed_the_brake_and_is_counted(call: str, _feedback: DownstreamFeedback) -> None:
    store = _store()
    method = "GET" if "get" in call else "PUT"
    args = (_entry(method),) if method == "GET" else (_entry(method), b"x")
    try:
        with pytest.raises(aiohttp.ClientConnectorError):
            await getattr(store, call)(*args)
        assert _feedback.drain().is_empty
        assert call_failures.snapshot()["connect"] == 1
    finally:
        await blob_storage_module.close_shared_session()  # the transfer opened the pooled session; pruning would not close it


@pytest.mark.parametrize(("error", "reason"), [
    (aiohttp.ServerDisconnectedError(), "disconnect"),
    (aiohttp.ClientOSError(104, "reset"), "disconnect"),
    # The body broke off before its declared length, or arrived in a form that cannot be read: the transfer broke.
    (aiohttp.ClientPayloadError("Response payload is not completed"), "disconnect"),
    (aiohttp.ClientPayloadError("Can not decode content-encoding: gzip"), "disconnect"),
    (TimeoutError(), "timeout"),
])
async def test_disconnects_and_timeouts_are_counted_too(error: Exception, reason: str, _feedback: DownstreamFeedback) -> None:
    store = _store()

    async def attempt() -> None:
        raise error

    with pytest.raises(type(error)):
        await store._retry("paid-result test", attempt)
    assert _feedback.drain().is_empty
    assert call_failures.snapshot()[reason] == 1


async def test_a_non_transport_error_is_not_counted() -> None:
    async def attempt() -> None:
        raise ValueError("bad")

    with pytest.raises(ValueError, match="bad"):
        await _store()._retry("paid-result test", attempt)
    assert sum(call_failures.snapshot().values()) == 0


def test_a_parsing_pod_serves_the_failure_count_on_its_own_metrics() -> None:
    call_failures.record(aiohttp.ServerDisconnectedError())
    call_failures.record(TimeoutError())
    call_failures.record(TimeoutError())
    text = render_metrics()
    assert 'pipeshub_paid_cache_storage_calls_failed_total{reason="disconnect"} 1' in text
    assert 'pipeshub_paid_cache_storage_calls_failed_total{reason="timeout"} 2' in text
    assert 'pipeshub_paid_cache_storage_calls_failed_total{reason="connect"} 0' in text


async def test_presign_urls_signed_with_the_stored_loopback_follow_the_pod_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Node signs local-storage file URLs with its stored address (http://localhost:3001): the pod must not PUT itself."""
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    service = ConfigurationService.__new__(ConfigurationService)
    service.logger = MagicMock()
    service._sealed_endpoints_in = None
    service._get_config_stored = AsyncMock(return_value={"storage": {"endpoint": "http://localhost:3001"}})
    blob = BlobStorage(logger=MagicMock(), config_service=service, graph_provider=MagicMock())
    store = NodePaidResultStore(blob, logging.getLogger("parsing-pod-reach"))
    monkeypatch.setattr(store, "_call", AsyncMock(return_value={"files": [
        {"path": "a.json", "mode": "put", "url": "http://localhost:3001/api/v1/document/internal/paid-results/r1/files/a.json", "headers": {"Authorization": "Bearer t"}},
        {"path": "b.json", "mode": "get", "url": "https://bucket.s3.amazonaws.com/b.json?X-Amz-Signature=s", "headers": {}},
        {"path": "c.json", "mode": "get", "url": "http://evil.example:3001/api/v1/document/internal/paid-results/r1/files/c.json", "headers": {}},
    ]}))
    signed = await store.presign("org", "r1", [("a.json", "put"), ("b.json", "get"), ("c.json", "get")])
    assert signed[("a.json", "put")].url == f"{APP}/api/v1/document/internal/paid-results/r1/files/a.json"
    assert signed[("b.json", "get")].url == "https://bucket.s3.amazonaws.com/b.json?X-Amz-Signature=s"
    assert signed[("c.json", "get")].url.startswith("http://evil.example:3001/")


async def test_a_config_service_that_cannot_rewrite_is_never_skipped_silently(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configuration service wrapper that did not forward the method once let the store pass the localhost URL on without a word."""
    monkeypatch.setenv("PIPESHUB_NODE_ENDPOINT", APP)
    seen: list[logging.LogRecord] = []

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    logger = logging.getLogger("reach-loud")
    handler = Handler()
    logger.addHandler(handler)
    try:
        blob = BlobStorage(logger=MagicMock(), config_service=object(), graph_provider=MagicMock())
        store = NodePaidResultStore(blob, logger)
        for _ in range(3):
            assert await store._reach("http://localhost:3001/x") == "http://localhost:3001/x"
    finally:
        logger.removeHandler(handler)  # the logger is process-wide; a later run must not write into this list
    logged_line(seen, logging.WARNING, "cannot rewrite")  # once, as a warning
    assert handler not in logger.handlers

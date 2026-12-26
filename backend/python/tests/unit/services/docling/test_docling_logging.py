"""The Docling client's recovery probe and the Docling service log a failure once, without emoji or error text.

docs/logging.md: an outage is WARNING (``unavailable``/``timeout``), our bug is ERROR, a failure is logged once by the layer
that handles it, and no emoji. The source-level rules (no emoji, no log-and-raise) are pinned by the Docling rows of
``tests/unit/core/test_indexing_log_once.py``.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import BackgroundTasks

import app.services.docling.docling_service as mod
from app.services.base_client import BaseServiceClient
from app.services.docling.client import DoclingClient
from app.services.docling.docling_service import DoclingService
from app.services.resource_governor.lanes import LaneWaitTimeout
from tests.support.eventually import until
from tests.support.log_capture import assert_not_logged, failure_line, log_record_fields
from tests.support.service_tokens import SecretsConfig
from tests.unit.core.test_indexing_log_once import _log_emoji

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

SEED = "seed-7f3a91"  # stands in for a URL, a path or vendor text an exception can carry
NAME = f"Board-Minutes-{SEED}.pdf"  # a record (file) name
EMOJI = _log_emoji().EMOJI
_RealAsyncClient = httpx.AsyncClient


def _probe(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[..., httpx.AsyncClient]:
    """``httpx.AsyncClient`` as the probe builds it, answering through ``handler``."""
    return lambda *_a, **k: _RealAsyncClient(transport=httpx.MockTransport(handler), timeout=k.get("timeout"))


def _raising(exc: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(exc, httpx.RequestError):
            exc.request = request
        raise exc

    return handler


async def _docling_probe(handler: Callable[[httpx.Request], httpx.Response]) -> bool:
    client = DoclingClient(config_service=SecretsConfig(), service_url="http://docling.test")
    with patch("httpx.AsyncClient", _probe(handler)):
        return await client.health_check()


def _loud(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


def _no_emoji(caplog: pytest.LogCaptureFixture) -> None:
    assert caplog.records, "nothing was logged"
    with_emoji = [r.getMessage() for r in caplog.records if EMOJI.search(r.getMessage())]
    assert not with_emoji, f"emoji in log text: {with_emoji}"


# --- DoclingClient.health_check (the circuit breaker's recovery probe) ---------------------------------------------


def test_the_docling_client_uses_the_shared_probe() -> None:
    assert DoclingClient.health_check is BaseServiceClient.health_check


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "error_class", "level"),
    [
        (httpx.ConnectError(f"All connection attempts failed {SEED}"), "unavailable", logging.WARNING),
        (httpx.ConnectTimeout(f"timed out reaching http://docling.test {SEED}"), "timeout", logging.WARNING),
        (TypeError(f"bad argument {SEED}"), "internal", logging.ERROR),
    ],
    ids=["refused", "timeout", "our-bug"],
)
async def test_a_failed_probe_is_one_line_at_its_class_level_without_text(
    exc: Exception, error_class: str, level: int, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    assert await _docling_probe(_raising(exc)) is False
    fields = failure_line(caplog.records, "service.health_check_failed", error_class, level, SEED, handler="health_check")
    assert fields["upstream"] == "DoclingService"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 503])
async def test_probe_lines_carry_no_emoji(status: int, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    assert await _docling_probe(lambda _r: httpx.Response(status, json={})) is (status == 200)
    _no_emoji(caplog)
    assert [r.levelno for r in _loud(caplog)] == ([] if status == 200 else [logging.WARNING])


# --- DoclingService (the Docling service process) ------------------------------------------------------------------


def _service(processor: object | None) -> DoclingService:
    svc = DoclingService(logger=logging.getLogger("test.docling_service"))
    svc.processor = processor
    return svc


@pytest.mark.asyncio
async def test_a_failed_initialize_is_raised_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    """Lower layers raise; docling_main's lifespan (or uvicorn, standalone) reports it."""
    caplog.set_level(logging.DEBUG)
    svc = DoclingService(config_service=MagicMock(), logger=logging.getLogger("test.docling_service"))
    with (
        patch.object(mod, "ensure_docling", AsyncMock()),
        patch.object(mod, "DoclingProcessor", side_effect=RuntimeError(f"no model at /models/{SEED}")),
        pytest.raises(RuntimeError),
    ):
        await svc.initialize()
    assert not _loud(caplog), [(r.levelname, r.getMessage()) for r in _loud(caplog)]


@pytest.mark.asyncio
async def test_initialize_and_health_lines_carry_no_emoji(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    svc = DoclingService(config_service=MagicMock(), logger=logging.getLogger("test.docling_service"))
    assert await svc.health_check() is False  # not initialized yet
    with patch.object(mod, "ensure_docling", AsyncMock()), patch.object(mod, "DoclingProcessor"):
        await svc.initialize()
    _no_emoji(caplog)


@pytest.mark.asyncio
async def test_a_service_health_check_that_raises_is_one_failure_line(caplog: pytest.LogCaptureFixture) -> None:
    class _Broken(DoclingService):
        @property
        def processor(self) -> object:
            raise RuntimeError("processor unreadable")

        @processor.setter
        def processor(self, _value: object) -> None:
            pass

    caplog.set_level(logging.DEBUG)
    assert await _Broken(logger=logging.getLogger("test.docling_service")).health_check() is False
    [line] = _loud(caplog)
    assert (line.getMessage(), line.levelno, line.error_class) == ("docling.health_check_failed", logging.ERROR, "internal")


async def _parse_endpoint() -> object:
    upload = MagicMock(read=AsyncMock(return_value=b"%PDF-1.4"))
    return await mod.parse_pdf_endpoint(
        background_tasks=BackgroundTasks(), file=upload, record_name=NAME, start_page=None, end_page=None,
    )


@pytest.fixture
def wired() -> Iterator[Callable[[object], None]]:
    original = mod.docling_service
    mod._parse_tasks.clear()
    mod._abandoned.clear()

    def wire(parse_document: object) -> None:
        mod.docling_service = _service(MagicMock(parse_document=parse_document))

    yield wire
    mod.docling_service = original


@pytest.mark.asyncio
async def test_a_failed_parse_is_logged_once_without_the_name_or_the_text(
    wired: Callable[[object], None], caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    wired(AsyncMock(side_effect=RuntimeError(f"cannot open /tmp/{NAME}: page 3 says {SEED}")))
    response = await _parse_endpoint()
    assert response.status_code == 422
    failure_line(caplog.records, "docling.parse_failed", "internal", logging.ERROR, SEED, "Board-Minutes",
                 handler="parse_pdf_endpoint")
    assert len(_loud(caplog)) == 1, [(r.name, r.levelname, r.getMessage()) for r in _loud(caplog)]
    _no_emoji(caplog)


@pytest.mark.asyncio
async def test_the_parse_lines_carry_no_file_name(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await _service(MagicMock(parse_document=AsyncMock(return_value=object()))).parse_pdf_only(NAME, b"%PDF-1.4")
    assert_not_logged(caplog.records, "Board-Minutes")


@pytest.mark.asyncio
async def test_no_free_lane_is_backpressure_not_an_error(
    wired: Callable[[object], None], caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    wired(AsyncMock(side_effect=LaneWaitTimeout("no lane became free in time")))
    response = await _parse_endpoint()
    assert response.status_code == 429
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_an_abandoned_parse_failure_is_one_warning_without_text(
    wired: Callable[[object], None], caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    answered = asyncio.Event()

    async def late_failure(*_a: object, **_k: object) -> None:
        await answered.wait()  # fails only after the caller has been answered
        raise RuntimeError(f"cannot open /tmp/{NAME}: {SEED}")

    wired(late_failure)
    with patch.object(mod, "PDF_PARSING_TIMEOUT_SECONDS", 0.01):
        response = await _parse_endpoint()
    assert response.status_code == 422  # PARSE_TIMEOUT
    [task] = mod._parse_tasks
    answered.set()
    await asyncio.gather(task, return_exceptions=True)
    assert await until(lambda: not mod._parse_tasks)  # the done callback runs on a later loop pass
    fields = failure_line(caplog.records, "docling.parse_failed", "internal", logging.WARNING, SEED, "Board-Minutes")
    assert fields["reason"] == "abandoned"


@pytest.mark.asyncio
async def test_the_service_start_failure_is_one_error_line_without_emoji(caplog: pytest.LogCaptureFixture) -> None:
    """docling_main's lifespan is where a failed DoclingService.initialize is handled."""
    from app.docling_main import lifespan

    caplog.set_level(logging.DEBUG)
    container = MagicMock()
    container.logger.return_value = logging.getLogger("test.docling_main")
    container.config_service.return_value = MagicMock(close=AsyncMock())
    svc = MagicMock(initialize=AsyncMock(side_effect=RuntimeError(f"no model at /models/{SEED}")))
    with (
        patch("app.docling_main.get_initialized_container", new_callable=AsyncMock, return_value=container),
        patch("app.docling_main.DoclingService", return_value=svc),
        patch("app.docling_main.set_docling_service"),
        pytest.raises(RuntimeError),
    ):
        async with lifespan(MagicMock()):
            pass
    # Only the failure line: importing docling_main and the Redis eviction check (mock config) log lines of their own.
    [line] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert (line.getMessage(), line.levelno, line.error_class) == ("docling.start_failed", logging.ERROR, "internal")
    assert "no model at" in str(log_record_fields(line).get("error_message"))  # the operator needs it (masked)

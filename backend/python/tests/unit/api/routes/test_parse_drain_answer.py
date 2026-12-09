"""A parse still running when the parsing service is told to stop is answered with a marked 503, not cut.

The notice is set directly here (the signal wiring is covered with a real uvicorn in test_parsing_main_sigterm_drain.py).
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx
import pytest

from app.services.parsing.drain import DrainNotice, reset_drain_notice
from app.services.parsing.registry import ParserRegistry
from tests.unit.api.routes.test_parsing_routes import _build_app, _ok_result

if TYPE_CHECKING:
    from collections.abc import Iterator

POST = {
    "files": {"file": ("s.pdf", b"%PDF-1.4 x", "application/pdf")},
    "data": {"record_name": "s.pdf", "mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
}


@pytest.fixture(autouse=True)
def _fresh_notice() -> Iterator[DrainNotice]:
    notice = reset_drain_notice()
    yield notice
    reset_drain_notice()


def _app(parse: Any) -> Any:  # noqa: ANN401
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=MagicMock(parse=parse))
    return _build_app(registry)


def _assert_marked(answer: httpx.Response) -> None:
    assert answer.status_code == 503
    assert answer.headers["X-Parsing-Draining"] == "1"
    assert answer.headers["Retry-After"] == "1"
    assert answer.headers["Connection"] == "close"
    assert answer.json()["error"]["code"] == "PARSE_DRAINING"
    assert answer.json()["success"] is False


async def test_requests_seen_while_stopping_are_answered_marked(
    monkeypatch: pytest.MonkeyPatch, _fresh_notice: Any,  # noqa: ANN401
) -> None:
    monkeypatch.setenv("PARSING_DRAIN_ANSWER_SECONDS", "1")
    started = asyncio.Event()
    calls: list[int] = []

    cut: list[bool] = []

    async def slow(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
        calls.append(1)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cut.append(True)
            raise
        return _ok_result()

    async def fast(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
        calls.append(1)
        return _ok_result()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(slow)), base_url="http://p.test") as client:
        # In flight when the stop begins: answered at the deadline (1 s after it) while the parse is still running; when
        # it is answered is pinned on the loop's own clock in test_drain_deadline.py.
        inflight = asyncio.ensure_future(client.post("/api/v1/parse", **POST))
        await asyncio.wait_for(started.wait(), 5)
        _fresh_notice.set()
        answer = await asyncio.wait_for(inflight, 10)
        _assert_marked(answer)
        assert cut == [True]
        # Arrives after the stop began: answered at once, and no parse work is started.
        before = len(calls)
        again = await asyncio.wait_for(client.post("/api/v1/parse", **POST), 2)
        _assert_marked(again)
        assert len(calls) == before

    # Control: a parse that finishes before the deadline gets its 200.
    _fresh_notice_2 = reset_drain_notice()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(fast)), base_url="http://p.test") as client:
        assert (await client.post("/api/v1/parse", **POST)).status_code == 200
    assert not _fresh_notice_2.is_set


async def test_a_parse_that_ends_before_the_deadline_gets_its_answer(
    monkeypatch: pytest.MonkeyPatch, _fresh_notice: Any,  # noqa: ANN401
) -> None:
    monkeypatch.setenv("PARSING_DRAIN_ANSWER_SECONDS", "5")
    started = asyncio.Event()
    release = asyncio.Event()

    async def parse(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
        started.set()
        await release.wait()
        return _ok_result()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(parse)), base_url="http://p.test") as client:
        inflight = asyncio.ensure_future(client.post("/api/v1/parse", **POST))
        await asyncio.wait_for(started.wait(), 5)
        # The parse ends only once the stop has begun, inside the answer interval.
        _fresh_notice.set()
        await asyncio.sleep(0)
        assert not inflight.done()
        release.set()
        assert (await asyncio.wait_for(inflight, 10)).status_code == 200

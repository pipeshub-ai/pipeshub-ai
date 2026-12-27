# ruff: noqa: ANN401
"""The endpoint stops answering (a black hole, not a refused connection) mid-record.

A Spot kill or a node loss leaves established keep-alive connections without an RST: the pod's next request times out
on read, it is not refused. The contract: "The endpoint cannot serve within the call's deadline -> PaidCallsUnavailable,
leaves always"; "no page comes back empty and no table gets plain text".
"""

from __future__ import annotations

import base64
import logging
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from app.modules.parsers.excel.prompt_template import (
    KeyedRowDescription,
    TableEnrichment,
)
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from app.services.paid_calls.context import RemoteRecord
from app.services.paid_calls.interface import (
    PageRef,
    PaidCallsUnavailable,
    RunOutcome,
    TablePurpose,
)
from app.services.paid_calls.remote import RemotePaidCalls
from app.services.paid_calls.remote_vlm import remote_page_reader
from tests.support.table_model import keyed_rows
from tests.unit.services.paid_calls.support import (
    Fabric,
    PageReaderSpy,
    grant_context,
    make_world,
    remote_for,
)
from tests.unit.services.paid_calls.table_support import (
    Provider,
    install_provider,
    open_remote,
    paid_cache,
)
from tests.unit.services.paid_calls.test_table_formats_equivalence import CASES
from tests.unit.services.paid_calls.test_table_remote_equivalence import variables

FAULTS = {
    "read_timeout": lambda req: httpx.ReadTimeout("timed out", request=req),
    "write_timeout": lambda req: httpx.WriteTimeout("timed out", request=req),
    "pool_timeout": lambda req: httpx.PoolTimeout("timed out"),
}


def black_hole(fabric: Fabric, fault: str) -> None:
    """From now on every request to the endpoint times out instead of being refused."""
    make = FAULTS[fault]

    async def handle(request: httpx.Request) -> httpx.Response:
        raise make(request)

    fabric.handle_async_request = handle  # type: ignore[method-assign]


@pytest.mark.parametrize("fault", list(FAULTS))
async def test_ocr_pages_after_a_black_hole_fail_the_record_transient(fault: str) -> None:
    world = make_world(max_pages=5, reader=PageReaderSpy())
    fabric = Fabric({"core": world.app})
    paid = remote_for(fabric, page_deadline_s=0.05)
    run = await paid.open_run(grant_context(jti=f"jti-bh-{fault}"), orphan={})
    strategy = VLMOCRStrategy(logging.getLogger("qa"), MagicMock(), remote_pages=remote_page_reader(RemoteRecord(paid, run)))
    strategy.CONCURRENCY_LIMIT = 1
    strategy.PAGE_RENDER_BATCH_SIZE = 1
    strategy.doc = MagicMock(pages=[MagicMock(width=10, height=20) for _ in range(3)])
    strategy._pdf_path = "/unused.pdf"
    strategy._text_layer = lambda _page: ""  # type: ignore[method-assign]

    def render(numbers: list[int]) -> dict[int, str]:
        if any(n >= 2 for n in numbers):
            black_hole(fabric, fault)
        return {n: "data:image/png;base64," + base64.b64encode(f"p{n}".encode()).decode() for n in numbers}

    strategy._render_page_batch_to_base64 = render  # type: ignore[method-assign]
    with pytest.raises(PaidCallsUnavailable):
        result = await strategy._preprocess_document()
        pytest.fail(f"returned pages: {[p.get('markdown') for p in result.get('pages', [])]!r}")


def _black_hole_after_first(remote: Any, fault: str) -> Any:
    def behave(schema: type, messages: list, n: int) -> Any:
        if n == 1:
            black_hole(remote.fabric, fault)
            if schema is TableEnrichment:
                rows = keyed_rows(messages)
                return TableEnrichment(
                    summary="", headers=[], header_row_count=0,
                    descriptions=[KeyedRowDescription(key=k, description="d") for k, _r in rows],
                )
        return None

    return behave


@pytest.mark.parametrize("fault", list(FAULTS))
@pytest.mark.parametrize("case", list(CASES))
async def test_tables_after_a_black_hole_fail_the_record_transient(
    monkeypatch: pytest.MonkeyPatch, case: str, fault: str,
) -> None:
    remote = await open_remote(page_deadline_s=0.05)
    install_provider(monkeypatch, Provider(behave=_black_hole_after_first(remote, fault)))
    with paid_cache(monkeypatch), remote.record():
        with pytest.raises(PaidCallsUnavailable):
            out = await CASES[case]()
            pytest.fail(f"the record completed: {str(out)[:300]!r}")


async def test_close_run_after_a_black_hole_does_not_raise() -> None:
    """``close_run`` is best effort: in the parse route's ``except BaseException`` it must not replace the record's error."""
    world = make_world()
    fabric = Fabric({"core": world.app})
    paid = remote_for(fabric, page_deadline_s=0.05)
    run = await paid.open_run(grant_context(jti="jti-bh-close"), orphan={})
    black_hole(fabric, "read_timeout")
    await paid.close_run(run, RunOutcome.ABANDONED)


# --- request deadlines and answers that do not decode -------------------------------------------------------------------------

class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.mark.parametrize("addresses", [1, 3])
async def test_the_page_deadline_holds_when_every_address_blocks_for_the_client_timeout(addresses: int) -> None:
    world = make_world()
    fabric = Fabric({"core": world.app})
    good = remote_for(fabric)
    run = await good.open_run(grant_context(jti=f"jti-dl-{addresses}"), orphan={})
    clock = Clock()
    per_request_timeout = 300.0     # new_remote_client: httpx.Timeout(300.0, connect=3.0)

    class Silent(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            clock.t += per_request_timeout
            raise httpx.ReadTimeout("timed out", request=request)

    async def urls() -> list[str]:
        return [f"http://core{i}" for i in range(addresses)]

    async def no_sleep(s: float) -> None:
        clock.t += s

    paid = RemotePaidCalls(base_urls=urls, client=httpx.AsyncClient(transport=Silent()), clock=clock, sleep=no_sleep)
    paid._grant, paid._caps = good._grant, good._caps
    with pytest.raises(PaidCallsUnavailable):
        await paid.ocr_page(run, b"img", "image/png", PageRef(1))
    print(f"addresses={addresses}: gave up after {clock.t:.0f} s (page deadline {paid._deadline_s:.0f} s)")
    assert clock.t <= paid._deadline_s + per_request_timeout, f"{clock.t} s past a {paid._deadline_s} s deadline"


class Garbled(httpx.AsyncBaseTransport):
    """Answers with a body that claims gzip and is not: ``httpx.DecodingError`` (a RequestError, not a TransportError)."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"not gzip at all"))


async def test_close_run_with_a_body_that_does_not_decode_does_not_raise() -> None:
    world = make_world()
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(jti="jti-dec-close"), orphan={})
    paid._client = httpx.AsyncClient(transport=Garbled())
    await paid.close_run(run, RunOutcome.ABANDONED)


async def test_ocr_pages_after_bodies_stop_decoding_fail_the_record_transient() -> None:
    world = make_world(max_pages=5, reader=PageReaderSpy())
    fabric = Fabric({"core": world.app})
    paid = remote_for(fabric, page_deadline_s=0.05)
    run = await paid.open_run(grant_context(jti="jti-dec-ocr"), orphan={})
    strategy = VLMOCRStrategy(logging.getLogger("qa"), MagicMock(), remote_pages=remote_page_reader(RemoteRecord(paid, run)))
    strategy.CONCURRENCY_LIMIT = 1
    strategy.PAGE_RENDER_BATCH_SIZE = 1
    strategy.doc = MagicMock(pages=[MagicMock(width=10, height=20) for _ in range(3)])
    strategy._pdf_path = "/unused.pdf"
    strategy._text_layer = lambda _page: ""  # type: ignore[method-assign]

    def render(numbers: list[int]) -> dict[int, str]:
        if any(n >= 2 for n in numbers):
            paid._client = httpx.AsyncClient(transport=Garbled())
        return {n: "data:image/png;base64," + base64.b64encode(f"p{n}".encode()).decode() for n in numbers}

    strategy._render_page_batch_to_base64 = render  # type: ignore[method-assign]
    with pytest.raises(PaidCallsUnavailable):
        result = await strategy._preprocess_document()
        pytest.fail(f"returned pages: {[p.get('markdown') for p in result.get('pages', [])]!r}")


async def test_a_success_answer_that_is_not_json_is_a_wait_not_a_verdict() -> None:
    """A 200 whose body is not JSON is not an answer core gave: ``PaidCallsUnavailable``, never a raw ``ValueError``."""

    class NotJson(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"<html>proxy error</html>")

    world = make_world()
    paid = remote_for(Fabric({"core": world.app}), page_deadline_s=0.05)
    run = await paid.open_run(grant_context(jti="jti-not-json"), orphan={})
    paid._client = httpx.AsyncClient(transport=NotJson())
    with pytest.raises(PaidCallsUnavailable):
        await paid.ocr_page(run, b"img", "image/png", PageRef(1))


async def test_each_request_is_bounded_by_the_time_left() -> None:
    """A request never waits longer than what is left of the call's deadline (open_run and close_run included)."""
    seen: list[float | None] = []

    class Spy(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen.append(request.extensions["timeout"]["read"])
            raise httpx.ReadTimeout("timed out", request=request)

    world = make_world()
    good = remote_for(Fabric({"core": world.app}))
    run = await good.open_run(grant_context(jti="jti-bound"), orphan={})
    paid = RemotePaidCalls(
        base_urls=good._base_urls, client=httpx.AsyncClient(transport=Spy(), timeout=httpx.Timeout(300.0)),
        page_deadline_s=2.0,
    )
    paid._grant, paid._caps = good._grant, good._caps
    with pytest.raises(PaidCallsUnavailable):
        await paid.ocr_page(run, b"img", "image/png", PageRef(1))
    assert seen and max(seen) <= 2.0, seen
    seen.clear()
    await paid.close_run(run, RunOutcome.ABANDONED)
    assert seen and max(seen) <= 5.0, seen


# --- answer shapes, close_run, deadline floor --------------------------------------------------------------------------------

async def test_a_slow_address_lookup_after_a_429_never_gives_a_zero_or_negative_timeout_and_ends() -> None:
    world = make_world()
    good = remote_for(Fabric({"core": world.app}))
    run = await good.open_run(grant_context(jti="jti-edge"), orphan={})
    clock = Clock()
    timeouts: list[float] = []
    lookups = {"n": 0}

    class Admission(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            t = request.extensions.get("timeout", {})
            timeouts.append(min(v for v in t.values() if v is not None))
            if len(timeouts) == 1:
                return httpx.Response(429, json={"error": {"code": "admission"}}, headers={"Retry-After": "1"})
            raise httpx.ReadTimeout("timed out", request=request)

    async def urls() -> list[str]:
        lookups["n"] += 1
        if lookups["n"] == 2:
            clock.t += 1000.0          # the second lookup is slow: the deadline passes before the next attempt
        if lookups["n"] > 50:
            raise AssertionError("the call does not end")
        return ["http://core"]

    async def sleep(s: float) -> None:
        clock.t += s

    paid = RemotePaidCalls(base_urls=urls, client=httpx.AsyncClient(transport=Admission()), clock=clock, sleep=sleep,
                           page_deadline_s=300.0)
    paid._grant, paid._caps = good._grant, good._caps
    with pytest.raises(PaidCallsUnavailable):
        await paid.ocr_page(run, b"img", "image/png", PageRef(1))
    print("per-request timeouts:", timeouts, "lookups:", lookups["n"])
    assert all(t > 0 for t in timeouts), timeouts
    assert len(timeouts) <= 3, timeouts


async def test_a_success_answer_without_the_expected_keys_is_a_wait_not_an_empty_page() -> None:
    world = make_world(max_pages=5, reader=PageReaderSpy())
    paid = remote_for(Fabric({"core": world.app}), page_deadline_s=0.05)
    run = await paid.open_run(grant_context(jti="jti-keys"), orphan={})

    class EmptyJson(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

    strategy = VLMOCRStrategy(logging.getLogger("qa"), MagicMock(), remote_pages=remote_page_reader(RemoteRecord(paid, run)))
    strategy.CONCURRENCY_LIMIT = 1
    strategy.PAGE_RENDER_BATCH_SIZE = 1
    strategy.doc = MagicMock(pages=[MagicMock(width=10, height=20) for _ in range(3)])
    strategy._pdf_path = "/unused.pdf"
    strategy._text_layer = lambda _page: ""  # type: ignore[method-assign]

    def render(numbers: list[int]) -> dict[int, str]:
        if any(n >= 2 for n in numbers):
            paid._client = httpx.AsyncClient(transport=EmptyJson())
        return {n: "data:image/png;base64," + base64.b64encode(f"p{n}".encode()).decode() for n in numbers}

    strategy._render_page_batch_to_base64 = render  # type: ignore[method-assign]
    with pytest.raises(PaidCallsUnavailable):
        result = await strategy._preprocess_document()
        pytest.fail(f"returned pages: {[p.get('markdown') for p in result.get('pages', [])]!r}")


async def test_close_run_never_raises_for_an_error_core_answers() -> None:
    """``close_run`` is called in the parse route's ``except BaseException`` (abandon) and after success (complete). An
    answer core gives for a failed close (``non_retryable``: any ``NonRetryableError`` in ``complete_run``/``abandon_run``)
    is rebuilt by ``_raise_for`` as a class that is not a ``PaidCallsError`` and would replace the record's own error."""
    from app.services.paid_calls.interface import RunOutcome

    world = make_world()
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(jti="jti-close-422"), orphan={})

    class CloseFails(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(422, json={"error": {"code": "non_retryable", "message": "manifest store refused"}})

    paid._client = httpx.AsyncClient(transport=CloseFails())
    await paid.close_run(run, RunOutcome.ABANDONED)


@pytest.mark.parametrize("body", [{}, [], "text", {"run_ref": 5}, {"run_ref": None}])
async def test_open_run_and_table_calls_with_an_answer_of_the_wrong_shape_are_a_wait(body: object) -> None:
    """``open_run`` and the table call refuse a 2xx answer without the keys they need; a table answer missing
    ``answer`` is not ``None`` (which would be plain text)."""
    from app.services.paid_calls.interface import TablePurpose

    class Wrong(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=body)

    world = make_world()
    good = remote_for(Fabric({"core": world.app}), page_deadline_s=0.05)
    run = await good.open_run(grant_context(jti="jti-shape"), orphan={})
    broken = remote_for(Fabric({"core": world.app}), page_deadline_s=0.05)
    broken._client = httpx.AsyncClient(transport=Wrong())
    with pytest.raises(PaidCallsUnavailable):
        await broken.open_run(grant_context(jti="jti-shape-2"), orphan={})
    good._client = httpx.AsyncClient(transport=Wrong())
    with pytest.raises(PaidCallsUnavailable):
        await good.table_purpose(run, TablePurpose.CSV_SUMMARY, {})


async def test_a_table_answer_of_null_is_still_a_null_answer() -> None:
    """The shape check requires the key, not a value: ``{"answer": null}`` is core saying the model gave nothing."""
    from app.services.paid_calls.interface import TablePurpose

    class Null(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"success": True, "answer": None})

    world = make_world()
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(jti="jti-null"), orphan={})
    paid._client = httpx.AsyncClient(transport=Null())
    assert await paid.table_purpose(run, TablePurpose.CSV_SUMMARY, {}) is None


async def test_close_run_still_lets_a_deleted_record_through() -> None:
    from app.services.paid_cache.orphan import RecordGone

    class Gone(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(410, json={"error": {"code": "record_gone", "message": "gone", "details": {"record_id": "r"}}})

    world = make_world()
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(jti="jti-gone"), orphan={})
    paid._client = httpx.AsyncClient(transport=Gone())
    with pytest.raises(RecordGone):
        await paid.close_run(run, RunOutcome.COMPLETED)


class FixedAnswer(httpx.AsyncBaseTransport):
    def __init__(self, body: object) -> None:
        self.body = body

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=self.body)


async def test_every_real_core_answer_passes_the_shape_check(monkeypatch: pytest.MonkeyPatch) -> None:
    world = make_world(max_pages=5)
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(jti="jti-shape"), orphan={})
    first = await paid.ocr_page(run, b"img-1", "image/png", PageRef(1))
    again = await paid.ocr_page(run, b"img-1", "image/png", PageRef(1))
    assert first == again and isinstance(first.page_number, int)
    install_provider(monkeypatch, Provider())
    remote = await open_remote()
    with paid_cache(monkeypatch), remote.record():
        for purpose in TablePurpose:
            await remote.paid.table_purpose(remote.run, purpose, variables()[purpose])
            await remote.paid.table_purpose(remote.run, purpose, variables()[purpose])


@pytest.mark.parametrize("body", [
    {"page_number": True, "markdown": "x"},
    {"page_number": "1", "markdown": "x"},
    {"page_number": 1.0, "markdown": "x"},
    {"page_number": 1, "markdown": None},
    {"page_number": 1, "markdown": 5},
    {"page_number": 1},
    [1, "x"],
])
async def test_a_page_answer_of_the_wrong_type_is_a_wait(body: object) -> None:
    world = make_world(max_pages=5)
    paid = remote_for(Fabric({"core": world.app}), page_deadline_s=0.05)
    run = await paid.open_run(grant_context(jti="jti-shape-bad"), orphan={})
    paid._client = httpx.AsyncClient(transport=FixedAnswer(body))
    with pytest.raises(PaidCallsUnavailable):
        await paid.ocr_page(run, b"img", "image/png", PageRef(1))


async def test_a_table_answer_without_the_answer_key_is_a_wait() -> None:
    world = make_world()
    paid = remote_for(Fabric({"core": world.app}), page_deadline_s=0.05)
    run = await paid.open_run(grant_context(jti="jti-shape-t"), orphan={})
    paid._client = httpx.AsyncClient(transport=FixedAnswer({"success": True}))
    with pytest.raises(PaidCallsUnavailable):
        await paid.table_purpose(run, TablePurpose.CSV_SUMMARY, {"sample_data": "a", "headers": "b"})

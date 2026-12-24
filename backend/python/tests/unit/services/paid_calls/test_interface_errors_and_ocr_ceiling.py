"""An error of the paid-call interface leaves the calling code, and the OCR
ceiling covers the legitimate worst page."""

from __future__ import annotations

import base64
import logging
from unittest.mock import MagicMock

import pytest

from app.api.routes.parsing import _paid_calls_error_response
from app.exceptions.non_retryable import NonRetryableError
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from app.services.paid_calls.ceilings import (
    OCR_CALLS_PER_PAGE,
    OCR_LEGITIMATE_CALLS_PER_PAGE,
)
from app.services.paid_calls.context import RemoteRecord
from app.services.paid_calls.interface import (
    PaidCallRefused,
    PaidCallsLeaves,
    PaidCallsUnavailable,
    PaidCeilingExceeded,
)
from app.services.paid_calls.remote_vlm import remote_page_reader
from app.services.paid_calls.tripwire import (
    PaidCallOutsideCore,
    install_tripwire,
    uninstall_tripwire,
)
from tests.unit.services.paid_calls.support import (
    Fabric,
    PageReaderSpy,
    grant_context,
    make_world,
    remote_for,
)

PAGES = 3


def _strategy(reader, *, contain: bool) -> VLMOCRStrategy:
    strategy = VLMOCRStrategy(logging.getLogger("r5"), MagicMock(), remote_pages=reader, contain_page_refusals=contain)
    strategy.CONCURRENCY_LIMIT = 1
    strategy.PAGE_RENDER_BATCH_SIZE = 1
    strategy.doc = MagicMock(pages=[MagicMock(width=10, height=20) for _ in range(PAGES)])
    strategy._pdf_path = "/unused.pdf"
    strategy._text_layer = lambda _page: ""  # type: ignore[method-assign]
    return strategy


@pytest.mark.parametrize("contain", [False, True])
async def test_the_endpoint_gone_mid_record_fails_the_record_transient_it_never_returns_empty_pages(contain: bool) -> None:
    """The endpoint is gone from page 2 on. The build returned pages 2 and 3 empty; the record must fail."""
    world = make_world(max_pages=5, reader=PageReaderSpy())
    fabric = Fabric({"core": world.app})
    paid = remote_for(fabric, page_deadline_s=0.05)
    run = await paid.open_run(grant_context(jti="jti-gone"), orphan={})
    strategy = _strategy(remote_page_reader(RemoteRecord(paid, run)), contain=contain)

    def render(numbers: list[int]) -> dict[int, str]:
        if any(n >= 2 for n in numbers):
            fabric._asgi.clear()
        return {n: "data:image/png;base64," + base64.b64encode(f"p{n}".encode()).decode() for n in numbers}

    strategy._render_page_batch_to_base64 = render  # type: ignore[method-assign]
    with pytest.raises(PaidCallsUnavailable):
        await strategy._preprocess_document()


def test_the_interface_errors_derive_from_the_class_every_best_effort_handler_lets_through() -> None:
    for cls in (PaidCallsUnavailable, PaidCallRefused, PaidCeilingExceeded, PaidCallOutsideCore):
        assert issubclass(cls, NonRetryableError), cls
    assert issubclass(PaidCallsUnavailable, PaidCallsLeaves)


async def test_the_table_library_does_not_turn_the_tripwire_into_plain_text() -> None:
    """``enrich_table_grid`` and ``describe_row_dicts`` returned plain text and a record that was not legacy
    reached the model unseen."""
    from app.utils import table_enrichment as te

    install_tripwire()
    try:
        log = logging.getLogger("r5-table")
        grid = [["a", "b"], ["1", "2"], ["3", "4"]]
        with pytest.raises(PaidCallOutsideCore):
            await te.enrich_table_grid(object(), grid, logger=log)
        with pytest.raises(PaidCallOutsideCore):
            await te.describe_row_dicts(object(), [{"a": "1", "b": "2"}] * 12, "summary", log)
    finally:
        uninstall_tripwire()


def test_the_ocr_ceiling_covers_the_legitimate_worst_page_read_from_the_strategys_constants() -> None:
    """3 sends, one resend and two halves are 6 calls on one page; 4 refused the second half."""
    legitimate = (VLMOCRStrategy.MAX_RETRY_ATTEMPTS + 1) + 1 + 2
    assert OCR_LEGITIMATE_CALLS_PER_PAGE == legitimate == 6
    assert OCR_CALLS_PER_PAGE >= legitimate


@pytest.mark.parametrize(
    ("exc", "status", "reason", "retry_after"),
    [
        (PaidCallsUnavailable("x", retry_after=7), 424, "paid_calls_unavailable", "7"),
        (PaidCallRefused("no_caps"), 422, "paid_call_refused", None),
        (PaidCeilingExceeded("ocr_page_calls"), 422, "paid_ceiling", None),
        (PaidCallOutsideCore("x"), 422, "paid_call_outside_core", None),
    ],
)
def test_the_parse_route_answers_each_interface_error_as_the_contract_says(exc, status, reason, retry_after) -> None:
    import json

    response = _paid_calls_error_response(exc, "rec.pdf", "req-1")
    body = json.loads(response.body)
    assert response.status_code == status
    assert body["error"]["details"]["reason"] == reason
    assert body["error"]["code"] == ("PARSE_BACKPRESSURE" if status == 424 else "PARSE_FAILED")
    assert response.headers.get("Retry-After") == retry_after


@pytest.mark.parametrize(("first_sent", "counted"), [(True, True), (False, False)])
async def test_a_remote_page_that_reached_the_provider_counts_against_a_later_refusal(first_sent: bool, counted: bool) -> None:
    """Page 1 is read by core; page 2 is refused by the provider before anything left. When page 1 went to the provider,
    that page may be what opened the circuit: the refusal is counted, as for a local send. When core answered page 1
    from its cache, nothing was sent and the refusal stays an uncounted wait."""
    from app.utils.llm import LLMUnavailableError

    async def reader(_image: str, page_number: int, _resend: bool) -> tuple[str, bool]:
        if page_number == 1:
            return "page one", first_sent
        raise LLMUnavailableError("circuit open", sent=False)

    strategy = _strategy(reader, contain=False)
    strategy._render_page_batch_to_base64 = lambda numbers: {  # type: ignore[method-assign]
        n: "data:image/png;base64," + base64.b64encode(f"p{n}".encode()).decode() for n in numbers
    }
    with pytest.raises(LLMUnavailableError) as caught:
        await strategy._preprocess_document()
    assert caught.value.sent is counted


async def test_core_says_whether_its_page_answer_cost_a_provider_request() -> None:
    """``sent`` crosses the wire: a miss is sent, the same page again (core's cache hit, a new request) is not."""
    from app.services.paid_calls.interface import PageRef, VlmMarkdown

    async def page_reader(*_a, page, charge, **_k) -> VlmMarkdown:
        return VlmMarkdown(page.page_number, "md", sent=page.page_number == 1)

    world = make_world(reader=page_reader)
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(), orphan={})
    assert (await paid.ocr_page(run, b"img-1", "image/png", PageRef(1))).sent is True
    assert (await paid.ocr_page(run, b"img-2", "image/png", PageRef(2))).sent is False

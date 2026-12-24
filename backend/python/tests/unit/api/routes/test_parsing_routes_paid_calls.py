"""The parse route answers each error of the paid-call interface with its status, through the route.

The route's ``except (PaidCallsLeaves, PaidCallOutsideCore)`` clause is what turns a requeueable outage into a 424 and the
others into a final 422 with a reason; without it ``PaidCallsUnavailable`` falls to the generic ``NonRetryableError`` answer
and an outage becomes a permanent verdict. The test raises each class from the parser, so it fails when the clause is gone.
"""

from __future__ import annotations

import pytest

from app.services.paid_calls.interface import (
    PaidCallRefused,
    PaidCallsUnavailable,
    PaidCeilingExceeded,
)
from app.services.paid_calls.tripwire import PaidCallOutsideCore
from tests.unit.api.routes.test_parsing_routes import _post_pdf_to_parser_raising


def test_an_unavailable_endpoint_is_424_backpressure_with_retry_after() -> None:
    response = _post_pdf_to_parser_raising(PaidCallsUnavailable("endpoint gone", retry_after=7))
    assert response.status_code == 424
    assert response.headers["Retry-After"] == "7"
    error = response.json()["error"]
    assert error["code"] == "PARSE_BACKPRESSURE"
    assert error["details"]["reason"] == "paid_calls_unavailable"


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (PaidCallRefused("tables_plain"), "paid_call_refused"),
        (PaidCeilingExceeded("ocr_page_calls"), "paid_ceiling"),
        (PaidCallOutsideCore("get_llm_for_role"), "paid_call_outside_core"),
    ],
)
def test_a_refusal_or_ceiling_or_bypass_is_a_final_422_with_its_reason(exc: Exception, reason: str) -> None:
    response = _post_pdf_to_parser_raising(exc)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "PARSE_FAILED"
    assert error["details"]["reason"] == reason

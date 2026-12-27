"""A parse slot that does not come free in time is queue time, not a damaged file: the record goes back in line (no
attempt counted, bounded by the delivery backstop), and if it is given up its reason says the server was busy."""

from __future__ import annotations

import functools
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.parsers.pdf import untrusted_pdf
from app.services.messaging.consumer_concurrency import (
    ParseAdmissionTimeout,
    admission_wait_in,
)
from app.utils.user_errors import SERVER_TOO_BUSY, to_user_reason

from . import file_matrix_run, new_type_harness
from .file_matrix import pdf_text
from .file_matrix_run import run
from .samples import make_xlsx

pytestmark = pytest.mark.timeout(240)


def _no_slot(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
    raise ParseAdmissionTimeout("parsing", 120.0)


async def test_the_pdf_inspection_hands_back_a_wait_for_a_slot_instead_of_calling_the_file_unreadable() -> None:
    with patch.object(untrusted_pdf.parse_pool, "submit", AsyncMock(side_effect=_no_slot)), \
         pytest.raises(ParseAdmissionTimeout):
        await untrusted_pdf.inspect_untrusted_pdf(pdf_text(), label="long.pdf")


def test_a_wait_for_capacity_wrapped_as_a_failure_is_found_and_read_as_a_busy_server() -> None:
    from app.capacity.member_budget import AdmissionTimeout

    for root in (ParseAdmissionTimeout("parsing", 120.0), AdmissionTimeout()):
        try:
            try:
                raise root
            except Exception as inner:
                raise DocumentProcessingError("Failed to process document: no slot") from inner
        except DocumentProcessingError as wrapped:
            assert isinstance(admission_wait_in(wrapped), ParseAdmissionTimeout)
            assert to_user_reason(wrapped) == SERVER_TOO_BUSY
    assert admission_wait_in(DocumentProcessingError("damaged")) is None


@pytest.mark.parametrize("final", [False, True], ids=["first-attempt", "last-attempt"])
@pytest.mark.parametrize("ext", ["pdf", "xlsx"])
async def test_a_record_that_got_no_parse_slot_goes_back_in_line_not_failed(ext: str, final: bool) -> None:
    """The PDF inspection (and its pdfium rewrite) and a workbook load that wraps the wait as a processing error."""
    content = pdf_text() if ext == "pdf" else make_xlsx({"S": [["A"], [1]]})
    handler = functools.partial(new_type_harness.handler_run, attempt_final=final)
    with patch("app.modules.parsers.parse_pool.submit", AsyncMock(side_effect=_no_slot)), \
         patch("app.modules.parsers.excel.excel_parser.load_workbook_model", side_effect=_no_slot), \
         patch.object(file_matrix_run, "handler_run", handler):
        out = await run(ext, None, content)

    assert out["status"] not in {"FAILED", "COMPLETED"}
    assert "damaged" not in out["reason"]


@pytest.mark.parametrize("wrapper", [RuntimeError, DocumentProcessingError], ids=["any-error", "processing-error"])
async def test_a_wait_for_a_slot_wrapped_by_any_error_is_handed_back(wrapper: type[Exception]) -> None:
    """The handler finds the wait inside any wrapper that reaches it: an indexing error, or any other exception."""
    from app.events.events import EventProcessor

    async def on_event(self: EventProcessor, *_a: Any, **_k: Any) -> Any:  # noqa: ANN401
        try:
            _no_slot()
        except ParseAdmissionTimeout as exc:
            raise wrapper("stopped") from exc
        yield  # pragma: no cover - an async generator that raises first

    handler = functools.partial(new_type_harness.handler_run, attempt_final=True)
    with patch.object(EventProcessor, "on_event", on_event), patch.object(file_matrix_run, "handler_run", handler):
        out = await run("xlsx", None, make_xlsx({"S": [["A"], [1]]}))

    assert out["status"] not in {"FAILED", "COMPLETED"}


def test_only_an_explicit_cause_is_followed_to_a_wait() -> None:
    """An error raised while a wait was being handled (a fallback that found the file damaged) is its own verdict."""
    from app.services.parsing.interface import UnreadableFileError, damaged_file_reason

    def verdict_in_wait_handler(suppress: bool) -> Exception:
        try:
            try:
                raise ParseAdmissionTimeout("parsing", 120.0)
            except ParseAdmissionTimeout:
                if suppress:
                    raise UnreadableFileError("xlsx", damaged_file_reason("xlsx")) from None
                raise UnreadableFileError("xlsx", damaged_file_reason("xlsx"))  # noqa: B904 - the implicit context is the case
        except UnreadableFileError as exc:
            return exc

    for suppress in (True, False):
        exc = verdict_in_wait_handler(suppress)
        assert isinstance(exc.__context__, ParseAdmissionTimeout)
        assert admission_wait_in(exc) is None
        assert to_user_reason(exc) != SERVER_TOO_BUSY


@pytest.mark.parametrize("suppress", [True, False], ids=["from-none", "implicit-context"])
async def test_a_file_verdict_raised_while_handling_a_wait_fails_the_record(suppress: bool) -> None:
    from app.events.events import EventProcessor
    from app.services.parsing.interface import UnreadableFileError, damaged_file_reason

    async def on_event(self: EventProcessor, *_a: Any, **_k: Any) -> Any:  # noqa: ANN401
        try:
            _no_slot()
        except ParseAdmissionTimeout:
            if suppress:
                raise UnreadableFileError("xlsx", damaged_file_reason("xlsx")) from None
            raise UnreadableFileError("xlsx", damaged_file_reason("xlsx"))  # noqa: B904 - the implicit context is the case
        yield  # pragma: no cover - an async generator that raises first

    handler = functools.partial(new_type_harness.handler_run, attempt_final=True)
    with patch.object(EventProcessor, "on_event", on_event), patch.object(file_matrix_run, "handler_run", handler):
        out = await run("xlsx", None, make_xlsx({"S": [["A"], [1]]}))

    assert out["status"] == "FAILED" and "damaged" in out["reason"]

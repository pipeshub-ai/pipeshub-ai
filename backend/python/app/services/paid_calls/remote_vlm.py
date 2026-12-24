"""The parse-side adapter between ``VLMOCRStrategy`` (base64 data URLs, per-page markdown) and ``PaidCalls.ocr_page``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.services.paid_calls.interface import PageRef
from app.services.paid_calls.vlm_page import from_data_url

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.paid_calls.context import RemoteRecord


def remote_page_reader(record: RemoteRecord) -> Callable[[str, int, bool], Awaitable[tuple[str, bool]]]:
    """``async (image_data_url, page_number, resend) -> (markdown, sent)``: ``sent`` says the answer cost a provider
    request (core's cache hit did not). A cut-off answer raises ``VlmOutputTruncated`` with ``resend_possible`` and
    ``sent`` (core knows the model; this process does not)."""

    async def read(image_data_url: str, page_number: int, resend: bool) -> tuple[str, bool]:  # noqa: FBT001
        from app.modules.parsers.pdf.vlm_ocr_strategy import VlmOutputTruncated

        image, media_type = from_data_url(image_data_url)
        answer = await record.paid.ocr_page(record.run, image, media_type, PageRef(page_number, 1 if resend else 0))
        if answer.truncated:
            cut = VlmOutputTruncated(f"VLM OCR output was truncated for page {page_number}", partial=answer.markdown)
            cut.resend_possible = answer.resend_possible
            cut.sent = answer.sent
            raise cut
        return answer.markdown, answer.sent  # type: ignore[union-attr]

    return read

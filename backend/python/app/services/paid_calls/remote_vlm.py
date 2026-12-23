"""The parse-side adapter between ``VLMOCRStrategy`` (base64 data URLs, per-page markdown) and ``PaidCalls.ocr_page``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.services.paid_calls.interface import PageRef
from app.services.paid_calls.vlm_page import from_data_url

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.paid_calls.context import RemoteRecord


def remote_page_reader(record: RemoteRecord) -> Callable[[str, int, bool], Awaitable[str]]:
    """``async (image_data_url, page_number, resend) -> markdown``; a cut-off answer raises ``VlmOutputTruncated`` with
    ``resend_possible`` (core knows the model; this process does not)."""

    async def read(image_data_url: str, page_number: int, resend: bool) -> str:  # noqa: FBT001
        from app.modules.parsers.pdf.vlm_ocr_strategy import VlmOutputTruncated

        image, media_type = from_data_url(image_data_url)
        answer = await record.paid.ocr_page(record.run, image, media_type, PageRef(page_number, 1 if resend else 0))
        if answer.truncated:
            cut = VlmOutputTruncated(f"VLM OCR output was truncated for page {page_number}", partial=answer.markdown)
            cut.resend_possible = answer.resend_possible
            raise cut
        return answer.markdown  # type: ignore[union-attr]

    return read

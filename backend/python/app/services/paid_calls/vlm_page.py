"""One page read by the VLM route, in core: the code that has always run in the parsing process, behind ``ocr_page``.

It drives ``VLMOCRStrategy`` (the model choice, the gateway, the paid-result cache with its server-side key, the
truncation rule) so the answer is byte-for-byte today's and the cache key is today's key.
"""

from __future__ import annotations

import base64
import re
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from app.services.paid_calls.interface import PageRef, PaidCallRefused, VlmMarkdown

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy

#: The model a strategy resolved is reused for this long per org: a page is one call, and resolving it reads the AI
#: settings each time. A model changed in the settings is picked up within this window (the cache key names the model).
MODEL_HOLD_SECONDS = 30.0
_DATA_URL = re.compile(r"^data:(?P<media>[A-Za-z0-9.+/\-]+);base64,(?P<data>[A-Za-z0-9+/=]*)$")
_held: dict[int, tuple[float, str, VLMOCRStrategy]] = {}

ChargeCall = Callable[[int], Awaitable[None]]


def to_data_url(image: bytes, media_type: str) -> str:
    """The data URL the strategy's cache key is computed from (``sha256`` of this exact string)."""
    return f"data:{media_type};base64,{base64.b64encode(image).decode('ascii')}"


def from_data_url(data_url: str) -> tuple[bytes, str]:
    """``(bytes, media type)`` of a data URL; raises ``ValueError`` for anything else."""
    match = _DATA_URL.match(data_url)
    if match is None:
        raise ValueError("not a base64 image data URL")
    return base64.b64decode(match["data"], validate=True), match["media"]


async def _strategy(config_service: ConfigurationService, logger: logging.Logger, org_id: str) -> VLMOCRStrategy:
    from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy

    now = time.monotonic()
    held = _held.get(id(config_service))
    if held is not None and held[1] == org_id and now - held[0] < MODEL_HOLD_SECONDS:
        return held[2]
    strategy = VLMOCRStrategy(logger, config_service)
    strategy.llm = await strategy._get_multimodal_llm()
    _held[id(config_service)] = (now, org_id, strategy)
    return strategy


async def read_vlm_page(
    config_service: ConfigurationService, logger: logging.Logger, *, org_id: str, image: bytes, media_type: str,
    page: PageRef, charge: ChargeCall | None,
) -> VlmMarkdown:
    """One page's markdown through the strategy. ``charge`` is awaited before each provider call (a cache miss)."""
    from app.modules.parsers.pdf.vlm_ocr_strategy import VlmOutputTruncated

    base = await _strategy(config_service, logger, org_id)
    # A private copy per call: the hook belongs to this call, the model and its config are shared.
    strategy = type(base).__new__(type(base))
    strategy.__dict__.update(base.__dict__)
    strategy.provider_call_hook = charge
    cap: int | None = None
    if page.attempt >= 1:
        cap = strategy._retry_cap()
        if cap is None:
            raise PaidCallRefused("resend_not_possible")
    image_data_url = to_data_url(image, media_type)
    resend_possible = strategy._retry_cap() is not None
    strategy._attempt_sent = False      # set by the strategy when this call reaches the provider; a cache hit leaves it
    try:
        markdown = await strategy._call_llm_for_markdown(image_data_url, page.page_number, max_tokens=cap)
    except VlmOutputTruncated as cut:
        return VlmMarkdown(
            page.page_number, cut.partial, truncated=True, resend_possible=resend_possible, sent=strategy._attempt_sent,
        )
    return VlmMarkdown(page.page_number, markdown, resend_possible=resend_possible, sent=strategy._attempt_sent)


def reset_held_models() -> None:
    _held.clear()

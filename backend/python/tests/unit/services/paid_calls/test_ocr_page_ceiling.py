"""The OCR ceiling covers the legitimate worst page and no more.

The strategy sends a page up to ``MAX_RETRY_ATTEMPTS`` + 1 times, resends a cut-off page once at a larger cap and reads the
two halves of a page that is still cut off: 6 provider calls on one page in the worst legitimate case. The round-4 ceiling of
4 refused the second half after one ordinary provider failure and the page lost half its text.
"""

from __future__ import annotations

import base64
import io
import logging
from unittest.mock import MagicMock

import pytest
from PIL import Image

from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from app.services.paid_calls.ceilings import OCR_CALLS_PER_PAGE
from app.services.paid_calls.context import RemoteRecord
from app.services.paid_calls.interface import PaidCeilingExceeded, VlmMarkdown
from app.services.paid_calls.remote_vlm import remote_page_reader
from tests.unit.services.paid_calls.support import (
    Fabric,
    grant_context,
    make_world,
    remote_for,
)


def _png() -> str:
    out = io.BytesIO()
    Image.new("RGB", (40, 80), "white").save(out, "PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


WHOLE = _png()


class ScriptedCore:
    """Core's reader: charges before each provider call (as ``read_vlm_page`` does), then follows the script: the first
    ``fail_first`` provider calls fail for an ordinary reason, then the whole page is cut off, and its halves read."""

    def __init__(self, fail_first: int, *, halves_read: bool = True) -> None:
        self.fail_first = fail_first
        self.halves_read = halves_read
        self.sends: list[tuple[str, int]] = []
        self.refused: list[str] = []

    async def __call__(self, config_service, logger, *, org_id, image, media_type, page, charge):  # noqa: ANN204
        whole = image == base64.b64decode(WHOLE.split(",")[1])
        try:
            await charge(page.page_number)
        except PaidCeilingExceeded as exc:
            self.refused.append(exc.scope)
            raise
        self.sends.append(("whole" if whole else "half", page.attempt))
        n = len(self.sends)
        if n <= self.fail_first:
            raise RuntimeError("provider 500")
        if whole or not self.halves_read:
            return VlmMarkdown(page.page_number, "partial text", truncated=True, resend_possible=True)
        return VlmMarkdown(page.page_number, f"half-{n}", resend_possible=True)


async def read_one_page(core: ScriptedCore, jti: str) -> tuple[dict, list[str]]:
    world = make_world(max_pages=5, reader=core)
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(jti=jti), orphan={})
    strategy = VLMOCRStrategy(logging.getLogger("p3"), MagicMock(), remote_pages=remote_page_reader(RemoteRecord(paid, run)))
    strategy.doc = MagicMock(pages=[MagicMock(width=10, height=20)])
    strategy._pdf_path = "/unused.pdf"
    strategy._render_page_batch_to_base64 = lambda numbers: dict.fromkeys(numbers, WHOLE)  # type: ignore[method-assign]
    strategy._text_layer = lambda _page: ""  # type: ignore[method-assign]
    out = await strategy._preprocess_document()
    return out["pages"][0], core.refused


def test_the_ceiling_covers_the_strategys_own_retries() -> None:
    """The legitimate maximum is computed from the strategy's constants, so a change to the retry count fails here
    instead of silently eating the margin."""
    legitimate = (VLMOCRStrategy.MAX_RETRY_ATTEMPTS + 1) + 1 + 2
    assert legitimate == 6
    assert OCR_CALLS_PER_PAGE >= legitimate + 2, "two calls above the legitimate maximum cover a repeat after a lost response"


@pytest.mark.parametrize("failures", [0, 1, 2])
async def test_a_flaky_cut_off_page_is_read_whole(failures: int) -> None:
    """0, 1 and 2 ordinary failures, then a cut-off, a cut-off resend and two halves that read: 4, 5 and 6 calls, and
    the page equals what the in-process read gives (nothing refused, no half lost)."""
    core = ScriptedCore(failures)
    page, refused = await read_one_page(core, f"jti-flaky-{failures}")
    assert refused == []
    assert len(core.sends) == 4 + failures
    assert page["markdown"].count("half-") == 2, page


async def test_a_ninth_call_fails_the_record_with_paid_ceiling() -> None:
    """Eight calls on one page were already paid (a stolen grant, or a repeat the memo did not catch); the strategy's
    next call is the ninth, and the record fails with ``paid_ceiling``: not contained as a refused page, not retried."""
    core = ScriptedCore(0)
    world = make_world(max_pages=5, reader=core)
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(jti="jti-ninth"), orphan={})
    from app.services.paid_calls.interface import PageRef

    for n in range(OCR_CALLS_PER_PAGE):
        await paid.ocr_page(run, b"other-%d" % n, "image/png", PageRef(1))
    spent = len(core.sends)
    strategy = VLMOCRStrategy(logging.getLogger("p3"), MagicMock(), remote_pages=remote_page_reader(RemoteRecord(paid, run)))
    strategy.doc = MagicMock(pages=[MagicMock(width=10, height=20)])
    strategy._pdf_path = "/unused.pdf"
    strategy._render_page_batch_to_base64 = lambda numbers: dict.fromkeys(numbers, WHOLE)  # type: ignore[method-assign]
    strategy._text_layer = lambda _page: ""  # type: ignore[method-assign]
    with pytest.raises(PaidCeilingExceeded) as raised:
        await strategy._preprocess_document()
    assert raised.value.scope == "ocr_page_calls"
    assert len(core.sends) == spent == OCR_CALLS_PER_PAGE, "no provider call was made past the ceiling"
    assert core.refused == ["ocr_page_calls"], "the one refusal was the ninth call, before any provider request"

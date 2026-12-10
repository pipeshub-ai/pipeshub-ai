"""One document through the generic route: which pages are read, and how a cap ends as a mark, not a crash."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.modules.ocr.detector import PageVerdict
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.pipeline import add_text_layer
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.result import OcrIdentity, OcrResult, estimated_page
from app.modules.ocr.text_layer import (
    LayerPass,
    TextLayerError,
    ocrmypdf_command,
    passes_for,
)
from tests.support.pdf_samples import text_pdf
from tests.unit.modules.ocr.samples import image_bomb_pdf, mixed_pdf, scan_pdf

if TYPE_CHECKING:
    from collections.abc import Sequence

LOG = logging.getLogger("test.ocr.pipeline")
IDENTITY = OcrIdentity.of("cpu_local", "fake", "1")


class FakeProvider:
    def __init__(self, fail_pages: Sequence[int] = (), error: Exception | None = None) -> None:
        self.asked: list[list[int]] = []
        self.scripts: list[str | None] = []
        self._fail, self._error = set(fail_pages), error

    @property
    def identity(self) -> OcrIdentity:
        return IDENTITY

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        self.asked.append(list(page_numbers))
        self.scripts.append(script)
        if self._error:
            raise self._error
        pages = tuple(estimated_page(n, [f"page {n} text"]) for n in page_numbers if n not in self._fail)
        return OcrResult(IDENTITY, pages, tuple(n for n in page_numbers if n in self._fail))


def _fake_layer(pdf: bytes, result: OcrResult, passes: Sequence[LayerPass], limits: OcrLimits, deadline: float) -> bytes:
    return b"LAYERED:" + ",".join(f"{p.mode}={p.pages}" for p in passes).encode()


async def test_a_text_pdf_is_not_read() -> None:
    provider = FakeProvider()

    outcome = await add_text_layer(text_pdf(pages=2), provider, OcrLimits(), LOG)

    assert outcome.status == "not_needed"
    assert provider.asked == []


async def test_only_the_pages_that_need_it_are_read_each_in_its_mode() -> None:
    provider = FakeProvider()
    original = mixed_pdf()
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        outcome = await add_text_layer(original, provider, OcrLimits(), LOG)

    assert provider.asked == [[2, 4]]
    assert outcome.status == "done"
    assert outcome.content == b"LAYERED:skip=(2,),force=(4,)"
    assert outcome.pages_read == (2, 4)
    assert outcome.identity == IDENTITY


async def test_pages_over_the_caps_are_marked_and_the_rest_layered() -> None:
    provider = FakeProvider(fail_pages=[2])
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        outcome = await add_text_layer(scan_pdf([["a"], ["b"], ["c"]], dpi=50), provider, OcrLimits(max_pages=2), LOG)

    assert provider.asked == [[1, 2]]
    assert outcome.status == "partial"
    assert outcome.skipped == {3: "page_cap", 2: "not_read"}
    assert outcome.pages_read == (1,)


async def test_a_document_that_hits_every_cap_is_skipped_without_reading_a_page() -> None:
    provider = FakeProvider()
    bomb = image_bomb_pdf(pages=2)

    outcome = await add_text_layer(bomb, provider, OcrLimits(), LOG)

    assert (outcome.status, outcome.content) == ("skipped", bomb)
    assert outcome.skipped == {1: "image_too_large", 2: "image_too_large"}
    assert provider.asked == []


@pytest.mark.parametrize("reason", ["timed_out", "failed"])
async def test_a_layer_that_could_not_be_written_skips_the_document_with_the_original_bytes(reason: str) -> None:
    def failing(*_: object) -> bytes:
        raise TextLayerError("no layer", reason=reason)

    original = scan_pdf([["a"], ["b"]], dpi=50)
    with patch("app.modules.ocr.pipeline.write_text_layer", failing):
        outcome = await add_text_layer(original, FakeProvider(), OcrLimits(), LOG)

    assert (outcome.status, outcome.content, outcome.layered) == ("skipped", original, False)
    assert outcome.skipped == {1: reason, 2: reason}


async def test_an_engine_that_cannot_run_is_retried_not_skipped() -> None:
    with pytest.raises(OcrBackendError):
        await add_text_layer(scan_pdf(dpi=50), FakeProvider(error=OcrBackendError("down")), OcrLimits(), LOG)


async def test_the_outcome_is_logged_with_counts_and_no_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=LOG.name)
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        await add_text_layer(scan_pdf([["a"], ["b"], ["c"]], dpi=50), FakeProvider(), OcrLimits(max_pages=1), LOG)

    (record,) = [r for r in caplog.records if r.getMessage() == "ocr.text_layer"]
    assert (record.ocr_status, record.pages_read, record.pages_skipped) == ("partial", 1, 2)  # type: ignore[attr-defined]
    assert record.skip_reasons == "page_cap:2"  # type: ignore[attr-defined]
    assert "page 1 text" not in str(record.__dict__)


def test_each_page_class_gets_its_mode_and_unread_pages_none() -> None:
    verdicts = [
        PageVerdict(1, "text", "text_layer"), PageVerdict(2, "no_text", "x"), PageVerdict(3, "broken_invisible", "x"),
        PageVerdict(4, "outlined", "x"), PageVerdict(5, "broken_visible", "x"), PageVerdict(6, "blank", "x"),
        PageVerdict(7, "no_text", "x"),
    ]

    assert passes_for(verdicts, {1, 2, 3, 4, 5, 6}) == [
        LayerPass("skip", (2,)), LayerPass("redo", (3,)), LayerPass("force", (4, 5)),
    ]


def test_ocrmypdf_never_needs_ghostscript_and_never_runs_an_engine() -> None:
    command = ocrmypdf_command("in.pdf", "out.pdf", LayerPass("skip", (1, 3)), OcrLimits(jobs=3))
    joined = " ".join(command)

    assert "--rasterizer pypdfium" in joined and "--ocr-engine none" in joined
    assert "--mode skip" in joined and "--pages 1,3" in joined and "--jobs 3" in joined
    assert "--output-type pdf " in joined and "--optimize 0" in joined
    assert "ghostscript" not in joined and "pdfa" not in joined and "--clean" not in joined
    assert command[-2:] == ["in.pdf", "out.pdf"]


def test_the_plugin_reads_the_result_from_the_variable_the_writer_sets() -> None:
    """The plugin is loaded by path in the OCRmyPDF process and imports nothing from the app, so it keeps its own
    copy of the name."""
    from pathlib import Path

    from app.modules.ocr import text_layer

    source = Path(text_layer.PLUGIN_PATH).read_text(encoding="utf-8")
    assert f'RESULT_ENV = "{text_layer.RESULT_ENV}"' in source
    assert "from app" not in source and "import app" not in source


async def test_the_document_s_own_script_reaches_the_engine() -> None:
    provider = FakeProvider()
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        await add_text_layer(mixed_pdf(), provider, OcrLimits(), LOG)
        await add_text_layer(scan_pdf(dpi=50), provider, OcrLimits(), LOG)
    verdicts = [PageVerdict(1, "text", "text_layer", "CJK"), PageVerdict(2, "no_text", "x"), PageVerdict(3, "text", "text_layer", "CJK")]
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        await add_text_layer(scan_pdf([["a"], ["b"], ["c"]], dpi=50), provider, OcrLimits(), LOG, verdicts=verdicts)

    assert provider.scripts == ["LATIN", None, "CJK"]


async def test_no_more_documents_are_read_at_once_than_the_limit() -> None:
    import asyncio

    running, peak = 0, 0

    class SlowProvider(FakeProvider):
        async def recognize(self, pdf: bytes, page_numbers: Sequence[int], **kw: object) -> OcrResult:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            running -= 1
            return await super().recognize(pdf, page_numbers, **kw)  # type: ignore[arg-type]

    pdfs = [scan_pdf(dpi=50) for _ in range(4)]
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        await asyncio.gather(*(add_text_layer(p, SlowProvider(), OcrLimits(max_concurrent=1), LOG) for p in pdfs))

    assert peak == 1


async def test_the_ocr_slot_admits_documents_one_at_a_time_at_a_limit_of_one() -> None:
    import asyncio

    from app.modules.ocr.pipeline import _ocr_slot

    inside: list[int] = []
    release = asyncio.Event()

    async def document(i: int) -> None:
        async with _ocr_slot(1):
            inside.append(i)
            await release.wait()

    tasks = [asyncio.create_task(document(i)) for i in range(3)]
    for _ in range(20):
        await asyncio.sleep(0)
    assert inside == [0]
    release.set()
    await asyncio.gather(*tasks)
    assert inside == [0, 1, 2]


async def test_every_engine_read_takes_the_ocr_slot() -> None:
    import contextlib

    taken: list[int] = []

    @contextlib.asynccontextmanager
    async def recording_slot(limit: int):  # noqa: ANN202
        taken.append(limit)
        yield

    with patch("app.modules.ocr.pipeline._ocr_slot", recording_slot), \
         patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        await add_text_layer(scan_pdf(dpi=50), FakeProvider(), OcrLimits(max_concurrent=3), LOG)

    assert taken == [3]


async def test_layer_writes_hold_the_ocr_slot_too() -> None:
    """OCRmyPDF holds a document's pages and a process of its own: the slot bounds the layer writes as well as the
    engine reads, so no more documents are in either at once than ``max_concurrent``."""
    import asyncio
    import threading
    import time

    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    def write(pdf: bytes, result: OcrResult, passes: object, limits: OcrLimits, deadline: float) -> bytes:
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return pdf + b"%layer"

    limits = OcrLimits()
    verdicts = [PageVerdict(1, "no_text", "test")]
    with patch("app.modules.ocr.pipeline.write_text_layer", write):
        outcomes = await asyncio.gather(*(
            add_text_layer(scan_pdf(dpi=50), FakeProvider(), limits, LOG, verdicts=verdicts) for _ in range(6)
        ))

    assert all(o.status == "done" for o in outcomes)
    assert state["peak"] <= limits.max_concurrent


def test_the_default_limits_are_the_measured_ones() -> None:
    """Two documents in an engine at once, two threads each: about 4 vCPU and 2.5 GB of a 16 vCPU / 64 GB host."""
    limits = OcrLimits()

    assert (limits.max_concurrent, limits.jobs) == (2, 2)
    assert (limits.max_page_mpixels, limits.memory_mb) == (50.0, 3072)


async def test_a_page_the_engine_could_not_trust_is_marked_with_its_reason() -> None:
    """A page left unread for its script or its confidence is not layered: the outcome is partial and says why."""

    class Untrusting(FakeProvider):
        async def recognize(self, pdf: bytes, page_numbers: Sequence[int], **kw: object) -> OcrResult:
            read = await super().recognize(pdf, page_numbers, **kw)  # type: ignore[arg-type]
            return OcrResult(IDENTITY, read.pages[:1], (2,), ((2, "unsupported_script"),))

    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        outcome = await add_text_layer(scan_pdf([["one"], ["two"]], dpi=50), Untrusting(), OcrLimits(), LOG)

    assert outcome.status == "partial"
    assert outcome.pages_read == (1,)
    assert outcome.skipped == {2: "unsupported_script"}


async def test_a_page_read_in_part_is_layered_and_makes_the_record_partial() -> None:
    """A page that kept its Latin lines but not a line in another script: layered, and listed with its reason."""

    class PartlyRead(FakeProvider):
        async def recognize(self, pdf, page_numbers, *, timeout_s, script=None):  # noqa: ANN202
            result = await super().recognize(pdf, page_numbers, timeout_s=timeout_s, script=script)
            return OcrResult(IDENTITY, result.pages, (), ((page_numbers[0], "unsupported_script"),))

    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        outcome = await add_text_layer(scan_pdf([["a"], ["b"]], dpi=50), PartlyRead(), OcrLimits(), LOG)

    assert outcome.status == "partial"
    assert outcome.pages_read == (1, 2)
    assert outcome.skipped == {1: "unsupported_script"}


async def test_a_cancelled_document_keeps_its_slot_until_its_layer_writer_stops() -> None:
    """A lost record lease cancels the handler while OCRmyPDF writes: the slot is given back only once the writer
    thread has stopped, so a replacement document never adds a writer past the limit."""
    import asyncio
    import threading

    from app.modules.ocr.pipeline import _ocr_slot

    writing, release = threading.Event(), threading.Event()

    def slow_layer(pdf: bytes, result: OcrResult, passes: Sequence[LayerPass], limits: OcrLimits, deadline: float) -> bytes:
        writing.set()
        release.wait(30)
        return pdf

    with patch("app.modules.ocr.pipeline.write_text_layer", slow_layer):
        first = asyncio.ensure_future(add_text_layer(scan_pdf(dpi=50), FakeProvider(), OcrLimits(max_concurrent=1), LOG))
        await asyncio.to_thread(writing.wait, 30)
        first.cancel()
        await asyncio.sleep(0)  # the cancellation is delivered

        async def second() -> None:
            async with _ocr_slot(1):
                pass

        waiting = asyncio.ensure_future(second())
        done, _ = await asyncio.wait([waiting], timeout=0.2)
        assert not done  # the slot is still held by the writer of the cancelled document
        release.set()
        await asyncio.wait_for(waiting, timeout=30)
        with pytest.raises(asyncio.CancelledError):
            await first

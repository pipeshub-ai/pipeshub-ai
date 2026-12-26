"""One document through the generic route: which pages are read, and how a cap ends as a mark, not a crash."""

from __future__ import annotations

import asyncio
import io
import logging
import sys
from types import SimpleNamespace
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
from tests.support.eventually import until
from tests.support.log_capture import assert_event_absent, logged_line
from tests.support.pdf_samples import text_pdf
from tests.unit.modules.ocr.samples import image_bomb_pdf, mixed_pdf, scan_pdf

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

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


async def test_a_page_ocrmypdf_cannot_take_loses_only_that_page() -> None:
    """One malformed page fails OCRmyPDF's whole run: the layer is then written one page at a time, and only that
    page is listed."""
    import pikepdf

    original = scan_pdf([["a"], ["b"], ["c"]], dpi=50)
    with pikepdf.open(io.BytesIO(original)) as document:
        malformed = document.pages[1].obj["/Contents"].read_bytes()
    calls: list[int] = []

    def layer(pdf: bytes, result: OcrResult, passes: Sequence[LayerPass], limits: OcrLimits, deadline: float) -> bytes:
        with pikepdf.open(io.BytesIO(pdf)) as document:
            calls.append(len(document.pages))
            if any(page.obj["/Contents"].read_bytes() == malformed for page in document.pages):
                raise TextLayerError("no layer", reason="failed")
        return _fake_ocrmypdf(pdf)

    with patch("app.modules.ocr.pipeline.write_text_layer", layer):
        outcome = await add_text_layer(original, FakeProvider(), OcrLimits(), LOG)

    assert (outcome.status, outcome.skipped, outcome.pages_read) == ("partial", {2: "failed"}, (1, 3))
    assert calls == [3, 1, 1, 1]  # the whole run, then each page from a copy of its own
    with pikepdf.open(io.BytesIO(outcome.content)) as out:
        assert len(out.pages) == 3


async def test_a_page_left_out_for_its_memory_is_left_out_of_ocrmypdf_s_file_too() -> None:
    """OCRmyPDF reads every page of its input, also those it does not layer: a page that inflates when it loads took
    it 3 GB. It gets a copy of the pages it layers, and they go back in place."""
    import pikepdf

    from app.modules.ocr.preflight import Preflight

    seen: list[tuple[int, list[LayerPass], list[int]]] = []

    def layer(pdf: bytes, result: OcrResult, passes: Sequence[LayerPass], limits: OcrLimits, deadline: float) -> bytes:
        with pikepdf.open(io.BytesIO(pdf)) as doc:
            seen.append((len(doc.pages), list(passes), [p.page_number for p in result.pages]))
            for page in doc.pages:
                page.contents_add(doc.make_stream(b"BT (layered) Tj ET"), prepend=False)
            out = io.BytesIO()
            doc.save(out)
            return out.getvalue()

    async def checked(*_a: object, **_k: object) -> Preflight:
        return Preflight(3, (1, 3), {2: "image_too_large"})

    original = scan_pdf([["a"], ["b"], ["c"]], dpi=50)
    with patch("app.modules.ocr.pipeline.write_text_layer", layer), patch("app.modules.ocr.pipeline._in_worker", checked):
        outcome = await add_text_layer(original, FakeProvider(), OcrLimits(), LOG, verdicts=[
            PageVerdict(n, "no_text", "no_text_layer") for n in (1, 2, 3)])

    assert seen == [(2, [LayerPass("skip", (1, 2))], [1, 2])]
    assert (outcome.status, outcome.skipped, outcome.pages_read) == ("partial", {2: "image_too_large"}, (1, 3))
    with pikepdf.open(io.BytesIO(outcome.content)) as doc:
        for page in doc.pages:
            page.contents_coalesce()
        assert [b"(layered)" in page.obj.Contents.read_bytes() for page in doc.pages] == [True, False, True]


@pytest.mark.parametrize(("limit_gb", "setting", "jobs"), [(64, 2, 2), (2.5, 2, 2), (1.5, 2, 1), (1.5, 1, 1)])
def test_ocr_documents_at_once_are_bounded_by_the_container_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, limit_gb: float, setting: int, jobs: int,
) -> None:
    """Two engines in 1.5 GB were killed by the kernel: at most as many documents at once as the container's limit
    holds beside this process (here 0.3 GB), about 1 GiB each. From the limit, which does not change. Logged once."""
    from app.modules.ocr import pipeline, render
    from app.utils import process_hardening

    monkeypatch.setattr(render, "memory_total", lambda: int(limit_gb * (1 << 30)))
    monkeypatch.setattr(process_hardening, "resident_bytes", lambda: 300 << 20)
    with caplog.at_level(logging.INFO, logger="app.modules.ocr.pipeline"):
        assert pipeline.ocr_concurrency(setting) == jobs
        assert pipeline.ocr_concurrency(setting) == jobs

    line = logged_line(caplog.records, logging.INFO, "ocr.concurrency")
    assert (line.ocr_jobs, line.ocr_max_concurrent) == (jobs, setting)


def _memory(monkeypatch: pytest.MonkeyPatch, free: list[int], limit: int = 4 << 30) -> None:
    """The container stood in: its limit, and the memory free at each look (the last one repeats)."""
    from app.modules.ocr import pipeline, render
    from app.utils import logging_fields, process_hardening

    monkeypatch.setattr(render, "memory_total", lambda: limit)
    monkeypatch.setattr(process_hardening, "resident_bytes", lambda: 200 << 20)
    monkeypatch.setattr(render, "memory_headroom", lambda: free.pop(0) if len(free) > 1 else free[0])
    monkeypatch.setattr(pipeline, "_ADMISSION_POLL_S", 0.01)
    monkeypatch.setattr(pipeline, "_parse_workers_resident", lambda: 0)
    monkeypatch.setattr(logging_fields, "_log_once_last", {})


async def test_a_moment_of_low_memory_refuses_that_document_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """A neighbour held memory while the first document waited: that document is refused, named. Once it let go, the
    documents after it are read (the count of slots was once read from that moment and kept, refusing every later
    document until a restart)."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    free = [600 << 20]
    _memory(monkeypatch, free)
    provider = FakeProvider()
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        first = await add_text_layer(scan_pdf([["a"]], dpi=50), provider, OcrLimits(), LOG)
        free[0] = 3 << 30
        second = await add_text_layer(scan_pdf([["b"]], dpi=50), provider, OcrLimits(), LOG)
        third = await add_text_layer(scan_pdf([["c"]], dpi=50), provider, OcrLimits(), LOG)

    assert (first.status, first.skipped) == ("skipped", {1: "memory_limit"})
    assert [second.status, third.status] == ["done", "done"]


async def test_a_document_waits_for_memory_and_is_read_once_it_is_free(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 30.0)
    _memory(monkeypatch, [600 << 20, 600 << 20, 600 << 20, 3 << 30])
    provider = FakeProvider()
    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.pipeline"), \
            patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        outcome = await add_text_layer(scan_pdf([["a"]], dpi=50), provider, OcrLimits(), LOG)

    assert (outcome.status, provider.asked) == ("done", [[1]])
    assert_event_absent(caplog.records, "ocr.not_enough_memory")


async def test_a_document_refused_for_memory_says_what_it_needed_and_what_was_free(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [600 << 20])
    provider = FakeProvider()
    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.pipeline"), \
            patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        outcome = await add_text_layer(scan_pdf([["a"], ["b"]], dpi=50), provider, OcrLimits(), LOG)
        await add_text_layer(scan_pdf([["a"]], dpi=50), provider, OcrLimits(), LOG)

    assert (outcome.status, outcome.skipped, provider.asked) == ("skipped", {1: "memory_limit", 2: "memory_limit"}, [])
    line = logged_line(caplog.records, logging.WARNING, "ocr.not_enough_memory")  # once a minute at most
    assert (line.needed_mb, line.free_mb) == (pipeline.OCR_JOB_BYTES >> 20, 600)


async def test_a_container_given_more_memory_reads_again_without_a_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    """A limit too small for one document is not kept: once the container has more, documents are read."""
    from app.modules.ocr import render

    _memory(monkeypatch, [3 << 30], limit=1000 << 20)
    provider = FakeProvider()
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        first = await add_text_layer(scan_pdf([["a"]], dpi=50), provider, OcrLimits(), LOG)
        monkeypatch.setattr(render, "memory_total", lambda: 4 << 30)
        second = await add_text_layer(scan_pdf([["b"]], dpi=50), provider, OcrLimits(), LOG)

    assert (first.status, second.status) == ("skipped", "done")


async def test_memory_its_parse_workers_hold_counts_toward_a_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """An engine's worker keeps its memory between documents, and the next document's jobs run in the same workers:
    little free in the container, but 0.9 GB held by this process's parse workers, and the document is read."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [300 << 20])
    monkeypatch.setattr(pipeline, "_parse_workers_resident", lambda: 900 << 20)
    provider = FakeProvider()
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        outcome = await add_text_layer(scan_pdf([["a"]], dpi=50), provider, OcrLimits(), LOG)

    assert (outcome.status, provider.asked) == ("done", [[1]])


async def test_parse_worker_memory_is_counted_for_one_document_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two documents start while 0.3 GB is free and idle parse workers hold 0.9 GB: the first counts on the workers'
    memory, so the second, which would run in the same memory, is refused; once the first is done, it is there
    again."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [300 << 20])
    monkeypatch.setattr(pipeline, "_parse_workers_resident", lambda: 900 << 20)
    first_in, second_done = asyncio.Event(), asyncio.Event()

    async def first() -> bool:
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            admitted = await slot.admit()
            first_in.set()
            await second_done.wait()
            return admitted

    async def second() -> bool:
        await first_in.wait()
        try:
            async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
                return await slot.admit()
        finally:
            second_done.set()

    assert await asyncio.gather(first(), second()) == [True, False]
    async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as again:
        assert await again.admit()
    assert all(slots.held_count() == 0 for slots in pipeline._job_slots.values() if slots is not None)


async def test_a_parse_worker_running_a_job_is_not_counted_as_reusable(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import sys

    from app.modules.ocr import pipeline
    from app.modules.parsers import parse_pool

    child = subprocess.Popen(  # stands in for a parse worker: its command line names the module
        [sys.executable, "-c", "import time; b = bytearray(64 << 20); time.sleep(60)", "app.modules.parsers.parse_worker"])
    try:
        def busy_gap() -> int:
            nonlocal idle, busy
            idle = pipeline._parse_workers_resident()
            with monkeypatch.context() as patcher:  # only this patch is undone, not the autouse ones
                patcher.setattr(parse_pool, "busy_worker_pids", lambda: frozenset({child.pid}))
                busy = pipeline._parse_workers_resident()
            return idle - busy

        idle = busy = 0
        await until(lambda: busy_gap() >= 60 << 20, timeout=20.0)  # until its 64 MB is resident
        assert idle - busy >= 60 << 20
    finally:
        child.kill()
        child.wait()


def test_a_job_that_cannot_be_pickled_leaves_its_worker_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from app.modules.parsers import parse_pool

    monkeypatch.setattr(parse_pool, "_busy", set())
    worker = object.__new__(parse_pool._Worker)
    worker.process = SimpleNamespace(pid=-8)  # type: ignore[assignment]
    worker._requests = io.BytesIO()  # type: ignore[assignment]

    with pytest.raises((__import__("pickle").PicklingError, AttributeError)):  # what pickle raises for a lambda
        worker.send(("job", (lambda: None,)))

    assert -8 not in parse_pool.busy_worker_pids() and worker._requests.getvalue() == b""  # type: ignore[attr-defined]


def test_a_worker_is_busy_from_its_job_to_its_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from app.modules.parsers import parse_pool, parse_worker

    monkeypatch.setattr(parse_pool, "_busy", set())  # this test's own registry: a failed assertion leaves none behind

    worker = object.__new__(parse_pool._Worker)
    worker.process = SimpleNamespace(pid=-7)  # type: ignore[assignment]
    worker._requests = io.BytesIO()  # type: ignore[assignment]
    replies = io.BytesIO()
    parse_worker.write_frame(replies, "done")
    replies.seek(0)
    worker._replies = replies  # type: ignore[assignment]

    worker.send(("job", ()))
    assert -7 in parse_pool.busy_worker_pids()
    assert worker.receive() == "done"
    assert -7 not in parse_pool.busy_worker_pids()


async def test_a_container_too_small_for_one_document_says_so_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The limit itself cannot hold one document's OCR: a setting to change, said once with what it needs; every
    document's pages are named, and no engine starts."""
    _memory(monkeypatch, [3 << 30], limit=1000 << 20)  # 1000 - 200 MB of this process: under one document
    provider = FakeProvider()
    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.pipeline"), \
            patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        outcomes = [await add_text_layer(scan_pdf([["a"]], dpi=50), provider, OcrLimits(), LOG) for _ in range(2)]

    assert [o.skipped for o in outcomes] == [{1: "memory_limit"}] * 2 and provider.asked == []
    line = logged_line(caplog.records, logging.WARNING, "ocr.not_enough_memory")
    assert (line.memory_mb, line.needed_mb) == (1000, 200 + 1024)


async def test_one_slot_covers_a_document_s_whole_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Classify and the pre-flight run inside the document's slot too (three documents in 1.3 GB killed a worker
    while two of them classified beside a running engine): with one slot, one document's OCR runs at a time."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ocr_concurrency", lambda _setting: 1)
    running, most = 0, 0
    original, go = pipeline._in_worker, asyncio.Event()

    async def in_worker(fn: object, *args: object, **kwargs: object) -> object:
        nonlocal running, most
        running += 1
        most = max(most, running)
        try:
            await go.wait()  # held until the other documents have asked for the slot
            return await original(fn, *args, **kwargs)
        finally:
            running -= 1

    monkeypatch.setattr(pipeline, "_in_worker", in_worker)
    with patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        documents = asyncio.gather(*(add_text_layer(scan_pdf([["a"]], dpi=50), FakeProvider(), OcrLimits(), LOG)
                                     for _ in range(3)))
        # One document is in a worker and the other two wait for the slot, not beside it.
        one_in = await until(lambda: running == 1 and _slot_waiters(pipeline) == 2)
        go.set()
        await documents  # drained whether or not the wait above held

    assert one_in and most == 1


async def test_classify_called_on_its_own_takes_a_slot_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller that classifies before ``add_text_layer`` (as the indexing route may) still holds a slot while it
    does: its worker and pdfium process count against the container like the rest of the document's OCR."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ocr_concurrency", lambda _setting: 1)
    running, most = 0, 0
    go = asyncio.Event()

    async def in_worker(fn: object, *args: object, **kwargs: object) -> object:
        nonlocal running, most
        running += 1
        most = max(most, running)
        try:
            await go.wait()  # held until the other classifications have asked for the slot
            return []
        finally:
            running -= 1

    monkeypatch.setattr(pipeline, "_in_worker", in_worker)
    classified = asyncio.gather(*(pipeline.classify(b"%PDF") for _ in range(3)))
    one_in = await until(lambda: running == 1 and _slot_waiters(pipeline) == 2)
    go.set()
    await classified  # drained whether or not the wait above held

    assert one_in and most == 1


async def test_classify_on_its_own_never_waits_for_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Classify runs no engine: it takes its slot and goes on, however little memory is free."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ocr_concurrency", lambda _setting: 1)

    async def admitted(_wait_s: float) -> bool:
        pytest.fail("classify waited for admission")

    async def in_worker(fn: object, *args: object, **kwargs: object) -> object:
        return []

    monkeypatch.setattr(pipeline, "_admitted", admitted)
    monkeypatch.setattr(pipeline, "_in_worker", in_worker)

    assert await pipeline.classify(b"%PDF") == []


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
        yield True

    with patch("app.modules.ocr.pipeline._ocr_slot", recording_slot), \
         patch("app.modules.ocr.pipeline.write_text_layer", _fake_layer):
        await add_text_layer(scan_pdf(dpi=50), FakeProvider(), OcrLimits(max_concurrent=3), LOG)

    assert taken == [3]


async def test_layer_writes_hold_the_ocr_slot_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCRmyPDF holds a document's pages and a process of its own: the slot bounds the layer writes as well as the
    engine reads, so no more documents are in either at once than the slots allow."""
    import threading

    from app.modules.ocr import pipeline

    async def admitted(*_a: object) -> tuple[bool, None, None]:
        return True, None, None

    # Two slots whatever the host's memory, and no wait for memory: the real semaphore and writer path stay.
    monkeypatch.setattr(pipeline, "ocr_concurrency", lambda _setting: 2)
    monkeypatch.setattr(pipeline, "_admitted", admitted)
    lock, gate = threading.Lock(), threading.Event()
    state = {"now": 0, "peak": 0}

    def write(pdf: bytes, result: OcrResult, passes: object, limits: OcrLimits, deadline: float) -> bytes:
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        gate.wait(30)  # held until the test has seen who writes and who waits
        with lock:
            state["now"] -= 1
        return pdf + b"%layer"

    verdicts = [PageVerdict(1, "no_text", "test")]
    with patch("app.modules.ocr.pipeline.write_text_layer", write):
        documents = asyncio.gather(*(
            add_text_layer(scan_pdf(dpi=50), FakeProvider(), OcrLimits(), LOG, verdicts=verdicts) for _ in range(6)
        ))
        # Two documents write, and the other four have reached the slot and wait there, not beside them.
        full = await until(lambda: state["now"] == 2 and _slot_waiters(pipeline) == 4)
        gate.set()
        outcomes = await documents  # drained whether or not the wait above held

    assert full
    assert all(o.status == "done" for o in outcomes)
    assert state["peak"] == 2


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


async def test_a_document_whose_pages_need_no_engine_never_waits_for_its_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """A text PDF in a Private mode: classify finds no page to read, and the document is done at once, though the
    memory an engine takes is not free (it waited up to ADMISSION_WAIT_S before)."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 30.0)
    _memory(monkeypatch, [300 << 20])

    outcome = await asyncio.wait_for(add_text_layer(text_pdf(), FakeProvider(), OcrLimits(), LOG), 5)

    assert outcome.status == "not_needed"


async def test_a_wait_for_memory_cancelled_leaves_no_slot_marker_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelled while it waits for memory, the task holds no slot: a later document in the same task waits again."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 30.0)
    _memory(monkeypatch, [300 << 20])

    async def waits() -> None:
        async with pipeline._document_slot(OcrLimits()) as slot:
            await slot.admit()

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):  # in this task, so its own context is the one checked
            await waits()

    assert not pipeline._slot_held.get()
    assert all(slots.held_count() == 0 for slots in pipeline._job_slots.values() if slots is not None)


def _bookmarked_two_pages() -> bytes:
    """Two scanned pages, with a bookmark to the first."""
    import pikepdf

    pdf = pikepdf.open(io.BytesIO(scan_pdf([["first"], ["second"]], dpi=50)))
    with pdf.open_outline() as outline:
        outline.root.append(pikepdf.OutlineItem("First", 0))
    buffer = io.BytesIO()
    pdf.save(buffer)
    return buffer.getvalue()


def _fake_ocrmypdf(pdf: bytes, *_args: object) -> bytes:
    """Stands in for OCRmyPDF: each page gets a content stream of its own, as the text layer is."""
    import pikepdf

    document = pikepdf.open(io.BytesIO(pdf))
    for page in document.pages:
        page.contents_add(document.make_stream(b"BT /F0 1 Tf (layer) Tj ET"), prepend=False)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_a_page_layered_beside_one_left_out_keeps_its_bookmark(monkeypatch: pytest.MonkeyPatch) -> None:
    import pikepdf

    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass

    monkeypatch.setattr(pipeline, "write_text_layer", _fake_ocrmypdf)
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]),))

    layered = pipeline._write_layer(_bookmarked_two_pages(), result, [LayerPass("force", (1,))], OcrLimits(), 60.0, {2})

    document = pikepdf.open(io.BytesIO(layered))
    with document.open_outline() as outline:
        target = outline.root[0].destination[0]
    assert target.objgen == document.pages[0].obj.objgen
    assert b"(layer)" in document.pages[0].obj.Contents[-1].read_bytes()
    assert len(document.pages) == 2


def test_a_copy_pikepdf_cannot_open_is_a_layer_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import pikepdf

    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass, TextLayerError

    def refuses(*_a: object, **_k: object) -> object:
        raise pikepdf.PdfError("cannot open")

    pdf = _bookmarked_two_pages()
    monkeypatch.setattr(pikepdf, "open", refuses)
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]),))

    with pytest.raises(TextLayerError) as raised:
        pipeline._write_layer(pdf, result, [LayerPass("force", (1,))], OcrLimits(), 60.0, {2})
    assert raised.value.reason == "failed"


def test_a_force_pass_beside_a_page_left_out_keeps_the_page_upright(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCRmyPDF writes a force-pass page upright (/Rotate 0) at the size it was read: the original page takes that
    rotation and size with the layer."""
    import pikepdf

    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass

    def upright(pdf: bytes, *_args: object) -> bytes:
        document = pikepdf.open(io.BytesIO(_fake_ocrmypdf(pdf)))
        for page in document.pages:
            page.obj["/Rotate"] = 0
            page.obj["/MediaBox"] = pikepdf.Array([0, 0, 792, 612])
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    source = pikepdf.open(io.BytesIO(scan_pdf([["first"], ["second"]], dpi=50)))
    source.pages[0].obj["/Rotate"] = 90
    buffer = io.BytesIO()
    source.save(buffer)
    monkeypatch.setattr(pipeline, "write_text_layer", upright)
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]),))

    layered = pipeline._write_layer(buffer.getvalue(), result, [LayerPass("force", (1,))], OcrLimits(), 60.0, {2}, 2)

    with pikepdf.open(io.BytesIO(layered)) as out:
        first = out.pages[0].obj
        assert int(first.get("/Rotate", 0)) == 0
        assert [int(v) for v in first["/MediaBox"]] == [0, 0, 792, 612]


def test_a_page_tree_pdfium_and_pikepdf_number_differently_puts_no_text_by_number(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass, TextLayerError

    monkeypatch.setattr(pipeline, "write_text_layer", _fake_ocrmypdf)
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]),))

    with pytest.raises(TextLayerError):  # pdfium counted 3 pages, pikepdf reads 2
        pipeline._write_layer(_bookmarked_two_pages(), result, [LayerPass("force", (1,))], OcrLimits(), 60.0, {2}, 3)


async def test_the_page_by_page_fallback_gets_only_the_layer_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import TextLayerError

    clock = [0.0]
    given: list[float] = []

    def whole(*_a: object) -> bytes:
        clock[0] += 29.0  # the whole run failed after 29 of its seconds
        raise TextLayerError("failed", reason="failed")

    def by_page(pdf: bytes, result: object, passes: object, limits: object, deadline: float, *_a: object) -> object:
        given.append(deadline)
        return pdf, {}

    monkeypatch.setattr(pipeline, "_write_layer", whole)
    monkeypatch.setattr(pipeline, "_layer_page_by_page", by_page)
    # The pipeline's clock only: asyncio's own stays real.
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def admitted(_wait_s: float, *_a: object) -> tuple[bool, None, None]:
        return True, None, None

    monkeypatch.setattr(pipeline, "_admitted", admitted)
    limits = OcrLimits()

    await add_text_layer(scan_pdf([["a"], ["b"]], dpi=50), FakeProvider(), limits, LOG,
                         verdicts=[PageVerdict(n, "no_text", "no_text_layer") for n in (1, 2)])

    assert given and given[0] == pytest.approx(limits.deadline_for(2) - 29.0)


async def test_classification_runs_within_the_caller_s_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.ocr import pipeline

    seen: list[object] = []

    async def in_worker(fn: object, *args: object, **_k: object) -> object:
        seen.append(args[-1])
        return []

    monkeypatch.setattr(pipeline, "_in_worker", in_worker)
    limits = OcrLimits(page_timeout_s=1.0)

    await add_text_layer(text_pdf(), FakeProvider(), limits, LOG)

    assert seen == [limits]


def test_preparing_the_copy_is_charged_to_the_layer_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy of the pages to layer took the time left: OCRmyPDF is not started past the deadline."""
    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass, TextLayerError

    ticks = iter([0.0, 2.0])
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(pipeline, "write_text_layer", lambda *_a: pytest.fail("OCRmyPDF started past the deadline"))
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]),))

    with pytest.raises(TextLayerError) as raised:
        pipeline._write_layer(_bookmarked_two_pages(), result, [LayerPass("force", (1,))], OcrLimits(), 1.0, {2}, 2)
    assert raised.value.reason == "timed_out"


def test_a_layer_written_past_the_deadline_is_not_grafted(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCRmyPDF answered after the layer's time ran out: the copy is not grafted back, and the page is timed out."""
    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass, TextLayerError

    ticks = iter([0.0, 0.5, 2.0])  # started, copy made, OCRmyPDF answered
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(pipeline, "write_text_layer", _fake_ocrmypdf)
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]),))

    with pytest.raises(TextLayerError) as raised:
        pipeline._write_layer(_bookmarked_two_pages(), result, [LayerPass("force", (1,))], OcrLimits(), 1.0, {2}, 2)
    assert raised.value.reason == "timed_out"


def test_a_layer_grafted_and_saved_past_the_deadline_is_not_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCRmyPDF answered in time but the graft and the save took past it: the page is timed out, not layered."""
    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass, TextLayerError

    ticks = iter([0.0, 0.5, 0.95, 1.1])  # started, copy made, OCRmyPDF answered, saved
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(pipeline, "write_text_layer", _fake_ocrmypdf)
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]),))

    with pytest.raises(TextLayerError) as raised:
        pipeline._write_layer(_bookmarked_two_pages(), result, [LayerPass("force", (1,))], OcrLimits(), 1.0, {2}, 2)
    assert raised.value.reason == "timed_out"


def test_a_force_pass_beside_a_page_left_out_moves_its_links_with_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCRmyPDF moves a link's rectangle with the page it redraws upright: the original link takes that rectangle and
    keeps its target."""
    import pikepdf

    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass

    def upright(pdf: bytes, *_args: object) -> bytes:
        document = pikepdf.open(io.BytesIO(_fake_ocrmypdf(pdf)))
        document.pages[0].obj["/Rotate"] = 0
        document.pages[0].obj["/Annots"][0]["/Rect"] = pikepdf.Array([20, 10, 40, 30])
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    source = pikepdf.open(io.BytesIO(scan_pdf([["first"], ["second"]], dpi=50)))
    link = source.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[10, 20, 30, 40],
        Dest=pikepdf.Array([source.pages[1].obj, pikepdf.Name.Fit]),
    ))
    source.pages[0].obj["/Rotate"] = 90
    source.pages[0].obj["/Annots"] = pikepdf.Array([link])
    buffer = io.BytesIO()
    source.save(buffer)
    monkeypatch.setattr(pipeline, "write_text_layer", upright)
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]),))

    layered = pipeline._write_layer(buffer.getvalue(), result, [LayerPass("force", (1,))], OcrLimits(), 60.0, {2}, 2)

    with pikepdf.open(io.BytesIO(layered)) as out:
        [annot] = out.pages[0].obj["/Annots"]
        assert [int(v) for v in annot["/Rect"]] == [20, 10, 40, 30]
        assert annot["/Dest"][0].objgen == out.pages[1].obj.objgen


def test_a_link_beside_a_comment_takes_the_written_rectangle_and_quadrilateral(monkeypatch: pytest.MonkeyPatch) -> None:
    """The writer keeps the link (moved) and leaves the comment behind: the counts of annotations differ, the links
    still match, and /QuadPoints moves with /Rect."""
    import pikepdf

    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass

    def upright(pdf: bytes, *_args: object) -> bytes:
        document = pikepdf.open(io.BytesIO(_fake_ocrmypdf(pdf)))
        document.pages[0].obj["/Rotate"] = 0
        link = next(a for a in document.pages[0].obj["/Annots"] if str(a["/Subtype"]) == "/Link")
        link["/Rect"] = pikepdf.Array([20, 10, 40, 30])
        link["/QuadPoints"] = pikepdf.Array([20, 30, 40, 30, 20, 10, 40, 10])
        document.pages[0].obj["/Annots"] = pikepdf.Array([link])
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    source = pikepdf.open(io.BytesIO(scan_pdf([["first"], ["second"]], dpi=50)))
    note = source.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Text,
                                                   Rect=[1, 1, 5, 5], Contents=pikepdf.String("c")))
    link = source.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[10, 20, 30, 40], QuadPoints=[10, 40, 30, 40, 10, 20, 30, 20],
        Dest=pikepdf.Array([source.pages[1].obj, pikepdf.Name.Fit]),
    ))
    source.pages[0].obj["/Rotate"] = 90
    source.pages[0].obj["/Annots"] = pikepdf.Array([note, link])
    buffer = io.BytesIO()
    source.save(buffer)
    monkeypatch.setattr(pipeline, "write_text_layer", upright)
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]),))

    layered = pipeline._write_layer(buffer.getvalue(), result, [LayerPass("force", (1,))], OcrLimits(), 60.0, {2}, 2)

    with pikepdf.open(io.BytesIO(layered)) as out:
        by_type = {str(a["/Subtype"]): a for a in out.pages[0].obj["/Annots"]}
        assert [int(v) for v in by_type["/Link"]["/Rect"]] == [20, 10, 40, 30]
        assert [int(v) for v in by_type["/Link"]["/QuadPoints"]] == [20, 30, 40, 30, 20, 10, 40, 10]
        assert [int(v) for v in by_type["/Text"]["/Rect"]] == [1, 1, 5, 5]


def test_the_page_by_page_layer_writes_each_page_from_a_copy_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCRmyPDF refuses ``redo`` for a document with a form, whichever pages it is asked for: each page alone, from a
    copy that does not carry the form, gets its layer, and the original keeps its form."""
    import pikepdf

    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass, TextLayerError

    def refuses_forms(pdf: bytes, *_args: object) -> bytes:
        with pikepdf.open(io.BytesIO(pdf)) as document:
            if "/AcroForm" in document.Root:
                raise TextLayerError("OCRmyPDF exited with 2", reason="failed")
        return _fake_ocrmypdf(pdf)

    source = pikepdf.open(io.BytesIO(scan_pdf([["first"], ["second"]], dpi=50)))
    source.Root["/AcroForm"] = pikepdf.Dictionary(Fields=pikepdf.Array())
    buffer = io.BytesIO()
    source.save(buffer)
    monkeypatch.setattr(pipeline, "write_text_layer", refuses_forms)
    result = OcrResult(IDENTITY, (estimated_page(1, ["first"]), estimated_page(2, ["second"])))

    layered, failed = pipeline._layer_page_by_page(buffer.getvalue(), result, [LayerPass("redo", (1, 2))],
                                                   OcrLimits(), 60.0)

    assert failed == {} and layered is not None
    with pikepdf.open(io.BytesIO(layered)) as out:
        assert "/AcroForm" in out.Root


async def test_a_picture_first_makes_the_shared_ocr_slots_the_container_s_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pictures and documents share one set of slots: a picture that comes first makes it as many as the container
    holds, not the setting."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ocr_concurrency", lambda _setting: 1)

    async with pipeline._ocr_slot(2):
        assert pipeline._slots[asyncio.get_running_loop()].locked()


async def test_two_documents_do_not_both_count_on_the_same_free_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """1.5 GB free, no idle parse workers, two OCR slots: the first document is promised the memory its engine takes
    before that engine is resident, so the second, sampling the same 1.5 GB, is refused; once the first is done, the
    second is read."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [3 << 29])
    first_in, second_done = asyncio.Event(), asyncio.Event()

    async def first() -> bool:
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            admitted = await slot.admit()
            first_in.set()
            await second_done.wait()
            return admitted

    async def second() -> bool:
        await first_in.wait()
        try:
            async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
                return await slot.admit()
        finally:
            second_done.set()

    assert await asyncio.gather(first(), second()) == [True, False]
    async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as again:
        assert await again.admit()
    # Every promise went with its slot.
    assert all(slots.held_count() == 0 for slots in pipeline._job_slots.values() if slots is not None)


def _worker_process_admits(directory: str, free: int, ready, release, max_concurrent: int = 1, send_debt: bool = False) -> None:  # type: ignore[no-untyped-def]
    """Another process of the container: admits one document with ``free`` bytes free and holds it until told."""
    import asyncio as _asyncio

    from app.modules.ocr import pipeline, render
    from app.services.resource_governor import shared_slots

    pipeline._concurrency.clear()
    shared_slots.shared_slots_directory = lambda name: __import__("pathlib").Path(directory) / name  # type: ignore[assignment]
    render.memory_total = lambda: 4 << 30  # type: ignore[assignment]
    render.memory_headroom = lambda: free  # type: ignore[assignment]
    pipeline._parse_workers_resident = lambda: 0  # type: ignore[assignment]

    async def run() -> None:
        async with pipeline._document_slot(OcrLimits(max_concurrent=max_concurrent)) as slot:
            admitted = await slot.admit()
            ready.put((admitted, slot.debt) if send_debt else admitted)
            await _asyncio.get_running_loop().run_in_executor(None, release.wait)

    _asyncio.run(run())


async def test_a_document_in_another_process_holds_the_container_to_its_job_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Each process has its own semaphore and memory ledger. Two processes of one container, one OCR job allowed: the
    other process's admitted document keeps this one's out (even with memory free, which neither ledger can tie to the
    other), and this one is admitted once the other is done."""
    import multiprocessing

    from app.modules.ocr import pipeline
    from app.services.resource_governor import shared_slots

    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Queue(), ctx.Event()
    monkeypatch.setattr(shared_slots, "shared_slots_directory", lambda name: tmp_path / name)
    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [8 << 30], limit=8 << 30)
    other = ctx.Process(target=_worker_process_admits, args=(str(tmp_path), 8 << 30, ready, release))
    other.start()
    try:
        assert await asyncio.get_running_loop().run_in_executor(None, ready.get, True, 60) is True
        async with pipeline._document_slot(OcrLimits(max_concurrent=1)) as slot:
            assert not await slot.admit()
        release.set()
        other.join(30)
        async with pipeline._document_slot(OcrLimits(max_concurrent=1)) as slot:
            assert await slot.admit()
    finally:
        release.set()
        other.join(30)
        if other.is_alive():
            other.terminate()


async def test_a_document_in_another_process_holds_the_memory_it_was_promised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Two processes of one container, two OCR jobs allowed, 1.5 GiB free. The other process's document was promised
    1 GiB its engine does not hold yet: this one's engine would need the same memory, so it is not admitted (the
    job count alone allows it); once the other is done, it is."""
    import multiprocessing

    from app.modules.ocr import pipeline
    from app.services.resource_governor import shared_slots

    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Queue(), ctx.Event()
    monkeypatch.setattr(shared_slots, "shared_slots_directory", lambda name: tmp_path / name)
    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [1536 << 20])
    other = ctx.Process(target=_worker_process_admits, args=(str(tmp_path), 1536 << 20, ready, release, 2))
    other.start()
    try:
        assert await asyncio.get_running_loop().run_in_executor(None, ready.get, True, 60) is True
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            assert not await slot.admit()
        release.set()
        other.join(30)
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            assert await slot.admit()
    finally:
        release.set()
        other.join(30)
        if other.is_alive():
            other.terminate()


async def test_the_promise_of_a_process_that_died_is_gone_with_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The other process is killed while its document holds a promise: the kernel drops its slot's lock, and with it
    the promise, so this process's document is admitted on the same 1.5 GiB."""
    import multiprocessing

    from app.modules.ocr import pipeline
    from app.services.resource_governor import shared_slots

    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Queue(), ctx.Event()
    monkeypatch.setattr(shared_slots, "shared_slots_directory", lambda name: tmp_path / name)
    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [1536 << 20])
    other = ctx.Process(target=_worker_process_admits, args=(str(tmp_path), 1536 << 20, ready, release, 2))
    other.start()
    try:
        assert await asyncio.get_running_loop().run_in_executor(None, ready.get, True, 60) is True
        other.kill()
        other.join(30)
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            assert await slot.admit()
    finally:  # no release.set(): it would wait for the killed process to wake
        if other.is_alive():
            other.kill()
            other.join(30)


def _small_picture_on_a_big_page() -> bytes:
    """A 1000x1000 scan drawn in a one-inch square on an 8x10 inch page: 1 MP to the pre-flight, 80 MP to OCRmyPDF,
    which extrapolates the picture's resolution over the whole page."""
    import pikepdf

    pdf = pikepdf.new()
    image = pdf.make_stream(b"\xff" * 1_000_000, Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image, Width=1000,
                            Height=1000, ColorSpace=pikepdf.Name.DeviceGray, BitsPerComponent=8)
    page = pdf.add_blank_page(page_size=(576, 720))
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))
    page.Contents = pdf.make_stream(b"q 72 0 0 72 100 100 cm /Im0 Do Q")
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


async def test_a_page_ocrmypdf_skips_for_its_size_is_listed_not_read() -> None:
    """OCRmyPDF writes a valid PDF without a page it judges too big (``--skip-big``, by the picture's resolution over
    the whole page): the page has no layer, so it is named ``image_too_large`` and the record is partial, not counted
    as read. No page of the document got a layer, so it is skipped and keeps its own bytes, not a copy without text.
    Real OCRmyPDF, the replay plugin."""
    verdicts = [PageVerdict(1, "no_text", "no_text_layer")]
    pdf = _small_picture_on_a_big_page()
    outcome = await add_text_layer(pdf, FakeProvider(), OcrLimits(), LOG, verdicts=verdicts)

    assert (outcome.status, outcome.pages_read, outcome.skipped) == ("skipped", (), {1: "image_too_large"})
    assert outcome.content == pdf


def test_a_page_skipped_by_ocrmypdf_is_noted_through_the_copy_of_the_pages() -> None:
    """The same when only the pages to layer are copied (``subset``): the copy's page numbers map back to the
    document's. A leading page is left out of the copy, so the skipped page is page 2 of the copy and page 3 of the
    document: only a mapped number names it."""
    import pikepdf

    from app.modules.ocr import pipeline
    from app.modules.ocr.text_layer import LayerPass

    with pikepdf.open(io.BytesIO(scan_pdf([["left out"], ["first"]], dpi=50))) as source, \
            pikepdf.open(io.BytesIO(_small_picture_on_a_big_page())) as picture:
        source.pages.append(picture.pages[0])
        out = io.BytesIO()
        source.save(out)
    result = OcrResult(IDENTITY, (estimated_page(2, ["a"]), estimated_page(3, ["b"])))
    noted: set[int] = set()
    token = pipeline._unlayered.set(noted)
    try:
        pipeline._write_layer(out.getvalue(), result, [LayerPass("force", (2, 3))], OcrLimits(), 120.0, set(), 3,
                              subset=True)
    finally:
        pipeline._unlayered.reset(token)

    assert noted == {3}


async def _documents_in_turn(steps: list[object], max_concurrent: int = 3) -> list[bool]:
    """Runs documents, each in a task of its own (as the indexing service does), one step at a time: ``("admit",
    name)`` starts a document and waits for its admission, ``("loads", name)`` has its engine marked in memory (what
    the worker running its engine job does), ``("returns", name)`` ends that job (the worker frees its model),
    ``("end", name)`` ends it, and a callable is run between steps. Returns each
    document's admission, in order. A document that fails surfaces its error at once, and every document started is
    ended and drained whatever happens."""
    import contextvars

    from app.modules.ocr import pipeline

    loop = asyncio.get_running_loop()
    inboxes: dict[str, asyncio.Queue[str]] = {}
    acks: dict[str, asyncio.Event] = {}
    tasks: dict[str, asyncio.Task[None]] = {}
    results: list[bool] = []

    async def settled(name: str, event: asyncio.Event) -> None:
        waiting = loop.create_task(event.wait())
        await asyncio.wait({waiting, tasks[name]}, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        if tasks[name].done():
            tasks.pop(name).result()  # the document failed: its error, not a time-out

    try:
        for step in steps:
            if callable(step):
                step()
                continue
            what, name = step  # type: ignore[misc]
            if what == "admit":
                inboxes[name], acks[name] = asyncio.Queue(), asyncio.Event()

                async def document(inbox: asyncio.Queue[str] = inboxes[name], ack: asyncio.Event = acks[name]) -> None:
                    async with pipeline._document_slot(OcrLimits(max_concurrent=max_concurrent)) as slot:
                        results.append(await slot.admit())
                        ack.set()
                        while (command := await inbox.get()) != "end":
                            if command == "loads":
                                pipeline.engine_loaded()
                            elif command == "returns":
                                pipeline.engine_unloaded()
                            ack.set()

                tasks[name] = loop.create_task(document(), context=contextvars.Context())
                await settled(name, acks[name])
            elif what in ("loads", "returns"):
                acks[name].clear()
                inboxes[name].put_nowait(what)
                await settled(name, acks[name])
            else:
                inboxes[name].put_nowait("end")
                await tasks.pop(name)
    finally:
        for name in tasks:
            inboxes[name].put_nowait("end")
        drained = await asyncio.gather(*tasks.values(), return_exceptions=True)
        failed = [outcome for outcome in drained if isinstance(outcome, BaseException)]
        if failed and sys.exc_info()[1] is None:  # an error already on its way out is not hidden by these
            raise failed[0]
    return results


def _container(monkeypatch: pytest.MonkeyPatch, shared: bool) -> list[int]:
    """A 4 GiB container whose free memory the test sets (``free[0]``), with or without the container-wide slots."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    free = [2560 << 20]
    _memory(monkeypatch, free)
    if not shared:  # no private directory: each process counts its own
        from app.services.resource_governor import shared_slots

        monkeypatch.setattr(shared_slots, "shared_slots_directory", lambda _name: None)
    return free


def _set(free: list[int], mib: int) -> object:
    return lambda: free.__setitem__(0, mib << 20)


BOTH = pytest.mark.parametrize("shared", [True, False], ids=["container-wide slots", "this process only"])


@BOTH
async def test_an_engine_marked_loaded_is_not_owed_again(monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    """A is admitted at 2.5 GiB and its engine loads (1.5 GiB): it owes nothing more, so B is admitted on the 1.5 GiB.
    Owed again, 0.5 GiB would be left for B."""
    free = _container(monkeypatch, shared)

    assert await _documents_in_turn([("admit", "A"), ("loads", "A"), _set(free, 1536), ("admit", "B")]) == [True, True]


@BOTH
async def test_a_fall_no_engine_made_pays_no_debt(monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    """A is admitted at 2.5 GiB; another process takes 1 GiB before A's engine loads (1.5 GiB). A still owes its
    engine's 1 GiB, so B is refused."""
    free = _container(monkeypatch, shared)

    assert await _documents_in_turn([("admit", "A"), _set(free, 1536), ("admit", "B")]) == [True, False]


@BOTH
async def test_the_older_document_ends_after_its_engine_loaded(monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    """A and B are admitted at 2.5 GiB; A's engine loads (1.5 GiB) and A ends. B still owes 1 GiB, so C is refused."""
    free = _container(monkeypatch, shared)

    assert await _documents_in_turn([
        ("admit", "A"), ("admit", "B"), ("loads", "A"), _set(free, 1536), ("end", "A"), ("admit", "C"),
    ]) == [True, True, False]


@BOTH
async def test_the_newer_document_ends_after_its_engine_loaded(monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    """A and B are admitted at 2.5 GiB; B's engine loads (1.5 GiB) and B ends. A's engine has not loaded and still
    owes 1 GiB, so C is refused."""
    free = _container(monkeypatch, shared)

    assert await _documents_in_turn([
        ("admit", "A"), ("admit", "B"), ("loads", "B"), _set(free, 1536), ("end", "B"), ("admit", "C"),
    ]) == [True, True, False]


@BOTH
async def test_a_document_polling_meanwhile_changes_no_debt(monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    """A and B are admitted at 2.5 GiB; B's engine loads (1.5 GiB); P polls and is refused; B ends. A still owes
    1 GiB, so C is refused."""
    free = _container(monkeypatch, shared)

    assert await _documents_in_turn([
        ("admit", "A"), ("admit", "B"), ("loads", "B"), _set(free, 1536), ("admit", "P"), ("end", "P"), ("end", "B"),
        ("admit", "C"),
    ]) == [True, True, False, False]


@BOTH
async def test_an_engine_that_never_started_leaves_no_debt_behind(monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    """A and B are admitted at 2.5 GiB; B's engine loads (1.5 GiB); A ends without running one. B owes nothing and A is
    gone, so C is admitted on the 1.5 GiB."""
    free = _container(monkeypatch, shared)

    assert await _documents_in_turn([
        ("admit", "A"), ("admit", "B"), ("loads", "B"), _set(free, 1536), ("end", "A"), ("admit", "C"),
    ]) == [True, True, True]


@BOTH
async def test_an_engine_once_resident_is_not_owed_when_another_worker_frees_its_memory(
    monkeypatch: pytest.MonkeyPatch, shared: bool,
) -> None:
    """A's engine loads (1.5 GiB); B is admitted and its engine loads (0.5 GiB); A ends and its worker exits
    (1.5 GiB). B owes nothing, so C is admitted on the 1.5 GiB."""
    free = _container(monkeypatch, shared)

    assert await _documents_in_turn([
        ("admit", "A"), ("loads", "A"), _set(free, 1536), ("admit", "B"), ("loads", "B"), _set(free, 512),
        ("end", "A"), _set(free, 1536), ("admit", "C"),
    ]) == [True, True, True]


async def test_a_release_does_not_take_the_slots_mutex(monkeypatch: pytest.MonkeyPatch) -> None:
    """Giving a slot back takes no mutex: once A is admitted, any try at the mutex fails the test at once, and A still
    ends."""
    from app.modules.ocr import pipeline
    from app.services.resource_governor import shared_slots

    _container(monkeypatch, shared=True)
    real = shared_slots._try_lock

    def no_mutex() -> None:
        mutex = pipeline._job_slots[3]._mutex_fd  # type: ignore[union-attr]

        def guarded(fd: int) -> bool:
            assert fd != mutex, "a release took the slots' mutex"
            return real(fd)

        monkeypatch.setattr(shared_slots, "_try_lock", guarded)

    assert await _documents_in_turn([("admit", "A"), no_mutex, ("end", "A")]) == [True]


async def test_a_document_takes_a_job_slot_when_free_memory_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no reading of free memory, the container-wide job slot still bounds the documents read at once."""
    from app.modules.ocr import pipeline, render

    _container(monkeypatch, shared=True)
    monkeypatch.setattr(render, "memory_headroom", lambda: None)
    held: list[int] = []

    def count() -> None:
        held.append(pipeline._job_slots[3].held_count())  # type: ignore[union-attr]

    assert await _documents_in_turn([("admit", "A"), count]) == [True]
    assert held == [1]


def _engine_in_memory(loaded, done) -> None:  # type: ignore[no-untyped-def]
    from app.modules.ocr import pipeline

    pipeline.engine_loaded()
    loaded.put(True)
    done.wait(60)  # the job reads its pages


def _engine_loads_in_another_process(debt: object, loaded, done) -> None:  # type: ignore[no-untyped-def]
    """A parse worker running a document's engine job, in a process of its own: its engine is in memory until told."""
    from app.modules.ocr import pipeline

    pipeline.engine_job(debt, _engine_in_memory, loaded, done)  # type: ignore[arg-type]


async def test_a_worker_in_another_process_marks_the_document_s_engine_loaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Another indexing process's document owes 1 GiB, so this one, with 1.5 GiB free, is refused. The worker running
    that document's engine job marks it while the engine is in memory, by its slot and name: this document is then
    admitted, and refused again once that job has ended."""
    import multiprocessing

    from app.modules.ocr import pipeline
    from app.services.resource_governor import shared_slots

    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Queue(), ctx.Event()
    monkeypatch.setattr(shared_slots, "shared_slots_directory", lambda name: tmp_path / name)
    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [1536 << 20])
    other = ctx.Process(target=_worker_process_admits, args=(str(tmp_path), 2560 << 20, ready, release, 2, True))
    children = [other]
    other.start()
    try:
        admitted, debt = await asyncio.get_running_loop().run_in_executor(None, ready.get, True, 60)
        assert admitted is True
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            assert not await slot.admit()
        loaded, done = ctx.Queue(), ctx.Event()
        worker = ctx.Process(target=_engine_loads_in_another_process, args=(debt, loaded, done))
        children.append(worker)
        worker.start()
        assert await asyncio.get_running_loop().run_in_executor(None, loaded.get, True, 60) is True
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            assert await slot.admit()
        done.set()
        await asyncio.get_running_loop().run_in_executor(None, worker.join, 60)
        assert worker.exitcode == 0
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:  # the job ended: owed again
            assert not await slot.admit()
    finally:
        release.set()
        for child in children:
            child.join(30)
            if child.is_alive():
                child.terminate()
                child.join(30)


def test_every_engine_job_marks_its_own_document_while_its_engine_is_in_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker builds the engine for each job: each document's job marks that document, and only that one, as soon
    as its engine is there, and the mark goes when the job ends and the worker frees the model."""
    from app.modules.ocr import onnxtr_backend, pipeline

    first, second, untouched = [1.0, OCR_GIB, 0, 0, 0], [2.0, OCR_GIB, 0, 0, 0], [3.0, OCR_GIB, 0, 0, 0]
    during: list[tuple[int, int, int]] = []
    monkeypatch.setattr(onnxtr_backend, "_predictor", lambda *_a: object())

    def pages(*_a: object) -> object:  # the engine reads its pages: its job's document is marked meanwhile
        during.append((int(first[3]), int(second[3]), int(untouched[3])))
        return iter(())

    monkeypatch.setattr(onnxtr_backend, "page_images", pages)

    for debt in (first, second):
        pipeline.engine_job(debt, onnxtr_backend.onnxtr_pages, scan_pdf(dpi=50), [1], OcrLimits(), 30.0)

    assert during == [(1, 0, 0), (0, 1, 0)]  # marked inside the job, while the engine is held
    assert (first[3], second[3], untouched[3]) == (0, 0, 0)


def test_two_engine_jobs_running_at_once_mark_their_own_documents() -> None:
    """Two engine jobs in executor threads of one process (no parse workers): B's job starts while A's engine loads,
    and A's mark goes to A, not to B."""
    import threading

    from app.modules.ocr import pipeline

    a, b = [1.0, OCR_GIB, 0, 0, 0], [2.0, OCR_GIB, 0, 0, 0]
    b_started, a_marked, seen = threading.Event(), threading.Event(), []

    def job_a() -> None:
        b_started.wait(10)
        pipeline.engine_loaded()
        seen.append((int(a[3]), int(b[3])))
        a_marked.set()

    def job_b() -> None:
        b_started.set()
        a_marked.wait(10)

    threads = [threading.Thread(target=pipeline.engine_job, args=(a, job_a)),
               threading.Thread(target=pipeline.engine_job, args=(b, job_b))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert seen == [(1, 0)]


OCR_GIB = 1 << 30


def _slot_waiters(pipeline: object) -> int:
    """How many documents wait for this event loop's OCR slot."""
    slot = pipeline._slots.get(asyncio.get_running_loop())  # type: ignore[attr-defined]
    return len(slot._waiters or ()) if slot is not None else 0


async def test_a_document_that_fails_as_it_ends_fails_the_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    """A document left for the driver to end, whose release raises, fails the test rather than passing it."""
    from app.services.resource_governor.shared_slots import SlotHold

    _container(monkeypatch, shared=True)

    def broken(self: SlotHold) -> None:
        raise RuntimeError("release failed")

    monkeypatch.setattr(SlotHold, "release", broken)

    with pytest.raises(RuntimeError, match="release failed"):
        await _documents_in_turn([("admit", "A")])


@BOTH
async def test_a_document_owes_again_once_its_engine_job_ends(monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    """A's engine loads (1.5 GiB) and its job ends: the worker frees the model (2.5 GiB) and A owes 1 GiB again, for
    its next engine job. B is admitted on 2.5 GiB less A's 1 GiB; C, which would need A's memory too, is refused."""
    free = _container(monkeypatch, shared)

    assert await _documents_in_turn([
        ("admit", "A"), ("loads", "A"), _set(free, 1536), ("returns", "A"), _set(free, 2560), ("admit", "B"),
        ("admit", "C"),
    ]) == [True, True, False]


async def test_admission_reads_free_memory_with_the_debts_under_the_slots_mutex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Free memory and the idle parse-worker memory are read under the mutex the charges are read under, so a worker
    marking an engine in memory cannot fall between the readings."""
    from app.modules.ocr import pipeline, render
    from app.services.resource_governor.shared_slots import SharedSlots

    _container(monkeypatch, shared=True)
    probes: list[SharedSlots] = []
    reads: list[bool | None] = []

    def headroom() -> int:
        slots = pipeline._job_slots.get(3)
        busy = None
        if slots is not None:
            if not probes:
                probes.append(SharedSlots(slots.directory, 3))
            try:
                probes[0].held_count(budget=0)
                busy = False
            except TimeoutError:
                busy = True
        reads.append(busy)
        return 2560 << 20

    idle_reads: list[bool | None] = []

    def idle() -> int:
        headroom()
        idle_reads.append(reads.pop())
        return 0

    monkeypatch.setattr(render, "memory_headroom", headroom)
    monkeypatch.setattr(pipeline, "_parse_workers_resident", idle)
    try:
        assert await _documents_in_turn([("admit", "A"), ("admit", "B")]) == [True, True]
    finally:
        for probe in probes:
            probe.close()

    assert reads and idle_reads and all(reads) and all(idle_reads)  # the first admission's too


async def test_a_document_keeps_the_idle_worker_memory_it_counted_while_its_engine_job_waits_for_a_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0.3 GiB free and 1.2 GiB in idle parse workers: A is admitted on them and sends its engine job, which has not
    reached a worker yet. Those workers are still idle and A still counts on them, so B is refused."""
    from app.modules.ocr import pipeline
    from app.modules.ocr.cpu_chain import CpuOcrProvider
    from app.modules.parsers import parse_pool

    _container(monkeypatch, shared=True)[0] = 300 << 20
    monkeypatch.setattr(pipeline, "_parse_workers_resident", lambda: 1200 << 20)
    sent, go = asyncio.Event(), asyncio.Event()

    async def submit(*_a: object, **_k: object) -> object:
        sent.set()
        await go.wait()  # queued for a worker
        return OcrResult(IDENTITY, ())

    monkeypatch.setattr(parse_pool, "submit", submit)
    provider = CpuOcrProvider(OcrLimits())

    async def a() -> None:
        async with pipeline._document_slot(OcrLimits(max_concurrent=3)) as slot:
            assert await slot.admit()
            await provider._run(lambda *_a: None, b"%PDF", [1], 30.0)

    first = asyncio.get_running_loop().create_task(a(), context=__import__("contextvars").Context())
    try:
        waiting = asyncio.get_running_loop().create_task(sent.wait())
        await asyncio.wait({waiting, first}, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        if first.done():
            first.result()  # A failed before its job was queued: its error, not a time-out
        assert await _documents_in_turn([("admit", "B")]) == [False]
    finally:
        go.set()
        await first


@pytest.mark.parametrize("readable", [True, False], ids=["free memory known", "free memory unknown"])
async def test_a_proc_that_cannot_be_listed_counts_no_idle_worker(monkeypatch: pytest.MonkeyPatch, readable: bool) -> None:
    """``/proc`` cannot be listed: no idle worker is counted. With free memory known (0.5 GiB) the document is refused
    as it would be with none idle; with it unknown, a free job slot admits it."""
    from app.modules.ocr import pipeline, render

    _container(monkeypatch, shared=True)
    monkeypatch.setattr(render, "memory_headroom", lambda: (512 << 20) if readable else None)

    def unlistable() -> int:
        raise PermissionError("/proc")

    monkeypatch.setattr(pipeline, "_parse_workers_resident", unlistable)

    assert await _documents_in_turn([("admit", "A")]) == [not readable]


async def test_an_engine_lease_that_cannot_be_taken_leaves_the_charge_owed_and_the_ocr_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The engine's lease file cannot be opened: the engine job still returns its pages, the failure is logged
    without page data, and the document still owes, so a second document on the same 1.5 GiB is refused."""
    import contextvars

    from app.modules.ocr import pipeline

    free = _container(monkeypatch, shared=True)
    free[0] = 1536 << 20
    monkeypatch.setattr(pipeline, "_lease_path", lambda *_a: "/nonexistent-ocr-lease-dir/lease")
    seen: list[bool] = []

    async def run() -> object:
        async with pipeline._document_slot(OcrLimits(max_concurrent=3)) as slot:
            assert await slot.admit()

            def job() -> str:
                with pipeline.engine_in_memory():
                    return "pages"

            result = pipeline.engine_job(slot.debt, job)
            seen.extend(await _documents_in_turn([("admit", "B")]))
            return result

    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.pipeline"):
        assert await asyncio.get_running_loop().create_task(run(), context=contextvars.Context()) == "pages"
    line = logged_line(caplog.records, logging.WARNING, "ocr.engine_lease_failed")
    assert line.error_class in ("FileNotFoundError", "OSError")  # type: ignore[attr-defined]
    assert seen == [False]


@BOTH
async def test_a_document_owes_again_before_its_engine_s_model_is_freed(
    monkeypatch: pytest.MonkeyPatch, shared: bool,
) -> None:
    """The engine job's model is freed when the job's function returns: by then its document must owe again, or an
    admission would see the model's memory freed and the charge still paid. The model records its document's mark as
    it is freed."""
    import contextvars

    from app.modules.ocr import onnxtr_backend, pipeline

    _container(monkeypatch, shared)
    at_free: list[int] = []

    def mark_of(debt: object) -> int:
        if isinstance(debt, list):
            return int(debt[3])
        return int(pipeline._leased(pipeline._lease_path(debt.directory, debt.index, debt.made)))  # type: ignore[attr-defined]

    class Model:
        def __init__(self, debt: object) -> None:
            self.debt = debt

        def __del__(self) -> None:
            at_free.append(mark_of(self.debt))

    async def document() -> None:
        async with pipeline._document_slot(OcrLimits(max_concurrent=3)) as slot:
            assert await slot.admit()
            monkeypatch.setattr(onnxtr_backend, "_predictor", lambda *_a: Model(slot.debt))
            monkeypatch.setattr(onnxtr_backend, "page_images", lambda *_a: iter(()))
            pipeline.engine_job(slot.debt, onnxtr_backend.onnxtr_pages, scan_pdf(dpi=50), [1], OcrLimits(), 30.0)

    await asyncio.get_running_loop().create_task(document(), context=contextvars.Context())

    assert at_free == [0]


async def test_the_lease_of_a_worker_that_dies_with_its_engine_in_memory_is_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Another process's worker holds its document's lease (engine in memory), so this document is admitted on
    1.5 GiB. The worker is killed: no write marks the charge owed again, the lock goes with the process, and this
    document is refused."""
    import multiprocessing

    from app.modules.ocr import pipeline
    from app.services.resource_governor import shared_slots

    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Queue(), ctx.Event()
    monkeypatch.setattr(shared_slots, "shared_slots_directory", lambda name: tmp_path / name)
    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [1536 << 20])
    other = ctx.Process(target=_worker_process_admits, args=(str(tmp_path), 2560 << 20, ready, release, 2, True))
    children = [other]
    other.start()
    try:
        admitted, debt = await asyncio.get_running_loop().run_in_executor(None, ready.get, True, 60)
        assert admitted is True
        loaded, done = ctx.Queue(), ctx.Event()
        worker = ctx.Process(target=_engine_loads_in_another_process, args=(debt, loaded, done))
        children.append(worker)
        worker.start()
        assert await asyncio.get_running_loop().run_in_executor(None, loaded.get, True, 60) is True
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            assert await slot.admit()
        worker.kill()
        await asyncio.get_running_loop().run_in_executor(None, worker.join, 60)
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            assert not await slot.admit()
    finally:
        release.set()
        for child in children:
            child.join(30)
            if child.is_alive():
                child.kill()
                child.join(30)


def test_a_probe_never_keeps_a_worker_from_its_lease(tmp_path: Path) -> None:
    """A probe holds the lease file's lock shared, briefly, while a worker takes it: the worker waits for it and takes
    the lease; it never fails for the probe."""
    import fcntl
    import os
    import threading

    from app.modules.ocr import pipeline

    debt = pipeline.NoteRef(str(tmp_path), 1, 0, 1.0)
    path = pipeline._lease_path(debt.directory, debt.index, debt.made)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    probe = os.open(path, os.O_RDONLY)
    fcntl.flock(probe, fcntl.LOCK_SH)
    taken: list[int | None] = []
    worker = threading.Thread(target=lambda: taken.append(pipeline._take_lease(debt)))
    worker.start()
    worker.join(0.2)
    assert worker.is_alive()  # waiting out the probe, not failed
    fcntl.flock(probe, fcntl.LOCK_UN)
    os.close(probe)
    worker.join(10)
    assert taken and taken[0] is not None and pipeline._leased(path)
    os.close(taken[0])
    assert not pipeline._leased(path)


async def test_a_cancelled_document_keeps_its_job_slot_until_its_engine_thread_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With engine jobs in executor threads (no parse workers), a document cancelled while its engine reads gives its
    container-wide slot back only once that thread has stopped."""
    import contextvars
    import threading

    from app.modules.ocr import pipeline

    _container(monkeypatch, shared=True)
    reading, finish = threading.Event(), threading.Event()

    def engine() -> None:
        reading.set()
        finish.wait(30)

    async def document() -> None:
        async with pipeline._document_slot(OcrLimits(max_concurrent=3)) as slot:
            assert await slot.admit()
            await asyncio.get_running_loop().run_in_executor(None, pipeline.engine_job, slot.debt, engine)

    task = asyncio.get_running_loop().create_task(document(), context=contextvars.Context())
    await asyncio.get_running_loop().run_in_executor(None, reading.wait, 10)
    task.cancel()
    await asyncio.sleep(0)
    try:
        assert await until(lambda: True)  # the cancellation reaches the slot's cleanup
        assert pipeline._job_slots[3].held_count() == 1  # type: ignore[union-attr]
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pipeline._job_slots[3].held_count() == 0  # type: ignore[union-attr]


def test_another_process_s_idle_worker_credit_is_not_taken_from_this_one_s() -> None:
    """Free-memory debts are the container's; the idle-worker memory a document counts on is its own process's, so a
    document in another process counts on its workers, not on these."""
    import os

    from app.modules.ocr import pipeline

    mine, theirs = [1.0, 600, 424, 0, os.getpid()], [2.0, 600, 424, 0, os.getpid() + 1]

    assert pipeline._open_charge([mine, theirs]) == (1200, 424)


async def test_a_slot_store_that_cannot_be_written_refuses_the_document_and_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from app.services.resource_governor.shared_slots import SharedSlots

    _container(monkeypatch, shared=True)

    def broken(self: SharedSlots, limit: int, note_for: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(SharedSlots, "try_acquire_noted", broken)
    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.pipeline"):
        assert await _documents_in_turn([("admit", "A")]) == [False]
    line = logged_line(caplog.records, logging.WARNING, "ocr.job_slot_unreadable")
    assert line.error_class == "OSError"  # type: ignore[attr-defined]


async def test_a_refusal_with_every_job_slot_held_measures_no_memory(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Every container-wide job slot is held by other processes' documents: the refusal says so, without memory
    figures it never measured."""
    from app.services.resource_governor.shared_slots import SharedSlots

    _container(monkeypatch, shared=True)
    monkeypatch.setattr(SharedSlots, "try_acquire_noted", lambda *_a: None)
    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.pipeline"):
        assert await _documents_in_turn([("admit", "A")]) == [False]
    logged_line(caplog.records, logging.WARNING, "ocr.job_slots_full")
    assert_event_absent(caplog.records, "ocr.not_enough_memory")


async def test_a_document_no_page_of_which_got_a_layer_keeps_its_own_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every requested page was skipped by OCRmyPDF (its write reports none layered): the outcome is skipped with the
    original bytes and the pages' reasons, so no viewing copy without text is saved."""
    from app.modules.ocr import pipeline, text_layer

    def writes_no_layer(pdf: bytes, *_args: object) -> bytes:
        wrote = text_layer.layered_pages.get()
        if wrote is not None:
            wrote.add(0)  # the writer reports which pages it layered: none
        return pdf + b"%copy"

    monkeypatch.setattr(pipeline, "write_text_layer", writes_no_layer)
    pdf = scan_pdf([["a"]], dpi=50)

    outcome = await add_text_layer(pdf, FakeProvider(), OcrLimits(), LOG,
                                   verdicts=[PageVerdict(1, "no_text", "no_text_layer")])

    assert (outcome.status, outcome.pages_read, outcome.content) == ("skipped", (), pdf)
    assert outcome.skipped == {1: "image_too_large"}

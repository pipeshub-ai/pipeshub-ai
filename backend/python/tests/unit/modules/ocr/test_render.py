"""Every pdfium touch of the OCR path runs in the pdfium process, within one memory budget: a page that passes it
ends that process only, and is named; the caller and the other pages are untouched. The budget is the container's
free memory, read before each page (stood in for here), and never more than the ceiling."""

from __future__ import annotations

import asyncio
import io
import json
import math
import mmap
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY

import pytest

from app.modules.ocr import render
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.render import (
    IMAGE_TOO_LARGE,
    MEMORY_LIMIT,
    RenderRefused,
    page_images,
)
from tests.support.eventually import until
from tests.unit.modules.ocr.samples import (
    _gray_image,
    _pdf,
    _stream,
    hidden_image_pdf,
    scan_pdf,
    with_page_between,
)

ROOT = Path(__file__).resolve().parents[4]
MIB = 1 << 20
# A small ceiling, so a bomb of a few hundred MB passes it: a soft mask decodes to 1 byte a pixel (256 MB here).
TIGHT = OcrLimits(render_memory_mb=128)
SIDE = 16_000
JPX_SIDE = 8_000  # 5 bytes a sample decoded: 320 MB

# Tests that read /proc (a process's CPU time, resident memory) or need the address-space limit, which the pdfium
# process sets only where /proc is (macOS has neither).
LINUX_ONLY = pytest.mark.skipif(not Path("/proc/self/statm").exists(), reason="needs Linux /proc and RLIMIT_AS")


@pytest.fixture(autouse=True)
def plenty_of_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """The container's free memory, stood in for: ample unless a test says otherwise."""
    monkeypatch.setattr(render, "memory_headroom", lambda: 64 << 30)


def _rendered(pdf: bytes, pages: list[int], limits: OcrLimits = TIGHT, deadline_s: float = 120.0) -> list[object]:
    return [image.reason if isinstance(image, RenderRefused) else image if image is None else "image"
            for _number, image, _dpi in page_images(pdf, pages, limits, deadline_s)]


def test_a_bomb_page_ends_only_its_render_and_the_pages_around_it_are_rendered() -> None:
    pdf = with_page_between(scan_pdf([["first"], ["third"]], dpi=150), hidden_image_pdf("smask", SIDE, real=True))

    assert _rendered(pdf, [1, 2, 3]) == ["image", IMAGE_TOO_LARGE, "image"]


def test_the_pixels_are_the_ones_pdfium_renders_in_process() -> None:
    """Local OCR reads the same pixels as before."""
    import pypdfium2

    from app.modules.ocr.render import image_dpi, render_scale

    pdf = scan_pdf(dpi=200)
    [(_, image, dpi)] = list(page_images(pdf, [1], OcrLimits(), 60.0))
    [(_, gray, _)] = list(page_images(pdf, [1], OcrLimits(), 60.0, grayscale=True))

    page = pypdfium2.PdfDocument(pdf)[0]
    scale = render_scale(*page.get_size(), OcrLimits().max_ocr_mpixels, image_dpi(page))
    bitmap = page.render(scale=scale)
    assert image.tobytes() == bitmap.to_pil().convert("RGB").tobytes()
    assert gray.tobytes() == page.render(scale=scale, grayscale=True).to_pil().tobytes()
    assert dpi == round(scale * 72)


def test_rows_padded_past_their_pixels_are_read_by_their_stride() -> None:
    """pdfium may pad a bitmap's rows (its stride); the padding is not pixels."""
    rows = [bytes([10 * y + x for x in range(9)]) + b"\xee\xee\xee" for y in range(2)]  # 3 RGB pixels + 3 padding

    image = render._image({"mode": "RGB", "width": 3, "height": 2, "stride": 12}, b"".join(rows), grayscale=False)

    assert image.tobytes() == rows[0][:9] + rows[1][:9]


# Constructions that took 0.4-3.5 GB to render behind a 100 x 100 dictionary. Each is refused before it renders
# (its decode estimated from the PDF's objects), with no pre-flight.
@pytest.mark.parametrize("kind", [
    "smask", "form_smask", "annot_smask", "annot_states", "pattern_smask", "type3_smask", "smask_jpx", "jp2_box_far",
    "jp2_fake_siz", "jpx", "jpx_filter_chain", "smask_jpx_chain", "extg_smask_group",
])
def test_every_hidden_image_construction_is_refused_before_it_renders(kind: str) -> None:
    side = JPX_SIDE if "jp" in kind else SIDE
    started = time.monotonic()

    assert _rendered(hidden_image_pdf(kind, side, real=True), [1]) == [IMAGE_TOO_LARGE]
    # wall-clock-ok: decoding these takes seconds and hundreds of MB; a backstop, not a speed bound
    assert time.monotonic() - started < 30.0


# Decoded when the page loads, where no estimate sees them: the address-space limit stops each (pdfium aborts).
@LINUX_ONLY
@pytest.mark.parametrize("kind", ["content_bomb", "inline_huge", "icc_bomb"])
def test_a_page_that_inflates_when_it_loads_is_refused(kind: str) -> None:
    pdf = with_page_between(scan_pdf([["first"], ["third"]], dpi=100), hidden_image_pdf(kind, SIDE, real=True))

    assert _rendered(pdf, [1, 2, 3]) == ["image", IMAGE_TOO_LARGE, "image"]


@LINUX_ONLY
def test_the_address_space_limit_alone_stops_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resident-memory poll is only a backstop: off, the page is still stopped, by the address-space limit."""
    monkeypatch.setattr(render, "_POLL_SLACK", 1 << 50)

    assert _rendered(hidden_image_pdf("content_bomb", SIDE, real=True), [1]) == [IMAGE_TOO_LARGE]


@LINUX_ONLY
def test_the_resident_memory_poll_alone_stops_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(render, "ADDRESS_SPACE_SLACK", 1 << 40)

    assert _rendered(hidden_image_pdf("content_bomb", SIDE, real=True), [1]) == [IMAGE_TOO_LARGE]


def test_a_large_document_does_not_count_against_its_pages_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pdfium process holds the whole file (here 160 MB); a page is held to what it adds, not to that."""
    pdf = scan_pdf(dpi=100)
    pad = b"%" + os.urandom(80 * MIB).hex().encode()[: 160 * MIB] + b"\n"
    pdf = pdf.replace(b"\nxref", b"\n" + pad + b"xref", 1)
    monkeypatch.setattr(render, "memory_headroom", lambda: render.RESERVE_BYTES + 96 * MIB)

    assert _rendered(pdf, [1], OcrLimits(render_memory_mb=96)) == ["image"]


def test_a_page_that_aborts_pdfium_is_refused_and_the_others_are_rendered() -> None:
    """A JPEG 2000 stencil mask makes this pdfium abort (a library bug, not memory): only that page is lost."""
    pdf = with_page_between(scan_pdf([["first"], ["third"]], dpi=100), hidden_image_pdf("mask_jpx", 300, real=True))

    assert _rendered(pdf, [1, 2, 3], OcrLimits()) == ["image", IMAGE_TOO_LARGE, "image"]


@pytest.mark.parametrize(("kind", "pages"), [("kids_junk_first", 2), ("kids_dup_innocent", 3)])
def test_a_bomb_behind_a_page_tree_the_readers_number_differently_refuses_every_page(kind: str, pages: int) -> None:
    """The documented rule (as in the pre-flight): no page can be matched to its objects, so each is charged the
    most any page holds; pdfium would drop an image it cannot allocate without a word."""
    pdf = hidden_image_pdf(kind, SIDE, real=True)

    assert _rendered(pdf, list(range(1, pages + 1))) == [IMAGE_TOO_LARGE] * pages


def test_a_page_under_the_budget_is_rendered() -> None:
    assert _rendered(hidden_image_pdf("smask", 2_000, real=True), [1]) == ["image"]


def test_a_legal_colour_jpeg_2000_scan_is_rendered_when_the_memory_is_there() -> None:
    """An A4 RGB JPEG 2000 at 600 dpi (34.8 MP) takes about 0.55 GB to render: read, under the default ceiling."""
    assert _rendered(hidden_image_pdf("jpx_scan", 4_960, real=True), [1], OcrLimits()) == ["image"]


def test_a_jpeg_2000_drawn_at_half_its_size_is_estimated_at_a_quarter() -> None:
    """pdfium decodes it one resolution level lower: a 49 MP RGB scan at 715 dpi rendered to 300 dpi takes 0.23 GB.
    Counted whole (0.77 GB), it would be refused under a 512 MB ceiling."""
    assert _rendered(hidden_image_pdf("jpx_scan", 7_000, real=True), [1], OcrLimits(render_memory_mb=512)) == ["image"]


def test_a_progressive_jpeg_is_estimated_at_its_buffered_cost() -> None:
    """libjpeg keeps every coefficient of a progressive JPEG while it decodes: counted at one byte a sample, a 44 MP
    RGB page took 1.8 times its estimate, and pdfium drew it black when the budget fell in between."""
    from app.modules.ocr.preflight import HiddenPixels

    pdf = hidden_image_pdf("dct_progressive", 2_000, real=True)
    decoded, jpx = HiddenPixels(pdf, 1).decoded_bytes(0)  # type: ignore[misc]

    assert (decoded, jpx) == (2_000 * 2_828 * 3 * 3, 0)  # three 4:4:4 components, 3 bytes a coefficient sample


@pytest.mark.parametrize("kind", ["pattern_progressive", "smaskgroup_progressive"])
def test_a_progressive_jpeg_drawn_in_a_pattern_or_soft_mask_group_is_counted_whole(kind: str) -> None:
    """A plain picture in a pattern cell renders within the raster, but a progressive JPEG is decoded whole wherever
    it is drawn: uncounted, its page came back without it, and without a word, under a budget it did not fit."""
    from app.modules.ocr.preflight import HiddenPixels

    decoded, _jpx = HiddenPixels(hidden_image_pdf(kind, 8_000), 1).decoded_bytes(0)  # type: ignore[misc]

    assert decoded >= 8_000 * 8_000 * 3  # one component, 3 bytes a coefficient sample


class _NoCosts:
    """The pre-flight's count, stood in for: nothing hidden on the page."""

    def decoded_bytes(self, _index: int) -> tuple[int, int]:
        return 0, 0


def _job(**extra: object) -> dict[str, object]:
    return {"ceiling": 1 << 30, "budget": 1 << 30, "address_space": 1 << 30, "max_ocr_mpixels": 9.0,
            "grayscale": True, **extra}


def _suspect_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pdfium process answers every rendered page or crop as suspect (its peak came near the limit)."""
    original = render.PdfiumProcess.receive

    def receive(self: render.PdfiumProcess, **_: object) -> tuple[dict[str, object], bytes | None]:
        header, data = original(self)
        if "dpi" in header or "crops" in header:
            return {"suspect": True, "estimate": header["estimate"]}, None
        return header, data

    monkeypatch.setattr(render.PdfiumProcess, "receive", receive)


def test_a_render_whose_peak_came_near_its_limit_is_answered_suspect(monkeypatch: pytest.MonkeyPatch) -> None:
    """pdfium draws a page without an image it could not allocate and says nothing. Which page and budget make it do
    that depends on the pdfium build, so the peak is stood in for: the page's raster is never sent."""
    import pypdfium2

    monkeypatch.setattr(render, "_suspect", lambda *_a, **_k: "near_limit")
    document = pypdfium2.PdfDocument(scan_pdf([["first"]], dpi=100))

    assert render._render(document, 1, _job(), _NoCosts()) == ({"suspect": True, "estimate": ANY}, None)


def test_a_raster_that_may_have_hit_the_limit_is_never_handed_to_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """A suspect page is tried once more with the engine idle; at the full budget it is refused, never passed on as an
    image."""
    _suspect_replies(monkeypatch)
    pdf = scan_pdf([["first"], ["second"]], dpi=100)

    assert _rendered(pdf, [1, 2], OcrLimits()) == [IMAGE_TOO_LARGE, IMAGE_TOO_LARGE]


def test_a_page_whose_picture_is_black_is_read_as_black() -> None:
    """All black far below the limit is drawn again with no address-space limit (the poll still holds the budget):
    a picture that is black stays black, and is kept; it is not refused for a memory it never needed."""
    pdf = with_page_between(scan_pdf([["first"]], dpi=100), hidden_image_pdf("black_scan", 1_000, real=True))

    assert _rendered(pdf, [1, 2], OcrLimits()) == ["image", "image"]


def test_a_render_whose_peak_came_near_its_limit_is_suspect(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other sign of a refused allocation: the render's resident peak reached the limit's margin. Read from fixed
    readings of /proc/self/status: the real peak is the whole worker's, which every other test's memory moves."""
    from PIL import Image

    blank = render._image({"mode": "L", "width": 2, "height": 1, "stride": 2}, b"\xff\xff", grayscale=True)
    start, allowance = 512 * MIB, 96 * MIB + render._SUSPECT_MARGIN
    readings = {"VmHWM": start + 96 * MIB}
    monkeypatch.setattr(render, "_status_kb", lambda key: readings[key])

    assert render._suspect(_Bitmap(blank), start, allowance, has_images=False) == "near_limit"
    readings["VmHWM"] = start + 96 * MIB - 1  # one byte short of the margin
    assert render._suspect(_Bitmap(blank), start, allowance, has_images=False) is None
    assert render._suspect(_Bitmap(blank), start, 1 << 30, has_images=True) is None
    assert render._suspect(_Bitmap(Image.new("RGB", (4, 4))), start, 1 << 30, has_images=True) == "black"


@LINUX_ONLY
def test_the_peak_is_reset_to_the_memory_held_now() -> None:
    """`_peak_reset` lowers the resident peak to the memory held now, so a render's peak is its own. Memory others free
    meanwhile only lowers the peak further: the check cannot fail for it."""
    try:
        with open("/proc/self/clear_refs", "w") as refs:
            refs.write("5")
    except OSError as exc:  # a read-only /proc (some sandboxes): the reset cannot happen here, whatever the code does
        pytest.skip(f"/proc/self/clear_refs is not writable here ({type(exc).__name__})")
    # a mapping of its own, not malloc: malloc may serve 128 MiB from heap memory an earlier test freed, and that stays resident after it
    held = mmap.mmap(-1, 128 * MIB)
    held[:: 4096] = b"x" * len(held[:: 4096])  # touched: resident
    held.close()  # unmapped: back to the system at once
    before = render._status_kb("VmHWM")
    render._peak_reset()
    assert render._status_kb("VmHWM") < before - 64 * MIB


class _Bitmap:
    def __init__(self, image: object) -> None:
        self._image = image

    def to_pil(self) -> object:
        return self._image


def test_the_worker_gives_back_freed_memory_before_it_gives_up_on_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the engine idle, memory the engine freed may still sit in its heap: it is given back first, and the
    page rendered if it then fits."""
    from app.utils import memory_release

    trimmed: list[bool] = []
    monkeypatch.setattr(memory_release, "release_freed_memory", lambda: trimmed.append(True))
    monkeypatch.setattr(render, "memory_headroom",
                        lambda: render.RESERVE_BYTES + (512 * MIB if trimmed else 16 * MIB))

    assert _rendered(scan_pdf([["a"]], dpi=100), [1], OcrLimits()) == ["image"]
    assert trimmed


def test_a_page_whose_estimate_passes_the_ceiling_is_refused_without_rendering(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    original = render.PdfiumProcess.receive

    def receive(self: render.PdfiumProcess, **_: object) -> tuple[dict[str, object], bytes | None]:
        reply = original(self)
        sent.append("pixels" if reply[1] else str(reply[0].get("refused")))
        return reply

    monkeypatch.setattr(render.PdfiumProcess, "receive", receive)

    assert _rendered(hidden_image_pdf("jpx_scan", 4_960, real=True), [1], OcrLimits(render_memory_mb=256)) == [
        IMAGE_TOO_LARGE]
    assert sent == [IMAGE_TOO_LARGE]


def _budgets(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """(page, budget) of each render job sent."""
    sent: list[tuple[int, int]] = []
    original = render.PdfiumProcess.send

    def send(self: render.PdfiumProcess, job: dict[str, object], budget: int, **kw: object) -> None:
        if job.get("job") == "render":
            sent.append((int(job["page"]), budget))  # type: ignore[arg-type]
        original(self, job, budget, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(render.PdfiumProcess, "send", send)
    return sent


def test_with_memory_to_spare_the_next_page_renders_while_this_one_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The overlap costs nothing when memory is ample: each page is sent once, the next one ahead."""
    sent = _budgets(monkeypatch)

    assert _rendered(scan_pdf([["a"], ["b"], ["c"]], dpi=100), [1, 2, 3], OcrLimits()) == ["image"] * 3
    assert [page for page, _ in sent] == [1, 2, 3]


def test_a_page_that_fits_only_with_the_engine_idle_waits_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Free memory for the page, but not for it and an engine's read together: it is not rendered ahead; it is
    rendered once the page before has been read."""
    sent = _budgets(monkeypatch)
    replies: list[dict[str, object]] = []
    original = render.PdfiumProcess.receive

    def receive(self: render.PdfiumProcess, **_: object) -> tuple[dict[str, object], bytes | None]:
        reply = original(self)
        replies.append({k: v for k, v in reply[0].items() if k in ("deferred", "refused", "dpi")})
        return reply

    monkeypatch.setattr(render.PdfiumProcess, "receive", receive)
    free = render.RESERVE_BYTES + render.ENGINE_READ_BYTES // 2 + 512 * MIB
    monkeypatch.setattr(render, "memory_headroom", lambda: free)
    pdf = with_page_between(scan_pdf([["first"]], dpi=100), hidden_image_pdf("jpx_scan", 4_960, real=True))

    assert _rendered(pdf, [1, 2], OcrLimits()) == ["image", "image"]
    busy, idle = render.memory_budget(OcrLimits().render_memory_mb * MIB, busy=True), 512 * MIB + render.ENGINE_READ_BYTES // 2
    assert sent == [(1, idle), (2, busy), (2, idle)]
    assert [bool(r.get("deferred")) for r in replies] == [False, True, False]  # never started beside the engine


def test_a_page_that_does_not_fit_even_with_the_engine_idle_says_memory_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the ceiling (the page is legal) but over what the container has free: the machine was short."""
    monkeypatch.setattr(render, "memory_headroom", lambda: render.RESERVE_BYTES + 256 * MIB)
    pdf = with_page_between(scan_pdf([["first"]], dpi=100), hidden_image_pdf("jpx_scan", 4_960, real=True))

    assert _rendered(pdf, [1, 2], OcrLimits()) == ["image", MEMORY_LIMIT]


def test_the_budget_is_the_free_memory_less_the_reserve_and_never_over_the_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(render, "memory_headroom", lambda: 2 << 30)
    assert render.memory_budget(1 << 30) == 1 << 30
    assert render.memory_budget(4 << 30) == (2 << 30) - render.RESERVE_BYTES
    assert render.memory_budget(4 << 30, busy=True) == (2 << 30) - render.RESERVE_BYTES - render.ENGINE_READ_BYTES
    monkeypatch.setattr(render, "memory_headroom", lambda: None)
    assert render.memory_budget(1 << 30) == 1 << 30


def test_a_cgroup_s_free_memory_is_its_limit_less_what_it_holds_but_page_cache(tmp_path: Path) -> None:
    (tmp_path / "memory.max").write_text("1500000000\n")
    (tmp_path / "memory.current").write_text("900000000\n")
    (tmp_path / "memory.stat").write_text("anon 700000000\ninactive_file 100000000\n")
    assert render._limit_less_used(str(tmp_path), "memory.max", "memory.current", "inactive_file") == 700_000_000
    (tmp_path / "memory.max").write_text("max\n")
    assert render._limit_less_used(str(tmp_path), "memory.max", "memory.current", "inactive_file") is None


def test_pages_that_do_not_exist_or_come_after_the_deadline_have_no_image() -> None:
    pdf = scan_pdf([["one"], ["two"]], dpi=100)

    assert _rendered(pdf, [1, 9]) == ["image", None]
    assert _rendered(pdf, [1, 2], deadline_s=-1.0) == ["timed_out", "timed_out"]


def test_a_page_pdfium_raises_on_is_unreadable_and_the_others_are_rendered(monkeypatch: pytest.MonkeyPatch) -> None:
    original, replies = render.PdfiumProcess.receive, []

    def receive(self: render.PdfiumProcess, **_: object) -> tuple[dict[str, object], bytes | None]:
        reply = original(self)
        replies.append(reply)
        return ({"error": "PdfiumError"}, None) if len(replies) == 2 else reply

    monkeypatch.setattr(render.PdfiumProcess, "receive", receive)
    pdf = scan_pdf([["first"], ["second"], ["third"]], dpi=150)

    assert _rendered(pdf, [1, 2, 3], OcrLimits()) == ["image", render.UNREADABLE_PAGE, "image"]


def test_a_file_pdfium_cannot_open_is_a_backend_error() -> None:
    with pytest.raises(OcrBackendError):
        list(page_images(b"%PDF-1.7 not a pdf", [1], OcrLimits(), 60.0))


@LINUX_ONLY
def test_classify_and_the_pre_flight_name_a_page_that_inflates_when_it_loads() -> None:
    """They load every page too: in the pdfium process, so the worker survives, and the page says why."""
    from app.modules.ocr.detector import classify_pages
    from app.modules.ocr.preflight import preflight

    pdf = with_page_between(scan_pdf([["first"], ["third"]], dpi=100), hidden_image_pdf("content_bomb", 40_000, real=True))

    verdicts = classify_pages(pdf)
    checked = preflight(pdf, 300, 50.0)

    assert [(v.page_number, v.reason) for v in verdicts if v.page_number == 2] == [(2, IMAGE_TOO_LARGE)]
    assert {v.page_number for v in verdicts} == {1, 2, 3}
    assert (checked.allowed, checked.skipped) == ((1, 3), {2: IMAGE_TOO_LARGE})


def _slow_pdf(draws: int = 1_000) -> bytes:
    """One page that draws a 2000^2 image ``draws`` times: about 30 ms a draw."""
    content = b"q 612 0 0 792 0 0 cm /Im1 Do Q\n" * draws
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject << /Im1 5 0 R >> >> "
        b"/Contents 4 0 R >>",
        _stream(content), _gray_image(2_000, 2_000),
    ])


def test_a_page_that_runs_past_the_deadline_is_stopped_and_has_no_image() -> None:
    started = time.monotonic()

    assert _rendered(_slow_pdf(), [1], OcrLimits(page_timeout_s=1.0), deadline_s=0.5) == ["timed_out"]
    # wall-clock-ok: the page takes about 30 s to render; a hang backstop, not a speed bound
    assert time.monotonic() - started < 20.0


@LINUX_ONLY
def test_the_pdfium_process_is_contained(tmp_path: Path) -> None:
    """It runs with none of the service's environment and is not dumpable (a same-uid process cannot read its
    environ), it is the OOM killer's first choice, no copy of the document is written to disk, and it ends with the
    worker that started it (a parse-pool timeout kills the worker, not it)."""
    source = tmp_path / "slow.pdf"
    source.write_bytes(_slow_pdf())
    temp = tmp_path / "tmp"
    temp.mkdir()
    script = textwrap.dedent(f"""
        from app.modules.ocr import render
        from app.modules.ocr.limits import OcrLimits
        started = render.PdfiumProcess._start
        def start(self, budget):
            process = started(self, budget)
            print(process.pid, flush=True)
            return process
        render.PdfiumProcess._start = start
        list(render.page_images(open({str(source)!r}, "rb").read(), [1], OcrLimits(), 600.0))
    """)
    env = {**os.environ, "PLANTED_SECRET": "do-not-pass", "TMPDIR": str(temp)}
    worker = subprocess.Popen([sys.executable, "-c", script], cwd=ROOT, stdout=subprocess.PIPE, text=True, env=env)
    try:
        child = int(worker.stdout.readline())  # type: ignore[union-attr]
        # Rendering, not starting: a process killed while starting dies on its first write to the closed pipe anyway.
        assert asyncio.run(until(lambda: _cpu_seconds(child) > 1.0, timeout=60.0))
        # Not dumpable: its /proc files are out of a same-uid process's reach (and of a container's root without
        # ptrace rights); a root that can read them still finds none of the service's variables.
        try:
            assert b"PLANTED_SECRET" not in Path(f"/proc/{child}/environ").read_bytes()
            assert os.geteuid() == 0
        except PermissionError:
            pass
        assert Path(f"/proc/{child}/oom_score_adj").read_text().strip() == "1000"
        assert list(temp.iterdir()) == []
        os.kill(worker.pid, signal.SIGKILL)
        worker.wait(timeout=30)
        assert asyncio.run(until(lambda: not _alive(child)))
        assert list(temp.iterdir()) == []
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=30)  # reaped on a failed assertion too


def test_the_pdfium_process_gets_only_the_variables_it_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same allowlist as Tesseract and OCRmyPDF: no secret of the service reaches a process parsing a file."""
    seen: dict[str, str] = {}

    class Stop(Exception):
        pass

    def popen(*_a: object, env: dict[str, str], **_k: object) -> None:
        seen.update(env)
        raise Stop

    monkeypatch.setenv("DATABASE_PASSWORD", "secret")
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(Stop):
        render.PdfiumProcess(b"%PDF", 60.0, 60.0)._start(64 << 20)

    assert "PATH" in seen
    assert set(seen) <= {"PATH", "LANG", "LC_ALL", "TZ", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "OMP_NUM_THREADS",
                         "OPENBLAS_NUM_THREADS"}


def _cpu_seconds(pid: int) -> float:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            fields = stat.read().rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return 0.0
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    # A process that exits between the open and the read makes the read fail with ESRCH.
    except (FileNotFoundError, ProcessLookupError):
        return False


def test_a_process_that_exits_while_its_stat_is_read_is_not_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    class Gone:
        def __enter__(self) -> "Gone":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> str:
            raise ProcessLookupError(3, "No such process")

    monkeypatch.setattr("builtins.open", lambda *_a, **_k: Gone())
    assert _alive(12345) is False


def test_no_ocr_module_touches_pdfium_outside_the_pdfium_process() -> None:
    folder = ROOT / "app" / "modules" / "ocr"
    outside = sorted(
        p.name for p in folder.glob("*.py")
        if p.name != "render.py" and ("PdfDocument(" in p.read_text() or ".render(" in p.read_text())
    )
    # OCRmyPDF's own process reads each page's size through the replay plugin, and renders nothing.
    assert outside == ["replay_plugin.py"]
    assert ".render(" not in (folder / "replay_plugin.py").read_text()


# The Hindi check's line crops (``ContainedPages.crops``): the same pixels as pdfium draws in-process, under the
# same budget as a page image.
BOXES = [(0.1, 0.1, 0.6, 0.13), (0.05, 0.4, 0.9, 0.43), (0.3, 0.7, 0.5, 0.71)]
# A short line: the crop is drawn near MAX_DPI, so a JPEG 2000 under it is decoded at full resolution.
SHORT_LINE = [(0.1, 0.5, 0.9, 0.508)]


def _crops(pdf: bytes, number: int, limits: OcrLimits, boxes: list[tuple[float, float, float, float]] = BOXES) -> object:
    with render.ContainedPages(pdf, "crops", limits) as pages:
        return pages.crops(number, boxes, line_px=36, min_line_px=16)


def _in_process_crops(pdf: bytes, number: int, boxes: list[tuple[float, float, float, float]]) -> list[bytes]:
    """What the check rendered in the worker before the crops moved to the pdfium process."""
    import math

    import pypdfium2

    page = pypdfium2.PdfDocument(pdf)[number - 1]
    width, height = page.get_size()
    rotated = bool(page.get_rotation())
    out = []
    for x0, y0, x1, y1 in boxes:
        line_pt = max(1.0, (y1 - y0) * height)
        pad = 0.2 * line_pt
        area_pt = width * height if rotated else max(1.0, (x1 - x0) * width + 2 * pad) * (line_pt + 2 * pad)
        scale = min(36 / line_pt, render.MAX_DPI / 72.0, math.sqrt(OcrLimits().max_ocr_mpixels * 1_000_000 / area_pt))
        if rotated:
            image = page.render(scale=scale, grayscale=True).to_pil().crop((
                max(0, int((x0 * width - pad) * scale)), max(0, int((y0 * height - pad) * scale)),
                int((x1 * width + pad) * scale), int((y1 * height + pad) * scale),
            ))
        else:
            crop = (max(0.0, x0 * width - pad), max(0.0, (1 - y1) * height - pad),
                    max(0.0, (1 - x1) * width - pad), max(0.0, y0 * height - pad))
            image = page.render(scale=scale, crop=crop, grayscale=True).to_pil()
        out.append(image.tobytes() + repr(image.size).encode())
    return out


def _rotated(pdf: bytes) -> bytes:
    import io

    import pypdfium2

    document = pypdfium2.PdfDocument(pdf)
    document[0].set_rotation(90)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("kind", ["scan", "rotated_scan", "hindi_scan"])
def test_a_line_crop_is_the_crop_pdfium_draws_in_process(kind: str) -> None:
    from tests.unit.modules.ocr.samples import indic_fonts, indic_scan_pdf

    if kind == "hindi_scan":
        fonts = indic_fonts()
        if fonts is None:
            pytest.skip("Noto Sans Devanagari and raqm are not installed")
        pdf = indic_scan_pdf(["भारत सरकार की अधिसूचना", "नाम / Name: रमेश कुमार शर्मा"], fonts)
    else:
        pdf = scan_pdf([["Pump station 14", "maintenance schedule", "spare parts"]], dpi=150)
        pdf = _rotated(pdf) if kind == "rotated_scan" else pdf

    crops = _crops(pdf, 1, OcrLimits())

    assert isinstance(crops, list) and len(crops) == len(BOXES)
    assert [c.tobytes() + repr(c.size).encode() for c in crops] == _in_process_crops(pdf, 1, BOXES)


def test_a_line_the_pixel_cap_would_leave_unreadable_is_not_rendered() -> None:
    import io

    import pypdfium2

    document = pypdfium2.PdfDocument.new()
    document.new_page(14400, 14400).set_rotation(270)
    buffer = io.BytesIO()
    document.save(buffer)

    assert _crops(buffer.getvalue(), 1, OcrLimits(), [(0.4, 0.5, 0.6, 0.501)]) == render.PAGE_TOO_LARGE


def test_a_crop_that_needs_more_than_the_ceiling_is_too_large_as_a_page_is() -> None:
    pdf = hidden_image_pdf("jpx_scan", 4_960, real=True)
    limits = OcrLimits(render_memory_mb=256)

    assert _crops(pdf, 1, limits, SHORT_LINE) == _rendered(pdf, [1], limits)[0] == IMAGE_TOO_LARGE


def test_a_crop_over_what_is_free_says_memory_limit_as_a_page_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the ceiling, over what the container has free: as ``page_images`` with the engine idle."""
    monkeypatch.setattr(render, "memory_headroom", lambda: render.RESERVE_BYTES + 256 * MIB)
    pdf = hidden_image_pdf("jpx_scan", 4_960, real=True)

    assert _crops(pdf, 1, OcrLimits(), SHORT_LINE) == _rendered(pdf, [1], OcrLimits())[0] == MEMORY_LIMIT


def test_a_crop_whose_peak_came_near_its_limit_is_answered_suspect(monkeypatch: pytest.MonkeyPatch) -> None:
    import pypdfium2

    monkeypatch.setattr(render, "_suspect", lambda *_a, **_k: "near_limit")
    document = pypdfium2.PdfDocument(scan_pdf([["first"]], dpi=100))
    job = _job(boxes=[list(box) for box in BOXES], line_px=36, min_line_px=16)

    assert render._crops(document, 1, job, _NoCosts()) == ({"suspect": True, "estimate": ANY}, None)


def test_a_crop_that_may_have_hit_the_limit_is_refused_as_a_page_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never handed to Tesseract: at the full budget, ``image_too_large``, as ``page_images`` says of a page."""
    _suspect_replies(monkeypatch)
    pdf = scan_pdf([["first"]], dpi=100)

    assert _crops(pdf, 1, OcrLimits()) == _rendered(pdf, [1], OcrLimits())[0] == IMAGE_TOO_LARGE


def test_a_page_that_runs_past_its_page_time_out_is_stopped_before_the_document_deadline() -> None:
    started = time.monotonic()

    assert _rendered(_slow_pdf(), [1], OcrLimits(page_timeout_s=1.0), deadline_s=120.0) == ["timed_out"]
    # wall-clock-ok: the page takes about 30 s to render and the deadline is 120 s; a hang backstop, not a speed bound
    assert time.monotonic() - started < 20.0


def test_a_process_that_never_opens_the_document_is_a_backend_error_not_no_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pdfium process that stalls before it has opened the file is ended at the page time-out, and the document is
    a backend error (retried), never "no page needs OCR"."""
    real_popen = render.subprocess.Popen

    def stalled(args: list[str], **kwargs: object) -> object:
        return real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(render.subprocess, "Popen", stalled)
    started = time.monotonic()

    with pytest.raises(OcrBackendError, match="did not open"), \
            render.ContainedPages(scan_pdf([["a"]], dpi=50), "classify", OcrLimits(page_timeout_s=1.0)):
        pass
    # wall-clock-ok: the stalled process sleeps 60 s; a hang backstop, not a speed bound
    assert time.monotonic() - started < 20.0


def test_a_page_rendered_ahead_has_its_page_time_out_too() -> None:
    """Every page after the first is rendered ahead while the engine reads the one before: a stuck one is stopped at
    its page time-out, not held to the document's deadline, and the page after it is still rendered."""
    started = time.monotonic()

    pdf = with_page_between(scan_pdf([["first"], ["third"]], dpi=150), _slow_pdf())

    assert _rendered(pdf, [1, 2, 3], OcrLimits(page_timeout_s=1.0), deadline_s=120.0) == ["image", "timed_out", "image"]
    # wall-clock-ok: the middle page takes about 30 s to render and the deadline is 120 s; a hang backstop
    assert time.monotonic() - started < 20.0


def test_a_nested_cgroup_v1_memory_limit_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Under cgroup v1 with the whole hierarchy mounted, this process is in ``memory:/jobs/a``: its limit is there (or
    on a cgroup above it), not on the controller's root, which may be unlimited."""
    import builtins

    member = tmp_path / "memory" / "jobs" / "a"
    member.mkdir(parents=True)
    (tmp_path / "memory" / "memory.limit_in_bytes").write_text(str(1 << 62))
    (member / "memory.limit_in_bytes").write_text(str(2 << 30))
    (member / "memory.usage_in_bytes").write_text(str(512 << 20))
    (member / "memory.stat").write_text("total_inactive_file 0\n")
    membership = tmp_path / "cgroup"
    membership.write_text("12:cpu,cpuacct:/jobs/a\n4:memory:/jobs/a\n")
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda f, *a, **k: real_open(
        membership if f == "/proc/self/cgroup" else f, *a, **k))

    assert render._cgroup_limit(str(tmp_path)) == 2 << 30
    assert render._cgroup_headroom(str(tmp_path)) == (2 << 30) - (512 << 20)


def test_a_renderer_that_never_opens_the_document_is_a_backend_error_for_the_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine's own renderer stalls before it has opened the file: the job is a backend error (the chain falls
    back), never a document whose pages were all unread."""
    real_popen = render.subprocess.Popen

    def stalled(args: list[str], **kwargs: object) -> object:
        return real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(render.subprocess, "Popen", stalled)

    with pytest.raises(OcrBackendError, match="did not open"):
        list(render.page_images(scan_pdf([["a"]], dpi=50), [1, 2], OcrLimits(page_timeout_s=1.0), 60.0))


def test_the_page_count_job_has_the_page_time_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pre-flight's object walk runs in the count job: it is bounded as a page is."""
    timeouts: list[object] = []
    real_send = render.PdfiumProcess.send

    def send(self: render.PdfiumProcess, job: dict[str, object], budget: int, **kwargs: object) -> None:
        if job["job"] == "count":
            timeouts.append(kwargs.get("timeout_s"))
        real_send(self, job, budget, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(render.PdfiumProcess, "send", send)

    with render.ContainedPages(scan_pdf([["a"]], dpi=50), "inspect", OcrLimits(page_timeout_s=7.0)):
        pass

    assert timeouts == [7.0]


@LINUX_ONLY
def test_the_document_is_read_and_opened_under_its_memory_cap(tmp_path: Path) -> None:
    """The pdfium process holds itself to the document's size and its budget before it reads the document, so the
    open is bounded as each page is; the cap is lifted once the document is open."""
    script = textwrap.dedent("""
        import io, resource, struct, sys
        from app.modules.ocr import render
        import pypdfium2
        seen = []
        real = pypdfium2.PdfDocument
        def opened(data):
            seen.append(resource.getrlimit(resource.RLIMIT_AS)[0])
            return real(data)
        pypdfium2.PdfDocument = opened
        render._harden = lambda parent: None
        pdf = open(sys.argv[1], "rb").read()
        sys.stdin = io.TextIOWrapper(io.BytesIO(struct.pack(">QQ", len(pdf), 64 << 20) + pdf))
        sys.stdout = io.TextIOWrapper(io.BytesIO())
        render._main(0)
        sys.__stdout__.write(f"{seen[0]} {resource.getrlimit(resource.RLIMIT_AS)[0]} {render._inherited_as()[0]}")
    """)
    source = tmp_path / "scan.pdf"
    source.write_bytes(scan_pdf([["a"]], dpi=50))
    done = subprocess.run([sys.executable, "-c", script, str(source)], capture_output=True, text=True, cwd=str(ROOT),
                          timeout=60, check=False)

    capped, after, inherited = (int(v) for v in done.stdout.split())
    assert 0 < capped < 2**62 and after == inherited  # back to what it started with


def test_no_pdfium_process_is_started_past_the_document_s_stop_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(render.subprocess, "Popen", lambda *a, **k: pytest.fail("a process was started"))
    pdfium = render.PdfiumProcess(scan_pdf([["a"]], dpi=50), 0.0, 0.0)  # its stop time is now

    with pytest.raises(render.PageNotRead) as refused:
        pdfium._start(64 << 20)
    assert refused.value.reason == "timed_out"


def test_a_process_killed_by_a_signal_before_it_opens_is_not_a_time_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ended by something else (the OOM killer) before its ready line: not read, but not "timed out"."""
    real_popen = render.subprocess.Popen

    def killed(args: list[str], **kwargs: object) -> object:
        return real_popen([sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"],
                          **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(render.subprocess, "Popen", killed)

    with pytest.raises(render.PageNotRead) as refused:
        render.PdfiumProcess(scan_pdf([["a"]], dpi=50), 60.0, 30.0)._start(64 << 20)
    assert refused.value.reason != "timed_out"


def test_a_page_deferred_past_the_deadline_is_not_rendered_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page rendered ahead comes back deferred just after the deadline: it is not sent again."""
    from types import SimpleNamespace

    clock = [0.0]
    sent: list[int] = []

    class Pdfium:
        started = True

        def __init__(self, *_a: object) -> None:
            pass

        def __enter__(self) -> Pdfium:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def send(self, job: dict[str, object], budget: int, **_k: object) -> None:
            sent.append(int(job["page"]))  # type: ignore[call-overload]

        def receive(self, **_k: object) -> tuple[dict[str, object], None]:
            if sent[-1] == 2:
                clock[0] = 1_000.0  # the reply arrives past the deadline
                return {"deferred": True}, None
            return {"missing": True}, None

    monkeypatch.setattr(render, "PdfiumProcess", Pdfium)
    monkeypatch.setattr(render, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(render, "memory_budget", lambda ceiling, busy=False: ceiling)

    out = list(render.page_images(b"%PDF", [1, 2], OcrLimits(), 60.0))

    assert sent == [1, 2] and [image for _n, image, _dpi in out] == [None, RenderRefused("timed_out")]


def test_the_address_space_cap_is_skipped_where_there_is_no_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS has no /proc (and does not enforce an address-space limit): the job runs uncapped, as before."""
    import builtins
    import resource

    real_open = builtins.open
    set_limits: list[object] = []

    def no_proc(path: object, *a: object, **k: object) -> object:
        if str(path).startswith("/proc/"):
            raise FileNotFoundError(path)
        return real_open(path, *a, **k)  # type: ignore[call-overload]

    monkeypatch.setattr(builtins, "open", no_proc)
    monkeypatch.setattr(resource, "setrlimit", lambda *a: set_limits.append(a))

    render._cap(64 << 20)

    assert set_limits == []


def test_a_memory_reply_disarms_the_page_time_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """A job answered "memory" just before its time-out: the next job's process is not ended by that old time-out."""
    pdfium = render.PdfiumProcess(scan_pdf([["a"]], dpi=50), 60.0, 60.0)
    pdfium._process = SimpleNamespace(  # type: ignore[assignment]
        stdout=io.BytesIO(json.dumps({"memory": True}).encode() + b"\n"), poll=lambda: None,
    )
    pdfium._job_stop_at = time.monotonic() + 0.01

    with pytest.raises(render.PageNotRead):
        pdfium.receive()
    assert pdfium._job_stop_at == math.inf


def test_a_replacement_process_that_does_not_open_leaves_the_page_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a first process opened the file, the one started for the next page ends before it opens: that page is
    unreadable, not "timed out" with time left."""
    real_start = render.PdfiumProcess._start
    starts = [0]

    def start(self: render.PdfiumProcess, budget: int) -> object:
        starts[0] += 1
        if starts[0] > 1:
            raise render.PageNotRead("unreadable_page")
        return real_start(self, budget)

    monkeypatch.setattr(render.PdfiumProcess, "_start", start)
    real_receive = render.PdfiumProcess.receive

    def receive(self: render.PdfiumProcess, **kwargs: object) -> object:
        if starts[0] == 1 and self._process is not None:
            self._end()  # the first process ends after its page: the next page needs a new one
            return {"missing": True}, None
        return real_receive(self, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(render.PdfiumProcess, "receive", receive)

    out = [image for _n, image, _dpi in render.page_images(scan_pdf([["a"], ["b"]], dpi=50), [1, 2], OcrLimits(), 60.0)]

    assert out[0] is None and isinstance(out[1], render.RenderRefused) and out[1].reason == "unreadable_page"



def test_the_address_space_limit_is_back_after_a_black_crop_is_drawn_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A crop that comes back black is drawn again with no address-space limit; the crops after it are drawn under the
    limit again."""
    from PIL import Image

    from app.modules.ocr import render

    events: list[str] = []
    verdicts = iter(["black", None, None])

    class Page:
        def get_size(self) -> tuple[float, float]:
            return 600.0, 800.0

        def get_rotation(self) -> int:
            return 0

        def close(self) -> None:
            events.append("close")

    monkeypatch.setattr(render, "crop_scale", lambda *_a, **_k: 1.0)
    monkeypatch.setattr(render, "page_estimate", lambda *_a, **_k: 0)
    monkeypatch.setattr(render, "image_dpi", lambda _page: None)
    monkeypatch.setattr(render, "_peak_reset", lambda: 0)
    monkeypatch.setattr(render, "_suspect", lambda *_a, **_k: next(verdicts))
    monkeypatch.setattr(render, "_uncap", lambda: events.append("uncap"))
    monkeypatch.setattr(render, "_cap", lambda allowance: events.append(f"cap {allowance}"))
    monkeypatch.setattr(render, "_line_crop", lambda *_a, **_k: events.append("draw") or Image.new("L", (4, 2)))
    job = {"boxes": [[0, 0, 1, 0.1], [0, 0.2, 1, 0.3], [0, 0.4, 1, 0.5]], "max_ocr_mpixels": 50, "line_px": 30,
           "min_line_px": 10, "ceiling": 1 << 40, "budget": 1 << 40, "address_space": 777}

    class NoCosts:
        def decoded_bytes(self, _index: int) -> int:
            return 0

    header, _ = render._crops({0: Page()}, 1, job, NoCosts())  # type: ignore[arg-type]

    assert len(header["crops"]) == 3  # type: ignore[arg-type]
    # The black crop: drawn, the cap lifted, drawn again, the cap put back; then the next crop.
    uncap = events.index("uncap")
    assert events[uncap - 1:uncap + 3] == ["draw", "uncap", "draw", "cap 777"]
    assert "draw" in events[uncap + 3:]


def test_a_page_past_the_deadline_is_refused_as_timed_out_and_a_missing_page_is_none() -> None:
    from app.modules.ocr.render import RenderRefused
    from app.modules.ocr.result import TIMED_OUT

    out = list(page_images(scan_pdf([["a"]], dpi=50), [1, 2], OcrLimits(), -1.0))
    assert out == [(1, RenderRefused(TIMED_OUT), 0), (2, RenderRefused(TIMED_OUT), 0)]
    [(_, missing, _)] = list(page_images(scan_pdf([["a"]], dpi=50), [2], OcrLimits(), 60.0))
    assert missing is None


def test_a_page_time_out_shorter_than_an_open_lists_the_page_timed_out() -> None:
    """Starting the pdfium process and opening the document is not a page: under a page time-out shorter than that, the
    document still opens and the page is listed timed out, never a backend error."""
    from app.modules.ocr.result import TIMED_OUT

    # A page that takes about 30 s, under a page time-out far shorter than starting the process and opening the file.
    assert _rendered(_slow_pdf(), [1], OcrLimits(page_timeout_s=0.05)) == [TIMED_OUT]


def test_a_hybrid_cgroup_host_reads_the_v1_memory_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hybrid host lists the v2 tree (``0::/``) and a v1 memory controller: with no v2 memory limit, the v1 one
    holds this process, and is read."""
    import builtins

    member = tmp_path / "memory" / "jobs" / "a"
    member.mkdir(parents=True)
    (member / "memory.limit_in_bytes").write_text(str(2 << 30))
    (member / "memory.usage_in_bytes").write_text(str(512 << 20))
    (member / "memory.stat").write_text("total_inactive_file 0\n")
    membership = tmp_path / "cgroup"
    membership.write_text("0::/\n4:memory:/jobs/a\n")
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda f, *a, **k: real_open(
        membership if f == "/proc/self/cgroup" else f, *a, **k))

    assert render._cgroup_limit(str(tmp_path)) == 2 << 30
    assert render._cgroup_headroom(str(tmp_path)) == (2 << 30) - (512 << 20)


def test_an_inherited_hard_address_space_limit_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process starts under a hard address-space limit, which it may not raise: its cap stays under it, and lifting
    the cap goes back to what it started with."""
    import resource

    hard = 6 << 30
    set_limits: list[tuple[int, int]] = []
    monkeypatch.setattr(render, "_inherited", [(hard, hard)])
    monkeypatch.setattr(resource, "setrlimit", lambda _kind, limits: set_limits.append(limits))

    render._cap(64 << 40)
    render._uncap()

    assert set_limits == [(hard, hard), (hard, hard)]


def test_a_renderer_that_cannot_be_started_is_a_backend_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The system refuses a new process (EAGAIN) before any opened the document: a backend error, as a failed open."""
    import errno

    def refused(*_a: object, **_k: object) -> object:
        raise OSError(errno.EAGAIN, "Resource temporarily unavailable")

    monkeypatch.setattr(render.subprocess, "Popen", refused)

    with pytest.raises(OcrBackendError, match="did not open"):
        list(render.page_images(scan_pdf([["a"]], dpi=50), [1], OcrLimits(), 60.0))


def test_a_renderer_ended_just_after_its_reply_is_started_again_for_the_next_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page's time-out fell just after its reply: the process is ended, the reply is read. The next page gets a new
    process, not the ended one's end of file as a time-out of its own."""
    real_receive = render.PdfiumProcess.receive
    killed: list[bool] = []

    def receive(self: render.PdfiumProcess, **kwargs: object) -> object:
        reply = real_receive(self, **kwargs)  # type: ignore[arg-type]
        if not killed and self._process is not None:
            killed.append(True)
            self._out_of_time = True
            self._process.kill()
            self._process.wait()
        return reply

    monkeypatch.setattr(render.PdfiumProcess, "receive", receive)

    assert _rendered(scan_pdf([["a"], ["b"]], dpi=50), [1, 2], OcrLimits()) == ["image", "image"]

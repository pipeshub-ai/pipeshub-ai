"""Four-page documents, a bomb page among three scans, through classify, the pre-flight, the engines in real parse
workers and the text layer, inside a 1.5 GB memory limit while the engine reads. Nothing may be killed for memory:
the bomb page is refused with its reason, the other pages are read, and a legal colour JPEG 2000 scan is read."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.ocr.cpu_chain import CpuOcrProvider
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.models import engine_problems, model_dir
from app.modules.ocr.pipeline import add_text_layer
from app.modules.parsers import parse_pool
from tests.unit.modules.ocr.real_tools.scoring import recall
from tests.unit.modules.ocr.samples import (
    SCAN_LINES,
)

pytestmark = pytest.mark.timeout(1200)
# Run with ``--noconftest`` inside the limit (``unit-test.yml``): the suite's shared fixtures import most of the app,
# 1.1 GB, and the test process plays the indexing service here (0.16 GB, as measured for the service).
LOG = logging.getLogger("test.ocr.memory_limit")
# The pre-flight off: every page goes to the engines, so only the pdfium process's budget stands.
NO_PREFLIGHT = OcrLimits(max_page_mpixels=5_000.0)
CASES = [
    ("jpx_filter_chain", 20_600, OcrLimits()),
    ("extg_smask_group", 30_000, OcrLimits()),
    ("content_bomb", 40_000, OcrLimits()),
    ("smask", 30_000, NO_PREFLIGHT),
    ("jp2_box_far", 20_000, NO_PREFLIGHT),
    ("pattern_smask", 30_000, NO_PREFLIGHT),
]


ROOT = Path(__file__).resolve().parents[5]
PAGES = [SCAN_LINES, ["Second page of the report", "Signed by the engineer"], SCAN_LINES]


def _built(kind: str, side: int, folder: Path) -> bytes:
    """The document, from ``PIPESHUB_OCR_MEMORY_DOCS`` when it was built there before the limit (``python -m`` this
    module: encoding a 20,000^2 JPEG 2000 takes more than the limit leaves), else built in a process of its own."""
    folder = Path(os.environ.get("PIPESHUB_OCR_MEMORY_DOCS") or folder)
    target = folder / f"{kind}-{side}.pdf"
    if target.exists():
        return target.read_bytes()
    script = (
        "import sys\n"
        "from tests.unit.modules.ocr.samples import hidden_image_pdf, scan_pdf, with_page_between\n"
        f"pages = {PAGES!r}\n"
        f"bomb = hidden_image_pdf({kind!r}, {side}, real=True)\n"
        f"pdf = bomb if {kind!r} == 'jpx_scan' else with_page_between(scan_pdf(pages, dpi=200), bomb, after=2)\n"
        f"open({str(target)!r}, 'wb').write(pdf)\n"
    )
    subprocess.run([sys.executable, "-c", script], cwd=ROOT, check=True, timeout=600,
                   env={**os.environ, "PYTHONPATH": str(ROOT)})
    return target.read_bytes()


def cgroup_folder() -> str:
    with open("/proc/self/cgroup") as lines:
        path = next(line.strip().split("::", 1)[1] for line in lines if line.startswith("0::"))
    return "/sys/fs/cgroup" + path.rstrip("/")


@pytest.fixture(autouse=True)
def _a_real_memory_limit() -> int:
    """Only where ``PIPESHUB_OCR_MEMORY_LIMIT_MB`` names the limit the tests run in (a ``docker run --memory`` with
    ``--memory-swap`` equal, or ``scripts/run_in_memory_limit.sh`` in CI); there they fail, never skip, when the limit
    or its swap cap is not in force, or a tool is missing."""
    wanted = os.environ.get("PIPESHUB_OCR_MEMORY_LIMIT_MB")
    if not wanted:
        pytest.skip("not run inside a memory limit (PIPESHUB_OCR_MEMORY_LIMIT_MB)")
    missing = engine_problems(model_dir())
    if missing:
        pytest.fail(f"OCR tools missing: {', '.join(missing)}")
    with open(f"{cgroup_folder()}/memory.max") as fh:
        limit = fh.read().strip()
    if limit == "max" or int(limit) > int(wanted) * 1024 * 1024:
        pytest.fail(f"the memory limit is not in force: memory.max {limit}")
    # With swap allowed, code that the limit would kill passes by swapping (seen: 50 min, 1.4 GB of swap, no kill).
    try:
        with open(f"{cgroup_folder()}/memory.swap.max") as fh:
            swap = fh.read().strip()
    except FileNotFoundError:
        swap = "0" if _meminfo_kb("SwapTotal:") == 0 else "absent, with swap on the host"
    if swap != "0":
        pytest.fail(f"swap is not capped in the memory limit: memory.swap.max {swap}")
    return int(limit)


def _meminfo_kb(key: str) -> int:
    with open("/proc/meminfo") as fh:
        return next(int(line.split()[1]) for line in fh if line.startswith(key))


def _text(pdf: bytes, number: int) -> str:
    """One page's text layer; the bomb page is never loaded here (this process plays the service)."""
    import pypdfium2

    document = pypdfium2.PdfDocument(pdf)
    try:
        page = document[number - 1]
        textpage = page.get_textpage()
        try:
            return textpage.get_text_range()
        finally:
            textpage.close()
            page.close()
    finally:
        document.close()


def _oom_kills() -> int:
    with open(f"{cgroup_folder()}/memory.events") as fh:
        return next(int(line.split()[1]) for line in fh if line.startswith("oom_kill "))


@pytest.fixture
def workers() -> object:
    """Engines in real parse workers, as indexing runs them (a stand-in for the resource governor)."""
    parse_pool.set_resource_governor(SimpleNamespace(  # type: ignore[arg-type]
        ceilings=SimpleNamespace(heavy=8), report_memory_incident=lambda *a, **k: None))
    yield
    parse_pool.shutdown_parse_pool()
    parse_pool.set_resource_governor(None)


@pytest.mark.parametrize(("kind", "side", "limits"), CASES, ids=[c[0] + ("-no-preflight" if c[2] is NO_PREFLIGHT else "")
                                                                 for c in CASES])
def test_a_bomb_page_among_scans_is_refused_and_nothing_is_killed(
    workers: object, tmp_path: Path, kind: str, side: int, limits: OcrLimits,
) -> None:
    pdf = _built(kind, side, tmp_path)
    before = _oom_kills()

    outcome = asyncio.run(add_text_layer(pdf, CpuOcrProvider(limits), limits, LOG))

    assert _oom_kills() == before
    assert outcome.status == "partial", outcome.skipped
    assert set(outcome.skipped) == {3} and outcome.skipped[3] in ("image_too_large", "memory_limit")
    for number, truth in ((1, PAGES[0]), (2, PAGES[1]), (4, PAGES[2])):
        assert recall("\n".join(truth), _text(outcome.content, number)) >= 0.9, number


PROGRESSIVE = [(5_580, OcrLimits()), (3_760, OcrLimits()), (5_580, NO_PREFLIGHT)]


@pytest.mark.parametrize(("side", "limits"), PROGRESSIVE, ids=["44mp", "20mp", "44mp-no-preflight"])
def test_a_legal_progressive_jpeg_page_is_read_or_named_never_lost(
    workers: object, tmp_path: Path, side: int, limits: OcrLimits,
) -> None:
    """A progressive JPEG decodes at 1.6-1.8 times its size: once, under a budget between the two, pdfium drew it
    black with no error and the page vanished from a ``done`` record. It is read, or listed ``memory_limit``."""
    pdf = _built("dct_progressive", side, tmp_path)
    before = _oom_kills()

    outcome = asyncio.run(add_text_layer(pdf, CpuOcrProvider(limits), limits, LOG))

    assert _oom_kills() == before
    assert set(outcome.skipped) <= {3} and outcome.skipped.get(3, "memory_limit") == "memory_limit", outcome.skipped
    if 3 not in outcome.skipped:
        assert recall("\n".join(SCAN_LINES), _text(outcome.content, 3)) >= 0.9
    for number, truth in ((1, PAGES[0]), (2, PAGES[1]), (4, PAGES[2])):
        assert recall("\n".join(truth), _text(outcome.content, number)) >= 0.9, number


def test_a_legal_colour_jpeg_2000_scan_is_read(workers: object, tmp_path: Path) -> None:
    """An A4 RGB JPEG 2000 at 600 dpi (34.8 MP): 0.55 GB to render, beside an engine with its model loaded."""
    pdf = _built("jpx_scan", 4_960, tmp_path)
    before = _oom_kills()

    outcome = asyncio.run(add_text_layer(pdf, CpuOcrProvider(OcrLimits()), OcrLimits(), LOG))

    assert _oom_kills() == before
    assert (outcome.status, outcome.skipped) == ("done", {})
    assert recall("\n".join(SCAN_LINES), _text(outcome.content, 1)) >= 0.9


if __name__ == "__main__":  # build every document into the folder given, outside the memory limit
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for kind, side, _ in [*CASES, ("jpx_scan", 4_960, None), *(("dct_progressive", side, None) for side, _ in PROGRESSIVE)]:
        _built(kind, side, out)

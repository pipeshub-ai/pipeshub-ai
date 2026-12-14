"""Writes an ``OcrResult`` as a hidden text layer into a copy of a PDF, with OCRmyPDF and the replay plugin.

The original bytes are never written: OCRmyPDF reads a private copy and writes another file. Each page class gets
its own mode (``passes_for``): ``skip`` for pages with no text layer (their images are kept byte for byte),
``redo`` for a bad invisible layer, ``force`` for text drawn as outlines or a visible layer that is not text (the
page is rasterised in the copy). OCRmyPDF runs in its own process group under an address-space limit, with
pdfium as the rasteriser, so Ghostscript is never needed, and the whole group is killed at the deadline.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from app.modules.ocr.limits import OcrLimits, with_memory_limit
from app.modules.ocr.provider import OcrBackendError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.modules.ocr.detector import PageVerdict
    from app.modules.ocr.result import OcrResult

# Where ``write_text_layer`` puts the page numbers (of the file it was given) OCRmyPDF wrote a layer for, when the caller
# set one: OCRmyPDF skips a page it judges too big or blank and still writes a valid PDF.
layered_pages: contextvars.ContextVar[set[int] | None] = contextvars.ContextVar("ocr_layered_pages", default=None)
PLUGIN_PATH: Final = str(Path(__file__).with_name("replay_plugin.py"))
# The plugin's own copy of this name: it is loaded by path in the OCRmyPDF process and imports nothing from here.
RESULT_ENV: Final = "PIPESHUB_OCR_RESULT_JSON"
DONE_ENV: Final = "PIPESHUB_OCR_DONE"
Mode = Literal["skip", "redo", "force"]
_MODE_OF: Final[dict[str, Mode]] = {
    "no_text": "skip",
    "broken_invisible": "redo",
    "outlined": "force",
    "broken_visible": "force",
}
# Applied in this order: a page is in one pass only.
_PASS_ORDER: Final[tuple[Mode, ...]] = ("skip", "redo", "force")


class TextLayerError(OcrBackendError):
    """OCRmyPDF did not write the layer: it failed, ran out of memory or passed the deadline."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        # "timed_out" or "failed": recorded with the outcome, never the process's output (it can name the file).
        self.reason = reason


@dataclass(frozen=True)
class LayerPass:
    mode: Mode
    pages: tuple[int, ...]


def passes_for(verdicts: Sequence[PageVerdict], readable: set[int]) -> list[LayerPass]:
    """The OCRmyPDF runs that write the layer for the pages that need OCR and were read."""
    by_mode: dict[Mode, list[int]] = {}
    for verdict in verdicts:
        mode = _MODE_OF.get(verdict.kind)
        if mode is not None and verdict.page_number in readable:
            by_mode.setdefault(mode, []).append(verdict.page_number)
    return [LayerPass(mode, tuple(sorted(by_mode[mode]))) for mode in _PASS_ORDER if by_mode.get(mode)]


def ocrmypdf_command(source: str, target: str, layer_pass: LayerPass, limits: OcrLimits) -> list[str]:
    return [
        sys.executable, "-m", "ocrmypdf",
        "--plugin", PLUGIN_PATH,
        "--ocr-engine", "none",
        "--mode", layer_pass.mode,
        "--pages", ",".join(str(n) for n in layer_pass.pages),
        "--output-type", "pdf",
        "--rasterizer", "pypdfium",
        "--optimize", "0",
        "--jobs", str(limits.jobs),
        # Already enforced by the pre-flight; kept so a page that slips through is never rasterised whole.
        "--skip-big", str(limits.max_page_mpixels),
        "--max-image-mpixels", str(max(250.0, limits.max_page_mpixels)),
        "--fast-web-view", "999999",
        "--quiet",
        source, target,
    ]


def _run(command: list[str], env: dict[str, str], timeout_s: float) -> int:
    process = subprocess.Popen(
        command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        return process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        # OCRmyPDF's page workers are in the same group: none outlives the deadline.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise


# OCRmyPDF's ExitCode.invalid_output_pdf.
_INVALID_OUTPUT = 4


def _same_pages(source: str, target: str) -> bool:
    """``target`` opens and has as many pages as ``source`` (read with pikepdf: nothing is rendered)."""
    try:
        import pikepdf

        with pikepdf.open(source) as before, pikepdf.open(target) as after:
            return len(after.pages) == len(before.pages) > 0
    except Exception:
        return False


def write_text_layer(pdf: bytes, result: OcrResult, passes: Sequence[LayerPass], limits: OcrLimits, deadline_s: float) -> bytes:
    """A copy of ``pdf`` with ``result`` written as its text layer. ``pdf`` itself is never written.

    Raises ``TextLayerError`` when OCRmyPDF fails or the passes outrun ``deadline_s`` together.
    """
    import time

    if not passes:
        return pdf
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ocr-layer-") as workdir:
        result_path = os.path.join(workdir, "result.json")
        with open(result_path, "w", encoding="utf-8") as fh:
            json.dump(result.to_json(), fh)
        done_path = os.path.join(workdir, "layered-pages.txt")
        current = os.path.join(workdir, "in-0.pdf")
        with open(current, "wb") as fh:
            fh.write(pdf)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": workdir,
            "TMPDIR": workdir,
            "LC_ALL": "C.UTF-8",
            "OMP_THREAD_LIMIT": "1",
            RESULT_ENV: result_path,
            DONE_ENV: done_path,
        }
        for index, layer_pass in enumerate(passes, start=1):
            target = os.path.join(workdir, f"out-{index}.pdf")
            left = deadline_s - (time.monotonic() - started)
            if left <= 0:
                raise TextLayerError("The text layer was not written in time", reason="timed_out")
            command = with_memory_limit(ocrmypdf_command(current, target, layer_pass, limits), limits.memory_bytes)
            try:
                code = _run(command, env, left)
            except subprocess.TimeoutExpired as exc:
                raise TextLayerError("The text layer was not written in time", reason="timed_out") from exc
            written = os.path.exists(target)
            # OCRmyPDF checks its output and says it is invalid when the input already held a stream nobody can
            # decode (a malformed CCITT image): the layer is written all the same, so it is kept when it has every page.
            if not written or (code != 0 and not (code == _INVALID_OUTPUT and _same_pages(current, target))):
                raise TextLayerError(f"OCRmyPDF exited with {code}", reason="failed")
            current = target
        collector = layered_pages.get()
        if collector is not None:
            collector.add(0)  # "this writer reports its pages" (no page is 0): none listed means none was layered
            if os.path.exists(done_path):
                with open(done_path, encoding="ascii") as marks:
                    collector.update(int(line) for line in marks.read().split())
        with open(current, "rb") as fh:
            return fh.read()

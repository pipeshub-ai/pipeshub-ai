"""The caps on one document's OCR: pages, pixels, time and memory. Read from the environment, with the defaults
measured for Tesseract on 4 cores (about 1 CPU-s and 60 MB per page and job)."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Final

from app.utils.env_config import env_float, env_int

MAX_PAGES_ENV: Final = "OCR_MAX_PAGES"
MAX_PAGE_MPIXELS_ENV: Final = "OCR_MAX_PAGE_MPIXELS"
MAX_OCR_MPIXELS_ENV: Final = "OCR_MAX_OCR_IMAGE_MPIXELS"
PAGE_TIMEOUT_ENV: Final = "OCR_PAGE_TIMEOUT_SECONDS"
DOCUMENT_TIMEOUT_ENV: Final = "OCR_DOCUMENT_TIMEOUT_SECONDS"
MEMORY_MB_ENV: Final = "OCR_MEMORY_MB"
RENDER_MEMORY_MB_ENV: Final = "OCR_RENDER_MEMORY_MB"
JOBS_ENV: Final = "OCR_JOBS"
LANGUAGES_ENV: Final = "OCR_LANGUAGES"
MAX_CONCURRENT_ENV: Final = "OCR_MAX_CONCURRENT"
NON_LATIN_CONFIDENCE_ENV: Final = "OCR_NON_LATIN_CONFIDENCE"


@dataclass(frozen=True)
class OcrLimits:
    # Pages past this are not read; the record is partial.
    max_pages: int = 300
    # A page whose images together hold more pixels than this (megapixels, from the image dictionaries, never
    # decoded) is not read: it is how a decompression bomb is stopped before any raster exists. The same figure that
    # bounds one image bounds their sum, so a page of many images costs no more than a page of one at the cap.
    max_page_mpixels: float = 50.0
    # Pages are rendered for OCR at 300 DPI or less, so the raster stays under this.
    max_ocr_mpixels: float = 9.0
    page_timeout_s: float = 60.0
    # 0: 2 s per page per job, plus 30 s.
    document_timeout_s: float = 0.0
    # Address space of each OCR process, in MB; 0 leaves it unlimited.
    memory_mb: int = 3072
    # The most one page may take in the pdfium process (``render``), in MB; less when the container has less free.
    # A legal page's images are under ``max_page_mpixels`` together: 50 MP of CMYK JPEG 2000 decodes to about 1 GB.
    render_memory_mb: int = 1200
    jobs: int = 2
    languages: str = "eng"
    # Documents read by an OCR engine at once in one indexing process. OnnxTR holds about 1 GB while it reads, so 2
    # (with 2 threads each, ``jobs``) keeps OCR within 4 vCPU and about 2.5 GB of a 16 vCPU / 64 GB host.
    max_concurrent: int = 2
    # A page OnnxTR reads with a mean word confidence under this is taken to be in a script its Latin recognizer
    # does not know, and is read again with RapidOCR. Measured: Latin scans 0.97-1.00 (eval kit, French), a Japanese
    # scan 0.56.
    non_latin_confidence: float = 0.85

    def deadline_for(self, pages: int) -> float:
        if self.document_timeout_s > 0:
            return self.document_timeout_s
        return 2.0 * pages / max(1, self.jobs) + 30.0

    @property
    def memory_bytes(self) -> int | None:
        return self.memory_mb * 1024 * 1024 if self.memory_mb > 0 else None


def limits_from_env() -> OcrLimits:
    import os

    default = OcrLimits()
    languages = (os.getenv(LANGUAGES_ENV) or default.languages).strip()
    # Tesseract's syntax (eng+fra); anything else is refused so it never reaches a command line.
    if not all(part.replace("_", "").isalnum() for part in languages.split("+")):
        languages = default.languages
    return OcrLimits(
        max_pages=max(1, env_int(MAX_PAGES_ENV, default.max_pages)),
        max_page_mpixels=_page_mpixels(default.max_page_mpixels),
        max_ocr_mpixels=env_float(MAX_OCR_MPIXELS_ENV, default.max_ocr_mpixels, low=0.5, high=100.0),
        page_timeout_s=env_float(PAGE_TIMEOUT_ENV, default.page_timeout_s, low=1.0, high=3600.0),
        document_timeout_s=env_float(DOCUMENT_TIMEOUT_ENV, default.document_timeout_s, low=0.0, high=86_400.0),
        memory_mb=max(0, env_int(MEMORY_MB_ENV, default.memory_mb)),
        render_memory_mb=min(16_384, max(128, env_int(RENDER_MEMORY_MB_ENV, default.render_memory_mb))),
        jobs=min(16, max(1, env_int(JOBS_ENV, default.jobs))),
        languages=languages,
        max_concurrent=min(8, max(1, env_int(MAX_CONCURRENT_ENV, default.max_concurrent))),
        non_latin_confidence=env_float(NON_LATIN_CONFIDENCE_ENV, default.non_latin_confidence, low=0.0, high=1.0),
    )


# OCRmyPDF refuses a larger --skip-big, which would fail every text layer.
MAX_PAGE_MPIXELS: Final = 5000.0


def _page_mpixels(default: float) -> float:
    import math
    import os

    value = env_float(MAX_PAGE_MPIXELS_ENV, default, low=1.0, high=MAX_PAGE_MPIXELS)
    try:
        asked = float(os.getenv(MAX_PAGE_MPIXELS_ENV) or default)
    except ValueError:
        asked = default
    if math.isfinite(asked) and asked > MAX_PAGE_MPIXELS:  # a non-finite setting is the default, not a clamp
        from app.utils.logging_fields import log_once

        if log_once("ocr.limits.max_page_mpixels"):
            import logging

            logging.getLogger(__name__).warning(
                "ocr.limit_clamped", extra={"setting": MAX_PAGE_MPIXELS_ENV, "value": MAX_PAGE_MPIXELS},
            )
    return value


_SET_LIMIT_AND_EXEC: Final = (
    "import os, resource, sys\n"
    "limit = int(sys.argv[1])\n"
    "resource.setrlimit(resource.RLIMIT_AS, (limit, limit))\n"
    # Tesseract and OCRmyPDF read untrusted files: the kernel's first choice when memory runs out, before the worker.
    "try:\n"
    "    open('/proc/self/oom_score_adj', 'w').write('1000')\n"
    "except OSError:\n"
    "    pass\n"
    "os.execvp(sys.argv[2], sys.argv[2:])\n"
)


def with_memory_limit(command: list[str], memory_bytes: int | None) -> list[str]:
    """``command`` run under an address-space limit. A small Python shim sets it and execs the command, so no
    ``preexec_fn`` runs in a process that has threads."""
    if not memory_bytes:
        return command
    return [sys.executable, "-I", "-c", _SET_LIMIT_AND_EXEC, str(memory_bytes), *command]

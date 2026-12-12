"""The one lock every pdfium call in this process must take.

pdfium is not thread-safe, even on different documents: its state is global to the process, so two threads inside it at
once can crash the interpreter. A parse worker process runs one job at a time and never contends for it; it matters
where pdfium work runs on threads of one process (no parse pool, lane threads, tests). Every caller must take this same lock:
two locks would still let two threads into pdfium together.

Taken by the OCR jobs (``app.modules.ocr``), page counting, the rasterizer's in-process path and the VLM page reads in
``pdf_inspection``. Other pdfium users in the parsers do not take it yet.
"""

from __future__ import annotations

import threading

# Re-entrant: the garbage collector can close an abandoned page generator on a thread that already holds it.
PDFIUM_LOCK = threading.RLock()

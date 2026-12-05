"""OCR quality on a scanned corpus with per-page truth: CER, WER and word recall of the layered PDF, and whether
every page became searchable.

The corpus is not in the repository. Point ``OCR_EVAL_KIT_DIR`` at a folder with ``ocr_truth/index.json`` (entries
``{"file": "<pdf under corpus/>", "pages": n, "truth_dir": "<dir under the kit>"}``, one ``page-NNN.txt`` per page),
and ``OCR_EVAL_REPORT`` at a file to write the per-file numbers to. Tesseract and OCRmyPDF must be installed.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path

import pytest

from app.modules.ocr.cpu_chain import CpuOcrProvider
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.pipeline import add_text_layer
from app.modules.ocr.tesseract import TesseractProvider
from tests.unit.modules.ocr.real_tools.scoring import cer, page_texts, recall, wer

KIT = os.environ.get("OCR_EVAL_KIT_DIR", "")
# "chain" (default): the product's cpu_local path (OnnxTR, RapidOCR for other scripts, Tesseract fallback).
BACKEND = os.environ.get("OCR_EVAL_BACKEND", "chain")
# Budgets: the measured spike gave CER 4.45 % and recall 0.998 with Tesseract on these pages.
MAX_MEAN_CER = 0.06
MIN_MEAN_RECALL = 0.97
MIN_PAGE_RECALL = 0.90

pytestmark = [
    pytest.mark.timeout(900),
    pytest.mark.skipif(not KIT, reason="OCR_EVAL_KIT_DIR is not set"),
    pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract is not installed"),
]


async def test_the_scanned_corpus_reads_within_budget() -> None:
    kit = Path(KIT)
    index = json.loads((kit / "ocr_truth" / "index.json").read_text(encoding="utf-8"))
    limits = OcrLimits()
    rows = []
    for entry in index:
        pdf = (kit / "corpus" / entry["file"]).read_bytes()
        truths = [(kit / entry["truth_dir"] / f"page-{n:03d}.txt").read_text(encoding="utf-8") for n in range(1, entry["pages"] + 1)]
        provider = TesseractProvider(limits) if BACKEND == "tesseract" else CpuOcrProvider(limits)
        outcome = await add_text_layer(pdf, provider, limits, logging.getLogger("ocr.eval"))
        texts = page_texts(outcome.content)
        for number, (truth, text) in enumerate(zip(truths, texts, strict=True), start=1):
            rows.append({
                "file": entry["file"], "page": number, "status": outcome.status,
                "cer": round(cer(truth, text), 4), "wer": round(wer(truth, text), 4), "recall": round(recall(truth, text), 4),
            })
    summary = {
        "backend": BACKEND,
        "pages": len(rows),
        "mean_cer": round(sum(r["cer"] for r in rows) / len(rows), 4),
        "mean_wer": round(sum(r["wer"] for r in rows) / len(rows), 4),
        "mean_recall": round(sum(r["recall"] for r in rows) / len(rows), 4),
        "rows": rows,
    }
    if os.environ.get("OCR_EVAL_REPORT"):
        Path(os.environ["OCR_EVAL_REPORT"]).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}))
    assert summary["mean_cer"] <= MAX_MEAN_CER
    assert summary["mean_recall"] >= MIN_MEAN_RECALL
    assert all(r["recall"] >= MIN_PAGE_RECALL for r in rows), [r for r in rows if r["recall"] < MIN_PAGE_RECALL]

"""Pinned model files, and how OnnxTR's and RapidOCR's output maps onto the OCR contract."""

from __future__ import annotations

import hashlib
import io
from types import SimpleNamespace as NS
from typing import TYPE_CHECKING

import numpy as np
import pytest

from app.modules.ocr import models
from app.modules.ocr.models import ModelFile, ModelUnavailable, checked_path, fetch
from app.modules.ocr.onnxtr_backend import page_from_document
from app.modules.ocr.rapidocr_backend import page_from_output

if TYPE_CHECKING:
    from pathlib import Path

BYTES = b"onnx model bytes"
GOOD = ModelFile("m.onnx", "https://example.invalid/m.onnx", hashlib.sha256(BYTES).hexdigest())


def test_a_model_is_used_only_when_present_and_matching_its_hash(tmp_path: Path) -> None:
    with pytest.raises(ModelUnavailable, match="not installed"):
        checked_path(GOOD, tmp_path)
    (tmp_path / "m.onnx").write_bytes(b"tampered")
    with pytest.raises(ModelUnavailable, match="pinned hash"):
        checked_path(GOOD, tmp_path)
    (tmp_path / "m.onnx").write_bytes(BYTES)

    assert checked_path(GOOD, tmp_path) == tmp_path / "m.onnx"


def test_a_model_this_service_cannot_read_is_unavailable_not_a_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "m.onnx").write_bytes(BYTES)

    def denied(path: Path) -> str:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(models, "_sha256", denied)
    with pytest.raises(ModelUnavailable, match="cannot be read"):
        checked_path(GOOD, tmp_path)


def test_fetch_keeps_only_files_that_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    served = {"body": BYTES}
    monkeypatch.setattr(models, "SHIPPED", (GOOD,))
    monkeypatch.setattr(models.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(served["body"]))

    assert fetch(tmp_path) == [tmp_path / "m.onnx"]

    (tmp_path / "m.onnx").unlink()
    served["body"] = b"something else"
    with pytest.raises(ModelUnavailable, match="downloaded"):
        fetch(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_every_shipped_model_is_pinned_to_a_https_url_and_a_full_hash() -> None:
    for model in models.SHIPPED:
        assert model.url.startswith("https://") and model.url.endswith(model.name)
        assert len(model.sha256) == 64 and model.name.split("-")[-1].split(".")[0] == model.sha256[:8]


def _word(value: str, box: tuple[float, float, float, float], confidence: float) -> NS:
    return NS(value=value, geometry=((box[0], box[1]), (box[2], box[3])), confidence=confidence)


def test_onnxtr_words_keep_their_relative_boxes_and_confidence() -> None:
    page = NS(blocks=[NS(lines=[
        NS(geometry=((0.1, 0.1), (0.4, 0.12)), words=[_word("Invoice", (0.1, 0.1, 0.25, 0.12), 0.97), _word("0931", (0.27, 0.1, 0.4, 0.12), 0.88)]),
        NS(geometry=((0.1, 0.2), (0.2, 0.22)), words=[_word("  ", (0.1, 0.2, 0.2, 0.22), 0.5)]),
    ])])

    out = page_from_document(page, 4)

    assert (out.page_number, out.text) == (4, "Invoice 0931")
    assert out.lines[0].words[1].bbox == pytest.approx((0.27, 0.1, 0.4, 0.12))
    assert out.lines[0].confidence == pytest.approx(0.925)


def test_rapidocr_lines_use_their_word_boxes_or_spread_the_text_when_there_are_none() -> None:
    quad = lambda x0, y0, x1, y1: np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])  # noqa: E731
    output = NS(
        txts=("Invoice 0931", "Total due"),
        boxes=[quad(100, 100, 400, 120), quad(100, 200, 300, 220)],
        scores=(0.95, 0.9),
        word_results=[[("Invoice", 0.96, quad(100, 100, 250, 120)), ("0931", 0.94, quad(270, 100, 400, 120))], []],
    )

    out = page_from_output(output, 2, 1000, 1000)

    first, second = out.lines
    assert first.words[1].bbox == pytest.approx((0.27, 0.1, 0.4, 0.12))
    assert [w.text for w in second.words] == ["Total", "due"]
    assert second.words[0].bbox[0] == pytest.approx(0.1) and second.words[1].bbox[2] == pytest.approx(0.3)
    assert second.words[0].confidence == pytest.approx(0.9)

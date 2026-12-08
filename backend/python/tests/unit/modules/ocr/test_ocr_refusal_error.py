"""The OCR locality refusal is the model funnel's refusal: one class for every "not local" answer, terminal for indexing."""

from __future__ import annotations

from app.ai_mode.funnel import AI_MODE_PLACEMENT_REFUSED, ModelNotLocalError
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.ocr.provider import OCR_MODEL_NOT_LOCAL, OcrModelNotLocalError
from app.utils.llm import ModelNotAllowedError


def test_the_ocr_refusal_is_the_funnels_refusal_with_its_code() -> None:
    error = OcrModelNotLocalError("rec-1")
    assert isinstance(error, ModelNotLocalError) and isinstance(error, ModelNotAllowedError)
    assert error.code == AI_MODE_PLACEMENT_REFUSED
    assert error.answer_code is None


def test_it_stays_terminal_for_the_record_with_its_own_words() -> None:
    error = OcrModelNotLocalError("rec-1")
    assert isinstance(error, DocumentProcessingError)
    assert error.doc_id == error.record_id == "rec-1"
    assert str(error) == error.message == OCR_MODEL_NOT_LOCAL
    assert OcrModelNotLocalError().doc_id is None

"""Process-wide OCR state reset around each test."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _ocr_concurrency_read_afresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """``pipeline.ocr_concurrency`` remembers what it read of the container's memory; each test reads its own."""
    from app.modules.ocr import pipeline

    monkeypatch.setattr(pipeline, "_concurrency", {})
    yield


@pytest.fixture(autouse=True)
def _ocr_admission_state_per_test(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """The memory promised to documents and the container-wide job slots are process-wide; each test has its own, in
    its own directory, so one test's slots (or another worker's under ``-n``) never count against the next."""
    from app.modules.ocr import pipeline
    from app.services.resource_governor import shared_slots

    directory = tmp_path_factory.mktemp("ocr-jobs")
    monkeypatch.setattr(pipeline, "_claims", pipeline._Claims())
    monkeypatch.setattr(pipeline, "_job_slots", {})
    monkeypatch.setattr(shared_slots, "shared_slots_directory", lambda name: directory / name)
    yield
    for slots in pipeline._job_slots.values():
        if slots is not None:
            slots.close()

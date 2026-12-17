"""An answer that cites ``refN`` ids the turn's ref map lacks is saved without those citations: the normalizers log one
``citations.unresolved_refs`` warning with counts, so it can be counted on a running stack."""

from __future__ import annotations

import logging

import pytest

from app.utils.citations import (
    normalize_citations_and_chunks,
    normalize_citations_and_chunks_for_agent,
)
from tests.support.log_capture import logged_line

URL = "https://app.test/record/rec-1/preview#blockIndex=0"
SECRET = "Quillmarsh passphrase ZEPHYR"


@pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
def test_refs_the_map_lacks_are_logged_with_counts_only(normalize, caplog: pytest.LogCaptureFixture) -> None:
    text = f"{SECRET} [source](ref1), and more [source](ref8) and [source](ref22)."
    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        normalize(text, [], ref_to_url={"ref1": URL})
    line = logged_line(caplog.records, logging.WARNING, "citations.unresolved_refs")
    assert (line.cited, line.unresolved, line.has_ref_map) == (3, 2, True)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
def test_resolved_refs_log_nothing(normalize, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        normalize("A fact [source](ref1).", [], ref_to_url={"ref1": URL})
        normalize("No citations at all.", [], ref_to_url={})
    assert "citations.unresolved_refs" not in caplog.text


def test_a_missing_ref_map_is_said() -> None:
    from app.utils.citations import _log_unresolved_refs

    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("app.utils.citations")
    handler = _Keep(level=logging.WARNING)
    logger.addHandler(handler)
    try:
        _log_unresolved_refs("A fact [source](ref3).", None)
    finally:
        logger.removeHandler(handler)
    line = logged_line(records, logging.WARNING, "citations.unresolved_refs")
    assert (line.cited, line.unresolved, line.has_ref_map) == (1, 1, False)

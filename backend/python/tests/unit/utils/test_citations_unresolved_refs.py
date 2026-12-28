"""An answer that cites ``refN`` ids the turn's ref map lacks is saved without those citations: a finished answer's
normalization (``report_unresolved=True``) logs one ``citations.unresolved_refs`` warning with counts, so it can be
counted on a running stack. Live refreshes normalize the same growing text many times and log nothing."""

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
        normalize(text, [], ref_to_url={"ref1": URL}, report_unresolved=True)
    line = logged_line(caplog.records, logging.WARNING, "citations.unresolved_refs")
    assert (line.cited, line.unresolved, line.has_ref_map) == (3, 2, True)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
def test_resolved_refs_log_nothing(normalize, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        normalize("A fact [source](ref1).", [], ref_to_url={"ref1": URL}, report_unresolved=True)
        normalize("No citations at all.", [], ref_to_url={}, report_unresolved=True)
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


@pytest.mark.parametrize("normalize", [normalize_citations_and_chunks, normalize_citations_and_chunks_for_agent])
def test_a_live_refresh_logs_nothing(normalize, caplog: pytest.LogCaptureFixture) -> None:
    # The streamer re-normalizes the growing answer every refresh: only the finished answer reports.
    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        for _ in range(5):
            normalize("A fact [source](ref8).", [], ref_to_url={"ref1": URL})
    assert "citations.unresolved_refs" not in caplog.text


@pytest.mark.parametrize("text", [
    "A fact [ref8].",                       # bracketed id
    "A fact [source](ref1, ref8).",         # grouped ids, one known
    "A fact [source](https://ref8.xyz).",   # the tiny URL the model is shown
])
def test_every_citation_form_the_normalizer_reads_is_counted(text: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        normalize_citations_and_chunks(text, [], ref_to_url={"ref1": URL}, report_unresolved=True)
    line = logged_line(caplog.records, logging.WARNING, "citations.unresolved_refs")
    assert line.unresolved == 1


def test_citations_a_caller_dropped_before_are_folded_into_the_one_warning(caplog: pytest.LogCaptureFixture) -> None:
    # A Private turn or an engine removes citations of sources the turn never showed before normalizing: one warning
    # counts them with the text's own.
    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        normalize_citations_and_chunks("A fact [source](ref1).", [], ref_to_url={"ref1": URL}, report_unresolved=True,
                                       dropped_before=2)
    line = logged_line(caplog.records, logging.WARNING, "citations.unresolved_refs")
    assert (line.cited, line.unresolved, line.dropped_before) == (3, 2, 2)


def test_an_answer_whose_every_text_part_was_removed_still_reports(caplog: pytest.LogCaptureFixture) -> None:
    # A Private answer that was only `[source](ref8)`: filtering emptied its one text part before normalizing.
    from app.agents.agent_loop.respond import AnswerFinalizer

    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        result = AnswerFinalizer._normalize_all_parts_citations(
            None, [{"type": "text", "content": ""}], [], [], {"ref1": URL}, {}, [], dropped_before=1,
        )
    assert result == ("", [])
    line = logged_line(caplog.records, logging.WARNING, "citations.unresolved_refs")
    assert (line.unresolved, line.dropped_before) == (1, 1)


def test_an_empty_answer_with_nothing_removed_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    from app.agents.agent_loop.respond import AnswerFinalizer

    with caplog.at_level(logging.WARNING, logger="app.utils.citations"):
        AnswerFinalizer._normalize_all_parts_citations(None, [], [], [], {"ref1": URL}, {}, [])
    assert "citations.unresolved_refs" not in caplog.text


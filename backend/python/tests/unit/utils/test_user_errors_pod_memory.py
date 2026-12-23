"""A parse pod too small for a file: the record fails once, with the pod's own sentence."""
from __future__ import annotations

import pytest

from app.services.messaging.error_classifier import MessageErrorClassifier
from app.services.parsing.client import ParsingClientError
from app.services.parsing.interface import ParseErrorCode
from app.utils import user_errors as ue

SENTENCE = "This server does not have enough memory to read this kind of file. Ask your administrator to give the parsing service at least 4 GiB."


@pytest.mark.parametrize("code", [ParseErrorCode.POD_MEMORY_TOO_SMALL, ParseErrorCode.PARSE_FAILED])
def test_the_record_stores_the_sentence_for_a_new_and_an_older_caller(code: ParseErrorCode) -> None:
    # an indexer that does not know the new code maps it to PARSE_FAILED and keeps the details
    exc = ParsingClientError(code, "The parsing service does not have enough memory for this file.", {"user_reason": SENTENCE})
    assert ue.to_user_reason(exc) == SENTENCE


def test_a_message_that_says_too_large_does_not_pick_the_file_too_large_hint() -> None:
    exc = ParsingClientError(
        ParseErrorCode.POD_MEMORY_TOO_SMALL, "the file is too large, exceeds the maximum", {"user_reason": SENTENCE}
    )
    assert ue.to_user_reason(exc) == SENTENCE
    assert ue.to_user_reason(exc) != ue.FILE_TOO_LARGE


def test_the_error_is_terminal_not_a_wait_for_capacity() -> None:
    exc = ParsingClientError(ParseErrorCode.POD_MEMORY_TOO_SMALL, "x", {"user_reason": SENTENCE})
    assert MessageErrorClassifier.classify_by_exception(exc) == "terminal"
    assert ue.to_user_reason(exc) != ue.SERVER_TOO_BUSY


def test_the_pod_full_429_is_still_a_wait() -> None:
    exc = ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "busy", {"reason": "pod_memory"})
    assert MessageErrorClassifier.classify_by_exception(exc) != "terminal"

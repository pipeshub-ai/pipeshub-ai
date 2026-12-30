"""One part of a sync that failed while the run goes on: ``log_skipped_part``."""
import logging

import pytest

from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    reset_run_stats,
)
from app.utils.api_call import ApiCallError
from app.utils.error_class import log_skipped_failure, log_skipped_part


def _raised(exc: Exception, cause: Exception | None = None) -> Exception:
    try:
        raise exc from cause
    except Exception as caught:
        return caught


def _line(caplog: pytest.LogCaptureFixture, exc: Exception, message: str, *args: object) -> logging.LogRecord:
    logger = logging.getLogger("test.skipped_part")
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        log_skipped_part(logger, exc, message, *args)
    (record,) = [r for r in caplog.records if r.name == logger.name]
    return record


@pytest.mark.parametrize(("exc", "reason"), [
    (ApiCallError("refused SENTINEL", 403), "forbidden (ApiCallError, HTTP 403)"),
    (ApiCallError("down SENTINEL", 503), "unavailable (ApiCallError, HTTP 503)"),
    (TimeoutError(), "timeout (TimeoutError)"),
])
def test_a_failed_part_is_a_warning_with_its_reason_and_no_stack(
    caplog: pytest.LogCaptureFixture, exc: Exception, reason: str,
) -> None:
    line = _line(caplog, _raised(exc), "Could not sync folder %s", "f1")
    assert (line.levelno, line.exc_info) == (logging.WARNING, None)
    assert line.getMessage() == f"Could not sync folder f1 | reason={reason}"  # a caller that left the text out keeps it out
    assert line.filename == "test_skipped_part_line.py"  # the caller's place, not the helper's


@pytest.mark.parametrize("wrapped", [False, True])
def test_our_own_bug_stays_an_error_with_its_stack(caplog: pytest.LogCaptureFixture, wrapped: bool) -> None:
    bug = _raised(TypeError("'int' object is not iterable"))
    line = _line(caplog, _raised(RuntimeError("folder f1"), bug) if wrapped else bug, "Could not sync folder f1")
    assert line.levelno == logging.ERROR
    assert line.exc_info


def test_the_cause_is_named_and_a_percent_sign_in_the_message_is_kept(caplog: pytest.LogCaptureFixture) -> None:
    exc = _raised(RuntimeError("an attachment could not be read"), ApiCallError("Not found", 404))
    line = _line(caplog, exc, f"Failed to process 100% plan.pdf: {exc}")
    assert line.getMessage() == (
        "Failed to process 100% plan.pdf: an attachment could not be read | cause=ApiCallError: Not found"
    )


def test_a_run_counts_the_parts_it_failed_on(caplog: pytest.LogCaptureFixture) -> None:
    stats = SyncRunStats()
    token = bind_run_stats(stats)
    try:
        _line(caplog, _raised(ApiCallError("down", 503)), "Could not sync folder f1")
    finally:
        reset_run_stats(token)
    before = len(caplog.records)
    log_skipped_part(logging.getLogger("test.skipped_part"), _raised(TimeoutError()), "outside a run")
    assert len(caplog.records) == before + 1
    assert stats.end_fields()["parts_failed"] == 1


@pytest.mark.parametrize(("exc", "level"), [(RuntimeError("SENTINEL"), logging.WARNING), (TypeError("SENTINEL"), logging.ERROR)])
def test_the_typed_line_follows_the_same_rule_and_is_counted(
    caplog: pytest.LogCaptureFixture, exc: Exception, level: int,
) -> None:
    stats, logger = SyncRunStats(), logging.getLogger("test.skipped_part")
    token = bind_run_stats(stats)
    try:
        with caplog.at_level(logging.DEBUG, logger=logger.name):
            log_skipped_failure(logger, "bucket.failed", _raised(exc), include_error_text=False, bucket="b1")
    finally:
        reset_run_stats(token)
    (line,) = [r for r in caplog.records if r.name == logger.name]
    assert (line.levelno, line.getMessage(), line.filename) == (level, "bucket.failed", "test_skipped_part_line.py")
    assert "SENTINEL" not in str(vars(line))
    assert stats.end_fields()["parts_failed"] == 1

"""One part of a sync that failed while the run goes on: ``log_skipped_part``."""
import logging

import pytest

from app.utils.api_call import ApiCallError
from app.utils.error_class import log_skipped_part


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


@pytest.mark.parametrize("exc", [ApiCallError("refused", 403), ApiCallError("down", 503), TimeoutError(), Exception("no status")])
def test_a_failed_part_is_a_warning_without_a_stack(caplog: pytest.LogCaptureFixture, exc: Exception) -> None:
    line = _line(caplog, _raised(exc), "Could not sync folder %s", "f1")
    assert (line.levelno, line.getMessage(), line.exc_info) == (logging.WARNING, "Could not sync folder f1", None)
    assert line.filename == "test_skipped_part_line.py"  # the caller's place, not the helper's


@pytest.mark.parametrize("wrapped", [False, True])
def test_our_own_bug_stays_an_error_with_its_stack(caplog: pytest.LogCaptureFixture, wrapped: bool) -> None:  # noqa: FBT001
    bug = _raised(TypeError("'int' object is not iterable"))
    line = _line(caplog, _raised(RuntimeError("folder f1"), bug) if wrapped else bug, "Could not sync folder f1")
    assert line.levelno == logging.ERROR
    assert line.exc_info


def test_the_cause_is_named_and_a_percent_sign_in_the_message_is_kept(caplog: pytest.LogCaptureFixture) -> None:
    exc = _raised(RuntimeError("an attachment could not be read"), ApiCallError("Not found", 404))
    line = _line(caplog, exc, "Failed to process 100% plan.pdf")
    assert line.getMessage() == "Failed to process 100% plan.pdf | cause=ApiCallError: Not found"

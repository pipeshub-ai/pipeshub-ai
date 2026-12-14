"""Unit tests for app.utils.semaphore_logger."""

import logging
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.utils.semaphore_logger import SemaphoreLogger, get_timestamp


@pytest.fixture(autouse=True)
def reset_logger():
    """Reset SemaphoreLogger state before each test."""
    SemaphoreLogger._logger = None
    SemaphoreLogger._enabled = True
    yield
    SemaphoreLogger._logger = None
    SemaphoreLogger._enabled = True


@pytest.fixture(autouse=True)
def _writable_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The logger writes ./logs; keep that out of the source tree and off read-only mounts."""
    monkeypatch.chdir(tmp_path)


class TestGetTimestamp:
    def test_returns_float(self):
        ts = get_timestamp()
        assert isinstance(ts, float)

    def test_close_to_current_time(self):
        before = time.time()
        ts = get_timestamp()
        after = time.time()
        assert before <= ts <= after


class TestSemaphoreLoggerGetLogger:
    def test_creates_logger_with_correct_name(self):
        logger = SemaphoreLogger._get_logger()
        assert logger.name == "semaphore_debug"

    def test_returns_same_logger(self):
        logger1 = SemaphoreLogger._get_logger()
        logger2 = SemaphoreLogger._get_logger()
        assert logger1 is logger2

    def test_logger_has_handler(self):
        _fresh_semaphore_logger()
        logger = SemaphoreLogger._get_logger()
        assert len(logger.handlers) >= 1

    def test_disabled_via_env(self, monkeypatch):
        monkeypatch.setenv("SEMAPHORE_DEBUG_ENABLED", "false")
        SemaphoreLogger._logger = None
        SemaphoreLogger._get_logger()
        assert SemaphoreLogger._enabled is False


def _fresh_semaphore_logger() -> logging.Logger:
    """Reset the shared 'semaphore_debug' logger inside the test body.

    pytest's logging plugin attaches capture handlers during the call phase and an
    earlier test may have set propagate=False, so a setup-time fixture is not enough:
    with a handler already present, _get_logger skips its own setup.
    """
    lg = logging.getLogger("semaphore_debug")
    # Only detach: handlers present now may be inherited (capture handlers, or ones the
    # restore fixture puts back at teardown), and closing them would break that.
    for h in list(lg.handlers):
        lg.removeHandler(h)
    lg.propagate = True
    lg.setLevel(logging.NOTSET)
    SemaphoreLogger._logger = None
    return lg


class TestSemaphoreLoggerUnwritableLogDir:
    """A read-only working directory must not break the first caller."""

    @pytest.fixture(autouse=True)
    def restore_logger(self) -> Iterator[None]:
        lg = logging.getLogger("semaphore_debug")
        saved = (list(lg.handlers), lg.propagate, lg.level)
        yield
        for h in list(lg.handlers):
            if h not in saved[0]:
                lg.removeHandler(h)
                h.close()
        lg.handlers[:] = saved[0]
        lg.propagate, lg.level = saved[1], saved[2]

    def test_read_only_cwd_does_not_raise_for_the_first_caller(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        ro = tmp_path / "ro"
        ro.mkdir()
        ro.chmod(0o555)
        monkeypatch.chdir(ro)
        if os.access(ro, os.W_OK):
            pytest.skip("directory is writable (running as root)")
        lg = _fresh_semaphore_logger()
        try:
            with caplog.at_level(logging.DEBUG):
                SemaphoreLogger.log_message_start("m1", "topic", 0, 1)  # first call: used to raise
                SemaphoreLogger.log_message_start("m2", "topic", 0, 2)
        finally:
            ro.chmod(0o755)
        assert not (ro / "logs").exists()
        assert lg.handlers == []
        assert lg.propagate is True

    def test_makedirs_failure_leaves_no_half_built_logger(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*a: object, **k: object) -> None:
            raise PermissionError("read-only file system")

        monkeypatch.setattr(os, "makedirs", boom)
        lg = _fresh_semaphore_logger()
        first = SemaphoreLogger._get_logger()  # must not raise
        second = SemaphoreLogger._get_logger()
        assert first is second is lg
        assert lg.handlers == []

    def test_file_handler_failure_falls_back_too(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)

        def boom(*a: object, **k: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(logging, "FileHandler", boom)
        lg = _fresh_semaphore_logger()
        assert SemaphoreLogger._get_logger() is lg
        assert lg.handlers == []
        assert lg.propagate is True

    def test_fallback_adds_no_handler_and_logs_one_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def boom(*a: object, **k: object) -> None:
            raise PermissionError("read-only file system")

        monkeypatch.setattr(os, "makedirs", boom)
        lg = _fresh_semaphore_logger()
        with caplog.at_level(logging.WARNING):
            SemaphoreLogger.log_message_start("m1", "t", 0, 1)  # DEBUG: below the app's level
            SemaphoreLogger.log_message_error("m1", "bad")      # ERROR: shown
        assert lg.handlers == []  # no console handler of our own
        assert lg.level == logging.NOTSET  # the app's level decides
        sem = [r for r in caplog.records if r.name == "semaphore_debug"]
        assert [r.levelno for r in sem] == [logging.WARNING, logging.ERROR]
        assert sem[0].event_name == "semaphore_log.file_unavailable"
        assert sem[0].error_type == "PermissionError"
        assert not hasattr(sem[0], "error_message")
        assert "read-only file system" not in caplog.text

    def test_fallback_debug_lines_follow_the_app_level(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def boom(*a: object, **k: object) -> None:
            raise PermissionError("read-only file system")

        monkeypatch.setattr(os, "makedirs", boom)
        _fresh_semaphore_logger()
        with caplog.at_level(logging.DEBUG):
            SemaphoreLogger.log_message_start("m9", "t", 0, 1)
        assert any("m9" in r.getMessage() for r in caplog.records)

    def test_concurrent_first_callers_build_one_handler(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        real_makedirs = os.makedirs

        def slow_makedirs(*a: object, **k: object) -> None:
            time.sleep(0.05)  # widen the window between the check and addHandler
            real_makedirs(*a, **k)  # type: ignore[arg-type]

        monkeypatch.setattr(os, "makedirs", slow_makedirs)
        lg = _fresh_semaphore_logger()
        barrier = threading.Barrier(16)
        out: list[logging.Logger] = []

        def first_call() -> None:
            barrier.wait()
            out.append(SemaphoreLogger._get_logger())

        threads = [threading.Thread(target=first_call) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(out) == 16 and all(x is lg for x in out)
        assert [type(h) for h in lg.handlers] == [logging.FileHandler]


class TestSemaphoreLoggerWhenDisabled:
    def test_acquire_attempt_noop(self):
        SemaphoreLogger._enabled = False
        mock_logger = MagicMock()
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_acquire_attempt("parse", "msg1", 2, 3, 4, 5)
        mock_logger.debug.assert_not_called()

    def test_acquired_noop(self):
        SemaphoreLogger._enabled = False
        mock_logger = MagicMock()
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_acquired("msg1", 2, 3, 4, 5)
        mock_logger.debug.assert_not_called()

    def test_release_noop(self):
        SemaphoreLogger._enabled = False
        mock_logger = MagicMock()
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_release("parse", "msg1", 2, 3)
        mock_logger.debug.assert_not_called()

    def test_phase_transition_noop(self):
        SemaphoreLogger._enabled = False
        mock_logger = MagicMock()
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_phase_transition("msg1", "parsing_complete")
        mock_logger.debug.assert_not_called()

    def test_semaphore_state_noop(self):
        SemaphoreLogger._enabled = False
        mock_logger = MagicMock()
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_state(2, 3, 4, 5, 6)
        mock_logger.debug.assert_not_called()

    def test_message_start_noop(self):
        SemaphoreLogger._enabled = False
        mock_logger = MagicMock()
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_message_start("msg1", "topic", 0, 1)
        mock_logger.debug.assert_not_called()

    def test_message_error_noop(self):
        SemaphoreLogger._enabled = False
        mock_logger = MagicMock()
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_message_error("msg1", "boom")
        mock_logger.error.assert_not_called()


class TestSemaphoreLoggerWhenEnabled:
    def test_acquire_attempt_logs(self):
        mock_logger = MagicMock(spec=logging.Logger)
        mock_logger.handlers = [MagicMock()]
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_acquire_attempt("parse", "msg1", 2, 3, 4, 5)
        mock_logger.debug.assert_called_once()
        msg = mock_logger.debug.call_args[0][0]
        assert "msg1" in msg
        assert "ACQUIRE_ATTEMPT" in msg

    def test_acquired_logs_with_wait_time(self):
        mock_logger = MagicMock(spec=logging.Logger)
        mock_logger.handlers = [MagicMock()]
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_acquired("msg1", 2, 3, 4, 5, wait_time_ms=42.5)
        mock_logger.debug.assert_called_once()
        msg = mock_logger.debug.call_args[0][0]
        assert "ACQUIRED" in msg
        assert "42.50" in msg

    def test_acquired_logs_without_wait_time(self):
        mock_logger = MagicMock(spec=logging.Logger)
        mock_logger.handlers = [MagicMock()]
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_acquired("msg1", 2, 3, 4, 5)
        msg = mock_logger.debug.call_args[0][0]
        assert "wait_time" not in msg

    def test_release_logs_with_duration_and_reason(self):
        mock_logger = MagicMock(spec=logging.Logger)
        mock_logger.handlers = [MagicMock()]
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_release("parse", "msg1", 2, 3, duration=1.5, reason="done")
        msg = mock_logger.debug.call_args[0][0]
        assert "RELEASE" in msg
        assert "1.50" in msg
        assert "done" in msg

    def test_phase_transition_logs(self):
        mock_logger = MagicMock(spec=logging.Logger)
        mock_logger.handlers = [MagicMock()]
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_phase_transition("msg1", "indexing_complete", record_id="r1", duration=2.0)
        msg = mock_logger.debug.call_args[0][0]
        assert "PHASE_COMPLETE" in msg
        assert "r1" in msg

    def test_semaphore_state_with_message_id(self):
        mock_logger = MagicMock(spec=logging.Logger)
        mock_logger.handlers = [MagicMock()]
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_state(2, 3, 4, 5, 6, message_id="msg1")
        msg = mock_logger.debug.call_args[0][0]
        assert "STATE" in msg
        assert "msg1" in msg

    def test_semaphore_state_without_message_id(self):
        mock_logger = MagicMock(spec=logging.Logger)
        mock_logger.handlers = [MagicMock()]
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_semaphore_state(2, 3, 4, 5, 6)
        msg = mock_logger.debug.call_args[0][0]
        assert "STATE" in msg

    def test_message_start_logs(self):
        mock_logger = MagicMock(spec=logging.Logger)
        mock_logger.handlers = [MagicMock()]
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_message_start("msg1", "my-topic", 2, 100)
        msg = mock_logger.debug.call_args[0][0]
        assert "MESSAGE_START" in msg
        assert "my-topic" in msg

    def test_message_error_logs(self):
        mock_logger = MagicMock(spec=logging.Logger)
        mock_logger.handlers = [MagicMock()]
        SemaphoreLogger._logger = mock_logger
        SemaphoreLogger.log_message_error("msg1", "something broke")
        mock_logger.error.assert_called_once()
        msg = mock_logger.error.call_args[0][0]
        assert "ERROR" in msg
        assert "something broke" in msg

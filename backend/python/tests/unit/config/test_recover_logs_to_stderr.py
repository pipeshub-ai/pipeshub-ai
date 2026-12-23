"""The recover command runs beside the services, often as another user: it must never create or write the services'
logs/*.log files (a root-owned one stops every service from starting)."""

import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.utils.logger as service_logs
from app.config import recover_main


def test_recover_writes_no_service_log_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(service_logs, "_file_logs_allowed", True)
    monkeypatch.setattr("sys.argv", ["recover_main", "list"])
    with patch.object(recover_main, "run", AsyncMock(return_value=0)), pytest.raises(SystemExit):
        recover_main.main()

    logger = service_logs.create_logger("recover-test-store")
    try:
        assert not (tmp_path / "logs").exists()
        assert not [h for h in logger.handlers if isinstance(h, logging.FileHandler)]
    finally:
        logger.handlers.clear()


def test_recover_logs_to_stderr_not_into_its_report(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    console = logging.StreamHandler(sys.stdout)
    logging.getLogger().addHandler(console)
    # main() turns file logs off for the process; restore the switch so later tests' loggers still get their files.
    monkeypatch.setattr(service_logs, "_file_logs_allowed", service_logs._file_logs_allowed)
    monkeypatch.setattr("sys.argv", ["recover_main", "list"])
    try:
        with patch.object(recover_main, "run", AsyncMock(return_value=0)), pytest.raises(SystemExit):
            recover_main.main()
        assert console.stream is sys.stderr
    finally:
        logging.getLogger().removeHandler(console)

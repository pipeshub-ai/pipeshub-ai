"""The folder's ``caplog`` (``log_capture``) captures what the tests here read, with pytest's logging plugin loaded or not
(permission-conformance.yml runs this folder with ``-p no:logging``)."""

from __future__ import annotations

import logging

from .log_capture import LogCapture


def test_it_captures_records_text_and_levels(caplog: LogCapture) -> None:
    log = logging.getLogger("tests.permissions.log_capture_check")
    with caplog.at_level(logging.ERROR):
        log.error("could not recover %s", "connector A")
        log.info("not shown at ERROR")
    assert isinstance(caplog, LogCapture)
    assert any(r.levelname == "ERROR" and "connector A" in r.getMessage() for r in caplog.records)
    assert "could not recover connector A" in caplog.text and "not shown" not in caplog.text
    assert caplog.messages[-1] == "could not recover connector A"
    caplog.clear()
    assert caplog.records == [] and caplog.text == ""

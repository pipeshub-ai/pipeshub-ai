"""``caplog`` for this folder, whether or not pytest's logging plugin is loaded.

permission-conformance.yml runs these files with ``-p no:logging`` (it keeps the store suites' logs out of the reports), which takes the
built-in ``caplog`` away: a test that asks for it then errors at setup. This one captures the same way, a handler on the root logger for
the test's life, and has the parts the tests here use (``records``, ``text``, ``messages``, ``at_level``, ``set_level``, ``clear``).
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator


class _Handler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=0)
        self.records: list[logging.LogRecord] = []
        self.setFormatter(logging.Formatter("%(levelname)-8s %(name)s:%(filename)s:%(lineno)d %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class LogCapture:
    def __init__(self, handler: _Handler) -> None:
        self.handler = handler
        self._restore: list[tuple[logging.Logger, int]] = []

    @property
    def records(self) -> list[logging.LogRecord]:
        return self.handler.records

    @property
    def messages(self) -> list[str]:
        return [r.getMessage() for r in self.records]

    @property
    def text(self) -> str:
        return "\n".join(self.handler.format(r) for r in self.records)

    def clear(self) -> None:
        self.handler.records.clear()

    def set_level(self, level: int | str, logger: str | None = None) -> None:
        target = logging.getLogger(logger)
        self._restore.append((target, target.level))
        target.setLevel(level)

    @contextlib.contextmanager
    def at_level(self, level: int | str, logger: str | None = None) -> Iterator[None]:
        target = logging.getLogger(logger)
        before = target.level
        target.setLevel(level)
        try:
            yield
        finally:
            target.setLevel(before)

    def _undo(self) -> None:
        for target, level in reversed(self._restore):
            target.setLevel(level)


@pytest.fixture
def caplog() -> Iterator[LogCapture]:
    handler = _Handler()
    root = logging.getLogger()
    root.addHandler(handler)
    capture = LogCapture(handler)
    try:
        yield capture
    finally:
        capture._undo()
        root.removeHandler(handler)

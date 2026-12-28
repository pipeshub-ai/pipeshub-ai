"""Assert that no personal value or error text reached the logs (docs/logging.md, "Personal data", ``log_failure``).

A line carries a value in its message, its fields (bound or ``extra=``), its traceback or its
stack (``exc_text``, where ``log_failure`` writes it when it keeps no ``exc_info``), so all are
searched, as every log format renders them. Matching ignores case: code lowercases emails. Pass
the email whole and the first and last names separately. The record helpers fail when nothing
was logged, so a test whose logger was silenced cannot pass.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.utils.logger import log_record_fields

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from unittest.mock import Mock

LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log"})


#: A public handler whose body lives in a helper writes its log lines under the helper's function name. The helper is the same source: lines from
#: either are the handler's own. ``test_access_read_failure_logs.py`` pins that each helper exists, so a rename cannot silently narrow the check.
HANDLER_HELPERS: dict[str, tuple[str, ...]] = {"search_with_filters": ("_search_with_filters_once",)}


def _rendered(record: logging.LogRecord) -> str:
    parts = [record.getMessage(), *(f"{k}={v}" for k, v in log_record_fields(record).items())]
    if record.exc_info:
        parts.append(logging.Formatter().formatException(record.exc_info))
    if record.exc_text:
        parts.append(record.exc_text)
    if record.stack_info:
        parts.append(record.stack_info)
    return "\n".join(parts)


def _strings(value: Any, path: frozenset[int] = frozenset()) -> Iterator[str]:  # noqa: ANN401
    """Each string a logged value holds, unescaped: dict keys and values, and container items, at any depth.

    A container already on the current path (one that holds itself) is not entered again.
    """
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        if id(value) in path:
            return
        path = path | {id(value)}
        items = (x for kv in value.items() for x in kv) if isinstance(value, dict) else iter(value)
        for v in items:
            yield from _strings(v, path)
    else:
        yield str(value)


def _assert_absent(lines: list[str], values: Sequence[str]) -> None:
    for value in values:
        hits = [line for line in lines if value.lower() in line.lower()]
        assert not hits, f"{value!r} was logged: {hits[0]!r}"


def assert_not_logged(records: Sequence[logging.LogRecord], *values: str) -> None:
    """None of ``values`` is in any of ``records`` (``caplog.records``, or a handler's list)."""
    assert records, "no log records were captured; check the logger name and level the test captures"
    _assert_absent([_rendered(r) for r in records], values)


def assert_text_free(records: Sequence[logging.LogRecord], *values: str) -> None:
    """None of ``values`` is in any of ``records``, and none carries ``log_failure``'s ``error_message`` (the error's text).

    With no ``values`` only ``error_message`` is checked: pass the strings the test's errors carry.
    """
    assert_not_logged(records, *values)
    carrying = [r.getMessage() for r in records if log_record_fields(r).get("error_message") is not None]
    assert not carrying, f"error text was logged: error_message on {carrying}"


def assert_event_absent(records: Sequence[logging.LogRecord], event: str) -> None:
    """No record of ``records`` is the ``event`` line. Unlike ``assert_not_logged`` it accepts an empty capture: for a call that logs nothing when it succeeds."""
    hits = [r.getMessage() for r in records if r.getMessage() == event]
    assert not hits, f"{event!r} was logged {len(hits)} time(s)"


def logged_line(records: Sequence[logging.LogRecord], level: int, *values: str) -> logging.LogRecord:
    """The one record at ``level`` whose message, fields or stack hold every one of ``values`` (case ignored)."""
    assert records, "no log records were captured; check the logger name and level the test captures"
    hits = [r for r in records if r.levelno == level and all(v.lower() in _rendered(r).lower() for v in values)]
    assert len(hits) == 1, (
        f"expected one {logging.getLevelName(level)} line with {values!r}, got {len(hits)}: {[r.getMessage() for r in records]}"
    )
    return hits[0]


def failure_line(
    records: Sequence[logging.LogRecord], event: str, error_class: str, level: int, *values: str, handler: str | None = None,
) -> dict[str, object]:
    """The one ``event`` record, checked as a text-free ``log_failure`` line of ``error_class`` at ``level``; its fields.

    Text-free: none of ``values``, no ``error_message`` and no ``exc_info`` (the stack, if any, is the masked ``exc_text``).
    With ``handler`` (a function name) it is also the only record carrying an error, and the only WARNING-or-above record
    ``handler`` wrote: the failure is logged once, at the layer that handles it.
    """
    messages = [r.getMessage() for r in records]
    lines = [r for r in records if r.getMessage() == event]
    assert len(lines) == 1, f"expected one {event!r} line, got {len(lines)}: {messages}"
    line, fields = lines[0], log_record_fields(lines[0])
    got = (fields.get("outcome"), fields.get("error_class"), logging.getLevelName(line.levelno))
    assert got == ("failure", error_class, logging.getLevelName(level)), f"{event!r} is (outcome, class, level) {got}"
    assert line.exc_info is None, f"{event!r} carries exc_info: a formatter would print the error's text"
    assert_text_free(lines, *values)
    if handler is not None:
        carrying = [
            r.getMessage()
            for r in records
            if getattr(r, "error_type", None) or r.exc_info or r.exc_text
            or log_record_fields(r).get("error_message") is not None
        ]
        assert carrying == [event], f"records carrying an error: {carrying}, expected only {event!r}"
        sources = {handler, *HANDLER_HELPERS.get(handler, ())}
        warned = [r.getMessage() for r in records if r.funcName in sources and r.levelno >= logging.WARNING]
        assert warned == [event], f"{handler} wrote WARNING-or-above {warned}, expected only {event!r}"
    return fields


def assert_not_logged_mock(logger: Mock, *values: str) -> None:
    """None of ``values`` is in any log-level call on a mock logger: its args and kwargs, ``extra=`` and an exception
    passed as an arg or as ``exc_info=exc`` included. A mock records no traceback for ``exc_info=True`` or
    ``logger.exception(...)``; test those with :func:`assert_not_logged` on a real logger."""
    calls = [c for c in logger.mock_calls if c[0].rsplit(".", 1)[-1] in LOG_METHODS]
    assert calls, "the mock logger got no log-level calls"
    # repr leads, for the failure message; the raw strings follow, as repr escapes quotes and backslashes.
    _assert_absent(["\n".join([repr(c), *_strings((c.args, c.kwargs))]) for c in calls], values)


def warnings_of(logger: Mock) -> list[object]:
    """The WARNING calls of a mocked logger, by ``warning(...)`` or ``log(WARNING, ...)``."""
    return [*logger.warning.call_args_list, *(c for c in logger.log.call_args_list if c.args[0] == logging.WARNING)]

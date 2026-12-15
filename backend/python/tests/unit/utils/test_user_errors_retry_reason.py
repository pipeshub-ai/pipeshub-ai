"""``retry_reason`` stores what a handed-back record says it waits for."""
from __future__ import annotations

import ast
import inspect

import pytest

from app.exceptions.indexing_exceptions import IndexingError
from app.services.docling.client import DoclingNotServing
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.utils import user_errors
from app.utils.user_errors import (
    RETRY_SCHEDULED,
    WAITING_FOR_PARSING_CAPACITY,
    retry_reason,
)


class _Waiter(Exception):
    def __init__(self, queued_reason) -> None:
        super().__init__("waiting")
        self.queued_reason = queued_reason


def _caused_by(outer: Exception, cause: BaseException) -> Exception:
    outer.__cause__ = cause
    return outer


def test_queued_reason() -> None:
    assert retry_reason(_Waiter(WAITING_FOR_PARSING_CAPACITY)) == WAITING_FOR_PARSING_CAPACITY
    assert retry_reason(_caused_by(RuntimeError("wrapped"), _Waiter("custom wait"))) == "custom wait"
    assert retry_reason(_caused_by(IndexingError("wrapped"), _Waiter("custom wait"))) == "custom wait"
    assert retry_reason(RuntimeError("plain")) == RETRY_SCHEDULED
    assert retry_reason(None) == RETRY_SCHEDULED


def test_the_exceptions_that_wait_carry_the_text() -> None:
    assert RequeueWithoutAttempt().queued_reason is None
    assert DoclingNotServing("down").queued_reason == WAITING_FOR_PARSING_CAPACITY
    assert WAITING_FOR_PARSING_CAPACITY.startswith("Waiting for parsing capacity")


def test_context_only_ignored() -> None:
    try:
        try:
            raise _Waiter(WAITING_FOR_PARSING_CAPACITY)
        except _Waiter:
            raise RuntimeError("unrelated") from None
    except RuntimeError as exc:
        assert exc.__context__ is not None
        assert retry_reason(exc) == RETRY_SCHEDULED


def test_cyclic_cause() -> None:
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert retry_reason(a) == RETRY_SCHEDULED
    selfish = RuntimeError("self")
    selfish.__cause__ = selfish
    assert retry_reason(selfish) == RETRY_SCHEDULED


@pytest.mark.parametrize("value", ["", None, 3, ["x"]])
def test_only_a_non_empty_string_counts(value) -> None:
    assert retry_reason(_Waiter(value)) == RETRY_SCHEDULED


def test_duck_typed() -> None:
    class Plain:
        queued_reason = "plain class"

    class Boxed(Exception):  # not a RequeueWithoutAttempt
        queued_reason = "boxed"

    assert retry_reason(_caused_by(RuntimeError("x"), Boxed())) == "boxed"
    assert retry_reason(Plain()) == "plain class"  # type: ignore[arg-type]


def test_single_helper() -> None:
    tree = ast.parse(inspect.getsource(user_errors))
    helpers = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and "queued_reason" in n.name]
    assert helpers == ["_queued_reason_of"]
    assert "consumer_concurrency" not in inspect.getsource(user_errors)

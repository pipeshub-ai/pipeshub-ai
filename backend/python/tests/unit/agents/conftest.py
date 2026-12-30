"""Tests here drive the agent loop's entry points directly, below the HTTP routes,
so the loop's own caller check is admitted for them (`tests/support/loop_caller.py`)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.utils import conversation_tasks
from tests.support.loop_caller import admit_loop_callers

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _loop_caller_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    admit_loop_callers(monkeypatch)


@pytest.fixture(autouse=True)
def _no_tasks_left_for_the_next_test() -> Iterator[None]:
    """Many tests share the chat id "conv-1": a task one of them leaves registered would be collected by another's answer."""
    yield
    conversation_tasks._conversation_tasks.clear()

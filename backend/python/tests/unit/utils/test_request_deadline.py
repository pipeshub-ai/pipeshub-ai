"""A request's deadline, set by a route and read by the steps under it."""

import asyncio
import re
from pathlib import Path

import pytest

from app.utils.request_deadline import (
    deadline_after,
    knowledge_hub_deadline_seconds,
    search_deadline_seconds,
    seconds_left,
)


def test_no_deadline_unless_one_is_set() -> None:
    assert seconds_left() is None
    with deadline_after(None):
        assert seconds_left() is None


def test_a_deadline_counts_down_and_ends_with_its_block() -> None:
    with deadline_after(10):
        left = seconds_left()
        assert left is not None and 9 < left <= 10
    assert seconds_left() is None


def test_an_earlier_deadline_already_set_is_kept() -> None:
    with deadline_after(5):
        with deadline_after(60):
            left = seconds_left()
            assert left is not None and left <= 5
        with deadline_after(1):
            left = seconds_left()
            assert left is not None and left <= 1


@pytest.mark.asyncio
async def test_tasks_started_inside_share_it() -> None:
    async def read() -> float | None:
        return seconds_left()

    with deadline_after(10):
        lefts = await asyncio.gather(read(), read())
    assert all(left is not None and left <= 10 for left in lefts)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 50.0), ("", 50.0), ("45", 45.0), ("2.5", 2.5), ("0", None), ("-3", None), ("soon", 50.0),
     ("nan", 50.0), ("inf", 50.0), ("-inf", 50.0)],
)
def test_the_search_deadline_setting(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None) -> None:
    if raw is None:
        monkeypatch.delenv("SEARCH_DEADLINE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", raw)
    assert search_deadline_seconds() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 55.0), ("", 55.0), ("45", 45.0), ("0", None), ("-1", None), ("soon", 55.0), ("nan", 55.0)],
)
def test_the_knowledge_hub_deadline_setting(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None) -> None:
    """Inside the gateway's timeout for a listing by default; 0 or less turns it off."""
    if raw is None:
        monkeypatch.delenv("KNOWLEDGE_HUB_DEADLINE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("KNOWLEDGE_HUB_DEADLINE_SECONDS", raw)
    assert knowledge_hub_deadline_seconds() == expected


def test_a_listing_ends_before_the_gateway_answers_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gateway answers 504 at its own limit. A listing allowed to run past it keeps the graph store busy for nobody,
    so under load the abandoned ones slow the ones still waited for."""
    monkeypatch.delenv("KNOWLEDGE_HUB_DEADLINE_SECONDS", raising=False)
    controllers = Path(__file__).parents[4] / "nodejs/apps/src/modules/knowledge_base/controllers/kb_controllers.ts"
    gateway = re.search(r"KNOWLEDGE_HUB_NODES_TIMEOUT_MS = ([\d_]+);", controllers.read_text())
    assert gateway, "the gateway's listing timeout moved: point this test at it"
    assert knowledge_hub_deadline_seconds() < int(gateway.group(1).replace("_", "")) / 1000

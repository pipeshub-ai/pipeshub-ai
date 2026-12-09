"""A request's deadline, set by a route and read by the steps under it."""

import asyncio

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
    [(None, 80.0), ("", 80.0), ("45", 45.0), ("0", None), ("-1", None), ("soon", 80.0), ("nan", 80.0)],
)
def test_the_knowledge_hub_deadline_setting(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None) -> None:
    """Inside the web app's 90 s request timeout by default; 0 or less turns it off."""
    if raw is None:
        monkeypatch.delenv("KNOWLEDGE_HUB_DEADLINE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("KNOWLEDGE_HUB_DEADLINE_SECONDS", raw)
    assert knowledge_hub_deadline_seconds() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 15.0),
        ("", 15.0),
        ("10", 10.0),
        ("2.5", 2.5),
        ("0", None),
        ("-3", None),
        ("soon", 15.0),
        ("nan", 15.0),
        ("inf", 15.0),
        ("-inf", 15.0),
    ],
)
def test_the_search_access_deadline_setting(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None,
) -> None:
    from app.utils.request_deadline import search_access_deadline_seconds

    if raw is None:
        monkeypatch.delenv("SEARCH_ACCESS_DEADLINE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", raw)

    assert search_access_deadline_seconds() == expected

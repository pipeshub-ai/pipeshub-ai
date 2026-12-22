"""A connector lists its stored records by keyset, never by offset.

An offset page re-reads every earlier page, and a record that leaves the listing while it runs makes the walk skip a neighbour. On a
live stack with 312k records a local-folder sync listed its records by offset: 1,052,295 page hits for one page, on every sync.
"""

from __future__ import annotations

import ast
import pathlib
from types import SimpleNamespace

import pytest

from app.connectors.core.base.data_processor.record_pages import iter_record_pages

APP = pathlib.Path(__file__).resolve().parents[4] / "app"
REPO = pathlib.Path(__file__).resolve().parents[6]


def _records(n: int) -> list[SimpleNamespace]:
    return [SimpleNamespace(id=f"r{i:04d}") for i in range(n)]


class _Store:
    def __init__(self, records: list[SimpleNamespace], *, ignore_cursor: bool = False) -> None:
        self.records, self.ignore_cursor, self.calls = records, ignore_cursor, []

    async def get_records_by_status(self, connector_id, statuses, limit=None, after_key=None, **kw) -> list:
        self.calls.append((connector_id, statuses, limit, after_key, kw))
        rows = [r for r in self.records if self.ignore_cursor or after_key is None or r.id > after_key]
        return rows[:limit]


@pytest.mark.parametrize("n", [0, 1, 49, 50, 51, 120])
async def test_every_record_once_in_order_whatever_the_page_boundary(n: int) -> None:
    store = _Store(_records(n))
    seen = [r.id async for page in iter_record_pages(store.get_records_by_status, "c1", None, page_size=50) for r in page]
    assert seen == [r.id for r in store.records]
    assert all(call[3] is None or call[3] < "r9999" for call in store.calls)
    assert not any("offset" in call[4] for call in store.calls)


async def test_the_filters_reach_the_listing_and_the_cursor_advances() -> None:
    store = _Store(_records(120))
    async for _ in iter_record_pages(store.get_records_by_status, "c1", ["QUEUED"], page_size=50, visibility="ALL", is_placeholder=False):
        pass
    assert [call[3] for call in store.calls] == [None, "r0049", "r0099", "r0119"]
    assert all(call[1] == ["QUEUED"] and call[4] == {"visibility": "ALL", "is_placeholder": False} for call in store.calls)


async def test_a_failed_listing_raises_and_does_not_end_the_walk_as_if_the_records_ran_out() -> None:
    async def failing(*_a, **_k) -> None:
        raise RuntimeError("graph unavailable")
    with pytest.raises(RuntimeError):
        [p async for p in iter_record_pages(failing, "c1", None, page_size=5)]


def _offsetting_calls(root: pathlib.Path) -> list[str]:
    offenders = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8-sig", errors="ignore")
        if "get_records_by_status" not in text:   # most files: no parse
            continue
        for node in ast.walk(ast.parse(text)):
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "get_records_by_status"):
                continue
            if any(k.arg == "offset" for k in node.keywords) or len(node.args) > 4:
                offenders.append(f"{path.relative_to(REPO)}:{node.lineno}")
    return offenders


def test_no_caller_pages_the_record_listing_by_offset() -> None:
    """Static guard: ``get_records_by_status`` takes no offset from application code or the integration helpers (the providers refuse one)."""
    roots = [APP, REPO / "integration-tests"]
    assert all(root.is_dir() for root in roots), roots
    offenders = [o for root in roots for o in _offsetting_calls(root)]
    assert not offenders, offenders


async def test_a_cursor_that_is_ignored_raises_after_the_first_repeat_instead_of_ending_the_walk() -> None:
    store = _Store(_records(10), ignore_cursor=True)
    calls = 0
    inner = store.get_records_by_status

    async def counted(*args, **kwargs) -> list:
        nonlocal calls
        calls += 1
        assert calls <= 5, "the walk keeps asking after a page it has already seen"
        return await inner(*args, **kwargs)
    walk = iter_record_pages(counted, "c1", None, page_size=5)
    pages = [await walk.__anext__()]
    with pytest.raises(RuntimeError, match="did not advance"):
        await walk.__anext__()
    assert len(pages) == 1 and calls == 2

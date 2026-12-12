"""The PostgreSQL split reader reads a connector id or a cursor of more than 200 characters by the plain statement, as the legacy reader does.

The vetted function refuses such an input (SQLSTATE 22023), which would end the due and upload reads of the connector for the pass and leave its waiting
records unsent once the legacy walk is off. The plain statement reads the same rows in the same order.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.core.org_context import for_org
from app.services.graph_db.postgres import records

pytestmark = pytest.mark.asyncio

LONG = "x" * 201
FUNCTION = "graph.records_waiting_split"


class _Tx:
    def __init__(self, seen: list[tuple[str, tuple]], replies: list[list[dict]]) -> None:
        self.seen, self.replies = seen, replies

    async def execute(self, *_a: object) -> None:
        return None

    async def fetch(self, sql: str, *args: object) -> list[dict]:
        self.seen.append((sql, args))
        return self.replies.pop(0) if self.replies else []


def _provider(seen: list[tuple[str, tuple]], replies: list[list[dict]]) -> MagicMock:
    provider = MagicMock()

    async def q(fn, *_a, **_k):  # noqa: ANN202
        return await fn(_Tx(seen, replies))

    provider._q = q
    return provider


def _row(key: str, **doc: object) -> dict:
    return {"id": key, "doc": {"_key": key, "id": key, **doc}}


@pytest.mark.parametrize(("kind", "connector"), [("due", LONG), ("upload", LONG)])
async def test_a_connector_id_the_function_refuses_is_read_by_the_plain_statement(kind: str, connector: str) -> None:
    seen: list[tuple[str, tuple]] = []
    provider = _provider(seen, [[_row("r1", queuedAtTimestamp=5)]])
    with for_org("org-1", job="t"):
        page = await records.RecordsMixin.get_waiting_split_page(provider, "org-1", kind, "QUEUED", connector, 100.0, None, 10)
    assert [d["_key"] for d in page] == ["r1"]
    statements = [sql for sql, _ in seen if "SET LOCAL" not in sql]
    assert statements and all(FUNCTION not in sql for sql in statements), "the refused input must not reach the function"
    assert connector in seen[-1][1]


async def test_a_cursor_the_function_refuses_is_read_by_the_plain_statement_and_the_walk_continues() -> None:
    """A chunk that ends on an id of more than 200 characters: the next call of the same page takes the plain statement."""
    seen: list[tuple[str, tuple]] = []
    first = [_row(f"r{i}", queuedAtTimestamp=5) for i in range(1000 - 1)] + [_row(LONG, queuedAtTimestamp=5)]
    provider = _provider(seen, [first, [_row("after-long", queuedAtTimestamp=6)]])
    with for_org("org-1", job="t"):
        page = await records.RecordsMixin.get_waiting_split_page(provider, "org-1", "due", "QUEUED", "c1", 100.0, None, 1001)
    assert page[-1]["_key"] == "after-long" and len(page) == 1001
    sqls = [sql for sql, _ in seen if "SET LOCAL" not in sql]
    assert FUNCTION in sqls[0] and FUNCTION not in sqls[1], "the first chunk is the function's, the continuation after the long id the plain statement's"
    assert seen[-1][1][5] == LONG, "the plain statement continues after the long id"


async def test_ordinary_inputs_still_use_the_function() -> None:
    seen: list[tuple[str, tuple]] = []
    provider = _provider(seen, [[]])
    with for_org("org-1", job="t"):
        await records.RecordsMixin.get_waiting_split_page(provider, "org-1", "deferral", "QUEUED", None, 100.0, None, 10)
    assert any(FUNCTION in sql for sql, _ in seen)

"""PostgreSQL ``get_virtual_record_ids_in_use`` reads through the vetted read (one index probe per id on each key), a page of ids per call.

Row-level security keeps the plain statement off both keys' indexes, so it read every record of the org per call; the orphan vector point sweep
called it once per page of points, and a sweep of millions of points kept the database busy for hours. The plain statement is left for an id the
function refuses (over 200 characters). The plans themselves are pinned in backend/db/tests/test_graph.py and the PostgreSQL integration tests."""
from __future__ import annotations

import logging
from typing import Any

import pytest

from app.core.org_context import OrgContext, bind
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.postgres.records import RecordsMixin

ORG = "o" * 24


class _Tx:
    def __init__(self, sent: list[tuple[str, tuple]], held: set[str]) -> None:
        self.sent, self.held = sent, held

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:  # noqa: ANN401
        self.sent.append((sql, args))
        ids = next(a for a in args if isinstance(a, list))
        return [{"v": v} for v in ids if v in self.held]


class _Provider(RecordsMixin):
    def __init__(self, held: set[str]) -> None:
        self.logger = logging.getLogger("test")
        self.sent: list[tuple[str, tuple]] = []
        self.held = held

    async def _q(self, fn, transaction, **_: Any) -> Any:  # noqa: ANN401
        return await fn(_Tx(self.sent, self.held))


@pytest.mark.asyncio
@pytest.mark.parametrize(("n", "calls"), [(1, 1), (1000, 1), (1001, 2), (2500, 3)])
async def test_the_ids_are_read_by_the_vetted_read_a_page_at_a_time(n: int, calls: int) -> None:
    ids = [f"vr-{i}" for i in range(n)]
    p = _Provider(held=set(ids[::3]))
    with bind(OrgContext(ORG, None, "job", "job:test", "t")):
        got = await p.get_virtual_record_ids_in_use([*ids, ids[0], "", None], visibility=RecordVisibility.DELETED)  # type: ignore[list-item]
    assert got == set(ids[::3])
    assert len(p.sent) == calls
    for sql, (part, vis) in p.sent:
        assert "graph.virtual_record_ids_in_use($1::text[], $2::int)" in sql and "JOIN graph.nodes" not in sql
        assert 0 < len(part) <= 1000 and vis == 2
    assert [v for _, (part, _) in p.sent for v in part] == ids          # each id once, empty and non-text ones dropped


@pytest.mark.asyncio
async def test_an_id_the_vetted_read_refuses_takes_the_plain_statement_for_the_batch() -> None:
    long = "v" * 201
    p = _Provider(held={long, "a"})
    with bind(OrgContext(ORG, None, "job", "job:test", "t")):
        assert await p.get_virtual_record_ids_in_use(["a", long, "b"]) == {"a", long}
    [(sql, args)] = p.sent
    assert "JOIN graph.nodes" in sql and args == (ORG, ["a", long, "b"], 1)


@pytest.mark.asyncio
async def test_no_ids_reads_nothing() -> None:
    p = _Provider(held=set())
    with bind(OrgContext(ORG, None, "job", "job:test", "t")):
        assert await p.get_virtual_record_ids_in_use([]) == set()
    assert p.sent == []

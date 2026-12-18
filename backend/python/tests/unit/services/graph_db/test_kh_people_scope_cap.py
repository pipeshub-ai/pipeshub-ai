"""PostgreSQL Knowledge listing: the bound on a view too wide (``SCOPE_MAX``) applies to the people facets together.

Author and Last modified by are intersected inside the read (``kgl.AUTHOR_ROWS_AND``), so a facet that alone passes the bound is no refusal when what both keep fits.
The read is faked here (it returns what the statement it is given would for this world); ``tests/integration/graph_db/postgres/test_kh_modifier_filter.py`` runs it on a real database.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.exceptions.graph_db_exceptions import KnowledgeHubListingTooLarge
from app.services.graph_db.postgres import kh_listing
from app.services.graph_db.postgres.kg import listing as kgl


class Tx:
    def __init__(self, rows: dict[str, list[dict]], seen: list) -> None:
        self.rows, self.seen = rows, seen

    async def fetch(self, sql: str, *args):  # noqa: ANN002, ANN202
        self.seen.append((sql, args))
        return self.rows["and" if sql is kgl.AUTHOR_ROWS_AND else "one"]


def scope_of(rows: dict[str, list[dict]], seen: list):  # noqa: ANN202
    async def kq(fn, _transaction):  # noqa: ANN001, ANN202
        return await fn(Tx(rows, seen))
    mixin = object.__new__(kh_listing.KhListingMixin)
    mixin._kq = kq
    return mixin


async def admit_all(ids: list[str]) -> set[str]:
    return set(ids)


def recs(n: int) -> list[dict]:
    return [{"sk": i, "id": f"r{i}"} for i in range(n)]


async def test_two_facets_are_read_as_one_intersected_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kh_listing, "SCOPE_MAX", 3)
    seen: list = []
    # each facet alone would hold 10 rows (past the bound); the statement answers the 3 they share
    got = await scope_of({"and": recs(3), "one": recs(10)}, seen)._kh_author_scope(
        "org", 1, ["a"], None, admit_all, None, edges=["AUTHORED_BY"], also=(["e"], ["LAST_MODIFIED_BY"]))
    assert got == [0, 1, 2]
    assert [s for s, _ in seen] == [kgl.AUTHOR_ROWS_AND]
    assert seen[0][1] == ("org", 1, ["a"], ["AUTHORED_BY"], None, ["e"], ["LAST_MODIFIED_BY"])


async def test_the_bound_is_on_the_intersection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kh_listing, "SCOPE_MAX", 3)
    with pytest.raises(KnowledgeHubListingTooLarge):
        await scope_of({"and": recs(4), "one": recs(4)}, [])._kh_author_scope(
            "org", 1, ["a"], None, admit_all, None, edges=["AUTHORED_BY"], also=(["e"], ["LAST_MODIFIED_BY"]))


async def test_the_bound_counts_admitted_rows_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kh_listing, "SCOPE_MAX", 3)

    async def admit_two(ids: list[str]) -> set[str]:
        return set(ids[:2])
    got = await scope_of({"and": recs(5), "one": recs(5)}, [])._kh_author_scope(
        "org", 1, ["a"], None, admit_two, None, edges=["AUTHORED_BY"], also=(["e"], ["LAST_MODIFIED_BY"]))
    assert got == [0, 1]


async def test_one_facet_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kh_listing, "SCOPE_MAX", 3)
    seen: list = []
    assert await scope_of({"and": [], "one": recs(3)}, seen)._kh_author_scope("org", 1, ["a"], None, admit_all, None) == [0, 1, 2]
    assert [s for s, _ in seen] == [kgl.AUTHOR_ROWS]
    with pytest.raises(KnowledgeHubListingTooLarge):
        await scope_of({"and": [], "one": recs(4)}, [])._kh_author_scope("org", 1, ["a"], None, admit_all, None)


def test_the_intersected_statement_keeps_every_condition_of_the_single_one() -> None:
    sql = kgl.AUTHOR_ROWS_AND
    assert sql.startswith(kgl.AUTHOR_ROWS.replace("kg.listing_author_rows", "kg.listing_author_rows_and"))
    assert "e.org_id = $1" in sql and "e2.org_id = r.org_id" in sql and "n2.org_id = e2.org_id" in sql      # the second facet is org-bound as the first
    assert kgl.not_hidden("r", "$5") in sql and "NOT r.placeholder" in sql and "'isInternal'" in sql


async def test_an_empty_edge_list_is_refused_not_read_as_another_facets_edges() -> None:
    seen: list = []
    for kwargs in ({"edges": []}, {"edges": ["AUTHORED_BY"], "also": (["e"], [])}):
        with pytest.raises(ValueError):
            await scope_of({"and": recs(1), "one": recs(1)}, seen)._kh_author_scope("org", 1, ["a"], None, admit_all, None, **kwargs)
    assert seen == []      # nothing was read


async def test_no_edges_given_reads_the_authors_edges_of_the_registry() -> None:
    seen: list = []
    await scope_of({"and": [], "one": []}, seen)._kh_author_scope("org", 1, ["a"], None, admit_all, None)
    assert seen[0][1][3] == kh_listing.kh_author_edges()



async def test_the_caller_reads_both_facets_as_the_intersected_statement() -> None:
    """The listing's own call (``_kh_people_scope``) hands the second facet on: a call that drops it reads the Author facet alone."""
    seen: list = []
    got = await scope_of({"and": recs(2), "one": recs(9)}, seen)._kh_people_scope(
        "org", 1, {"author_ids": ["a"], "modifier_ids": ["m"]}, None, admit_all, None)
    assert got == [0, 1]
    assert [sql for sql, _ in seen] == [kgl.AUTHOR_ROWS_AND]
    args = seen[0][1]
    assert args[2] == ["a"] and args[3] == kh_listing.kh_author_edges()
    assert args[5] == ["m"] and args[6] == kh_listing.kh_modifier_edges()


async def test_the_caller_reads_a_modifier_alone_on_the_modifier_edges() -> None:
    seen: list = []
    await scope_of({"and": [], "one": recs(1)}, seen)._kh_people_scope("org", 1, {"modifier_ids": ["m"]}, None, admit_all, None)
    assert [sql for sql, _ in seen] == [kgl.AUTHOR_ROWS]
    assert seen[0][1][2] == ["m"] and seen[0][1][3] == kh_listing.kh_modifier_edges()


async def test_the_caller_reads_nothing_when_no_people_facet_was_sent() -> None:
    seen: list = []
    assert await scope_of({"and": [], "one": []}, seen)._kh_people_scope("org", 1, {"author_ids": [], "modifier_ids": None}, None, admit_all, None) is None
    assert seen == []

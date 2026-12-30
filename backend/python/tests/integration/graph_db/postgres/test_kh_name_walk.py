"""A name search of more rows than ``NAME_HITS_MAX`` walks the connector's order in windows with the search as a mark: each statement reads at most a window. Where the classes decide, the
connector's names have told how many rows it has, and a page whose windows end at the scan budget before it is full reads its next rows from all of them; where they do not, it hands back
where it got to (``resume``), and the pages from there list every match the viewer may read, once."""
from __future__ import annotations

import pytest

from app.services.graph_db.postgres import kh_listing

from .pg_support import new_org
from .test_kg_derivation import ctx
from .test_kg_read import _admin
from .test_kh_listing_flat import _page_and_reads, asks, prov, seed, walk

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


def overflow(monkeypatch: pytest.MonkeyPatch, *, window: int, scanned: int) -> list[object]:
    """Every search has more rows than a page is built from (``NAME_HITS_MAX``) and the scan budget is small; returns what each page's lookup by the name index answered."""
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 0)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", window)
    monkeypatch.setattr(kh_listing, "MAX_SCANNED", scanned)
    answers: list[object] = []
    real = kh_listing.KhListingMixin._kh_name_hits

    async def spy(self, *a, **kw) -> object:
        answers.append(got := await real(self, *a, **kw))
        return got
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_name_hits", spy)
    return answers


async def _fillers(org: str, n: int) -> None:
    """``n`` rows that sort before the others, decided by a synced record's class (as synced rows are), so the only reads of them are the listing's."""
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, name, name_key, name_sort, r13, path, class_id, updated_ms) SELECT $1, 9000000000 + i, 3, 'f' || i, 3, t.app_sk, "
                 "n, n, decode(regexp_replace(encode(convert_to(n, 'UTF8'), 'hex'), '(..)', '00\\1', 'g'), 'hex'), false, t.path, t.class_id, i FROM kg.records t, generate_series(1, $2::int) i, "
                 "LATERAL (SELECT 'a filler ' || i AS n) x WHERE t.org_id = $1 AND t.coll = 3 AND t.id = 'r0000'", org, n)


async def test_a_page_whose_matches_lie_past_the_scan_budget_is_filled_from_all_of_them(pg_db, monkeypatch) -> None:
    """3,300 rows, the one match sorting last. The page's windows stop at the budget (100 rows) having met nothing, and it came back empty with a "next": 30 such pages to the match. The
    names have told that there is a match, so the page reads its next rows from all of the search's: the connector's names twice, whatever the budget, and the total is exact."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300)
    await _fillers(org, 3000)
    answers = overflow(monkeypatch, window=50, scanned=100)
    for order in ({"sort_field": "updatedAt", "sort_dir": "ASC"}, {}):      # the search a mark on the order's windows, and in name order a condition of their read
        page, read = await _page_and_reads(p, org, granted=300, limit=50, filters={"search_query": "r0299"}, **order)
        assert [r["id"] for r in page["rows"]] == ["r0299"] and not page["hasMore"] and page["total"] == 1 and not page.get("totalCapped"), page
        assert read < 3 * 3300 + 1000, f"read {read} rows of kg.records"
    assert answers == [None, None], answers


async def test_a_search_no_class_decides_stops_at_the_scan_budget_instead_of_reading_the_connector(pg_db, monkeypatch) -> None:
    """The same rows on a connector kg does not serve: each row a page meets is asked of the access check, so what the names hold says nothing of what the viewer may read. As a condition of
    the window's read, one statement read every row before the match, whatever the scan budget; as a mark, a page reads windows up to the budget and hands back its position, and the
    pages from there reach the match."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300)
    await _fillers(org, 3000)
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    answers = overflow(monkeypatch, window=50, scanned=100)
    oldest = {"sort_field": "updatedAt", "sort_dir": "ASC"}
    page, read = await _page_and_reads(p, org, granted=300, limit=50, filters={"search_query": "r0299"}, **oldest)
    assert answers == [None], answers
    assert page["rows"] == [] and page["hasMore"] and page.get("resume") and page.get("totalCapped"), page
    assert read < 3300 + 1000, f"read {read} rows of kg.records for a page whose scan budget is 100 rows"
    ids, sizes, _ = await walk(p, org, 50, granted=300, filters={"search_query": "r0299"}, **oldest)
    assert ids == ["r0299"] and len(sizes) > 10, (ids, sizes)


@pytest.mark.parametrize("order", [{"sort_field": "updatedAt", "sort_dir": "DESC"}, {"sort_field": "updatedAt", "sort_dir": "ASC"},
                                   {"sort_field": "createdAt", "sort_dir": "DESC"}], ids=["updated_desc", "updated_asc", "created_desc"])
async def test_every_match_of_a_search_of_too_many_rows_is_listed_across_pages_once(pg_db, monkeypatch, order) -> None:
    """100 of 300 records match. Under a scan budget of 20 rows a page, the pages list exactly the rows the index-narrowed listing lists, in its order, none twice, each page full but the
    last, forward and backward; the total is exact on every page, up to COUNT_CAP."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300)
    kw = {"granted": 300, "filters": {"search_query": "r01"}, **order}
    want, _, by_index = await walk(p, org, 7, **kw)
    assert sorted(want) == [f"r{i:04d}" for i in range(100, 200)] and by_index["total"] == 100
    answers = overflow(monkeypatch, window=10, scanned=20)
    got, sizes, first = await walk(p, org, 7, **kw)
    assert answers and all(a is None for a in answers), answers
    assert got == want, (sorted(set(want) - set(got)), sorted(set(got) - set(want)))
    assert sizes == [7] * 14 + [2], sizes
    assert first["total"] == 100 and not first.get("totalCapped"), first["total"]
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), limit=50, include_total=True)
        last = page["rows"][-1]
        back = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), limit=7, after={k: last[k] for k in ("nullRank", "sortKey", "id")}, direction="prev", include_total=True)
    assert [r["id"] for r in page["rows"]] == want[:50] and [r["id"] for r in back["rows"]] == want[42:49] and back["total"] == 100
    monkeypatch.setattr(kh_listing, "COUNT_CAP", 60)
    _, _, capped = await walk(p, org, 7, **kw)
    assert capped["total"] == 60 and capped["totalCapped"], capped


@pytest.mark.parametrize("mode", ["served", "not_served", "by_window"])
async def test_a_search_of_too_many_rows_lists_and_counts_only_the_matches_the_viewer_may_read(pg_db, monkeypatch, mode) -> None:
    """The viewer may read r0000-r0149; the search matches r0100-r0199. Walked with the search as a mark, page by page under a small budget, it lists r0100-r0149 and
    never one of the 50 it may not read, as the index-narrowed listing does: by kg's classes (``served``), the live check (``not_served``), and the classes of each window
    (``by_window``: too many classes for the connector)."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300, readable=150)
    if mode == "not_served":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    if mode == "by_window":
        monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    kw = {"granted": 150, "filters": {"search_query": "r01"}, "sort_field": "updatedAt", "sort_dir": "DESC"}
    want, _, by_index = await walk(p, org, 7, **kw)
    assert want == [f"r{i:04d}" for i in range(149, 99, -1)] and by_index["total"] == 50
    overflow(monkeypatch, window=10, scanned=20)
    got, _, first = await walk(p, org, 7, **kw)
    assert got == want, (sorted(set(want) - set(got)), sorted(set(got) - set(want)))
    assert first["total"] <= 50, first["total"]
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 2_000)
    monkeypatch.setattr(kh_listing, "MAX_SCANNED", 50_000)
    got, _, whole = await walk(p, org, 7, **kw)
    assert got == want and whole["total"] == 50 and not whole.get("totalCapped"), whole

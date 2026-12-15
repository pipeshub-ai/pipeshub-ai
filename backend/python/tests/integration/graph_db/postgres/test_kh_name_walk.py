"""A name search the trigram index cannot narrow (it matches more nodes than ``NAME_HITS_MAX``) walks the connector's order in windows with the search as a mark: each
statement reads at most a window, a page stops at the scan budget and hands back where it got to (``resume``), and the pages from there list every match the viewer may
read, once."""
from __future__ import annotations

import pytest

from app.services.graph_db.postgres import kh_listing

from .pg_support import new_org
from .test_kg_read import _admin
from .test_kh_listing_flat import _page_and_reads, prov, seed, walk

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


def overflow(monkeypatch: pytest.MonkeyPatch, *, window: int, scanned: int) -> list[object]:
    """The name read gives up on every search (it matches more than ``NAME_HITS_MAX`` nodes) and the scan budget is small; returns what each page's name read answered."""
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


async def test_a_search_the_name_read_gives_up_on_stops_at_the_scan_budget_instead_of_reading_the_connector(pg_db, monkeypatch) -> None:
    """3,300 rows, the one match sorting last. As a condition of the window's read, one statement read every row before the match, whatever the scan budget; as a mark,
    a page reads windows up to the budget and hands back its position, and the pages from there reach the match. In name order the search stays a condition: a name window
    past a boundary reads from the connector's start (``kgl.after``), so windows would read the connector quadratically."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300)
    # rows that sort before it, decided by a synced record's class (as synced rows are), so the only reads of them are the listing's windows
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, name, name_key, name_sort, r13, path, class_id, updated_ms) SELECT $1, 9000000000 + i, 3, 'f' || i, 3, t.app_sk, "
                 "n, n, decode(regexp_replace(encode(convert_to(n, 'UTF8'), 'hex'), '(..)', '00\\1', 'g'), 'hex'), false, t.path, t.class_id, i FROM kg.records t, generate_series(1, 3000) i, "
                 "LATERAL (SELECT 'a filler ' || i AS n) x WHERE t.org_id = $1 AND t.coll = 3 AND t.id = 'r0000'", org)
    answers = overflow(monkeypatch, window=50, scanned=100)
    oldest = {"sort_field": "updatedAt", "sort_dir": "ASC"}
    page, read = await _page_and_reads(p, org, granted=300, limit=50, filters={"search_query": "r0299"}, **oldest)
    assert answers == [None], answers
    assert page["rows"] == [] and page["hasMore"] and page.get("resume") and page.get("totalCapped"), page
    assert read < 1000, f"read {read} rows of kg.records for a page whose scan budget is 100 rows"
    ids, sizes, _ = await walk(p, org, 50, granted=300, filters={"search_query": "r0299"}, **oldest)
    assert ids == ["r0299"] and len(sizes) > 10, (ids, sizes)
    by_name, _ = await _page_and_reads(p, org, granted=300, limit=50, filters={"search_query": "r0299"})
    assert [r["id"] for r in by_name["rows"]] == ["r0299"] and not by_name["hasMore"], by_name


@pytest.mark.parametrize("order", [{"sort_field": "updatedAt", "sort_dir": "DESC"}, {"sort_field": "updatedAt", "sort_dir": "ASC"},
                                   {"sort_field": "createdAt", "sort_dir": "DESC"}], ids=["updated_desc", "updated_asc", "created_desc"])
async def test_every_match_of_a_search_the_name_read_gives_up_on_is_listed_across_pages_once(pg_db, monkeypatch, order) -> None:
    """100 of 300 records match. Under a scan budget of 20 rows a page, the pages list exactly the rows the index-narrowed listing lists, in its order, none twice; the first
    page's total never counts more than there are, and is exact once its windows reach the end."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300)
    kw = {"granted": 300, "filters": {"search_query": "r01"}, **order}
    want, _, by_index = await walk(p, org, 7, **kw)
    assert sorted(want) == [f"r{i:04d}" for i in range(100, 200)] and by_index["total"] == 100
    answers = overflow(monkeypatch, window=10, scanned=20)
    got, sizes, first = await walk(p, org, 7, **kw)
    assert answers and all(a is None for a in answers), answers
    assert got == want, (sorted(set(want) - set(got)), sorted(set(got) - set(want)))
    assert 0 in sizes, sizes        # a page that met no match before the budget still moved on
    assert first["total"] <= 100 and (first.get("totalCapped") or first["total"] == 100), first["total"]
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 2_000)
    monkeypatch.setattr(kh_listing, "MAX_SCANNED", 50_000)
    _, _, whole = await walk(p, org, 7, **kw)
    assert whole["total"] == 100 and not whole.get("totalCapped"), whole


@pytest.mark.parametrize("mode", ["served", "not_served", "by_window"])
async def test_a_search_the_name_read_gives_up_on_lists_and_counts_only_the_matches_the_viewer_may_read(pg_db, monkeypatch, mode) -> None:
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

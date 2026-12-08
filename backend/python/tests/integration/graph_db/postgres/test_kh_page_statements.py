"""The statements one Knowledge Hub page sends: what a page reads once instead of once per window, and that it still lists exactly the same rows."""
from __future__ import annotations

import pytest

from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres import kh_listing

from .pg_support import new_org, statements
from .test_kg_read import _admin
from .test_kh_listing_flat import prov, seed, walk

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_a_page_sets_the_window_settings_once_not_around_every_window(pg_db, monkeypatch) -> None:
    """300 records, 3 readable, windows of 50: the page reads six windows to find its rows. The window settings (``kg.page_profile``) are set once and put back once for the
    page's windows, not around each of them, and the page lists what the default windows list."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300, readable=3)
    expected, _, _ = await walk(p, org, 2, granted=3)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    monkeypatch.setattr(kh_listing, "ADMITTED_WINDOW_MAX", 50)
    with statements(monkeypatch) as seen:
        got, _, _ = await walk(p, org, 2, granted=3)
    windows = seen["kg.listing_page"] + seen["kg.listing_page_admitted"]
    assert got == expected
    assert windows >= 6, seen
    assert seen["kg.page_profile"] < windows, seen
    assert seen["kg.page_profile"] == seen["kg.page_restore"], seen


async def test_the_access_check_between_windows_reads_with_the_units_own_settings(pg_db, monkeypatch) -> None:
    """A connector kg does not serve: every window's rows are asked of the walk. The walk never runs under the window settings (sorts, sequential and bitmap scans off)."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300, readable=3)
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    settings: list[tuple[str, str, str]] = []
    real = access_sql.accessible_rows

    async def spy(tx, org_, ids, vrids, access) -> list:
        settings.append(tuple([await tx.fetchval(f"SELECT current_setting('{k}')") for k in ("enable_sort", "enable_seqscan", "enable_bitmapscan")]))
        return await real(tx, org_, ids, vrids, access)
    monkeypatch.setattr(access_sql, "accessible_rows", spy)
    got, _, _ = await walk(p, org, 2, granted=3)
    assert got == [f"r{i:04d}" for i in range(3)]
    assert settings and set(settings) == {("on", "on", "on")}, settings


async def test_an_admitted_window_hands_back_the_rows_the_classes_open_and_its_boundary_not_the_whole_window(pg_db, monkeypatch) -> None:
    """300 records, 3 readable, windows of 50: each window the classes admit in the statement returns the rows they open and its last row (where the next window starts),
    not its 50 rows, each decoded on the event loop. The page lists what the default windows list, and the windows count every row they read toward the scan budget."""
    import app.core.db.uow as uow

    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300, readable=3)
    expected, _, _ = await walk(p, org, 2, granted=3)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    monkeypatch.setattr(kh_listing, "ADMITTED_WINDOW_MAX", 50)
    windows: list[tuple[int, int, int]] = []      # rows returned, rows the classes opened, rows the window read
    real = uow.Tx._run

    async def spy(self, op, sql, *args, internal=False) -> object:
        got = await real(self, op, sql, *args, internal=internal)
        if "pipeshub:kg.listing_page_admitted" in sql[:80]:
            windows.append((len(got), sum(1 for r in got if r["ok"]), got[0]["window_rows"] if got and "window_rows" in got[0] else len(got)))
        return got
    monkeypatch.setattr(uow.Tx, "_run", spy)
    got, _, _ = await walk(p, org, 2, granted=3)
    assert got == expected
    assert len(windows) >= 6, windows
    assert all(n <= ok + 1 for n, ok, _ in windows), windows
    assert sum(read for _, _, read in windows) >= 300, windows


async def test_a_sparse_listing_reads_its_admitted_windows_wide_and_lists_the_same_rows(pg_db, monkeypatch) -> None:
    """1,200 records, the viewer may read the last 3 in the order: the classes admit in each window's statement, so past the first window the windows grow to
    ADMITTED_WINDOW_MAX (400 here) rather than WINDOW_MAX (50). The listing is the one windows of 50 give, in a fifth of the windows and fewer statements."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 1200, readable=3)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    monkeypatch.setattr(kh_listing, "BUDGET_S", float("inf"))      # the counts are of window sizing: a slow host must not hand back a page early
    runs = {}
    for cap in (50, 400):
        monkeypatch.setattr(kh_listing, "ADMITTED_WINDOW_MAX", cap)
        with statements(monkeypatch) as seen:
            got, sizes, first = await walk(p, org, 2, granted=3, sort_dir="DESC")
        runs[cap] = (got, sizes, first["total"], seen["kg.listing_page_admitted"], sum(seen.values()))
    narrow, wide = runs[50], runs[400]
    assert wide[:3] == narrow[:3] and wide[0] == [f"r{i:04d}" for i in (2, 1, 0)], runs
    assert (narrow[3], wide[3]) == (25, 5), runs      # windows of the two pages: 50, 400, 400, 350 (the end) and the second page's one
    assert (narrow[4], wide[4]) == (60, 35), runs      # every statement of the two pages

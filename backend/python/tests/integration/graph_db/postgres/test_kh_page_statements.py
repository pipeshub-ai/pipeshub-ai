"""The statements one Knowledge Hub page sends: what a page reads once instead of once per window, and that it still lists exactly the same rows."""
from __future__ import annotations

import logging

import pytest

from app.agents.actions.knowledge_graph.navigator import GraphNavigator
from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres import kh_listing
from tests.support.log_capture import failure_line

from .pg_support import exact_totals, new_org, round_trips, statements, window_classes
from .test_kg_depth import _recompute, _world
from .test_kg_derivation import ctx, edge
from .test_kg_read import _admin, flip
from .test_kh_listing_flat import _wide_world, asks, prov, seed, walk

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_a_page_sets_the_window_settings_once_not_around_every_window(pg_db, monkeypatch) -> None:
    """300 records, 3 readable, windows of 50: the page reads six windows to find its rows. The window settings (``kg.page_profile``) are set once and put back once for the
    page's windows, not around each of them, and the page lists what the default windows list."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300, readable=3)
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 0)      # the windows are read, not the few rows the viewer may open at once (``_kh_opened_rows``)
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
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 0)      # the windows are read, not the few rows the viewer may open at once (``_kh_opened_rows``)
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
    exact_totals(monkeypatch)
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 1200, readable=3)
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 0)      # the windows are read, not the few rows the viewer may open at once (``_kh_opened_rows``)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    monkeypatch.setattr(kh_listing, "BUDGET_S", float("inf"))      # the counts are of window sizing: a slow host must not hand back a page early
    monkeypatch.setattr(kh_listing, "COUNT_QUICK_S", 60)      # nor its total
    runs = {}
    for cap in (50, 400):
        monkeypatch.setattr(kh_listing, "ADMITTED_WINDOW_MAX", cap)
        with statements(monkeypatch) as seen:
            got, sizes, first = await walk(p, org, 2, granted=3, sort_dir="DESC")
        runs[cap] = (got, sizes, first["total"], seen["kg.listing_page_admitted"], sum(seen.values()))
    narrow, wide = runs[50], runs[400]
    assert wide[:3] == narrow[:3] and wide[0] == [f"r{i:04d}" for i in (2, 1, 0)], runs
    assert (narrow[3], wide[3]) == (25, 5), runs      # windows of the two pages: 50, 400, 400, 350 (the end) and the second page's one
    # every statement of the two pages. The narrow windows stop before the end is known, so the total is a read of its own, under the page's settings (set, read, put back), once the page knows
    # whether the connector's size is told (``kg_counts.app_rows``). 62: each of the three reads for the total has a savepoint, which carries its time limit, and the last one is undone before the
    # page goes on: a slow read of the total does not hold the rows
    assert (narrow[4], wide[4]) == (62, 29), runs


async def test_a_navigate_three_levels_below_a_group_makes_a_pinned_number_of_round_trips(pg_db, monkeypatch) -> None:
    """The agent's navigate of g0 (20 records, each with one child) three levels down, on a connector kg serves whose classes decide every row: the start, each level
    of the walk down and the breadcrumbs' trail are decided by the classes the page holds (after one read of which of their ids kg holds twice), not each by a check of
    its own (about a dozen round trips apiece); the start is read once, in the page's snapshot; a savepoint's PROFILE goes with its SAVEPOINT, and its ROLLBACK TO with its RELEASE. The rows are the same. A change to this pin is a
    change in the round trips of every navigate: recount it on purpose."""
    p, org = prov(pg_db), new_org()
    await _wide_world(p, pg_db, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com", "userId": "mu1", "isActive": True}], "users")
    nav = GraphNavigator(p, "mu1", "u1", org)
    with ctx(org):
        await nav.navigate(node_id="g0", depth=3, page=1)      # warm: the per-epoch class cache, as a viewer's second page finds it
    with round_trips(monkeypatch) as seen, ctx(org):
        view = await nav.navigate(node_id="g0", depth=3, page=1)
    assert sorted(r.id for r in view.rows) == sorted([f"a0_{i:02d}" for i in range(20)] + [f"b0_{i:02d}" for i in range(20)])
    assert seen["kg.read_rows"] == 2, seen                 # the node's own check and the breadcrumbs' names: no check per level
    assert seen["kg.browse_start"] == 1, seen
    assert seen["kg.read_profile"] == 0 and seen["RELEASE"] == 0, seen
    assert seen["kg.held_twice"] == 3, seen           # the start and the two levels it walks down: whose id kg holds twice
    # 90: the page also reads its rows' authors and last modifiers (``get_records_people_summary``, #7203) in a transaction of its own: its BEGIN, a WITH and
    # its COMMIT, and the statement itself, four more round trips than the 86 before it. (The hides read changed its name, ``kg.listing_hiders`` to ``kg.listing_hides``,
    # and still runs once.) 78: a unit's BEGIN goes with its prologue (eight units), and a check's reads under PROFILE no longer switch the seek settings on and off
    # (two reads, two round trips each).
    # 74: the seek settings go with BEGIN and are put back only before a further read (kg.reader.SEEKS_FIRST).
    assert sum(seen.values()) == 65, seen


async def test_a_navigate_three_levels_below_a_connector_over_the_class_bound_marks_its_windows_once(pg_db, monkeypatch) -> None:
    """The agent's navigate of app1 three levels down, a bound too wide to carry read by stored depth, on a connector whose classes are over CLASS_MAX (each window
    decided by the classes it holds): a window's statement carries the way up of a row once (for the rows of depth 0) and the seek of an id kg holds twice once, asked
    of the rows the window keeps, not in each of its 12 reads (planned in each, they took about 30 ms a window at 10M records). The rows are those of the per-row walk
    and of the connector under the bound. A change to the round trips pinned here is a change for every such navigate: recount it on purpose."""
    import app.core.db.uow as uow

    p, org = prov(pg_db), new_org()
    await _world(p, pg_db, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com", "userId": "mu1", "isActive": True}], "users")
    nav = GraphNavigator(p, "mu1", "u1", org)
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)      # the 37 rows within three hops are too many to carry

    async def listed() -> list[str]:
        with ctx(org):
            return sorted(r.id for r in (await nav.navigate(node_id="app1", depth=3, page=1)).rows)
    want = sorted(["g1", "f1", "r1", "r4", "f2", "r2", "r9", *(f"x{i:02d}" for i in range(30))])      # r3 is four hops down; r9 belongs to g1 with no hierarchy parent
    assert await listed() == want                       # depths not stored yet: each row's way up
    assert await _recompute(pg_db, org) == "ready"
    assert await listed() == want                       # by stored depth, the classes admitting in the statement
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    assert await listed() == want                       # warm: the per-epoch class cache, as a viewer's second page finds it
    windows: list[str] = []
    real = uow.Tx._run

    async def spy(self, op, sql, *args, internal=False) -> object:
        if "pipeshub:kg.listing_page " in sql[:40]:
            windows.append(sql)
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", spy)
    with round_trips(monkeypatch) as seen, ctx(org):
        view = await nav.navigate(node_id="app1", depth=3, page=1)
    assert sorted(r.id for r in view.rows) == want
    assert windows and all(w.count("r.hdepth = ") >= 4 for w in windows), windows      # a read per range: depths 1 to 3, and 0
    assert all(w.count("graph.edges e") == 1 and w.count("unnest('{1,2,3}'::smallint[])") == 1 for w in windows), windows
    # 98: the people summary read of the page (#7203) as in the group walk above, four more round trips than the 94 before it. 88: the merged BEGINs
    # and the seek settings held by a check, as there.
    # 84: the seek settings, as in the group walk above.
    # 77: the page asks once which records are listed on their groups (kg.listing_on_groups); it read the linked records' keys and which ids kg holds twice.
    assert sum(seen.values()) == 77, seen


async def _spread(p, db, org: str, n: int, every: int) -> list[str]:
    """``seed``'s connector of ``n`` records, the viewer granted every ``every``-th one (each grant a class of its own, spread over the order). Returns the granted ids."""
    await seed(p, db, org, n, readable=0, promote=False)
    granted = [f"r{i:04d}" for i in range(0, n, every)]
    with ctx(org):
        await p.batch_create_edges([edge("u1", "users", g, "records", type="USER", role="READER") for g in granted], "permission")
    await flip(db, org)
    return granted


async def test_a_listing_decided_window_by_window_reads_its_windows_ahead_and_lists_the_same_rows(pg_db, monkeypatch) -> None:
    """1,200 records, every 97th readable, on a connector whose classes are too many to read whole (CLASS_MAX 0): each window is decided by the classes it holds. Past the
    first windows the page reads WINDOW_AHEAD rows (200 here) in one statement and their new classes in one read, and hands them out as the windows of 50 they were: the
    same rows, sizes and totals as a statement per window, in fewer statements, and no statement reads past the scan budget."""
    p, org = prov(pg_db), new_org()
    granted = await _spread(p, pg_db, org, 1200, 97)
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    monkeypatch.setattr(kh_listing, "BUDGET_S", float("inf"))
    reads: list[int] = []
    real = kh_listing.HeldProfile.fetch

    async def spy(self, sql, values) -> list:
        got = await real(self, sql, values)
        if "kg.listing_page " in sql[:40]:
            reads.append(len(got))
        return got
    monkeypatch.setattr(kh_listing.HeldProfile, "fetch", spy)
    runs = {}
    for sort_dir in ("DESC", "ASC"):
        for rows in (50, 120, 200):      # 120: windows of 50 leave part of a read ahead, read on from its last row
            monkeypatch.setattr(kh_listing, "WINDOW_AHEAD", rows)
            by_window = window_classes(monkeypatch)
            with statements(monkeypatch) as seen:
                got, sizes, first = await walk(p, org, 2, granted_ids=granted, sort_dir=sort_dir)
            runs[sort_dir, rows] = (got, sizes, first["total"], first.get("totalCapped"), by_window["windows"], seen["kg.listing_page"], seen["kg.listing_classes_of"],
                                    sum(seen.values()))
        assert all(runs[sort_dir, rows][:5] == runs[sort_dir, 50][:5] for rows in (120, 200)), runs
    one, ahead = runs["DESC", 50], runs["DESC", 200]
    assert sorted(one[0]) == sorted(granted) and runs["ASC", 50][0] == one[0][::-1], runs
    assert (one[5], ahead[5]) == (37, 13), runs      # window statements
    assert (one[6], ahead[6]) == (14, 8), runs       # class reads
    # every statement of the pages: a change here is a change for every such listing, recount it on purpose. One of them is the savepoint of the total's read, which carries its time limit
    assert (one[7], ahead[7]) == (173, 127), runs
    monkeypatch.setattr(kh_listing, "MAX_SCANNED", 120)
    pages = {}
    for rows in (50, 200):
        monkeypatch.setattr(kh_listing, "WINDOW_AHEAD", rows)
        reads.clear()
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=granted), limit=2, sort_dir="DESC")
        pages[rows] = ([r["id"] for r in page["rows"]], page.get("resume"), page["hasMore"], sum(reads))
    assert pages[200][:3] == pages[50][:3] and pages[50][1], pages      # the scan budget hands back the same position
    assert pages[200][3] <= 120, pages                                  # read ahead, never past the scan budget


async def test_a_failed_read_ahead_of_classes_is_logged_once_and_each_window_reads_its_own(pg_db, monkeypatch, caplog) -> None:
    """The classes of rows read ahead of their windows fail to read: the page logs one text-free ``graph.provider.step_failed`` line for it, each window then reads
    its own classes as before, and the page lists what it lists when the read succeeds."""
    p, org = prov(pg_db), new_org()
    granted = await _spread(p, pg_db, org, 1200, 97)
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    monkeypatch.setattr(kh_listing, "BUDGET_S", float("inf"))
    expected, _, _ = await walk(p, org, 2, granted_ids=granted, sort_dir="DESC")
    real = kh_listing.WindowClasses._classes
    calls: list[str] = []

    async def first_fails(self, new, why) -> object:
        calls.append("prime" if not why and not calls else "read")
        if len(calls) == 1:
            raise RuntimeError("secret-class-read-text")
        return await real(self, new, why)
    monkeypatch.setattr(kh_listing.WindowClasses, "_classes", first_fails)
    caplog.set_level(logging.WARNING)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=granted), limit=2, sort_dir="DESC")
    assert [r["id"] for r in page["rows"]] == expected[:2]
    assert calls[0] == "prime" and len(calls) > 1, calls
    fields = failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.WARNING, "secret-class-read-text")
    assert (fields.get("op"), fields.get("step")) == ("prime", "window_classes_ahead"), fields


async def test_a_refusal_rewind_reads_no_row_again_and_stays_within_the_scan_budget(pg_db, monkeypatch) -> None:
    """Windows of 4 and a scan budget of 8: the first read takes 8 rows ahead, the page fills from the first window, and a refused row rewinds the page to it. The
    rewound windows come from the rows already read, so the page reads no more than its budget of 8 rows (it read 12), and lists the same rows and position as a
    statement per window does."""
    p, org = prov(pg_db), new_org()
    granted = await _spread(p, pg_db, org, 40, 1)
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 4)
    monkeypatch.setattr(kh_listing, "MAX_SCANNED", 8)
    monkeypatch.setattr(kh_listing, "BUDGET_S", float("inf"))
    reads: list[int] = []
    real_fetch, real_refuse = kh_listing.HeldProfile.fetch, kh_listing.WindowClasses.refuse

    async def fetch(self, sql, values) -> list:
        got = await real_fetch(self, sql, values)
        if "kg.listing_page " in sql[:40]:
            reads.append(len(got))
        return got
    refused: list[str] = []

    async def refuse(self, rows) -> set:
        drop = await real_refuse(self, rows)
        if not refused and rows:
            refused.append(rows[-1]["id"])      # the page's last row: its document is refused once, so the page rewinds to it
            drop |= {rows[-1]["id"]}
        return drop
    monkeypatch.setattr(kh_listing.HeldProfile, "fetch", fetch)
    monkeypatch.setattr(kh_listing.WindowClasses, "refuse", refuse)
    pages = {}
    for rows in (4, 8_000):
        monkeypatch.setattr(kh_listing, "WINDOW_AHEAD", rows)
        reads.clear()
        refused.clear()
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=granted), limit=2, sort_dir="DESC")
        pages[rows] = ([r["id"] for r in page["rows"]], page.get("resume"), page["hasMore"], list(reads))
    assert refused and pages[8_000][:3] == pages[4][:3], pages
    assert max(sum(pages[4][3]), sum(pages[8_000][3])) <= 8, pages      # the rows read, never past the scan budget

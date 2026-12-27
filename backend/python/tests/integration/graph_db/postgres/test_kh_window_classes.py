"""A connector with more classes than a page evaluates whole (CLASS_MAX): each window of the flat listing is decided by the classes it holds, read once a page, and every row
those classes do not decide is the access check's. The listing must equal the walk's, row for row and in order, whatever the classes, documents and distrust say."""
from __future__ import annotations

import json

import pytest

from app.services.graph_db.postgres import kh_listing
from app.services.graph_db.postgres.kg import net
from app.services.graph_db.postgres.provider import PostgresGraphProvider

from .pg_support import new_org, statements, window_classes
from .test_kg_derivation import ctx
from .test_kg_read import _admin, flip
from .test_kh_listing_flat import asks, prov, seed, walk

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def _walked(p, org: str, limit: int, monkeypatch, **kw) -> list[str]:
    """The listing as the walk alone answers it (kg's read off): the reference every by-class listing must equal."""
    with monkeypatch.context() as m:
        m.setenv("PG_KG_READ", "0")
        ids, _, _ = await walk(p, org, limit, **kw)
    return ids


async def _by_class(p, org: str, limit: int, monkeypatch, **kw) -> tuple[list[str], dict]:
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    seen = window_classes(monkeypatch)
    ids, _, _ = await walk(p, org, limit, **kw)
    assert seen["windows"] > 0, seen
    return ids, seen


async def test_each_window_reads_only_the_classes_no_window_before_it_read_and_none_of_its_rows_reach_the_kg_check(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 60, readable=9)
    expected = await _walked(p, org, 4, monkeypatch, granted=9)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 5)
    asked: list[list[int]] = []
    real = kh_listing.class_sets

    async def spy(tx, org_, app_sk, held, only=None, **kw) -> object:
        if only is not None and kw.get("bound") == kh_listing.CLASS_WINDOW_MAX:
            asked.append(list(only))
        return await real(tx, org_, app_sk, held, only, **kw)
    monkeypatch.setattr(kh_listing, "class_sets", spy)
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    by_window = window_classes(monkeypatch)
    with statements(monkeypatch) as seen, ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=9), limit=50)
    assert [r["id"] for r in page["rows"]] == expected
    assert by_window["walked"] == 0 and by_window["windows"] >= 3, by_window
    flat = [c for a in asked for c in a]
    assert asked and len(flat) == len(set(flat)), asked          # within a page no class is read twice (each page is its own snapshot: a later page reads its own)
    assert seen["kg.listing_classes_of"] == len(asked), seen


@pytest.mark.parametrize("where", ["no_row", "another_connector"])
async def test_a_row_whose_class_this_connector_does_not_hold_is_asked_of_the_check_never_denied(pg_db, monkeypatch, where) -> None:
    """r0003 (readable) points at a class with no row, or at a class of another connector: the classes decide nothing of it, so the check does, and admits it."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    if where == "no_row":
        await _admin("UPDATE kg.records SET class_id = 990001 WHERE org_id = $1 AND id = 'r0003' AND coll = 3", org)
    else:
        await _admin("INSERT INTO kg.node_keys (org_id, sk, coll, id) VALUES ($1, 990002, 1, 'appz')", org)
        await _admin("INSERT INTO kg.scope_classes (org_id, id, app_sk, group_sk, clauses, hash) VALUES ($1, 990003, 990002, NULL, '[[]]'::jsonb, '\\x01')", org)
        await _admin("UPDATE kg.records SET class_id = 990003 WHERE org_id = $1 AND id = 'r0003' AND coll = 3", org)
    expected = await _walked(p, org, 4, monkeypatch, granted=7)
    asked: list[str] = []
    real = PostgresGraphProvider._kh_v3_accessible_rows

    async def check(self, user_key, org_id, node_ids, vrids, **kw) -> list:
        asked.extend(node_ids)
        return await real(self, user_key, org_id, node_ids, vrids, **kw)
    monkeypatch.setattr(PostgresGraphProvider, "_kh_v3_accessible_rows", check)
    ids, _ = await _by_class(p, org, 4, monkeypatch, granted=7)
    assert ids == expected and "r0003" in ids
    assert "r0003" in asked, asked


async def test_an_id_kg_holds_in_two_collections_is_asked_of_the_check(pg_db, monkeypatch) -> None:
    """A record group with the id of the readable record r0002: the walk answers such an id by id, so the window hands it to the check, as ``read.decide`` does."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7, promote=False)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "r0002", "groupName": "Twin", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
    await flip(pg_db, org)
    expected = await _walked(p, org, 4, monkeypatch, granted=7)
    asked: list[str] = []
    real = PostgresGraphProvider._kh_v3_accessible_rows

    async def check(self, user_key, org_id, node_ids, vrids, **kw) -> list:
        asked.extend(node_ids)
        return await real(self, user_key, org_id, node_ids, vrids, **kw)
    monkeypatch.setattr(PostgresGraphProvider, "_kh_v3_accessible_rows", check)
    ids, _ = await _by_class(p, org, 4, monkeypatch, granted=7)
    assert ids == expected
    assert "r0002" in asked, asked


async def _other_org_document(org: str, rec: str) -> None:
    """``rec``'s document names another organisation while kg still holds it as before (the change is not logged for the drain: kg and the graph disagree, which only the
    check's target read sees, and refuses)."""
    await _admin("UPDATE graph.nodes SET doc = jsonb_set(doc, '{orgId}', to_jsonb($3::text)) WHERE org_id = $1 AND coll = 'records' AND id = $2", org, rec, new_org())
    await _admin("DELETE FROM kg.graph_changes WHERE org_id = $1", org)


@pytest.mark.parametrize("window_max", [2_000, 2], ids=["one_window", "a_window_of_two"])
async def test_a_row_whose_document_is_refused_mid_page_loses_no_later_row_and_keeps_the_order(pg_db, monkeypatch, window_max) -> None:
    """Pages of 3 (4 asked). The classes admit r0000-r0006; the documents of r0001 and r0002 are refused. The window admitted rows past the page's end, so the page resumes
    right after its last kept row (r0003), not where the window began or ended: no row is listed twice or skipped, and the order holds on the pages that follow. With windows
    of two and no time budget each window hands back the position it reached, and the refused rows still never show."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    for rec in ("r0001", "r0002"):
        await _other_org_document(org, rec)
    expected = await _walked(p, org, 3, monkeypatch, granted=7)
    assert expected == ["r0000", *(f"r{i:04d}" for i in range(3, 7))]
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", window_max)
    if window_max == 2:
        monkeypatch.setattr(kh_listing, "BUDGET_S", -1.0)
    refused: list[str] = []
    real = kh_listing.WindowClasses.refuse

    async def refuse(self, rows) -> set:
        got = await real(self, rows)
        refused.extend(got)
        return got
    monkeypatch.setattr(kh_listing.WindowClasses, "refuse", refuse)
    ids, _ = await _by_class(p, org, 3, monkeypatch, granted=7)
    assert ids == expected
    assert sorted(refused) == ["r0001", "r0002"], refused          # the classes admitted them; their documents refused them, once each


async def test_a_distrust_between_two_windows_sends_every_later_window_to_the_check(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 40, readable=9)
    expected = await _walked(p, org, 20, monkeypatch, granted=9)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 5)
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    decided: list[int] = []
    asked_after: list[str] = []
    real_admit, real_check = kh_listing.WindowClasses.admit, PostgresGraphProvider._kh_v3_accessible_rows

    async def admit(self, rows) -> set:
        got = await real_admit(self, rows)
        decided.append(len(rows))
        if len(decided) == 1:
            monkeypatch.setattr(net, "DISTRUSTED", {(org, "app1"): None})
        return got

    async def check(self, user_key, org_id, node_ids, vrids, **kw) -> list:
        if decided:
            asked_after.extend(node_ids)
        return await real_check(self, user_key, org_id, node_ids, vrids, **kw)
    monkeypatch.setattr(kh_listing.WindowClasses, "admit", admit)
    monkeypatch.setattr(PostgresGraphProvider, "_kh_v3_accessible_rows", check)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=9), limit=20)
    assert [r["id"] for r in page["rows"]] == expected[:20]
    assert len(decided) >= 2 and len(asked_after) >= sum(decided[1:]), (decided, len(asked_after))


async def test_the_class_decisions_are_sampled_by_a_unit_that_outlives_the_page(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    calls: list[tuple] = []

    def sample(run, db, org_, decided, access) -> None:
        calls.append((run, org_, set(decided), access))
    monkeypatch.setattr(net, "maybe_sample", sample)
    ids, _ = await _by_class(p, org, 50, monkeypatch, granted=7)
    assert ids == [f"r{i:04d}" for i in range(7)]
    assert calls and {i for c in calls for i in c[2]} >= {f"r{i:04d}" for i in range(12)}, calls
    run = calls[0][0]

    async def one(tx) -> int:
        return await tx.fetchval("SELECT 1")
    with ctx(org):
        assert await run(one) == 1          # the page's snapshot has ended: the sample's unit is its own


async def test_a_class_read_that_fails_leaves_the_window_and_the_rest_of_the_page_to_the_check(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 30, readable=9)
    expected = await _walked(p, org, 20, monkeypatch, granted=9)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 5)
    real = kh_listing.class_sets

    async def broken(tx, org_, app_sk, held, only=None, **kw) -> object:
        if only is not None and kw.get("bound") == kh_listing.CLASS_WINDOW_MAX:
            await tx.fetchval("SELECT 1/0")
        return await real(tx, org_, app_sk, held, only, **kw)
    monkeypatch.setattr(kh_listing, "class_sets", broken)
    ids, seen = await _by_class(p, org, 20, monkeypatch, granted=9)
    assert ids == expected
    assert seen["walked"] > 0, seen


async def test_no_class_verdict_outlives_its_page(pg_db, monkeypatch) -> None:
    """Each page is its own snapshot and its own verdicts: a grant added between two pages is seen by the second (no verdict outlives its page)."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=3)
    first, _ = await _by_class(p, org, 50, monkeypatch, granted=3)
    assert first == [f"r{i:04d}" for i in range(3)]
    from .test_kg_derivation import edge
    with ctx(org):
        await p.batch_create_edges([edge("u1", "users", "r0005", "records", type="USER", role="READER")], "permission")
    await flip(pg_db, org)
    second, _ = await _by_class(p, org, 50, monkeypatch, granted_ids=["r0000", "r0001", "r0002", "r0005"])
    assert second == ["r0000", "r0001", "r0002", "r0005"], json.dumps(second)


@pytest.mark.parametrize("undecided", ["fenced", "unstamped", "no_class", "no_path"])
async def test_a_row_no_class_decides_is_asked_of_the_check(pg_db, monkeypatch, undecided) -> None:
    """Rows kg holds but cannot decide by class (a restamp hides it, it was never stamped, it has no class, it has no path): the window hands each to the check, which
    decides them as the walk does, readable or not."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    change = {"fenced": "fence_job = 1", "unstamped": "r13 = NULL", "no_class": "class_id = NULL", "no_path": "path = NULL"}[undecided]
    await _admin(f"UPDATE kg.records SET {change} WHERE org_id = $1 AND coll = 3 AND id IN ('r0002', 'r0009')", org)      # one readable, one not
    expected = await _walked(p, org, 4, monkeypatch, granted=7)
    asked: list[str] = []
    real = PostgresGraphProvider._kh_v3_accessible_rows

    async def check(self, user_key, org_id, node_ids, vrids, **kw) -> list:
        asked.extend(node_ids)
        return await real(self, user_key, org_id, node_ids, vrids, **kw)
    monkeypatch.setattr(PostgresGraphProvider, "_kh_v3_accessible_rows", check)
    ids, seen = await _by_class(p, org, 4, monkeypatch, granted=7)
    assert ids == expected and "r0002" in ids and "r0009" not in ids
    assert {"r0002", "r0009"} <= set(asked), asked
    assert seen["walked"] >= 2, seen


async def test_a_scan_budget_that_runs_out_during_a_top_up_hands_back_where_it_reached(pg_db, monkeypatch) -> None:
    """Pages of 3 (4 asked), windows of two. Of the readable r0000-r0006 the documents of all but r0000 and r0003 are refused. The page is cut at r0003, two refused
    rows are dropped, and the page tops up after r0003; the scan budget runs out (a clock that jumps once the first refusal is read) while the top-up still lacks rows,
    so the page hands back the position it reached. The listing, paged on from there, is exactly the walk's: nothing skipped, nothing twice, in order."""
    from types import SimpleNamespace
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    for rec in ("r0001", "r0002", "r0004", "r0005", "r0006"):
        await _other_org_document(org, rec)
    expected = await _walked(p, org, 3, monkeypatch, granted=7)
    assert expected == ["r0000", "r0003"]
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 2)
    late = [False]
    real = kh_listing.WindowClasses.refuse

    async def refuse(self, rows) -> set:
        got = await real(self, rows)
        late[0] = late[0] or bool(got)
        return got
    monkeypatch.setattr(kh_listing.WindowClasses, "refuse", refuse)
    monkeypatch.setattr(kh_listing, "time", SimpleNamespace(monotonic=lambda: 1e9 if late[0] else 0.0))
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    seen = window_classes(monkeypatch)
    ids, _, first = await walk(p, org, 3, granted=7)
    assert seen["windows"] > 0, seen
    assert first.get("resume") and first["hasMore"], first          # the first page stopped at the budget, inside its top-up
    assert [r["id"] for r in first["rows"]] == ["r0000", "r0003"], first["rows"]
    assert ids == expected


@pytest.mark.parametrize("stop", ["cap", "budget"])
async def test_a_page_whose_every_row_is_refused_window_after_window_stops_at_the_cap_and_resumes(pg_db, monkeypatch, stop) -> None:
    """Pages of 1 (2 asked), windows of four (the group, then r0000-r0002). The classes admit r0000-r0023; the documents of r0000-r0019 are refused, so window after window
    fills the page and every row of it is refused: the page reads on past them. Those refills are reads like any other: they count toward the scan cap and the time
    budget, so the first page stops with no rows at the last row it decided (two windows under a cap of eight, one when the budget is spent at once). The listing, paged
    on from there, is exactly the walk's, each refused row refused once, none listed."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 24)
    gone = [f"r{i:04d}" for i in range(20)]
    for rec in gone:
        await _other_org_document(org, rec)
    expected = await _walked(p, org, 1, monkeypatch, granted=24)
    assert expected == [f"r{i:04d}" for i in range(20, 24)]
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 4)
    monkeypatch.setattr(kh_listing, *(("MAX_SCANNED", 8) if stop == "cap" else ("BUDGET_S", -1.0)))
    refused: list[str] = []
    real = kh_listing.WindowClasses.refuse

    async def refuse(self, rows) -> set:
        got = await real(self, rows)
        refused.extend(got)
        return got
    monkeypatch.setattr(kh_listing.WindowClasses, "refuse", refuse)
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    seen = window_classes(monkeypatch)
    with ctx(org):
        first = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=24), limit=1, include_total=True)
    assert first["rows"] == [] and first["hasMore"] and first.get("resume"), first          # stopped at the cap or the budget, inside its refills
    assert (first["resume"]["id"], seen["windows"]) == (("r0003", 2) if stop == "cap" else ("r0001", 1)), (first["resume"], seen)
    refused.clear()
    ids, _, _ = await walk(p, org, 1, granted=24)
    assert ids == expected
    assert sorted(refused) == gone, refused          # each refused once over all the pages: none read past twice, none skipped


async def test_a_depth_bound_total_counted_from_the_windows_never_counts_a_refused_document(pg_db, monkeypatch) -> None:
    """A depth bound too wide to carry counts its first page's total from the windows, past the page's own rows. a2_19 is within the bound, its class admits it and its
    document names another organisation: the total must leave it out, as the walk's does, even though no page row reads it."""
    from .test_kh_listing_flat import _wide_world
    p, org = prov(pg_db), new_org()
    every = await _wide_world(p, pg_db, org)
    await _other_org_document(org, "a2_19")
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    walked, _, walked_first = await _walk_by_walk(p, org, monkeypatch, granted_ids=every)
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    seen = window_classes(monkeypatch)
    ids, _, first = await walk(p, org, 7, granted_ids=every, max_depth=2)
    assert seen["windows"] > 0, seen
    assert "a2_19" not in ids and ids == walked
    assert first["total"] == walked_first["total"] == len(walked) and not first.get("totalCapped"), (first["total"], walked_first["total"], len(walked))


async def _walk_by_walk(p, org: str, monkeypatch, **kw) -> tuple:
    with monkeypatch.context() as m:
        m.setenv("PG_KG_READ", "0")
        return await walk(p, org, 7, max_depth=2, **kw)


async def test_a_class_whose_literal_kg_cannot_vouch_for_leaves_its_rows_to_the_check(pg_db, monkeypatch) -> None:
    """Every record inherits from its group g1, which the viewer is granted, so the records' class has g1 as its literal. With g1's stamp gone (``leaf`` NULL: kg cannot vouch for it) no class
    decides the rows: the window hands every one to the check, which admits them as the walk does."""
    from .test_kg_derivation import edge
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=0, promote=False)
    with ctx(org):
        await p.batch_create_edges([edge("u1", "users", "g1", "recordGroups", type="USER", role="READER")], "permission")
        await p.batch_create_edges([edge("g1", "recordGroups", f"r{i:04d}", "records", relationshipType="PARENT_CHILD") for i in range(12)], "nodeRelations")
        await p.batch_create_edges([edge(f"r{i:04d}", "records", "g1", "recordGroups") for i in range(12)], "inheritPermissions")
    await flip(pg_db, org)
    await _admin("UPDATE kg.records SET leaf = NULL WHERE org_id = $1 AND coll = 2 AND id = 'g1'", org)
    expected = await _walked(p, org, 50, monkeypatch, granted_ids=["g1"])
    assert {f"r{i:04d}" for i in range(12)} <= set(expected), expected
    ids, seen = await _by_class(p, org, 50, monkeypatch, granted_ids=["g1"])
    assert ids == expected
    assert seen["walked"] >= 12, seen          # every row of the window reached the check


async def test_a_window_with_more_new_classes_than_its_bound_goes_to_the_check_and_the_next_is_still_decided_by_class(pg_db, monkeypatch) -> None:
    """Windows of eight, at most one new class a window (CLASS_WINDOW_MAX 1). The first window holds the readable and the unreadable rows' classes: too many, so the
    check decides it. That is no reason to stop: the next window brings one new class and is decided by it."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    expected = await _walked(p, org, 50, monkeypatch, granted=7)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 8)
    monkeypatch.setattr(kh_listing, "CLASS_WINDOW_MAX", 1)
    answers: list[bool] = []
    real = kh_listing.class_sets

    async def spy(tx, org_, app_sk, held, only=None, **kw) -> object:
        got = await real(tx, org_, app_sk, held, only, **kw)
        if kw.get("bound") == 1:
            answers.append(got is not None)
        return got
    monkeypatch.setattr(kh_listing, "class_sets", spy)
    ids, seen = await _by_class(p, org, 50, monkeypatch, granted=7)
    assert ids == expected
    assert answers[:2] == [False, True], answers       # the first window refused for class_max, the second decided by its classes
    assert seen["windows"] >= 2 and seen["walked"] == 8, seen


async def test_the_window_settings_are_put_back_when_a_window_read_fails(pg_db, monkeypatch) -> None:
    """In a caller's own transaction a page's second window read fails after the first set the window settings: the page raises, and the transaction it leaves to the
    caller reads with its own settings again (sorts, sequential and bitmap scans on)."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300, readable=3)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    monkeypatch.setattr(kh_listing, "WINDOW_AHEAD", 50)      # a statement per window: the second window is the second read
    real = kh_listing.HeldProfile.fetch
    calls: list[int] = []

    async def fails_second(self, sql, values) -> list:
        calls.append(1)
        got = await real(self, sql, values)
        if len(calls) == 2:
            raise RuntimeError("window read failed")
        return got
    monkeypatch.setattr(kh_listing.HeldProfile, "fetch", fails_second)
    with ctx(org):
        tid = await p.begin_transaction([], [])
        try:
            with pytest.raises(RuntimeError, match="window read failed"):
                await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=3), limit=5, transaction=tid)

            async def settings(tx) -> list[str]:
                return [await tx.fetchval(f"SELECT current_setting('{k}')") for k in ("enable_sort", "enable_seqscan", "enable_bitmapscan")]
            assert await p._q(settings, tid) == ["on", "on", "on"]
        finally:
            await p.rollback_transaction(tid)
    assert len(calls) == 2


async def test_a_failed_class_read_raises_its_own_error_not_the_put_back_of_the_sort_setting(pg_db, monkeypatch) -> None:
    """A statement of the connector's class read fails and aborts the unit: the setting ends with the unit, so the error raised is that statement's own (a timeout the
    caller classifies), never the aborted transaction's refusal of a put-back."""
    import asyncpg

    from app.services.graph_db.postgres.kg import read as kg_read

    monkeypatch.setattr(kg_read, "CLASSES_AT", "/* pipeshub:test.classes_fail */ SELECT 1 / 0 WHERE $1::text IS NOT NULL AND $2::bigint IS NOT NULL AND $3::int IS NOT NULL")
    org = new_org()
    with ctx(org), pytest.raises(asyncpg.DivisionByZeroError):
        await pg_db.run(lambda tx: kh_listing.class_sets(tx, org, 1, kh_listing.KhGrants(held=frozenset()), app_id="app1"))

"""The work-item reads of the deleted-item check, through the connector's real data source against the fake GitLab.

These hold the fake to GitLab's behaviour the later check relies on: ``iids[]`` filters, no ``X-Total`` above a
cap, and GraphQL rows, pages and counts that agree with REST.
"""

from __future__ import annotations

from gitlab_world import WEB, build_acme


async def test_batch_rows_page_and_count_agree_with_the_rest_listing(harness, gitlab) -> None:
    build_acme(gitlab)
    for iid in range(1, 251):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", "2026-09-01T10:00:00Z", created_at=f"2026-08-01T09:{iid // 60:02d}:{iid % 60:02d}Z")
    gitlab.remove_work_item(WEB, "issues", 7)
    ds = (await harness.connector()).data_source

    rows = await ds.work_item_rows(WEB, "issues", [6, 7, 8, 9999])
    assert rows.success and [r.iid for r in rows.data.rows] == [6, 8]

    walked, cursor = [], None
    while True:
        page = await ds.work_item_page(WEB, "issues", cursor)
        assert page.success
        walked += [r.iid for r in page.data.rows]
        if not page.data.has_next:
            break
        cursor = page.data.end_cursor
    rest = ds.list_issues(WEB, state="all", get_all=True, per_page=100)
    assert walked == sorted(i.iid for i in rest.data) == [i for i in range(1, 251) if i != 7]
    assert (await ds.count_work_items(WEB, "issues")).data.count == 249


async def test_the_rest_iids_filter_and_the_missing_total_above_the_cap(harness, gitlab) -> None:
    build_acme(gitlab)
    for iid in range(1, 6):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", "2026-09-01T10:00:00Z")
        gitlab.add_merge_request(WEB, iid, f"MR {iid}", "2026-09-01T10:00:00Z")
    ds = (await harness.connector()).data_source

    assert sorted(i.iid for i in ds.list_issues(WEB, iids=[2, 4, 77], state="all", per_page=100).data) == [2, 4]
    assert sorted(m.iid for m in ds.list_merge_requests(WEB, iids=[1, 5], state="all", per_page=100).data) == [1, 5]

    assert ds.list_issues(WEB, per_page=1, iterator=True).data.total == 5
    gitlab.x_total_cap = 3
    assert ds.list_issues(WEB, per_page=1, iterator=True).data.total is None
    assert (await ds.count_work_items(WEB, "issues")).data.count == 5       # the count still knows


async def test_an_unknown_project_is_project_not_found(harness, gitlab) -> None:
    build_acme(gitlab)
    ds = (await harness.connector()).data_source
    resp = await ds.work_item_rows(4040, "issues", [1])
    assert resp.success is False and resp.status_code == 404


def _issues(gitlab, n: int) -> None:
    for iid in range(1, n + 1):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", "2026-09-01T10:00:00Z", created_at=f"2026-08-01T09:{iid // 60:02d}:{iid % 60:02d}.{iid * 250 % 1000:03d}Z")


async def test_graphql_times_are_whole_seconds_while_rest_keeps_milliseconds(harness, gitlab) -> None:
    """As on gitlab.com: a check that compares GraphQL rows with stored REST times must meet the difference here."""
    build_acme(gitlab)
    _issues(gitlab, 5)
    ds = (await harness.connector()).data_source

    rows = (await ds.work_item_rows(WEB, "issues", [1, 2, 3, 4, 5])).data.rows
    page = (await ds.work_item_page(WEB, "issues")).data.rows

    assert all(r.created_ms % 1000 == 0 and r.updated_ms % 1000 == 0 for r in [*rows, *page])
    rest = {i.iid: i.created_at for i in ds.list_issues(WEB, state="all", per_page=100).data}
    assert rest[3].endswith(".750Z")                      # REST: milliseconds
    assert {r.iid: r.created_ms for r in rows}[3] == 1785574803000       # 2026-08-01T09:00:03.750 cut to the second, not rounded


async def test_a_minimal_page_and_the_page_sizes_are_answered_and_the_cursor_survives_a_deletion(harness, gitlab) -> None:
    build_acme(gitlab)
    _issues(gitlab, 25)
    ds = (await harness.connector()).data_source

    first = await ds.work_item_page(WEB, "issues", first=10, minimal=True)
    assert [r.iid for r in first.data.rows] == list(range(1, 11)) and first.data.has_next
    assert all(not r.full and r.notes_count == 0 and r.author_state is None for r in first.data.rows)
    gitlab.remove_work_item(WEB, "issues", 10)             # the node the cursor points at is deleted between two pages
    second = await ds.work_item_page(WEB, "issues", first.data.end_cursor, first=10, minimal=True)
    assert [r.iid for r in second.data.rows] == list(range(11, 21))
    one = await ds.work_item_page(WEB, "issues", second.data.end_cursor, first=1)
    assert [(r.iid, r.full) for r in one.data.rows] == [(21, True)]
    assert first.data.end_cursor not in {str(n) for n in range(100)}        # an opaque cursor, not a position


async def test_a_poison_node_fails_the_pages_that_hold_it_as_the_mode_says_and_never_a_rows_read(harness, gitlab) -> None:
    build_acme(gitlab)
    _issues(gitlab, 25)
    ds = (await harness.connector()).data_source

    gitlab.poison_nodes = {13: "field"}
    assert not (await ds.work_item_page(WEB, "issues", first=100)).success             # full fields: fails
    assert (await ds.work_item_page(WEB, "issues", first=100, minimal=True)).success   # minimal fields: fine
    assert (await ds.work_item_page(WEB, "issues", first=10)).success                  # page 1 does not hold iid 13

    gitlab.poison_nodes = {13: "node"}
    assert not (await ds.work_item_page(WEB, "issues", first=100, minimal=True)).success
    page = await ds.work_item_page(WEB, "issues", first=10, minimal=True)
    cursor = page.data.end_cursor                                                     # after iid 10
    assert not (await ds.work_item_page(WEB, "issues", cursor, first=10, minimal=True)).success   # 11..20 holds it
    walked = []
    for _ in range(3):                                                                # first:1 finds the node itself
        one = await ds.work_item_page(WEB, "issues", cursor, first=1, minimal=True)
        if not one.success:
            break
        walked.append(one.data.rows[0].iid)
        cursor = one.data.end_cursor
    assert walked == [11, 12]
    assert [r.iid for r in (await ds.work_item_rows(WEB, "issues", [12, 13, 14])).data.rows] == [12, 13, 14]


async def test_the_fake_checkpoint_store_compare_and_set_decides_as_the_real_one_does() -> None:
    """The behaviour tests' stand-in for ``SyncPoint.update_sync_point_if``: nothing is created, a differing or a present
    field refuses, ``None`` matches a missing field and removes a stored one."""
    from gitlab_store_fakes import FakeCheckpointStore

    store = FakeCheckpointStore()
    assert await store.update_sync_point_if("k", {"rev": None}, {"rev": 1}) is False and store.points == {}      # missing: never created
    await store.update_sync_point("k", {"rev": 1, "s": "a", "total": 4})
    assert await store.update_sync_point_if("k", {"rev": 2}, {"rev": 3}) is False and store.points["k"]["rev"] == 1
    assert await store.update_sync_point_if("k", {"rev": 1, "s": "b"}, {"rev": 3}) is False
    assert await store.update_sync_point_if("k", {"gone": None}, {"rev": 2, "total": None}) is True       # a missing field matches None
    assert store.points["k"] == {"rev": 2, "s": "a"}                                                 # None removed ``total``

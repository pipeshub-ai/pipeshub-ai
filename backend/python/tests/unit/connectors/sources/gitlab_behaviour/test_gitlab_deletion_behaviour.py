"""The deleted-item check end to end: the real connector syncs a fake GitLab that gives no ``X-Total`` above a cap,
and items that are deleted, moved or hidden are removed or brought back."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from gitlab_server_fake import parse_time
from gitlab_world import WEB, build_acme, web_issue_ids, web_mr_ids

from app.connectors.sources.gitlab.constants import DELETION_LAG_S

OLD = "2026-08-01T09:00:00Z"


def ms(ts: str) -> int:
    return int(parse_time(ts).timestamp() * 1000)


def _issues(gitlab, *iids: int) -> None:
    for iid in iids:
        gitlab.add_issue(WEB, iid, f"Issue {iid}", "2026-09-01T10:00:00Z")


async def _sync_confirmed(harness, deletion_clock) -> None:
    """A sync, then another 15 minutes later: a deleted item needs a 404 in each."""
    await harness.sync()
    deletion_clock.advance(DELETION_LAG_S)
    await harness.sync()


def _mrs(gitlab, *iids: int) -> None:
    for iid in iids:
        gitlab.add_merge_request(WEB, iid, f"MR {iid}", "2026-09-01T10:00:00Z")


async def test_a_deleted_issue_is_removed_when_gitlab_gives_no_total(harness, gitlab, db, deletion_clock) -> None:
    build_acme(gitlab)
    _issues(gitlab, 1, 2, 3)
    gitlab.x_total_cap = 1                              # GitLab omits X-Total above its cap
    await harness.sync()
    assert web_issue_ids(1, 2, 3) <= set(db.by_type("TICKET"))
    gitlab.remove_work_item(WEB, "issues", 2)
    await harness.sync()
    assert web_issue_ids(2) <= set(db.by_type("TICKET"))           # one 404 removes nothing
    deletion_clock.advance(DELETION_LAG_S)
    await harness.sync()
    assert set(db.by_type("TICKET")) >= web_issue_ids(1, 3) and not web_issue_ids(2) & set(db.by_type("TICKET"))


async def test_a_deleted_merge_request_is_removed_when_gitlab_gives_no_total(harness, gitlab, db, deletion_clock) -> None:
    build_acme(gitlab)
    _mrs(gitlab, 1, 2, 3)
    gitlab.x_total_cap = 1
    await harness.sync()
    gitlab.remove_work_item(WEB, "merge_requests", 3)
    await _sync_confirmed(harness, deletion_clock)
    remaining = set(db.by_type("PULL_REQUEST"))
    assert web_mr_ids(1, 2) <= remaining and not web_mr_ids(3) & remaining


async def test_an_issue_moved_in_does_not_hide_a_deletion(harness, gitlab, db, checkpoints, deletion_clock) -> None:
    """A moved-in issue is new and recently changed; a deleted one leaves the count unchanged. Both are handled."""
    build_acme(gitlab)
    _issues(gitlab, 1, 2, 3)
    gitlab.x_total_cap = 1
    await harness.sync()
    gitlab.remove_work_item(WEB, "issues", 2)
    gitlab.add_issue(WEB, 9, "Moved in", "2026-11-01T10:00:00Z", created_at=OLD)
    await _sync_confirmed(harness, deletion_clock)
    tickets = set(db.by_type("TICKET"))
    assert web_issue_ids(1, 3, 9) <= tickets and not web_issue_ids(2) & tickets


async def test_a_modified_before_bound_does_not_hide_a_deletion(harness, gitlab, db, deletion_clock) -> None:
    build_acme(gitlab)
    _issues(gitlab, 1, 2, 3)
    harness.set_sync_filter("modified", "is_before", {"start": None, "end": ms("2026-10-01T00:00:00Z")}, "datetime")
    await harness.sync()
    gitlab.remove_work_item(WEB, "issues", 3)
    await _sync_confirmed(harness, deletion_clock)
    tickets = set(db.by_type("TICKET"))
    assert web_issue_ids(1, 2) <= tickets and not web_issue_ids(3) & tickets


async def test_issues_gitlab_counts_as_zero_are_kept_and_reported(harness, gitlab, db, deletion_clock) -> None:
    """GitLab lists no issues and counts 0 (the list answers [] and each GET 404s), then lists them again: an
    explicit count of 0 for stored items removes nothing, and each such sync is reported incomplete."""
    build_acme(gitlab)
    _issues(gitlab, 1, 2, 3)
    gitlab.x_total_cap = 1
    await harness.sync()
    kept = list(gitlab.projects[WEB].issues)
    gitlab.projects[WEB].issues = []
    await harness.sync_incomplete()
    deletion_clock.advance(DELETION_LAG_S)
    await harness.sync_incomplete()
    assert web_issue_ids(1, 2, 3) <= set(db.by_type("TICKET"))
    gitlab.projects[WEB].issues = kept
    for _ in range(2):
        await harness.sync()
    assert web_issue_ids(1, 2, 3) <= set(db.by_type("TICKET"))


async def test_a_listing_that_is_refused_removes_nothing(harness, gitlab, db) -> None:
    build_acme(gitlab)
    _issues(gitlab, 1, 2)
    await harness.sync()
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/issues", 403)
    gitlab.fail("POST", r"^/api/graphql$", 403)
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/issues/\d+$", 403)
    connector = await harness.sync_incomplete()       # a refused listing is reported, not read as empty
    assert any("cannot read the issues" in p for p in connector.sync_problems)
    assert web_issue_ids(1, 2) <= set(db.by_type("TICKET"))


async def test_narrowing_the_created_filter_removes_out_of_range_items(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "old", "2026-09-01T10:00:00Z", created_at="2026-03-01T09:00:00Z")
    gitlab.add_issue(WEB, 2, "new", "2026-09-01T10:00:00Z", created_at="2026-08-01T09:00:00Z")
    await harness.sync()
    assert web_issue_ids(1, 2) <= set(db.by_type("TICKET"))
    harness.set_sync_filter("created", "is_after", {"start": ms("2026-06-01T00:00:00Z"), "end": None}, "datetime")
    before = len(gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/issues/1$"))
    await harness.sync()
    await harness.sync()                                # the same range twice
    tickets = set(db.by_type("TICKET"))
    assert web_issue_ids(2) <= tickets and not web_issue_ids(1) & tickets
    assert len(gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/issues/1$")) == before   # no GET for what the filter excludes


async def test_the_listing_hands_the_iids_it_showed_to_the_deletion_check(harness, gitlab, monkeypatch) -> None:
    """Every listing (the first and a full sync list every item) is a sighting: its iids reach the check, which
    drops their pending first 404s (unit: test_a_listing_sighting_voids_a_first_404)."""
    from app.connectors.sources.gitlab import deleted_work_items as deletions

    seen: dict[str, set[int]] = {}
    real = deletions.DeletedWorkItems.reconcile

    async def spy(self, project_id, **kw):  # noqa: ANN202
        if project_id == WEB:
            seen[self.kind.label] = set(kw.get("listed", ()))
        return await real(self, project_id, **kw)

    monkeypatch.setattr(deletions.DeletedWorkItems, "reconcile", spy)
    build_acme(gitlab)
    _issues(gitlab, 1, 2, 3)
    _mrs(gitlab, 4, 5)
    await harness.sync()
    assert seen == {"issue": {1, 2, 3}, "merge request": {4, 5}}



@pytest.mark.parametrize("kind", ["issue", "merge request"])
async def test_an_item_the_scan_brings_back_is_not_stored_without_its_attachments(harness, gitlab, db, monkeypatch, kind) -> None:
    """Only the deletion check's scan finds this item (it last changed before the checkpoint). If its attachments
    cannot be read it is not stored half, so the scan tries it again, and the sync says it could not be synced."""
    from app.connectors.sources.gitlab.issues import IssuesSync
    from app.connectors.sources.gitlab.merge_requests import MergeRequestsSync

    build_acme(gitlab)
    if kind == "issue":
        _issues(gitlab, 1, 2)
        cls, method, record_type, ids = IssuesSync, "_issue_attachment_records", "TICKET", web_issue_ids
    else:
        _mrs(gitlab, 1, 2)
        cls, method, record_type, ids = MergeRequestsSync, "_mr_attachment_records", "PULL_REQUEST", web_mr_ids
    await harness.sync()
    if kind == "issue":
        gitlab.add_issue(WEB, 3, "Came back", OLD, created_at=OLD)
    else:
        gitlab.add_merge_request(WEB, 3, "Came back", OLD)       # the fake creates merge requests at OLD
    real = getattr(cls, method)

    async def failing(self, item, record) -> object:
        if getattr(item, "iid", None) == 3:
            raise RuntimeError("upload read failed")
        return await real(self, item, record)

    with monkeypatch.context() as m:
        m.setattr(cls, method, failing)
        await harness.sync_incomplete()
    assert not ids(3) & set(db.by_type(record_type))
    await harness.sync()
    assert ids(1, 2, 3) <= set(db.by_type(record_type))


async def test_a_come_back_whose_reads_reach_the_deadline_stops_the_check_and_is_left_for_later(
    harness, gitlab, db, monkeypatch,
) -> None:
    """The check's deadline passes while it builds an item its scan brought back: the item's next read does not
    start, nothing of that batch is stored, the run is neither marked rate-limited nor incomplete, and a later sync
    stores the item."""
    from app.connectors.sources.gitlab import deleted_work_items as deletions
    from app.connectors.sources.gitlab.issues import IssuesSync

    build_acme(gitlab)
    _issues(gitlab, 1, 2)
    await harness.sync()
    gitlab.add_issue(WEB, 3, "Came back", OLD, created_at=OLD)
    real = IssuesSync._issue_attachment_records

    with monkeypatch.context() as m:
        def past_the_deadline(self, run, res) -> None:
            raise deletions.CheckStopped("deadline")

        async def late(self, item, record) -> object:
            if getattr(item, "iid", None) == 3:
                m.setattr(deletions.DeletedWorkItems, "_check_stop", past_the_deadline)
            return await real(self, item, record)

        m.setattr(IssuesSync, "_issue_attachment_records", late)
        connector = await harness.sync()
    assert not web_issue_ids(3) & set(db.by_type("TICKET"))
    assert connector.run_state.rate_limited is False and connector.sync_problems == []
    await harness.sync()
    assert web_issue_ids(1, 2, 3) <= set(db.by_type("TICKET"))


async def test_an_earlier_come_back_failure_is_reported_when_the_check_then_stops(harness, gitlab, db, monkeypatch) -> None:
    """Two items come back: the first one's attachments fail, then the deadline passes while the second is built.
    The stop drops the batch, and the first item's failure is still reported."""
    from app.connectors.sources.gitlab import deleted_work_items as deletions
    from app.connectors.sources.gitlab.issues import IssuesSync

    build_acme(gitlab)
    _issues(gitlab, 1, 2)
    await harness.sync()
    gitlab.add_issue(WEB, 3, "Came back", OLD, created_at=OLD)
    gitlab.add_issue(WEB, 4, "Came back too", OLD, created_at=OLD)
    real = IssuesSync._issue_attachment_records

    with monkeypatch.context() as m:
        def past_the_deadline(self, run, res) -> None:
            raise deletions.CheckStopped("deadline")

        async def failing_then_late(self, item, record) -> object:
            if getattr(item, "iid", None) == 3:
                raise RuntimeError("upload read failed")
            if getattr(item, "iid", None) == 4:
                m.setattr(deletions.DeletedWorkItems, "_check_stop", past_the_deadline)
            return await real(self, item, record)

        m.setattr(IssuesSync, "_issue_attachment_records", failing_then_late)
        connector = await harness.sync_incomplete()
    assert not web_issue_ids(3, 4) & set(db.by_type("TICKET"))
    assert any("could not be synced" in p for p in connector.sync_problems)
    await harness.sync()
    assert web_issue_ids(1, 2, 3, 4) <= set(db.by_type("TICKET"))


async def test_a_check_an_earlier_sync_queued_does_not_run_in_the_next(harness, gitlab) -> None:
    """A sync was stopped after a listing queued its check; the next sync's listing fails, so it queues none: the old
    check (with the old sync's listing and bounds) must not run."""
    build_acme(gitlab)
    _issues(gitlab, 1)
    connector = await harness.sync()
    ran: list[int] = []

    async def stale(project_id, **kw) -> None:
        ran.append(project_id)

    connector.deletion_checks.schedule(SimpleNamespace(kind=SimpleNamespace(label="issue"), reconcile=stale), WEB)
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/issues", 500)
    await harness.sync_incomplete(connector)
    assert ran == []

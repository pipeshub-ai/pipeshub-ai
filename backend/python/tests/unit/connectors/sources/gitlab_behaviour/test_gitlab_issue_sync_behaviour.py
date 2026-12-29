"""Issues and merge requests: paging, incremental checkpoints, and partial failures."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi import HTTPException
from gitlab_server_fake import GUEST, PLANNER, FakeGitLab, SeenRequest, parse_time
from gitlab_world import ALICE, BOB, WEB, build_acme, web_issue_ids, web_mr_ids

from app.config.constants.arangodb import ProgressStatus
from app.connectors.sources.gitlab.constants import DELETION_LAG_S
from app.connectors.sources.gitlab.item_keys import merge_request_key

if TYPE_CHECKING:
    from gitlab_store_fakes import FakeRecordsDb


def ms(ts: str) -> int:
    return int(parse_time(ts).timestamp() * 1000)


def issue_listings(gitlab: FakeGitLab) -> list[SeenRequest]:
    """The issue listing requests, not the one-item count the deletion check asks for."""
    return [r for r in gitlab.calls("GET", r"^/api/v4/projects/11/issues$") if r.params.get("order_by") == "updated_at"]


def written_since(db: FakeRecordsDb, mark: int) -> set[str]:
    return {ext for batch in db.record_writes[mark:] for ext in batch}


async def test_every_issue_and_merge_request_is_read_across_all_pages(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    gitlab.max_per_page = 2
    for iid in range(1, 6):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", f"2026-09-0{iid}T10:00:00Z")
    for iid in range(1, 4):
        gitlab.add_merge_request(WEB, iid, f"MR {iid}", f"2026-09-0{iid}T11:00:00Z")

    await harness.sync()

    assert set(db.by_type("TICKET")) == web_issue_ids(1, 2, 3, 4, 5)
    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1, 2, 3)
    # Each request reads on from the last update time already read, never "page N": an
    # issue edited or deleted mid-listing cannot shift another past the reader.
    afters = [r.params.get("updated_after") for r in issue_listings(gitlab)]
    assert afters[0] is None and len(afters) > 1
    assert [parse_time(a) for a in afters[1:]] == sorted(parse_time(a) for a in afters[1:])
    assert checkpoints.issues_checkpoint(WEB) == ms("2026-09-05T10:00:00Z")
    assert checkpoints.mrs_checkpoint(WEB) == ms("2026-09-03T11:00:00Z")


async def test_merge_close_and_due_dates_are_kept(harness, gitlab, db, checkpoints) -> None:
    """Asked when a merge request merged or an issue closed, the model had only
    the state word. GitLab sends the dates on the listing; they are stored."""
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Closed issue", "2026-09-05T10:00:00Z", state="closed").update(
        closed_at="2026-09-04T08:00:00Z", due_date="2026-09-10",
    )
    gitlab.add_issue(WEB, 2, "Open issue", "2026-09-05T10:00:00Z")
    gitlab.add_merge_request(WEB, 1, "Merged MR", "2026-09-05T11:00:00Z").update(
        state="merged", merged_at="2026-09-03T12:00:00Z", closed_at=None,
    )

    await harness.sync()

    closed = db.records[str(WEB * 1000 + 1)]
    assert closed.resolved_at == ms("2026-09-04T08:00:00Z")
    assert closed.due_date == ms("2026-09-10T00:00:00Z")
    assert db.records[str(WEB * 1000 + 2)].resolved_at is None
    merged = db.records[merge_request_key(WEB * 100000 + 1)]
    assert merged.merged_at == ms("2026-09-03T12:00:00Z")
    assert merged.closed_at is None
    assert merged.status_summary() == "merged 2026-09-03"


async def test_second_sync_reads_only_changes_since_the_checkpoint_without_duplicates(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    for iid in range(1, 4):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", f"2026-09-0{iid}T10:00:00Z")
    await harness.sync()
    ids_before = {ext: r.id for ext, r in db.by_type("TICKET").items()}

    gitlab.add_issue(WEB, 2, "Issue 2, retitled", "2026-09-10T10:00:00Z")
    mark = len(db.record_writes)
    first_listing = len(issue_listings(gitlab))
    await harness.sync()

    since = parse_time(issue_listings(gitlab)[first_listing].params["updated_after"])
    assert int(since.timestamp() * 1000) == ms("2026-09-03T10:00:00Z")
    assert "11002" in written_since(db, mark)
    assert "11001" not in written_since(db, mark)
    assert {ext: r.id for ext, r in db.by_type("TICKET").items()} == ids_before
    assert db.records["11002"].record_name == "Issue 2, retitled"
    assert checkpoints.issues_checkpoint(WEB) == ms("2026-09-10T10:00:00Z")


async def test_a_failed_write_keeps_the_checkpoint_and_the_next_sync_catches_up(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    for iid in range(1, 8):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", f"2026-09-0{iid}T10:00:00Z")
    db.fail_writes_for = {"11006"}

    await harness.sync_incomplete()
    assert set(db.by_type("TICKET")) == web_issue_ids(1, 2, 3, 4, 5)
    assert checkpoints.issues_checkpoint(WEB) is None

    await harness.sync()
    assert set(db.by_type("TICKET")) == web_issue_ids(*range(1, 8))
    assert checkpoints.issues_checkpoint(WEB) == ms("2026-09-07T10:00:00Z")


async def test_a_listing_page_that_fails_never_advances_the_checkpoint(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    gitlab.max_per_page = 2
    for iid in range(1, 6):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", f"2026-09-0{iid}T10:00:00Z")
    gitlab.fail("GET", r"^/api/v4/projects/11/issues$", 403, skip=1)

    await harness.sync_incomplete()
    assert db.by_type("TICKET") == {}
    assert checkpoints.issues_checkpoint(WEB) is None

    gitlab.clear_faults()
    await harness.sync()
    assert set(db.by_type("TICKET")) == web_issue_ids(1, 2, 3, 4, 5)


async def test_confidential_issues_are_hidden_from_guests_unless_they_wrote_or_own_them(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Open plan", "2026-09-01T10:00:00Z", author=ALICE)
    gitlab.add_issue(WEB, 2, "Salary review", "2026-09-02T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 3, "Bob's report", "2026-09-03T10:00:00Z", confidential=True, author=BOB)
    gitlab.add_issue(WEB, 4, "Assigned to Bob", "2026-09-04T10:00:00Z", confidential=True, author=ALICE,
                     assignees=(BOB,))

    await harness.sync()

    assert "bob@example.com" in db.access("11001")
    assert "bob@example.com" not in db.access("11002")
    assert "bob@example.com" in db.access("11003")
    assert "bob@example.com" in db.access("11004")
    assert "alice@example.com" in db.access("11002")


async def test_changing_confidentiality_moves_the_issue_between_audiences(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Was public", "2026-09-01T10:00:00Z", author=ALICE)
    gitlab.add_issue(WEB, 2, "Was secret", "2026-09-02T10:00:00Z", confidential=True, author=ALICE)
    await harness.sync()
    assert "bob@example.com" in db.access("11001")

    gitlab.add_issue(WEB, 1, "Now secret", "2026-09-05T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 2, "Now public", "2026-09-05T11:00:00Z", author=ALICE)
    await harness.sync()

    assert "bob@example.com" not in db.access("11001")
    assert "bob@example.com" in db.access("11002")


async def test_files_attached_to_a_confidential_issue_share_its_audience(harness, gitlab, db) -> None:
    build_acme(gitlab)
    spec = "/uploads/" + "a" * 32 + "/spec.pdf"
    notes_file = "/uploads/" + "b" * 32 + "/log.txt"
    gitlab.add_issue(WEB, 1, "Secret", "2026-09-01T10:00:00Z", confidential=True, author=ALICE,
                     description=f"See [spec]({spec})",
                     notes=[{"id": 1, "body": f"[log]({notes_file})", "author": {"username": "alice"}}])

    await harness.sync()

    files = db.by_type("FILE")
    spec_id = f"https://gitlab.example.com/api/v4/projects/11{spec}"
    log_id = f"https://gitlab.example.com/api/v4/projects/11{notes_file}"
    assert {spec_id, log_id} <= set(files)
    for ext in (spec_id, log_id):
        assert files[ext].parent_external_record_id == "11001"
        assert "bob@example.com" not in db.access(ext)
        assert "alice@example.com" in db.access(ext)


async def test_the_modified_date_filter_bounds_the_first_listing(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Old", "2026-06-01T10:00:00Z")
    gitlab.add_issue(WEB, 2, "Recent", "2026-09-02T10:00:00Z")
    harness.set_sync_filter("modified", "is_after", {"start": ms("2026-09-01T00:00:00Z"), "end": None}, "datetime")

    await harness.sync()

    since = parse_time(issue_listings(gitlab)[0].params["updated_after"])
    assert since == parse_time("2026-09-01T00:00:00Z")
    assert set(db.by_type("TICKET")) == web_issue_ids(2)


async def test_turning_off_issue_indexing_still_syncs_issues_but_does_not_index_them(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Issue", "2026-09-01T10:00:00Z")
    gitlab.add_merge_request(WEB, 1, "MR", "2026-09-01T11:00:00Z")
    harness.set_indexing_filter("issues", False)

    await harness.sync()

    assert db.records["11001"].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
    assert db.records[next(iter(web_mr_ids(1)))].indexing_status != ProgressStatus.AUTO_INDEX_OFF.value


async def test_an_issue_whose_comments_cannot_be_read_does_not_stop_the_others(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    for iid in range(1, 5):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", f"2026-09-0{iid}T10:00:00Z")
    gitlab.fail("GET", r"^/api/v4/projects/11/issues/2/notes$", 403)

    await harness.sync_incomplete()

    assert set(db.by_type("TICKET")) == web_issue_ids(1, 2, 3, 4)
    assert checkpoints.issues_checkpoint(WEB) < ms("2026-09-02T10:00:00Z")

    gitlab.clear_faults()
    await harness.sync()
    since = parse_time(issue_listings(gitlab)[-1].params["updated_after"])
    assert since <= parse_time("2026-09-02T10:00:00Z")
    assert checkpoints.issues_checkpoint(WEB) == ms("2026-09-04T10:00:00Z")


async def test_an_issue_that_fails_to_save_is_retried_rather_than_skipped_forever(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    for iid in range(1, 5):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", f"2026-09-0{iid}T10:00:00Z")
    db.fail_lookup_for = {"11002"}

    await harness.sync_incomplete()
    assert set(db.by_type("TICKET")) == web_issue_ids(1, 3, 4)

    db.fail_lookup_for = set()
    await harness.sync()
    assert set(db.by_type("TICKET")) == web_issue_ids(1, 2, 3, 4)
    assert checkpoints.issues_checkpoint(WEB) == ms("2026-09-04T10:00:00Z")


async def test_a_merge_request_whose_comments_cannot_be_read_does_not_stop_the_others(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    for iid in range(1, 4):
        gitlab.add_merge_request(WEB, iid, f"MR {iid}", f"2026-09-0{iid}T11:00:00Z")
    gitlab.fail("GET", r"^/api/v4/projects/11/merge_requests/1/notes$", 403)

    await harness.sync_incomplete()

    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1, 2, 3)
    assert checkpoints.mrs_checkpoint(WEB) < ms("2026-09-01T11:00:00Z")

    gitlab.clear_faults()
    await harness.sync()
    assert checkpoints.mrs_checkpoint(WEB) == ms("2026-09-03T11:00:00Z")


async def test_a_merge_request_that_fails_to_save_is_retried_on_the_next_sync(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    for iid in range(1, 4):
        gitlab.add_merge_request(WEB, iid, f"MR {iid}", f"2026-09-0{iid}T11:00:00Z")
    db.fail_lookup_for = set(web_mr_ids(2))

    await harness.sync_incomplete()
    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1, 3)

    db.fail_lookup_for = set()
    await harness.sync()
    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1, 2, 3)


# ---------------------------------------------------------------------------
# A group or subgroup whose path holds the words issues / merge_requests
# ---------------------------------------------------------------------------

NS_PROJ = 13


def _project_under(gitlab: FakeGitLab, path: str) -> None:
    build_acme(gitlab)
    parts = path.split("/")
    for i in range(2, len(parts)):
        gitlab.add_group("/".join(parts[:i]))
    gitlab.add_project(NS_PROJ, path, members={BOB: 10}, files={"a.txt": "x"})


async def _stream_text(connector, record) -> str:
    import json

    raw = b"".join(
        [c if isinstance(c, bytes) else c.encode() async for c in (await connector.stream_record(record)).body_iterator]
    )
    return json.dumps(json.loads(raw)["block_groups"])


async def test_an_issue_in_a_namespace_with_issues_and_a_number_streams_its_own_content(harness, gitlab, db) -> None:
    _project_under(gitlab, "acme/issues/2024/web")
    gitlab.add_issue(NS_PROJ, 7, "Seven", "2026-09-01T10:00:00Z", author=ALICE, description="SEVEN-BODY")
    gitlab.add_issue(NS_PROJ, 2024, "Other", "2026-09-02T10:00:00Z", author=ALICE, description="OTHER-BODY",
                     confidential=True)
    harness.set_sync_filter("project_ids", "in", ["acme/issues/2024/web"])
    connector = await harness.sync()

    text = await _stream_text(connector, db.records[str(NS_PROJ * 1000 + 7)])
    assert "SEVEN-BODY" in text
    assert "OTHER-BODY" not in text


async def test_a_merge_request_in_such_a_namespace_streams_its_own_content(harness, gitlab, db) -> None:
    _project_under(gitlab, "acme/merge_requests/2024/web")
    gitlab.add_merge_request(NS_PROJ, 3, "Three", "2026-09-01T10:00:00Z", description="THREE-BODY")
    gitlab.add_merge_request(NS_PROJ, 2024, "Other", "2026-09-02T10:00:00Z", description="OTHER-BODY")
    harness.set_sync_filter("project_ids", "in", ["acme/merge_requests/2024/web"])
    connector = await harness.sync()

    text = await _stream_text(connector, db.records[merge_request_key(NS_PROJ * 100000 + 3)])
    assert "THREE-BODY" in text
    assert "OTHER-BODY" not in text


async def test_every_issue_streams_when_a_group_is_simply_named_issues(harness, gitlab, db) -> None:
    _project_under(gitlab, "acme/issues/web")
    for iid in (1, 2, 3):
        gitlab.add_issue(NS_PROJ, iid, f"Issue {iid}", f"2026-09-0{iid}T10:00:00Z", author=ALICE, description=f"BODY-{iid}")
    harness.set_sync_filter("project_ids", "in", ["acme/issues/web"])
    connector = await harness.sync()

    assert set(db.by_type("TICKET")) == {str(NS_PROJ * 1000 + i) for i in (1, 2, 3)}
    for iid in (1, 2, 3):
        assert f"BODY-{iid}" in await _stream_text(connector, db.records[str(NS_PROJ * 1000 + iid)])


async def test_the_deletion_check_removes_nothing_live_in_such_a_namespace(harness, gitlab, db, deletion_clock) -> None:
    _project_under(gitlab, "acme/issues/2024/web")
    for iid in (7, 8, 2024):
        gitlab.add_issue(NS_PROJ, iid, f"Issue {iid}", f"2026-09-0{iid % 9 + 1}T10:00:00Z", author=ALICE)
    harness.set_sync_filter("project_ids", "in", ["acme/issues/2024/web"])
    await harness.sync()
    live = {str(NS_PROJ * 1000 + i) for i in (7, 8, 2024)}
    assert live <= set(db.by_type("TICKET"))

    gitlab.projects[NS_PROJ].issues = [i for i in gitlab.projects[NS_PROJ].issues if i["iid"] != 8]  # 8 deleted
    await harness.sync()
    deletion_clock.advance(DELETION_LAG_S)              # the second 404 must come 15 minutes after the first
    await harness.sync()

    remaining = set(db.by_type("TICKET"))
    assert str(NS_PROJ * 1000 + 7) in remaining and str(NS_PROJ * 1000 + 2024) in remaining
    assert str(NS_PROJ * 1000 + 8) not in remaining


async def test_the_deletion_check_removes_nothing_live_among_merge_requests_in_such_a_namespace(
    harness, gitlab, db, deletion_clock
) -> None:
    _project_under(gitlab, "acme/merge_requests/5/web")
    for iid in (1, 2, 3):
        gitlab.add_merge_request(NS_PROJ, iid, f"M{iid}", f"2026-09-0{iid}T10:00:00Z")
    harness.set_sync_filter("project_ids", "in", ["acme/merge_requests/5/web"])
    await harness.sync()
    gitlab.projects[NS_PROJ].merge_requests = [m for m in gitlab.projects[NS_PROJ].merge_requests if m["iid"] != 3]
    await harness.sync()
    deletion_clock.advance(DELETION_LAG_S)              # the second 404 must come 15 minutes after the first
    await harness.sync()

    remaining = set(db.by_type("PULL_REQUEST"))
    assert {merge_request_key(NS_PROJ * 100000 + i) for i in (1, 2)} <= remaining
    assert merge_request_key(NS_PROJ * 100000 + 3) not in remaining


@pytest.mark.parametrize("kind", ["TICKET", "PULL_REQUEST"])
async def test_a_record_whose_url_has_no_item_number_streams_a_400(harness, gitlab, db, kind) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "I1", "2026-09-01T10:00:00Z", author=ALICE)
    gitlab.add_merge_request(WEB, 1, "M1", "2026-09-01T10:00:00Z")
    connector = await harness.sync()
    record = next(iter(db.by_type(kind).values()))
    bad = record.model_copy(update={"weburl": "https://gitlab.example.com/acme/web/-/commits/abc"})

    with pytest.raises(HTTPException) as err:
        await connector.stream_record(bad)
    assert err.value.status_code == 400
    # A 4xx detail reaches the caller: it names no stored path.
    assert "acme/web" not in str(err.value.detail) and "commits" not in str(err.value.detail)
    assert isinstance(err.value.__cause__, ValueError)


async def test_a_live_issue_is_never_removed_when_the_namespace_number_is_no_issue(harness, gitlab, db, deletion_clock) -> None:
    """No issue 2024 exists; one other issue is deleted. The check removes that one and no live issue."""
    _project_under(gitlab, "acme/issues/2024/web")
    for iid in (7, 8, 9):
        gitlab.add_issue(NS_PROJ, iid, f"Issue {iid}", f"2026-09-0{iid - 6}T10:00:00Z", author=ALICE)
    harness.set_sync_filter("project_ids", "in", ["acme/issues/2024/web"])
    await harness.sync()
    gitlab.projects[NS_PROJ].issues = [i for i in gitlab.projects[NS_PROJ].issues if i["iid"] != 9]
    await harness.sync()
    deletion_clock.advance(DELETION_LAG_S)              # the second 404 must come 15 minutes after the first
    await harness.sync()

    remaining = set(db.by_type("TICKET"))
    assert {str(NS_PROJ * 1000 + 7), str(NS_PROJ * 1000 + 8)} <= remaining
    assert str(NS_PROJ * 1000 + 9) not in remaining


async def test_a_planner_demoted_to_guest_keeps_only_the_confidential_issues_they_wrote(harness, gitlab, db) -> None:
    build_acme(gitlab)
    harness.set_sync_filter("project_ids", "in", ["acme/web"], "select")
    gitlab.add_user(6, "erin", email="erin@example.com")
    gitlab.projects[WEB].members[BOB] = PLANNER
    gitlab.projects[WEB].members[6] = PLANNER
    gitlab.add_issue(WEB, 2, "Salary review", "2026-09-02T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 3, "Bob's report", "2026-09-03T10:00:00Z", confidential=True, author=BOB)
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=ALICE)
    await harness.sync()
    assert {"bob@example.com", "erin@example.com"} <= db.access("11002") & db.access("11003")

    gitlab.projects[WEB].members[BOB] = GUEST
    gitlab.projects[WEB].members[6] = GUEST
    await harness.sync()

    assert "bob@example.com" in db.access("11003")
    assert "bob@example.com" not in db.access("11002")
    assert "erin@example.com" not in db.access("11002") | db.access("11003")


async def test_unreadable_members_withhold_a_confidential_issues_exceptions(harness, gitlab, db) -> None:
    build_acme(gitlab)
    harness.set_sync_filter("project_ids", "in", ["acme/web"], "select")
    gitlab.add_issue(WEB, 3, "Bob's report", "2026-09-03T10:00:00Z", confidential=True, author=BOB)
    connector = await harness.sync()
    assert "bob@example.com" in db.access("11003")

    gitlab.fail("GET", r"/members/all", 200, body=[])
    gitlab.add_issue(WEB, 3, "Bob's report, edited", "2026-09-05T10:00:00Z", confidential=True, author=BOB)
    connector = await harness.sync_incomplete(connector)
    assert any("GitLab listed none" in p for p in connector.sync_problems), "the unchecked access is reported"

    assert db.records["11003"].record_name == "Bob's report, edited", "the issue is written, not failed"
    assert "bob@example.com" not in db.access("11003"), "who may read it is unknown: no exception"
    assert harness.checkpoints.issues_checkpoint(WEB) >= ms("2026-09-05T10:00:00Z")

    await connector.reindex_records([db.records["11003"]])
    assert "bob@example.com" not in db.access("11003")

    gitlab.clear_faults()
    await harness.sync(connector)
    assert "bob@example.com" in db.access("11003"), "the next run that reads the members gives it back"


async def test_unknown_readers_are_read_once_and_do_not_hold_the_checkpoint(harness, gitlab, db) -> None:
    build_acme(gitlab)
    harness.set_sync_filter("project_ids", "in", ["acme/web"], "select")
    await harness.sync()
    gitlab.fail("GET", r"/members/all", 200, body=[])

    checkpoints = []
    for day in (5, 6):
        for iid in (1, 2, 3):
            gitlab.add_issue(WEB, iid, f"secret {iid}", f"2026-09-0{day}T1{iid}:00:00Z", confidential=True,
                             author=BOB)
        seen = len(gitlab.requests)
        await harness.sync_incomplete()
        by_id = [r for r in gitlab.requests[seen:] if r.path.endswith(f"/projects/{WEB}/members/all")]
        assert len(by_id) == 1, "the grant step's read only: the issues reuse its unknown answer"
        checkpoints.append(harness.checkpoints.issues_checkpoint(WEB))
    assert checkpoints[0] >= ms("2026-09-05T13:00:00Z")
    assert checkpoints[1] >= ms("2026-09-06T13:00:00Z"), "every issue was written: the checkpoint moves on"

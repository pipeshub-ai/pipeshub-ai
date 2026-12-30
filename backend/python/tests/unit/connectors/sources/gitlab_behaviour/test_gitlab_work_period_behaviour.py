"""Milestones become RELEASE records and iterations ITERATION records in the project's work-items group.

Payloads are shaped as GitLab's REST API answers /projects/:id/milestones?include_ancestors=true
and /projects/:id/iterations?include_ancestors=true.
"""

from __future__ import annotations

import json

from gitlab_server_fake import FakeGitLab, parse_time
from gitlab_world import API, WEB, build_acme
from test_gitlab_full_sync_unlink_behaviour import full_sync

from app.config.constants.arangodb import ProgressStatus
from app.models.entities import ProjectRecord

MILESTONE_RELEASED = {
    "id": 501, "iid": 3, "project_id": WEB, "title": "v2.4", "description": "Checkout rewrite",
    "state": "closed", "created_at": "2026-08-01T09:00:00.000Z", "updated_at": "2026-10-02T12:00:00.000Z",
    "due_date": "2026-10-01", "start_date": "2026-09-01", "expired": True,
    "web_url": "https://gitlab.example.com/acme/web/-/milestones/3",
}
MILESTONE_GROUP = {
    "id": 77, "iid": 1, "group_id": 9, "title": "Q4 launch", "description": "",
    "state": "active", "created_at": "2026-08-01T09:00:00.000Z", "updated_at": "2026-08-01T09:00:00.000Z",
    "due_date": "2026-12-15", "start_date": None, "expired": False,
    "web_url": "https://gitlab.example.com/groups/acme/-/milestones/1",
}
ITERATION_CURRENT = {
    "id": 53, "iid": 13, "sequence": 1, "group_id": 9, "title": "Sprint 13", "description": None,
    "state": 2, "created_at": "2026-10-20T09:00:00.000Z", "updated_at": "2026-10-20T09:00:00.000Z",
    "start_date": "2026-11-02", "due_date": "2026-11-13",
    "web_url": "https://gitlab.example.com/groups/acme/-/iterations/53",
}
ITERATION_CADENCE = {
    "id": 54, "iid": 14, "sequence": 7, "group_id": 9, "title": None, "description": None,
    "state": 1, "created_at": "2026-10-20T09:00:00.000Z", "updated_at": "2026-10-20T09:00:00.000Z",
    "start_date": "2026-11-16", "due_date": "2026-11-27",
    "web_url": "https://gitlab.example.com/groups/acme/-/iterations/54",
}


def ms(ts: str) -> int:
    return int(parse_time(ts).timestamp() * 1000)


def periods(db) -> dict[str, ProjectRecord]:
    return {**db.by_type("RELEASE"), **db.by_type("ITERATION")}


def plan(gitlab: FakeGitLab) -> None:
    build_acme(gitlab)
    gitlab.projects[WEB].milestones = [dict(MILESTONE_RELEASED), dict(MILESTONE_GROUP)]
    gitlab.projects[WEB].iterations = [dict(ITERATION_CURRENT), dict(ITERATION_CADENCE)]
    gitlab.projects[API].milestones = [dict(MILESTONE_GROUP)]
    gitlab.add_issue(WEB, 1, "Pay by card", "2026-09-05T10:00:00Z").update(
        milestone={"id": 501, "title": "v2.4"}, iteration={"id": 53, "title": "Sprint 13"},
    )


async def test_milestones_and_iterations_are_records_in_the_projects_work_items_group(harness, gitlab, db) -> None:
    plan(gitlab)

    await harness.sync()

    stored = periods(db)
    assert set(stored) == {
        "gitlab-milestone-501", f"gitlab-milestone-77-p{WEB}", f"gitlab-milestone-77-p{API}",
        f"gitlab-iteration-53-p{WEB}", f"gitlab-iteration-54-p{WEB}",
    }
    release = stored["gitlab-milestone-501"]
    assert isinstance(release, ProjectRecord)
    assert (release.record_name, release.status, release.state_category) == ("v2.4", "Released", "done")
    assert (release.start_date, release.target_date, release.completed_at) == (
        ms("2026-09-01T00:00:00Z"), ms("2026-10-01T00:00:00Z"), None,
    )
    assert release.weburl == MILESTONE_RELEASED["web_url"]
    group_milestone = stored[f"gitlab-milestone-77-p{WEB}"]
    assert (group_milestone.status, group_milestone.state_category) == ("Unreleased", "not_started")
    sprint = stored[f"gitlab-iteration-53-p{WEB}"]
    assert (sprint.record_type.value, sprint.record_name, sprint.status, sprint.state_category) == (
        "ITERATION", "Sprint 13", "active", "in_progress",
    )
    assert (sprint.start_date, sprint.target_date) == (ms("2026-11-02T00:00:00Z"), ms("2026-11-13T00:00:00Z"))
    assert stored[f"gitlab-iteration-54-p{WEB}"].record_name == "Iteration 7"
    assert stored[f"gitlab-iteration-54-p{WEB}"].status == "future"
    for external_id, record in stored.items():
        project = API if external_id.endswith(f"p{API}") else WEB
        assert record.external_record_group_id == f"{project}-work-items"
        assert record.inherit_permissions is True
        assert db.record_permissions[external_id] == []
        assert record.parent_external_record_id is None


async def test_with_issue_indexing_off_they_are_not_indexed_either(harness, gitlab, db) -> None:
    """Indexing marks one COMPLETED (fields only), which would make it searchable while its issues are not."""
    plan(gitlab)
    harness.set_indexing_filter("issues", False)

    await harness.sync()

    stored = periods(db)
    assert len(stored) == 5
    assert {r.indexing_status for r in stored.values()} == {ProgressStatus.AUTO_INDEX_OFF.value}


async def test_with_issue_indexing_on_they_are_handed_to_indexing(harness, gitlab, db) -> None:
    plan(gitlab)

    await harness.sync()

    assert ProgressStatus.AUTO_INDEX_OFF.value not in {r.indexing_status for r in periods(db).values()}


async def test_each_has_exactly_the_audience_of_its_projects_issues(harness, gitlab, db) -> None:
    plan(gitlab)

    await harness.sync()

    issue_audience = db.access(str(WEB * 1000 + 1))
    assert issue_audience
    for external_id in ("gitlab-milestone-501", f"gitlab-milestone-77-p{WEB}", f"gitlab-iteration-53-p{WEB}"):
        assert db.access(external_id) == issue_audience, external_id
    assert db.access(f"gitlab-milestone-77-p{API}") == db.group_access(f"{API}-work-items")


async def test_tickets_keep_naming_their_milestone_and_iteration(harness, gitlab, db) -> None:
    plan(gitlab)

    await harness.sync()

    ticket = db.records[str(WEB * 1000 + 1)]
    assert (ticket.milestone, ticket.iterations) == ("v2.4", ["Sprint 13"])


async def test_one_listing_per_project_per_kind_and_nothing_per_issue(harness, gitlab, db) -> None:
    plan(gitlab)
    for iid in range(2, 6):
        gitlab.add_issue(WEB, iid, f"Issue {iid}", f"2026-09-0{iid}T10:00:00Z")

    await harness.sync()

    assert len(gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/milestones$")) == 1
    assert len(gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/iterations$")) == 1
    assert gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/milestones$")[0].params.get("include_ancestors") == "True"
    assert not gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/milestones/")


async def test_an_unchanged_second_run_writes_nothing_and_a_change_rewrites_one(harness, gitlab, db) -> None:
    plan(gitlab)
    await harness.sync()
    writes, ids = len(db.record_writes), {k: r.id for k, r in periods(db).items()}

    await harness.sync()

    assert not any(ext.startswith("gitlab-") for batch in db.record_writes[writes:] for ext in batch)
    assert db.content_updates == []
    assert {k: r.id for k, r in periods(db).items()} == ids

    gitlab.projects[WEB].iterations[0]["state"] = 3
    await harness.sync()

    assert db.content_updates == [f"gitlab-iteration-53-p{WEB}"]
    closed = periods(db)[f"gitlab-iteration-53-p{WEB}"]
    assert (closed.id, closed.status, closed.state_category) == (ids[f"gitlab-iteration-53-p{WEB}"], "closed", "done")


async def test_a_milestone_gone_from_gitlab_is_removed(harness, gitlab, db) -> None:
    plan(gitlab)
    await harness.sync()

    gitlab.projects[WEB].milestones = [dict(MILESTONE_GROUP)]
    await harness.sync()

    assert "gitlab-milestone-501" not in periods(db)
    assert f"gitlab-milestone-77-p{WEB}" in periods(db)


async def test_a_gitlab_without_iterations_answers_403_and_the_sync_still_completes(harness, gitlab, db) -> None:
    plan(gitlab)
    gitlab.projects[WEB].iterations_status = 403

    await harness.sync()

    assert db.by_type("ITERATION") == {}
    assert "gitlab-milestone-501" in periods(db)


async def test_a_failed_milestone_listing_keeps_what_is_stored_and_the_issues_sync(harness, gitlab, db) -> None:
    plan(gitlab)
    await harness.sync()

    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/milestones$", 500)
    gitlab.add_issue(WEB, 2, "New issue", "2026-09-06T10:00:00Z")
    await harness.sync_incomplete()

    assert "gitlab-milestone-501" in periods(db)
    assert str(WEB * 1000 + 2) in db.records

    gitlab.clear_faults()
    gitlab.projects[WEB].milestones = []
    await harness.sync()
    assert "gitlab-milestone-501" not in periods(db)


async def test_a_failed_listing_during_a_full_sync_keeps_the_stored_periods(harness, gitlab, db) -> None:
    plan(gitlab)
    await harness.sync()
    kept_id = periods(db)["gitlab-milestone-501"].id

    db.full_sync = True
    db.kept.clear()
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/milestones$", 500)
    await harness.sync_incomplete()

    assert kept_id in db.kept
    assert periods(db)[f"gitlab-milestone-77-p{WEB}"].id in db.kept


async def test_a_ticket_names_a_cadence_iteration_as_its_record_does(harness, gitlab, db) -> None:
    """An iteration from a cadence may have no title: the ticket and the ITERATION record both use its sequence."""
    plan(gitlab)
    gitlab.add_issue(WEB, 2, "Pay by invoice", "2026-09-06T10:00:00Z").update(
        iteration={"id": 54, "sequence": 7, "title": None},
    )

    await harness.sync()

    assert db.records[str(WEB * 1000 + 2)].iterations == ["Iteration 7"]
    assert periods(db)[f"gitlab-iteration-54-p{WEB}"].record_name == "Iteration 7"


async def test_refused_iterations_stay_as_stored_until_a_listing_is_read(harness, gitlab, db) -> None:
    """A 403 is not a gap in the sync, but it does not say the iterations are gone (a lapsed tier, a narrowed token)."""
    plan(gitlab)
    await harness.sync()
    stored = {k for k in periods(db) if k.startswith("gitlab-iteration-")}
    assert stored

    gitlab.projects[WEB].iterations_status = 403
    await harness.sync()

    assert stored <= set(periods(db))
    assert db.deleted == []

    gitlab.projects[WEB].iterations_status = 200
    gitlab.projects[WEB].iterations = []
    await harness.sync()

    assert not stored & set(periods(db)), "a listing read in full still withdraws them"


async def test_a_full_sync_keeps_refused_periods_linked_after_the_sync_point_reset(
    harness, gitlab, db, checkpoints,
) -> None:
    plan(gitlab)
    await harness.sync()
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/milestones$", 403)
    gitlab.projects[WEB].iterations_status = 403

    removed = await full_sync(harness, checkpoints, db)

    assert not {k for k in removed if k.startswith("gitlab-")}, removed
    assert {"gitlab-milestone-501", f"gitlab-iteration-53-p{WEB}"} <= set(periods(db))


async def test_a_full_sync_whose_keep_of_refused_iterations_fails_unlinks_none_of_them(
    harness, gitlab, db, checkpoints, caplog,
) -> None:
    """A 403 on the iterations is not a gap, so only the keep notes the stored ones. When reading them fails, the
    run must end incomplete: unlinking what it did not note would take every iteration's edges."""
    plan(gitlab)
    await harness.sync()
    stored = {k for k in periods(db) if k.startswith("gitlab-iteration-")}
    assert stored
    gitlab.projects[WEB].iterations_status = 403
    db.fail_type_reads = {"ITERATION"}

    removed = await full_sync(harness, checkpoints, db)

    assert not {k for k in removed if k.startswith("gitlab-")}, removed
    assert stored <= set(periods(db))
    assert harness.connectors[-1].sync_problems, "the run is reported incomplete"
    assert "graph unavailable" not in caplog.text


async def test_a_full_sync_rewrites_unchanged_periods_so_their_links_come_back(harness, gitlab, db, checkpoints) -> None:
    plan(gitlab)
    await harness.sync()
    writes = len(db.content_updates)

    removed = await full_sync(harness, checkpoints, db)

    assert set(periods(db)) <= set(db.relinks)
    assert len(db.content_updates) == writes, "nothing changed, so nothing is reindexed"
    assert not {k for k in removed if k.startswith("gitlab-")}


async def test_removing_the_project_removes_its_milestones_and_iterations(harness, gitlab, db) -> None:
    plan(gitlab)
    await harness.sync()

    gitlab.projects.pop(WEB)
    await harness.sync()

    assert not [k for k in periods(db) if k.endswith(f"p{WEB}") or k == "gitlab-milestone-501"]
    assert f"gitlab-milestone-77-p{API}" in periods(db)


async def test_it_streams_its_stored_fields(harness, gitlab, db) -> None:
    plan(gitlab)
    connector = await harness.sync()
    calls = len(gitlab.requests)

    response = await connector.stream_record(periods(db)["gitlab-milestone-501"])

    body = b"".join([chunk async for chunk in response.body_iterator])
    [group] = json.loads(body)["block_groups"]
    assert group["data"].startswith("# Release: v2.4")
    assert "Status: Released" in group["data"]
    assert len(gitlab.requests) == calls


async def test_reindex_requeues_them_without_a_source_call(harness, gitlab, db) -> None:
    plan(gitlab)
    connector = await harness.sync()
    calls = len(gitlab.requests)

    await connector.reindex_records([periods(db)["gitlab-milestone-501"]])

    assert [r.external_record_id for r in db.reindexed] == ["gitlab-milestone-501"]
    assert len(gitlab.requests) == calls


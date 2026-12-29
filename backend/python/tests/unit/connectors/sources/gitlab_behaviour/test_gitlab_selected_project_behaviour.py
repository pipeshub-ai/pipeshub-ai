"""The repository filter: a project it no longer selects goes, and one it selects stays.

A project that is not selected goes in the first sync after the change, whatever GitLab answers for the one that is: its
members are never read again, so whoever leaves it at GitLab would keep it here. A selected one keeps its records and
readers through every refusal, a rename and a move.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest
from gitlab_server_fake import DEVELOPER, GUEST
from gitlab_store_fakes import FakeDataStore
from gitlab_world import ALICE, API, BOB, CAROL, WEB, build_acme

from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.sources.gitlab.connector import GitLabSyncIncompleteError

if TYPE_CHECKING:
    from gitlab_store_fakes import FakeCheckpointStore, FakeRecordsDb

IN = "2026-09-01T10:00:00Z"
NEW = 13
WEB_ITSELF = rf"^/api/v4/projects/(acme/web|{WEB})$"
API_ITSELF = rf"^/api/v4/projects/(acme/platform/api|{API})$"


def select(harness, *paths: str) -> None:
    harness.set_sync_filter("project_ids", "in", list(paths), "select")


def world(harness, gitlab) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Web issue", IN)
    gitlab.add_merge_request(WEB, 1, "Web change", IN)
    gitlab.add_issue(API, 1, "Api issue", IN)
    select(harness, "acme/web")


def of_project(db: FakeRecordsDb, project_id: int) -> set[str]:
    """Every record and record group stored of the project."""
    def mine(group_id: str | None) -> bool:
        return str(group_id).split("-")[0] == str(project_id)

    return {ext for ext, r in db.records.items() if mine(r.external_record_group_id)} | {g for g in db.record_groups if mine(g)}


async def sync(harness, checkpoints: FakeCheckpointStore, db: FakeRecordsDb, *, full: bool = False) -> str:
    """One sync as ``run_sync_task`` runs it. A full one starts without the saved positions, but for those marked to
    outlive it, and unlinks at its end what it did not see, unless a part of GitLab could not be read."""
    if full:
        checkpoints.points = {k: v for k, v in checkpoints.points.items() if v.get("keepOnFullSync")}
        db.begin_full_sync()
    connector = await harness.connector()
    harness.clock.advance(harness.clock.RUN_GAP_MS)
    try:
        await connector.run_sync()
        outcome = "ok"
    except GitLabSyncIncompleteError:
        outcome = "incomplete"
    if (task := connector._code_file_timestamp_backfill_task) is not None:
        await task
    if full:
        missed = db.missed_by_full_sync() if connector.full_sync_coverage().complete else {}
        db.full_sync_seen = None
        for ext in missed.get("records", ()):
            db.records.pop(ext, None)
        for ext in missed.get("recordGroups", ()):
            db.record_groups.pop(ext, None)
    return outcome


# ---------------------------------------------------------------------- not selected any more


@pytest.mark.parametrize(("path", "status"), [
    (rf"^/api/v4/projects/{API}/issues$", 403), (rf"^/api/v4/projects/{API}/issues$", 500),
    (rf"^/api/v4/projects/{API}/merge_requests$", 403), (rf"^/api/v4/projects/{API}/members/all$", 403),
    (API_ITSELF, 403), (API_ITSELF, 404), (API_ITSELF, 500),
])
async def test_the_old_project_goes_whatever_the_new_one_answers(harness, gitlab, db, checkpoints, path, status) -> None:
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    assert "11001" in db.records and "11" in db.record_groups
    select(harness, "acme/platform/api")
    gitlab.fail("GET", path, status)

    await sync(harness, checkpoints, db)

    assert of_project(db, WEB) == set()


@pytest.mark.parametrize("status", [403, 404])
async def test_a_clear_refusal_needs_no_stored_entry(harness, gitlab, db, checkpoints, status) -> None:
    """Data of an older version does not say by which address the old project was selected. GitLab says where it is."""
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    checkpoints.points = {k: v for k, v in checkpoints.points.items() if "project-ref" not in k}
    select(harness, "acme/platform/api")
    gitlab.fail("GET", API_ITSELF, status)

    await sync(harness, checkpoints, db)

    assert of_project(db, WEB) == set()


async def test_a_new_project_at_the_selected_address_takes_the_place_of_the_old_one(harness, gitlab, db, checkpoints) -> None:
    """The filter names an address. The project it led to was renamed, and another one was made there."""
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    gitlab.projects[WEB].path_with_namespace = "acme/gadgets"
    gitlab.add_project(NEW, "acme/web", members={CAROL: DEVELOPER}, files={"NEW.md": "new\n"})
    gitlab.add_issue(NEW, 1, "New issue", IN)

    await sync(harness, checkpoints, db)

    assert of_project(db, WEB) == set()
    assert f"{NEW}001" in db.records
    entries = {k: v["project_id"] for k, v in checkpoints.points.items() if "project-ref" in k}
    assert list(entries.values()) == [NEW], "the address leads to the new project from now on"


async def test_the_old_project_is_removed_once(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    removals, remove = [], db.on_record_group_deleted

    async def counting(external_group_id: str, connector_id: str, **kwargs: object) -> bool:
        removals.append(external_group_id)
        # With the trash on, the groups stay with their records there, marked as gone, until the purge.
        kept = {i: g for i, g in db.record_groups.items() if i.split("-")[0] == external_group_id}
        done = await remove(external_group_id, connector_id, **kwargs)
        for group in kept.values():
            group.is_deleted_at_source = True
        db.record_groups.update(kept)
        return done

    monkeypatch.setattr(db, "on_record_group_deleted", counting)
    select(harness, "acme/platform/api")

    for _ in range(3):
        await sync(harness, checkpoints, db)

    assert removals == [str(WEB)]


async def test_a_removal_that_fails_is_reported_and_done_by_the_next_sync(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    select(harness, "acme/platform/api")
    with monkeypatch.context() as patched:
        async def refused(*_: object, **__: object) -> bool:
            return False

        patched.setattr(db, "on_record_group_deleted", refused)
        assert await sync(harness, checkpoints, db) == "incomplete"
    assert "11001" in db.records

    assert await sync(harness, checkpoints, db) == "ok"

    assert of_project(db, WEB) == set()


async def test_a_project_selected_again_is_read_from_its_beginning(harness, gitlab, db, checkpoints) -> None:
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    stored = of_project(db, WEB)
    select(harness, "acme/platform/api")
    await sync(harness, checkpoints, db)
    select(harness, "acme/web")

    await sync(harness, checkpoints, db)

    assert of_project(db, WEB) == stored and of_project(db, API) == set()


# ---------------------------------------------------------------------- still selected


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("status", [403, 429, 500, 502, 503])
async def test_a_selected_project_stays_while_gitlab_refuses_it(harness, gitlab, db, checkpoints, status, full) -> None:
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    stored = of_project(db, WEB)
    gitlab.fail("GET", WEB_ITSELF, status)

    await sync(harness, checkpoints, db, full=full)

    assert of_project(db, WEB) == stored
    gitlab.clear_faults()
    assert await sync(harness, checkpoints, db) == "ok"
    assert of_project(db, WEB) == stored


async def test_nothing_goes_while_the_sign_in_is_refused(harness, gitlab, db, checkpoints) -> None:
    world(harness, gitlab)
    harness.use_personal_access_token()
    await sync(harness, checkpoints, db)
    stored = of_project(db, WEB)
    select(harness, "acme/platform/api")
    gitlab.fail("GET", r"^/api/v4/projects/", 401)

    with contextlib.suppress(ReconnectRequiredError):
        assert await sync(harness, checkpoints, db) == "incomplete"

    assert of_project(db, WEB) == stored


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("status", [404, 403, 500])
async def test_a_renamed_project_stays_while_its_old_address_is_refused(harness, gitlab, db, checkpoints, status, full) -> None:
    """GitLab's redirect cannot always be followed. The id the address once led to is remembered, also by a full sync."""
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    gitlab.projects[WEB].path_with_namespace = "acme/site"
    await sync(harness, checkpoints, db)
    gitlab.fail("GET", r"^/api/v4/projects/acme/web$", status)

    for _ in range(2):
        await sync(harness, checkpoints, db, full=full)

    assert "11001" in db.records and str(WEB) in db.record_groups


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_nothing_goes_when_the_selected_address_may_be_the_former_one_of_what_is_stored(
    harness, gitlab, db, checkpoints, status,
) -> None:
    """The stored project was renamed, and nothing says by which address it was selected (data of an older version). GitLab
    answers the same for it and for a project that is not selected any more, so both wait for a better answer."""
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    gitlab.projects[WEB].path_with_namespace = "acme/site"
    await sync(harness, checkpoints, db)
    checkpoints.points = {k: v for k, v in checkpoints.points.items() if "project-ref" not in k}
    gitlab.fail("GET", r"^/api/v4/projects/acme/web$", status)

    assert await sync(harness, checkpoints, db) == "incomplete"

    assert "11001" in db.records and str(WEB) in db.record_groups


async def test_a_renamed_project_without_a_remembered_address_is_found_by_its_stored_name(harness, gitlab, db, checkpoints) -> None:
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    checkpoints.points = {k: v for k, v in checkpoints.points.items() if "project-ref" not in k}
    gitlab.projects[WEB].path_with_namespace = "acme/site"

    assert await sync(harness, checkpoints, db) == "ok"

    assert "11001" in db.records and str(WEB) in db.record_groups


async def test_the_same_project_in_other_capitals_stays(harness, gitlab, db, checkpoints) -> None:
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    stored = of_project(db, WEB)
    select(harness, "ACME/Web")

    await sync(harness, checkpoints, db)

    assert of_project(db, WEB) == stored


@pytest.mark.parametrize("full", [False, True])
async def test_data_without_the_remembered_address(harness, gitlab, db, checkpoints, full) -> None:
    """An older version stored no id beside the address."""
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    stored = of_project(db, WEB)

    def forget() -> None:
        checkpoints.points = {k: v for k, v in checkpoints.points.items() if "project-ref" not in k}

    forget()
    await sync(harness, checkpoints, db, full=full)
    assert of_project(db, WEB) == stored

    forget()
    gitlab.fail("GET", WEB_ITSELF, 503)
    await sync(harness, checkpoints, db, full=full)
    assert of_project(db, WEB) == stored

    forget()
    gitlab.clear_faults()
    select(harness, "acme/platform/api")
    gitlab.fail("GET", rf"^/api/v4/projects/{API}/issues$", 403)
    await sync(harness, checkpoints, db)
    assert of_project(db, WEB) == set()


@pytest.mark.parametrize("before_it", [None, 99], ids=["address-never-read", "address-of-a-project-long-gone"])
@pytest.mark.parametrize("status", [403, 500])
async def test_a_stored_project_now_selected_by_its_new_address_stays_while_that_address_fails(
    harness, gitlab, db, checkpoints, status, before_it,
) -> None:
    """No sync has read the stored project at the new address, so only GitLab can say, by the id, that it is there."""
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    stored = of_project(db, WEB)
    if before_it:
        checkpoints.points["GITLAB/project-ref:acme/site/"] = {"project_id": before_it, "keepOnFullSync": True}
    gitlab.projects[WEB].path_with_namespace = "acme/Site"
    select(harness, "acme/site")
    gitlab.fail("GET", r"^/api/v4/projects/acme/site$", status)

    await sync(harness, checkpoints, db)

    assert of_project(db, WEB) == stored


async def test_an_old_project_deleted_at_gitlab_goes_too(harness, gitlab, db, checkpoints) -> None:
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    select(harness, "acme/platform/api")
    del gitlab.projects[WEB], gitlab.projects[API]

    await sync(harness, checkpoints, db)

    assert of_project(db, WEB) == set()


async def test_a_project_gitlab_does_not_answer_for_waits_for_the_next_sync(harness, gitlab, db, checkpoints) -> None:
    """Neither the selected address nor the stored project answers: they may be the same project."""
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    select(harness, "acme/platform/api")
    gitlab.fail("GET", r"^/api/v4/projects/[^/]+(/web|/platform/api)?$", 503)

    assert await sync(harness, checkpoints, db) == "incomplete"
    assert "11001" in db.records

    gitlab.clear_faults()
    await sync(harness, checkpoints, db)

    assert of_project(db, WEB) == set()


async def test_a_store_that_cannot_say_what_it_holds_removes_nothing_and_says_so(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    world(harness, gitlab)
    await sync(harness, checkpoints, db)
    select(harness, "acme/platform/api")
    read = FakeDataStore.get_nodes_by_filters

    async def refused(self: FakeDataStore, collection: str, *args: object, raise_on_error: bool = False, **kwargs: object) -> list:
        if collection == "recordGroups":
            if raise_on_error:
                raise ConnectionError("graph unavailable")
            return []
        return await read(self, collection, *args, raise_on_error=raise_on_error, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(FakeDataStore, "get_nodes_by_filters", refused)
        assert await sync(harness, checkpoints, db) == "incomplete"
    assert "11001" in db.records

    await sync(harness, checkpoints, db)

    assert of_project(db, WEB) == set()


async def test_of_two_selected_projects_only_the_one_taken_out_goes(harness, gitlab, db, checkpoints) -> None:
    world(harness, gitlab)
    select(harness, "acme/web", "acme/platform/api")
    await sync(harness, checkpoints, db)
    web = of_project(db, WEB)
    assert web and of_project(db, API)
    select(harness, "acme/web")
    gitlab.fail("GET", WEB_ITSELF, 503)

    await sync(harness, checkpoints, db)

    assert of_project(db, API) == set() and of_project(db, WEB) == web


async def test_people_who_left_the_project_that_is_not_selected_read_nothing_of_it(harness, gitlab, db, checkpoints) -> None:
    world(harness, gitlab)
    gitlab.projects[WEB].members[ALICE] = GUEST
    await sync(harness, checkpoints, db)
    assert "bob@example.com" in db.access("11001")
    select(harness, "acme/platform/api")
    gitlab.fail("GET", rf"^/api/v4/projects/{API}/merge_requests$", 403)
    del gitlab.projects[WEB].members[BOB]

    for full in (False, True):
        await sync(harness, checkpoints, db, full=full)

    assert not [ext for ext in db.records if "bob@example.com" in db.access(ext)]
    assert "bob@example.com" not in db.group_access(str(WEB))

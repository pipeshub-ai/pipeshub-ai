"""Store faults on the removal and re-enable paths of a feature turned off."""
# ruff: noqa: ANN202

from __future__ import annotations

import time

import pytest
from gitlab_server_fake import GLProject
from gitlab_store_fakes import FakeDataStore
from gitlab_world import BOB, WEB, build_acme, web_issue_ids
from test_gitlab_feature_behaviour import (
    WEB_CODE,
    connector_with_notices,
    seed,
    web_code,
    web_files,
)

from app.connectors.sources.gitlab.constants import DELETION_LAG_S, DELETION_ZERO_HOLD_S

PARTS = ["repository", "issues", "merge_requests"]
PART_ATTR = {"repository": "repository_access_level", "issues": "issues_access_level",
             "merge_requests": "merge_requests_access_level"}
CHECKPOINT_SUFFIX = {"repository": "-code-repository", "issues": "-work-items", "merge_requests": "-merge-requests"}
FLAG_PART = {"repository": "repository", "issues": "issues", "merge_requests": "merge requests"}


def removal_notices(notices) -> list[str]:
    return [m for m in notices.sent if "turned off in GitLab" in m]


def content(db, part) -> set[str]:
    if part == "repository":
        return web_files(db)
    if part == "issues":
        return set(db.by_type("TICKET")) & web_issue_ids(1, 2)
    return set(db.by_type("PULL_REQUEST"))


def flag_key(part: str) -> str:
    return f"GITLAB/{WEB}-feature-off:{FLAG_PART[part]}/"


def turn(gitlab, part: str, level: str) -> None:
    setattr(gitlab.projects[WEB], PART_ATTR[part], level)


async def run(harness, connector) -> bool:
    """One sync; True when it completed, False when it ended incomplete or raised."""
    try:
        await harness.sync(connector)
        return True
    except Exception:
        return False


# --- 1. A record delete that fails part-way (store write error on the removal path) -----------------------------
@pytest.mark.parametrize("part", PARTS)
async def test_a_delete_that_fails_part_way_is_retried_and_announced_once(harness, gitlab, db, checkpoints, part,
                                                                          monkeypatch) -> None:
    seed(gitlab)
    gitlab.add_merge_request(WEB, 2, "Second change", "2026-09-01T10:00:00Z")
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    before = content(db, part)
    assert len(before) >= 2

    real = db.on_record_deleted
    calls = {"n": 0}

    async def flaky(record_id, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("graph write failed")
        return await real(record_id, **kw)

    monkeypatch.setattr(db, "on_record_deleted", flaky)
    turn(gitlab, part, "disabled")
    assert not await run(harness, connector)
    assert any("could not be removed" in p for p in connector.sync_problems)
    assert removal_notices(notices) == []
    assert flag_key(part) not in checkpoints.points

    monkeypatch.setattr(db, "on_record_deleted", real)
    assert await run(harness, connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == 1, notices.sent


# --- 2. The attachment lookup fails (graph read on the issue / MR removal path) -----------------------------------
@pytest.mark.parametrize("part", ["issues", "merge_requests"])
async def test_an_attachment_lookup_error_does_not_report_removed(harness, gitlab, db, checkpoints, part,
                                                                  monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert content(db, part)

    async def broken(*a, **k):
        raise RuntimeError("graph read failed")

    real = db.get_records_by_parent
    monkeypatch.setattr(db, "get_records_by_parent", broken)
    turn(gitlab, part, "disabled")
    assert not await run(harness, connector)
    assert content(db, part)
    assert removal_notices(notices) == []
    assert flag_key(part) not in checkpoints.points

    monkeypatch.setattr(db, "get_records_by_parent", real)
    assert await run(harness, connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == 1


# --- 3. The checkpoint delete fails after the records went (sync-point write error) -----------------------------
def _fail_checkpoint_delete_once(checkpoints, monkeypatch, part):
    real = checkpoints.delete_sync_point
    state = {"failed": False}

    async def flaky(key):
        if key == f"GITLAB/{WEB}{CHECKPOINT_SUFFIX[part]}/" and not state["failed"]:
            state["failed"] = True
            raise RuntimeError("kv write failed")
        return await real(key)

    monkeypatch.setattr(checkpoints, "delete_sync_point", flaky)
    return real


@pytest.mark.parametrize("part", PARTS)
async def test_a_checkpoint_delete_error_still_announces_the_removal_once(harness, gitlab, db, checkpoints, part,
                                                                         monkeypatch) -> None:
    """Content was stored and removed: the admin must hear of it once, even when the first try did not finish."""
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert content(db, part)
    _fail_checkpoint_delete_once(checkpoints, monkeypatch, part)
    turn(gitlab, part, "disabled")
    await run(harness, connector)
    await run(harness, connector)
    await run(harness, connector)
    assert not content(db, part)
    assert flag_key(part) in checkpoints.points
    assert len(removal_notices(notices)) == 1, notices.sent


@pytest.mark.parametrize("part", PARTS)
async def test_re_enable_after_a_checkpoint_delete_error_brings_everything_back(harness, gitlab, db, checkpoints,
                                                                              part, monkeypatch) -> None:
    """The checkpoints go before the records, so a failed checkpoint delete stops the removal with everything still
    stored; the feature is then turned back on and nothing is lost. (A fault after some records went is
    ``test_re_enable_after_a_part_way_delete_error_brings_everything_back``.)"""
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    before = content(db, part)
    _fail_checkpoint_delete_once(checkpoints, monkeypatch, part)
    turn(gitlab, part, "disabled")
    assert not await run(harness, connector)
    assert content(db, part) == before
    assert f"GITLAB/{WEB}{CHECKPOINT_SUFFIX[part]}/" in checkpoints.points
    assert removal_notices(notices) == []
    turn(gitlab, part, "enabled")
    await run(harness, connector)
    await run(harness, connector)
    assert content(db, part) == before


@pytest.mark.parametrize("part", PARTS)
async def test_re_enable_after_a_part_way_delete_error_brings_everything_back(harness, gitlab, db, checkpoints,
                                                                            part, monkeypatch) -> None:
    seed(gitlab)
    gitlab.add_merge_request(WEB, 2, "Second change", "2026-09-01T10:00:00Z")
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    before = content(db, part)
    real = db.on_record_deleted
    calls = {"n": 0}

    async def flaky(record_id, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("graph write failed")
        return await real(record_id, **kw)

    monkeypatch.setattr(db, "on_record_deleted", flaky)
    turn(gitlab, part, "disabled")
    await run(harness, connector)
    monkeypatch.setattr(db, "on_record_deleted", real)
    turn(gitlab, part, "enabled")
    await run(harness, connector)
    await run(harness, connector)
    assert content(db, part) == before


# --- 4. The removed-flag read fails while the part is back on (sync-point read error) ----------------------------
@pytest.mark.parametrize("part", PARTS)
async def test_a_flag_read_error_while_on_does_not_block_the_next_removal(harness, gitlab, db, checkpoints, part,
                                                                         monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    assert not content(db, part)

    real = checkpoints.read_sync_point

    async def flaky(key):
        if "feature-off" in key:
            raise RuntimeError("kv read failed")
        return await real(key)

    monkeypatch.setattr(checkpoints, "read_sync_point", flaky)
    turn(gitlab, part, "enabled")
    await run(harness, connector)          # the one run while the part is on
    monkeypatch.setattr(checkpoints, "read_sync_point", real)
    assert content(db, part), "the part should be back while on"

    turn(gitlab, part, "disabled")
    await run(harness, connector)
    await run(harness, connector)
    assert not content(db, part), (
        f"{part} turned off again but still stored and readable; stale flag "
        f"{checkpoints.points.get(flag_key(part))}")


@pytest.mark.parametrize("part", PARTS)
async def test_a_flag_read_error_while_off_retries_the_removal(harness, gitlab, db, checkpoints, part,
                                                              monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    real = checkpoints.read_sync_point

    async def flaky(key):
        if "feature-off" in key:
            raise RuntimeError("kv read failed")
        return await real(key)

    monkeypatch.setattr(checkpoints, "read_sync_point", flaky)
    turn(gitlab, part, "disabled")
    await run(harness, connector)
    await run(harness, connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == 1


# --- 5. The removed-flag write / delete fails ---------------------------------------------------------------------
@pytest.mark.parametrize("part", PARTS)
async def test_a_flag_write_error_after_the_removal_still_announces_once(harness, gitlab, db, checkpoints, part,
                                                                        monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    real = checkpoints.update_sync_point
    state = {"failed": False}

    async def flaky(key, data, **kw):
        if "feature-off" in key and not state["failed"]:
            state["failed"] = True
            raise RuntimeError("kv write failed")
        return await real(key, data, **kw)

    monkeypatch.setattr(checkpoints, "update_sync_point", flaky)
    turn(gitlab, part, "disabled")
    await run(harness, connector)
    await run(harness, connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == 1, notices.sent


@pytest.mark.parametrize("part", PARTS)
async def test_a_flag_delete_error_on_re_enable_converges(harness, gitlab, db, checkpoints, part,
                                                         monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    before = content(db, part)
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    real = checkpoints.delete_sync_point
    state = {"failed": False}

    async def flaky(key):
        if "feature-off" in key and not state["failed"]:
            state["failed"] = True
            raise RuntimeError("kv write failed")
        return await real(key)

    monkeypatch.setattr(checkpoints, "delete_sync_point", flaky)
    turn(gitlab, part, "enabled")
    first_ok = await run(harness, connector)
    assert not first_ok and connector.sync_problems  # the admin is told
    await run(harness, connector)
    assert content(db, part) == before
    turn(gitlab, part, "disabled")
    await run(harness, connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == 2


async def test_a_flag_delete_error_for_one_part_does_not_leave_another_disabled_part_readable(
        harness, gitlab, db, checkpoints, monkeypatch) -> None:
    """The repository comes back on (its flag delete fails) in the same run that turns issues off."""
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    turn(gitlab, "repository", "disabled")
    turn(gitlab, "merge_requests", "disabled")
    await harness.sync(connector)
    real = checkpoints.delete_sync_point
    state = {"failed": False}

    async def flaky(key):
        if "feature-off:repository" in key and not state["failed"]:
            state["failed"] = True
            raise RuntimeError("kv write failed")
        return await real(key)

    monkeypatch.setattr(checkpoints, "delete_sync_point", flaky)
    turn(gitlab, "repository", "enabled")
    turn(gitlab, "merge_requests", "enabled")
    turn(gitlab, "issues", "disabled")
    assert not await run(harness, connector)
    # Each part is handled on its own: the repository's flag error does not keep the issues.
    assert not content(db, "issues")
    assert [p for p in connector.sync_problems if p.startswith("the repository of") and "turned on again" in p], (
        connector.sync_problems)
    assert await run(harness, connector)
    assert not content(db, "issues")
    assert web_code(db) == WEB_CODE


# --- 6. A store error while the part is turned back on ------------------------------------------------------------
@pytest.mark.parametrize("part", PARTS)
async def test_a_write_error_while_turning_back_on_is_retried_in_full(harness, gitlab, db, checkpoints, part,
                                                                     monkeypatch) -> None:
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    before = content(db, part)
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    assert not content(db, part)

    real = db.on_new_records

    async def broken(records_with_permissions):
        if any(r.external_record_id in before for r, _ in records_with_permissions):
            raise RuntimeError("graph write failed")
        return await real(records_with_permissions)

    monkeypatch.setattr(db, "on_new_records", broken)
    turn(gitlab, part, "enabled")
    assert not await run(harness, connector)
    monkeypatch.setattr(db, "on_new_records", real)
    await run(harness, connector)
    assert content(db, part) == before


@pytest.mark.parametrize("part", PARTS)
async def test_a_graph_read_error_while_turning_back_on_keeps_nothing_stale(harness, gitlab, db, checkpoints, part,
                                                                           monkeypatch) -> None:
    """get_nodes_by_filters answers [] (no raise) during the re-enable run: the content must still come back."""
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    before = content(db, part)
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    real = FakeDataStore.get_nodes_by_filters

    async def outage(self, collection, filters, return_fields=None, *, raise_on_error=False):
        if raise_on_error:
            raise RuntimeError("graph store unavailable")
        return []

    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", outage)
    turn(gitlab, part, "enabled")
    await run(harness, connector)
    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", real)
    await run(harness, connector)
    assert content(db, part) == before


# --- 7. The notice: never for nothing, always for something -------------------------------------------------------
@pytest.mark.parametrize("part", PARTS)
async def test_no_notice_when_the_part_was_off_from_the_first_sync(harness, gitlab, db, part) -> None:
    seed(gitlab)
    turn(gitlab, part, "disabled")
    if part == "repository":
        turn(gitlab, "merge_requests", "disabled")
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    await harness.sync(connector)
    assert removal_notices(notices) == []
    assert not connector.sync_problems


async def test_a_notice_when_only_a_confidential_issue_was_stored(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 2, "Secret issue", "2026-09-01T10:00:00Z", confidential=True, author=BOB)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert web_issue_ids(2) <= set(db.records)
    turn(gitlab, "issues", "disabled")
    await harness.sync(connector)
    assert not set(db.records) & web_issue_ids(2)
    assert len(removal_notices(notices)) == 1


async def test_no_notice_after_a_missing_level_cleared_the_flag_and_nothing_came_back(harness, gitlab, db,
                                                                                      checkpoints) -> None:
    """off (removed, flag) -> a run without the level key (flag cleared, issues listed again from scratch:
    gitlab.com answers 200 [] while off) -> off again: nothing was stored, so no second notice."""
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    turn(gitlab, "issues", "disabled")
    await harness.sync(connector)
    assert len(removal_notices(notices)) == 1
    real_json = GLProject.to_json

    def no_levels(self):
        out = real_json(self)
        for k in ("repository_access_level", "issues_access_level", "merge_requests_access_level"):
            out.pop(k, None)
        return out

    GLProject.to_json = no_levels
    try:
        await run(harness, connector)
    finally:
        GLProject.to_json = real_json
    assert not content(db, "issues")
    await harness.sync(connector)
    assert len(removal_notices(notices)) == 1, notices.sent


# --- 8. Older GitLab (no access-level keys) with issues off: 200 [] on the list, 404 on one issue ----------------
def _older_gitlab(monkeypatch) -> None:
    real_json = GLProject.to_json

    def no_levels(self):
        out = real_json(self)
        for k in ("repository_access_level", "issues_access_level", "merge_requests_access_level"):
            out.pop(k, None)
        return out

    monkeypatch.setattr(GLProject, "to_json", no_levels)


def _issues_off_with_total(gitlab) -> None:
    """What gitlab.com answers with issues off, with the pagination headers of an empty page."""
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/issues$", 200, body=[],
                headers={"X-Total": "0", "X-Total-Pages": "1", "X-Page": "1", "X-Per-Page": "100"})


def _issues_off_without_a_total(gitlab) -> None:
    """Above 10,000 items GitLab leaves the count out; the check then asks GraphQL, which also counts 0."""
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/issues$", 200, body=[],
                headers={"X-Total-Pages": "1", "X-Page": "1", "X-Per-Page": "100"})


async def _held_for_a_day_then_removed(harness, connector, db, deletion_clock) -> None:
    """Without the level, an empty listing is all GitLab says, and it looks the same as every issue deleted or a
    listing gone wrong: the deletion check keeps them for 24 hours and says so on each run, then removes each one
    after two 'not found' answers at least 15 minutes apart."""
    for _ in range(2):
        assert not await run(harness, connector)
        assert content(db, "issues") == web_issue_ids(1, 2)
        assert any("GitLab lists no issues for project 11 while PipesHub holds 2" in p for p in connector.sync_problems)
        deletion_clock.advance(3600)
    deletion_clock.advance(DELETION_ZERO_HOLD_S)
    await run(harness, connector)                 # the hold ends: the first 'not found' for each
    assert any("for 24 hours" in p for p in connector.sync_problems)
    deletion_clock.advance(DELETION_LAG_S)
    assert await run(harness, connector)
    assert not content(db, "issues")


@pytest.mark.parametrize("count", ["x_total", "graphql"])
async def test_older_gitlab_issues_off_is_held_for_a_day_then_removed(harness, gitlab, db, monkeypatch,
                                                                       deletion_clock, count) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert content(db, "issues")
    _older_gitlab(monkeypatch)
    turn(gitlab, "issues", "disabled")     # the server answers as off; the payload has no level key
    (_issues_off_with_total if count == "x_total" else _issues_off_without_a_total)(gitlab)
    await _held_for_a_day_then_removed(harness, connector, db, deletion_clock)
    assert "12001" in db.records
    assert removal_notices(notices) == []  # no level was read, so no part is announced as turned off


async def test_older_gitlab_issues_off_with_a_graph_read_error_in_the_check(harness, gitlab, db, checkpoints,
                                                                            monkeypatch, deletion_clock) -> None:
    """A store outage in the deletion check is not an empty store: the run records nothing as checked, and the
    healthy runs after it still hold, then remove, the issues GitLab hides."""
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    _older_gitlab(monkeypatch)
    turn(gitlab, "issues", "disabled")
    _issues_off_with_total(gitlab)
    real = FakeDataStore.get_nodes_by_filters

    async def outage(self, collection, filters, return_fields=None, *, raise_on_error=False):
        if str(filters.get("externalGroupId", "")).startswith(f"{WEB}-") and "work-items" in str(
                filters.get("externalGroupId")):
            if raise_on_error:
                raise RuntimeError("graph store unavailable")
            return []
        return await real(self, collection, filters, return_fields, raise_on_error=raise_on_error)

    state = f"GITLAB/{WEB}-work-items-deletion-check/"
    before = checkpoints.points.get(state)
    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", outage)
    await run(harness, connector)
    assert content(db, "issues") == web_issue_ids(1, 2)
    assert checkpoints.points.get(state) == before
    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", real)
    await _held_for_a_day_then_removed(harness, connector, db, deletion_clock)


# --- 9. `private` level ------------------------------------------------------------------------------------------
async def test_private_repository_without_a_default_branch_keeps_code_and_reports(harness, gitlab, db) -> None:
    """A token below Reporter on a `private` repository: GitLab leaves `default_branch` out."""
    seed(gitlab)
    await harness.sync()
    gitlab.projects[WEB].repository_access_level = "private"
    gitlab.projects[WEB].omit_default_branch = True
    for _ in range(2):
        connector = await harness.sync_incomplete()
        assert any("cannot read the repository" in p for p in connector.sync_problems)
        assert web_code(db) == WEB_CODE


async def test_private_issues_with_200_empty_keep_them(harness, gitlab, db) -> None:
    """`private` issues read by a token that sees none: 200 []. Nothing is removed on that answer alone."""
    seed(gitlab)
    await harness.sync()
    gitlab.projects[WEB].issues_access_level = "private"
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/issues$", 200, body=[],
                headers={"X-Total": "0", "X-Total-Pages": "1", "X-Page": "1", "X-Per-Page": "100"})
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/issues/\d+$", 403)
    connector, notices = await connector_with_notices(harness)
    await run(harness, connector)
    assert content(db, "issues") == web_issue_ids(1, 2)
    assert removal_notices(notices) == []


# --- 10. Scope: another connector's records in the same group id are not touched ---------------------------------
@pytest.mark.parametrize("part", PARTS)
async def test_removal_touches_only_this_connectors_records(harness, gitlab, db, part) -> None:
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    sample = next(iter(content(db, part)))
    import copy
    foreign = copy.deepcopy(db.records[sample])
    foreign.id = "foreign-record"
    foreign.connector_id = "other-connector"
    foreign.external_record_id = "foreign-ext"
    db.records["foreign-ext"] = foreign
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    assert "foreign-ext" in db.records


# --- 11. Large part ------------------------------------------------------------------------------------------------
async def test_a_large_part_is_removed_in_one_run(harness, gitlab, db) -> None:
    seed(gitlab)
    for i in range(2, 402):
        gitlab.add_merge_request(WEB, i, f"Change {i}", "2026-09-01T10:00:00Z")
    for i in range(3, 403):
        gitlab.add_issue(WEB, i, f"Issue {i}", "2026-09-01T10:00:00Z")
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert len(db.by_type("PULL_REQUEST")) == 401
    web = gitlab.projects[WEB]
    web.merge_requests_access_level = web.issues_access_level = "disabled"
    t0 = time.monotonic()
    await harness.sync(connector)
    took = time.monotonic() - t0
    assert not db.by_type("PULL_REQUEST")
    assert not set(db.by_type("TICKET")) & {str(WEB * 1000 + i) for i in range(1, 403)}
    assert len(removal_notices(notices)) == 2
    print(f"removed 401 MRs + 402 issues in {took:.2f}s")


# --- 12. Pre-existing: _remove_unwalked reads without raise_on_error ---------------------------------------------
async def test_a_full_walk_with_a_graph_read_error_does_not_advance_past_a_deleted_file(harness, gitlab, db,
                                                                                       checkpoints,
                                                                                       monkeypatch) -> None:
    """A full walk (no checkpoint) after a file was deleted: _remove_unwalked's read answers [] on an outage. If
    the walk still counts as complete, the checkpoint moves on and the deleted file is never removed."""
    seed(gitlab)
    await harness.sync()
    assert any(p.endswith("src/util/helpers.py") for p in web_code(db))
    gitlab.change_files(WEB, delete=("src/util/helpers.py",))
    checkpoints.points.pop(f"GITLAB/{WEB}-code-repository/", None)   # e.g. a rename or an Exclude change
    real = FakeDataStore.get_nodes_by_filters

    async def outage(self, collection, filters, return_fields=None, *, raise_on_error=False):
        if filters.get("externalGroupId") == f"{WEB}-code-repository":
            if raise_on_error:
                raise RuntimeError("graph store unavailable")
            return []
        return await real(self, collection, filters, return_fields, raise_on_error=raise_on_error)

    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", outage)
    assert not await run(harness, await harness.connector())
    assert any(p.endswith("src/util/helpers.py") for p in web_code(db))
    assert f"GITLAB/{WEB}-code-repository/" not in checkpoints.points
    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", real)
    assert await run(harness, await harness.connector())
    assert not any(p.endswith("src/util/helpers.py") for p in web_code(db)), "deleted file kept for good"


# --- 3b. Same as 3, with items updated at different times (the checkpoint is the newest item's update time, so
# an incremental listing from a stale checkpoint returns only the newest; the seed's items all share one time).
@pytest.mark.parametrize("fault", ["checkpoint_delete", "part_way_delete"])
@pytest.mark.parametrize("part", ["issues", "merge_requests"])
async def test_re_enable_after_an_interrupted_removal_with_staggered_items(harness, gitlab, db, checkpoints, part,
                                                                          fault, monkeypatch) -> None:
    seed(gitlab)
    gitlab.add_merge_request(WEB, 2, "Second change", "2026-09-01T10:00:00Z")
    gitlab.add_issue(WEB, 3, "Newest issue", "2026-10-05T10:00:00Z")
    gitlab.add_merge_request(WEB, 3, "Newest change", "2026-10-05T10:00:00Z")
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    before = (set(db.by_type("TICKET")) & web_issue_ids(1, 2, 3)) if part == "issues" else set(
        db.by_type("PULL_REQUEST"))
    assert len(before) == 3
    with monkeypatch.context() as fault_patch:
        if fault == "checkpoint_delete":
            _fail_checkpoint_delete_once(checkpoints, fault_patch, part)
        else:
            real = db.on_record_deleted
            calls = {"n": 0}

            async def flaky(record_id, **kw):
                calls["n"] += 1
                if calls["n"] == 3:
                    raise RuntimeError("graph write failed")
                return await real(record_id, **kw)

            fault_patch.setattr(db, "on_record_deleted", flaky)
        turn(gitlab, part, "disabled")
        await run(harness, connector)
    turn(gitlab, part, "enabled")
    await run(harness, connector)
    await run(harness, connector)
    after = (set(db.by_type("TICKET")) & web_issue_ids(1, 2, 3)) if part == "issues" else set(
        db.by_type("PULL_REQUEST"))
    assert after == before, f"missing after re-enable: {sorted(before - after)}"


# --- 13. A store outage in the deletion check does not count as checked --------------------------------------------
async def test_a_deleted_issue_with_a_graph_read_error_in_the_check_is_removed_later(harness, gitlab, db, checkpoints,
                                                                                    monkeypatch, deletion_clock) -> None:
    """An issue deleted on GitLab; the check's stored read fails. Nothing is recorded as checked, so the next
    healthy runs find the deletion and remove it (two 'not found' answers 15 minutes apart)."""
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    assert "11001" in db.records
    gitlab.projects[WEB].issues = [i for i in gitlab.projects[WEB].issues if i["iid"] != 1]
    real = FakeDataStore.get_nodes_by_filters

    async def outage(self, collection, filters, return_fields=None, *, raise_on_error=False):
        if "work-items" in str(filters.get("externalGroupId", "")):
            if raise_on_error:
                raise RuntimeError("graph store unavailable")
            return []
        return await real(self, collection, filters, return_fields, raise_on_error=raise_on_error)

    state = f"GITLAB/{WEB}-work-items-deletion-check/"
    before = checkpoints.points.get(state)
    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", outage)
    await run(harness, connector)
    assert "11001" in db.records
    assert checkpoints.points.get(state) == before
    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", real)
    assert await run(harness, connector)
    deletion_clock.advance(DELETION_LAG_S)
    assert await run(harness, connector)
    assert "11001" not in db.records
    assert "11002" in db.records


# --- the removal runs every run while a part is off; the flag only records that it finished ------------------------
@pytest.mark.parametrize("part", PARTS)
async def test_a_finished_removal_is_flagged_and_the_next_run_does_nothing(
    harness, gitlab, db, checkpoints, part, monkeypatch,
) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    assert checkpoints.points[flag_key(part)] == {"removed": True}

    deleted_records, deleted_points = [], []
    real_record, real_point = db.on_record_deleted, checkpoints.delete_sync_point

    async def record_spy(record_id, **kw):
        deleted_records.append(record_id)
        return await real_record(record_id, **kw)

    async def point_spy(key):
        deleted_points.append(key)
        return await real_point(key)

    monkeypatch.setattr(db, "on_record_deleted", record_spy)
    monkeypatch.setattr(checkpoints, "delete_sync_point", point_spy)
    await harness.sync(connector)
    assert deleted_records == []
    assert [k for k in deleted_points if "feature-off" not in k and CHECKPOINT_SUFFIX[part] in k] == []
    assert len(removal_notices(notices)) == 1


@pytest.mark.parametrize("part", ["issues", "merge_requests"])
async def test_records_already_in_the_trash_are_not_counted_or_announced(harness, gitlab, db, part) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    for ext in content(db, part):
        db.records[ext].is_deleted = True
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    assert removal_notices(notices) == []


OWNED = {"repository": ["-code-repository"],
         "issues": ["-work-items", "-confidential-work-items", "-work-items-deletion-check"],
         "merge_requests": ["-merge-requests", "-merge-requests-deletion-check"]}


@pytest.mark.parametrize("part", PARTS)
@pytest.mark.parametrize("flag_readable", [True, False])
async def test_every_checkpoint_a_part_owns_goes_with_it(harness, gitlab, checkpoints, part, flag_readable,
                                                         monkeypatch) -> None:
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    for suffix in OWNED[part]:
        checkpoints.points[f"GITLAB/{WEB}{suffix}/"] = {"last_sync_time": 1, "last_commit_sha": "x", "total": 1}
    if not flag_readable:
        real = checkpoints.read_sync_point

        async def flaky(key):
            if "feature-off" in key:
                raise RuntimeError("kv down")
            return await real(key)

        monkeypatch.setattr(checkpoints, "read_sync_point", flaky)
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    assert [k for k in checkpoints.points if k in {f"GITLAB/{WEB}{s}/" for s in OWNED[part]}] == []


async def test_a_part_whose_removal_fails_does_not_stop_the_others_or_run_its_own_step(
    harness, gitlab, db, checkpoints, monkeypatch,
) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    real = checkpoints.update_sync_point

    async def flaky(key, data, **kw):
        if "feature-off:repository" in key:
            raise RuntimeError("kv down")
        return await real(key, data, **kw)

    monkeypatch.setattr(checkpoints, "update_sync_point", flaky)
    turn(gitlab, "repository", "disabled")
    turn(gitlab, "issues", "disabled")
    await harness.sync_incomplete(connector)
    assert not content(db, "issues")
    assert len([m for m in removal_notices(notices) if "issues" in m]) == 1
    assert any("the repository of project" in p and "could not be removed" in p for p in connector.sync_problems)
    assert not any("cannot read" in p for p in connector.sync_problems)
    assert gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/repository/tree") == []


@pytest.mark.parametrize("part", PARTS)
async def test_a_flag_that_cannot_be_read_does_not_keep_stale_checkpoints_of_an_empty_part(
    harness, gitlab, checkpoints, part, monkeypatch,
) -> None:
    """Nothing stored, checkpoints left over, the flag unreadable: unreadable is not 'already removed'."""
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    for suffix in OWNED[part]:
        checkpoints.points[f"GITLAB/{WEB}{suffix}/"] = {"last_sync_time": 1, "last_commit_sha": "x", "total": 1}
    real = checkpoints.read_sync_point

    async def flaky(key):
        if "feature-off" in key:
            raise RuntimeError("kv down")
        return await real(key)

    monkeypatch.setattr(checkpoints, "read_sync_point", flaky)
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    assert [k for k in checkpoints.points if k in {f"GITLAB/{WEB}{s}/" for s in OWNED[part]}] == []


# --- Flags, restarts and the trash -----------------------------------------------------------------------------------
def _fail_keys(checkpoints, monkeypatch, method: str, needle: str, times: int | None = None):
    real = getattr(checkpoints, method)
    state = {"n": 0}

    async def flaky(key, *a, **kw):
        if needle in key and (times is None or state["n"] < times):
            state["n"] += 1
            raise RuntimeError("kv down")
        return await real(key, *a, **kw)

    monkeypatch.setattr(checkpoints, method, flaky)
    return real


@pytest.mark.parametrize("part", PARTS)
async def test_a_flag_delete_error_while_on_is_not_reported_as_turned_off(harness, gitlab, db, checkpoints, part,
                                                                         monkeypatch) -> None:
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    _fail_keys(checkpoints, monkeypatch, "delete_sync_point", "feature-off")
    turn(gitlab, part, "enabled")
    assert not await run(harness, connector), "the run stays incomplete"
    assert content(db, part), "the part is on and must sync"
    assert [p for p in connector.sync_problems if "turned on again" in p], connector.sync_problems
    assert not [p for p in connector.sync_problems if "turned off in GitLab" in p], connector.sync_problems


@pytest.mark.parametrize("part", PARTS)
async def test_a_flag_write_error_then_a_restart_still_announces_once(harness, gitlab, db, checkpoints, part,
                                                                     monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    real = _fail_keys(checkpoints, monkeypatch, "update_sync_point", "feature-off", times=1)
    turn(gitlab, part, "disabled")
    await run(harness, connector)
    assert not content(db, part)
    restarted, notices2 = await connector_with_notices(harness)   # a new process on the same stores
    monkeypatch.setattr(checkpoints, "update_sync_point", real)
    await run(harness, restarted)
    sent = removal_notices(notices) + removal_notices(notices2)
    assert len(sent) == 1, sent


@pytest.mark.parametrize("part", PARTS)
async def test_a_stale_flag_after_a_read_error_still_announces_and_drops_checkpoints(
        harness, gitlab, db, checkpoints, part, monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    turn(gitlab, part, "disabled")
    await harness.sync(connector)
    real = _fail_keys(checkpoints, monkeypatch, "read_sync_point", "feature-off")
    turn(gitlab, part, "enabled")
    await run(harness, connector)
    monkeypatch.setattr(checkpoints, "read_sync_point", real)
    assert checkpoints.points.get(flag_key(part)), "precondition: the flag is stale"
    assert content(db, part)
    turn(gitlab, part, "disabled")
    await run(harness, connector)
    assert not content(db, part)
    assert [k for k in checkpoints.points if k in {f"GITLAB/{WEB}{s}/" for s in OWNED[part]}] == []
    assert len(removal_notices(notices)) == 2, notices.sent


@pytest.mark.parametrize("part", ["issues", "merge_requests"])
async def test_a_stale_flag_on_an_empty_part_does_not_hide_content_after_re_enable(harness, gitlab, db, checkpoints,
                                                                                 part) -> None:
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    checkpoints.points[flag_key(part)] = {"removed": True}
    for ext in content(db, part):
        db.records[ext].is_deleted = True
    turn(gitlab, part, "disabled")
    await run(harness, connector)
    turn(gitlab, part, "enabled")
    await run(harness, connector)
    await run(harness, connector)
    assert {e for e in content(db, part) if not db.records[e].is_deleted}


@pytest.mark.parametrize("part", PARTS)
async def test_a_removal_read_error_while_off_keeps_content_and_heals(harness, gitlab, db, checkpoints, part,
                                                                     monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    real = FakeDataStore.get_nodes_by_filters
    group = {"repository": f"{WEB}-code-repository", "issues": f"{WEB}-work-items",
             "merge_requests": f"{WEB}-merge-requests"}[part]

    async def down(self, collection, filters, return_fields=None, *, raise_on_error=False):
        if filters.get("externalGroupId") == group:
            if raise_on_error:
                raise RuntimeError("graph down")
            return []
        return await real(self, collection, filters, return_fields, raise_on_error=raise_on_error)

    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", down)
    turn(gitlab, part, "disabled")
    for _ in range(2):
        assert not await run(harness, connector)
        assert any("could not be removed" in p for p in connector.sync_problems), connector.sync_problems
    assert flag_key(part) not in checkpoints.points
    assert removal_notices(notices) == []
    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", real)
    await run(harness, connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == 1


async def test_all_parts_off_with_one_checkpoint_fault(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    real = _fail_keys(checkpoints, monkeypatch, "delete_sync_point", f"{WEB}-merge-requests", times=1)
    for part in PARTS:
        turn(gitlab, part, "disabled")
    await run(harness, connector)
    monkeypatch.setattr(checkpoints, "delete_sync_point", real)
    await run(harness, connector)
    msgs = removal_notices(notices)
    for part in PARTS:
        assert not content(db, part), part
        assert len([m for m in msgs if m.startswith(f"The {FLAG_PART[part]} ")]) == 1, msgs


async def test_a_run_without_the_issues_level_while_off_then_on_brings_issues_back(harness, gitlab, db,
                                                                                  monkeypatch) -> None:
    """GitLab leaves the level out for one run while issues are still off: the step reads `200 []`."""
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    before = set(content(db, "issues"))
    assert before
    turn(gitlab, "issues", "disabled")
    await run(harness, connector)
    real = GLProject.to_json

    def no_issue_level(self, **kw):
        out = real(self, **kw)
        out.pop("issues_access_level", None)
        return out

    monkeypatch.setattr(GLProject, "to_json", no_issue_level)
    await run(harness, connector)
    monkeypatch.setattr(GLProject, "to_json", real)
    await run(harness, connector)
    turn(gitlab, "issues", "enabled")
    await run(harness, connector)
    await run(harness, connector)
    assert {e for e in content(db, "issues") if not db.records[e].is_deleted} == before


@pytest.mark.parametrize("part", PARTS)
async def test_trashed_records_are_not_counted_or_announced_again_while_the_part_stays_off(harness, gitlab, db, part,
                                                                                          monkeypatch) -> None:
    """The app keeps a removed record in the trash (isDeleted) rather than dropping it, as the store does here."""
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    before = content(db, part)
    assert before
    deleted: list[str] = []

    async def trash(record_id, **_):
        deleted.append(record_id)
        for record in db.records.values():
            if record.id == record_id:
                record.is_deleted = True

    monkeypatch.setattr(db, "on_record_deleted", trash)
    turn(gitlab, part, "disabled")
    for _ in range(3):
        assert await run(harness, connector)
    assert all(db.records[e].is_deleted for e in before)
    assert deleted and len(deleted) == len(set(deleted)), "a trashed record was deleted again"
    assert len(removal_notices(notices)) == 1, notices.sent

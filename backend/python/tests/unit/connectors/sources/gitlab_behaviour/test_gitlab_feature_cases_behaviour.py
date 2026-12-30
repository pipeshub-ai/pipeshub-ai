"""More feature-off cases: levels, cycles, notices, 403s, a crash between steps."""
# ruff: noqa: ANN202

from __future__ import annotations

import pytest
from gitlab_store_fakes import FakeDataStore
from gitlab_world import WEB, build_acme, web_issue_ids, web_mr_ids
from test_gitlab_feature_behaviour import (
    WEB_CODE,
    connector_with_notices,
    seed,
    web_code,
    web_files,
)

PART_ATTR = {"repository": "repository_access_level", "issues": "issues_access_level",
             "merge_requests": "merge_requests_access_level"}
GROUP_SUFFIX = {"repository": "-code-repository", "issues": "-work-items", "merge_requests": "-merge-requests"}


def flag_key(part: str) -> str:
    return f"GITLAB/{WEB}-feature-off:{part.replace('_', ' ')}/"


def removal_notices(notices) -> list[str]:
    return [m for m in notices.sent if "turned off in GitLab" in m]


def content(db, part) -> set[str]:
    if part == "repository":
        return web_files(db)
    if part == "issues":
        return set(db.by_type("TICKET")) & web_issue_ids(1, 2)
    return set(db.by_type("PULL_REQUEST"))


# --- A store read that fails during removal is read as "nothing to remove" -----------------------------
@pytest.mark.parametrize("part", ["repository", "issues", "merge_requests"])
async def test_a_store_outage_during_removal_is_not_reported_as_removed(harness, gitlab, db, checkpoints, part,
                                                                         monkeypatch) -> None:
    """The graph providers answer [] for a failed get_nodes_by_filters unless raise_on_error=True. The removal
    must not then claim success: no notice, no 'removed' flag, and the next healthy run removes the content."""
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert content(db, part)

    real = FakeDataStore.get_nodes_by_filters
    suffix = f"{WEB}{GROUP_SUFFIX[part]}"

    async def outage(self, collection, filters, return_fields=None, *, raise_on_error=False):
        if filters.get("externalGroupId") == suffix:
            if raise_on_error:
                raise RuntimeError("graph store unavailable")
            return []  # what neo4j_provider / arango / postgres answer on an error without raise_on_error
        return await real(self, collection, filters, return_fields, raise_on_error=raise_on_error)

    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", outage)
    setattr(gitlab.projects[WEB], PART_ATTR[part], "disabled")
    before = content(db, part)
    await harness.sync_incomplete(connector)
    assert content(db, part) == before
    assert removal_notices(notices) == []
    assert flag_key(part) not in checkpoints.points

    # The store is back; the feature is still off.
    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", real)
    await harness.sync(connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == 1


# --- passing guards ------------------------------------------------------------------------------------------
async def test_private_levels_remove_nothing(harness, gitlab, db) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    web = gitlab.projects[WEB]
    web.repository_access_level = web.issues_access_level = web.merge_requests_access_level = "private"
    await harness.sync(connector)
    assert web_code(db) == WEB_CODE
    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1)
    assert set(db.by_type("TICKET")) >= web_issue_ids(1, 2)
    assert notices.sent == [] and not connector.sync_problems


async def test_an_older_gitlab_without_access_levels_syncs_as_before(harness, gitlab, db) -> None:
    seed(gitlab)
    web = gitlab.projects[WEB]
    web.repository_access_level = web.issues_access_level = web.merge_requests_access_level = None
    connector, notices = await connector_with_notices(harness)
    for _ in range(2):
        await harness.sync(connector)
        assert web_code(db) == WEB_CODE
        assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1)
        assert set(db.by_type("TICKET")) >= web_issue_ids(1, 2)
        assert notices.sent == [] and not connector.sync_problems


@pytest.mark.parametrize("level", ["Disabled", " disabled "])
async def test_a_disabled_level_is_read_regardless_of_case(harness, gitlab, db, level) -> None:
    seed(gitlab)
    await harness.sync()
    gitlab.projects[WEB].merge_requests_access_level = level
    await harness.sync()
    assert not db.by_type("PULL_REQUEST")


async def test_issues_off_removes_confidential_issues_too(harness, gitlab, db) -> None:
    seed(gitlab)
    await harness.sync()
    secret = [k for k, r in db.records.items() if k in web_issue_ids(2)]
    assert secret
    gitlab.projects[WEB].issues_access_level = "disabled"
    await harness.sync()
    assert not set(db.records) & web_issue_ids(1, 2)
    assert "12001" in db.records  # the other project's issue


@pytest.mark.parametrize("part", ["repository", "issues", "merge_requests"])
async def test_off_on_off_cycle_returns_content_and_announces_each_transition(harness, gitlab, db, checkpoints,
                                                                               part) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    before = content(db, part)
    web = gitlab.projects[WEB]
    attrs = [PART_ATTR[part]] + (["merge_requests_access_level"] if part == "repository" else [])

    for a in attrs:
        setattr(web, a, "disabled")
    await harness.sync(connector)
    await harness.sync(connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == len(attrs)

    for a in attrs:
        setattr(web, a, "enabled")
    await harness.sync(connector)
    assert content(db, part) == before
    if part == "repository":
        assert checkpoints.code_checkpoint(WEB) is not None
    flags = [k for k in checkpoints.points if "feature-off" in k]
    assert flags == []

    for a in attrs:
        setattr(web, a, "disabled")
    await harness.sync(connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == 2 * len(attrs)
    assert not connector.sync_problems


async def test_repository_off_while_merge_requests_read_enabled(harness, gitlab, db) -> None:
    """GitLab normally forces MRs off with the repository; an inconsistent payload must not crash the run."""
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    gitlab.projects[WEB].repository_access_level = "disabled"
    await harness.sync(connector)
    assert web_files(db) == set()
    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1)
    assert not connector.sync_problems
    assert len(removal_notices(notices)) == 1


async def test_merge_requests_off_while_repository_on(harness, gitlab, db) -> None:
    seed(gitlab)
    await harness.sync()
    gitlab.projects[WEB].merge_requests_access_level = "disabled"
    connector = await harness.sync()
    assert web_code(db) == WEB_CODE and not db.by_type("PULL_REQUEST") and not connector.sync_problems


async def test_an_empty_repository_then_disabled(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.projects[WEB].commits = []
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    gitlab.projects[WEB].repository_access_level = "disabled"
    await harness.sync(connector)
    assert web_files(db) == set() and not connector.sync_problems


async def test_a_role_403_on_listings_keeps_content_and_reports_every_run(harness, gitlab, db) -> None:
    seed(gitlab)
    await harness.sync()
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/issues$", 403)
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/merge_requests$", 403)
    for _ in range(2):
        connector = await harness.sync_incomplete()
        assert any("cannot read the issues" in p for p in connector.sync_problems)
        assert any("cannot read the merge requests" in p for p in connector.sync_problems)
        assert set(db.by_type("TICKET")) >= web_issue_ids(1, 2)
        assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1)


async def test_a_crash_after_removal_before_the_flag_converges(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    """The flag write fails once after the records went: the next run must still finish the job and announce."""
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    real = checkpoints.update_sync_point
    state = {"failed": False}

    async def flaky(key, data, **kw):
        if "feature-off" in key and not state["failed"]:
            state["failed"] = True
            raise RuntimeError("kv down")
        return await real(key, data, **kw)

    monkeypatch.setattr(checkpoints, "update_sync_point", flaky)
    gitlab.projects[WEB].merge_requests_access_level = "disabled"
    await harness.sync_incomplete(connector)
    assert state["failed"]
    assert not db.by_type("PULL_REQUEST")
    assert flag_key("merge_requests") not in checkpoints.points
    await harness.sync(connector)
    assert not db.by_type("PULL_REQUEST")
    assert checkpoints.points[flag_key("merge_requests")] == {"removed": True}
    assert len(removal_notices(notices)) == 1
    assert not connector.sync_problems


async def test_first_sync_of_a_project_with_a_feature_already_off(harness, gitlab, db) -> None:
    """Nothing was ever synced from the part: it is skipped. Records how many 'removed' notices go out."""
    seed(gitlab)
    gitlab.projects[WEB].issues_access_level = "disabled"
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert not set(db.by_type("TICKET")) & web_issue_ids(1, 2)
    assert "12001" in db.records
    assert gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/issues") == []
    # A 'was removed from PipesHub' notice for content PipesHub never held.
    assert len(removal_notices(notices)) == 0, notices.sent

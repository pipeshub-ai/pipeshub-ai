"""A project feature turned off in GitLab hides its content; one the token cannot read keeps it."""

from __future__ import annotations

import logging

import pytest
from gitlab_store_fakes import FakeDataStore
from gitlab_world import API, BOB, WEB, blob, build_acme, web_issue_ids, web_mr_ids

from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.sources.gitlab.features import ProjectFeatures
from app.services.notification.types import NotificationOutcome
from tests.support.log_capture import assert_not_logged, failure_line, logged_line

# Built at run time: a traceback quotes the raising line, which must not carry the marker itself.
SECRET = "-".join(("SECRET", "DETAIL"))
WEB_CODE = {blob("README.md"), blob("src/app.py"), blob("src/util/helpers.py")}


def web_code(db) -> set[str]:
    return {ext for ext in db.by_type("CODE_FILE") if ext.startswith("/acme/web")}


def web_files(db) -> set[str]:
    return {ext for ext in db.records if ext.startswith("/acme/web/-/")}


def seed(gitlab) -> None:
    build_acme(gitlab)
    gitlab.add_issue(WEB, 1, "Open issue", "2026-09-01T10:00:00Z")
    gitlab.add_issue(WEB, 2, "Secret issue", "2026-09-01T10:00:00Z", confidential=True, author=BOB)
    gitlab.add_merge_request(WEB, 1, "A change", "2026-09-01T10:00:00Z")
    gitlab.add_issue(API, 1, "Api issue", "2026-09-01T10:00:00Z")


class Notices:
    """Stands in for ``notify_and_wait``: records each notice the broker took; ``failing`` refuses that many first."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.failing = 0

    async def __call__(self, **kw) -> NotificationOutcome:
        if self.failing:
            self.failing -= 1
            return NotificationOutcome.FAILED
        self.sent.append(kw["message"])
        return NotificationOutcome.SENT


async def connector_with_notices(harness) -> tuple[object, Notices]:
    connector = await harness.connector()
    notices = Notices()
    connector.notify_and_wait = notices
    return connector, notices


async def test_a_disabled_repository_removes_the_code_and_the_run_completes(harness, gitlab, db, checkpoints) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert web_code(db) == WEB_CODE
    assert checkpoints.code_checkpoint(WEB) is not None

    web = gitlab.projects[WEB]
    web.repository_access_level = "disabled"
    web.merge_requests_access_level = "disabled"
    await harness.sync(connector)

    assert web_files(db) == set()
    assert checkpoints.code_checkpoint(WEB) is None
    assert not db.by_type("PULL_REQUEST")
    assert set(db.by_type("TICKET")) >= web_issue_ids(1, 2) | {"12001"}
    assert not connector.sync_problems
    assert sorted(m.split(" of project")[0] for m in notices.sent) == ["The merge requests", "The repository"]


async def test_a_disabled_repository_is_not_read_again(harness, gitlab, db) -> None:
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    gitlab.projects[WEB].repository_access_level = "disabled"
    gitlab.projects[WEB].merge_requests_access_level = "disabled"
    before = len(gitlab.requests)

    await harness.sync(connector)

    web_calls = [r for r in gitlab.requests[before:] if f"/projects/{WEB}/repository" in r.path
                 or (r.path.endswith("/api/graphql") and b'"acme/web"' in r.body)]
    assert web_calls == []


async def test_disabled_merge_requests_are_removed(harness, gitlab, db, checkpoints) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1)

    gitlab.projects[WEB].merge_requests_access_level = "disabled"
    await harness.sync(connector)

    assert not db.by_type("PULL_REQUEST")
    assert checkpoints.mrs_checkpoint(WEB) is None
    assert web_code(db) == WEB_CODE
    assert set(db.by_type("TICKET")) >= web_issue_ids(1, 2)
    assert len(notices.sent) == 1
    assert not connector.sync_problems


async def test_disabled_issues_are_removed_without_a_per_item_sweep(harness, gitlab, db, checkpoints) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert set(db.by_type("TICKET")) >= web_issue_ids(1, 2)
    before = len(gitlab.requests)

    gitlab.projects[WEB].issues_access_level = "disabled"
    await harness.sync(connector)

    assert not set(db.by_type("TICKET")) & web_issue_ids(1, 2)
    assert "12001" in db.records
    assert checkpoints.issues_checkpoint(WEB) is None
    assert gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/issues/\d+$") == []
    assert [r for r in gitlab.requests[before:] if f"/projects/{WEB}/issues" in r.path] == []
    assert len(notices.sent) == 1
    assert not connector.sync_problems


async def test_a_feature_removal_is_announced_once(harness, gitlab) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    web = gitlab.projects[WEB]

    web.merge_requests_access_level = "disabled"
    await harness.sync(connector)
    await harness.sync(connector)
    assert len(notices.sent) == 1

    web.merge_requests_access_level = "enabled"
    await harness.sync(connector)
    web.merge_requests_access_level = "disabled"
    await harness.sync(connector)
    assert len(notices.sent) == 2


async def test_a_feature_turned_back_on_is_listed_in_full(harness, gitlab, db) -> None:
    seed(gitlab)
    await harness.sync()
    web = gitlab.projects[WEB]
    web.repository_access_level = web.merge_requests_access_level = web.issues_access_level = "disabled"
    await harness.sync()
    assert web_files(db) == set()

    web.repository_access_level = web.merge_requests_access_level = web.issues_access_level = "enabled"
    await harness.sync()

    assert web_code(db) == WEB_CODE
    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1)
    assert set(db.by_type("TICKET")) >= web_issue_ids(1, 2)


async def test_an_unreadable_repository_keeps_its_code_and_is_reported(harness, gitlab, db) -> None:
    seed(gitlab)
    await harness.sync()
    gitlab.projects[WEB].omit_default_branch = True
    gitlab.projects[WEB].repository_access_level = None

    for _ in range(2):
        connector = await harness.sync_incomplete()
        assert any("cannot read the repository" in p for p in connector.sync_problems)
        assert web_code(db) == WEB_CODE


async def test_a_forbidden_merge_request_listing_keeps_them_and_is_reported(harness, gitlab, db) -> None:
    seed(gitlab)
    await harness.sync()
    gitlab.projects[WEB].merge_requests_access_level = "private"
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/merge_requests$", 403)

    connector = await harness.sync_incomplete()

    assert any("cannot read the merge requests" in p for p in connector.sync_problems)
    assert set(db.by_type("PULL_REQUEST")) == web_mr_ids(1)


async def test_an_account_that_cannot_read_the_issues_keeps_them_and_is_reported(harness, gitlab, db) -> None:
    seed(gitlab)
    await harness.sync()
    gitlab.projects[WEB].issues_access_level = None
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/issues$", 403)

    connector = await harness.sync_incomplete()

    assert any("cannot read the issues" in p for p in connector.sync_problems)
    assert set(db.by_type("TICKET")) >= web_issue_ids(1)


async def test_an_empty_repository_syncs_no_code_and_raises_nothing(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.projects[WEB].commits = []

    connector = await harness.sync()

    assert web_code(db) == set()
    assert not connector.sync_problems
    assert gitlab.projects[API].head is not None


@pytest.mark.parametrize("part", ["repository", "issues", "merge_requests"])
async def test_a_part_that_could_not_be_removed_is_reported_and_retried(harness, gitlab, db, part, monkeypatch) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    target = {"repository": (connector.repos, "remove_code"), "issues": (connector.deleted_issues, "remove_all"),
              "merge_requests": (connector.deleted_merge_requests, "remove_all")}[part]
    real = getattr(*target)

    async def failing(*a, **k) -> int:
        raise RuntimeError("could not remove")

    monkeypatch.setattr(target[0], target[1], failing)
    setattr(gitlab.projects[WEB], f"{part}_access_level", "disabled")
    await harness.sync_incomplete(connector)
    assert not [m for m in notices.sent if "turned off in GitLab" in m]

    monkeypatch.setattr(target[0], target[1], real)
    await harness.sync(connector)
    assert len([m for m in notices.sent if "turned off in GitLab" in m]) >= 1


async def test_a_record_of_a_disabled_feature_is_not_brought_back_by_reindex(harness, gitlab, db) -> None:
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)
    await harness.sync(connector)
    issue = db.records["11001"]
    gitlab.projects[WEB].issues_access_level = "disabled"
    await harness.sync(connector)
    assert "11001" not in db.records

    await connector.reindex_records([issue])

    assert "11001" not in db.records


PART_ATTR = {"repository": "repository_access_level", "issues": "issues_access_level",
             "merge_requests": "merge_requests_access_level"}
GROUP_SUFFIX = {"repository": "-code-repository", "issues": "-work-items", "merge_requests": "-merge-requests"}


def removal_notices(notices) -> list[str]:
    return [m for m in notices.sent if "turned off in GitLab" in m]


def content(db, part) -> set[str]:
    if part == "repository":
        return web_files(db)
    if part == "issues":
        return set(db.by_type("TICKET")) & web_issue_ids(1, 2)
    return set(db.by_type("PULL_REQUEST"))


@pytest.mark.parametrize("part", ["repository", "issues", "merge_requests"])
async def test_a_store_outage_during_removal_is_not_reported_as_removed(
    harness, gitlab, db, part, monkeypatch, caplog,
) -> None:
    """The graph providers answer [] for a failed read unless raise_on_error=True. An unreadable store is not an
    empty one: no notice, no removed flag, checkpoints kept, a sync problem, and the next healthy run removes."""
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert content(db, part)

    real = FakeDataStore.get_nodes_by_filters
    group = f"{WEB}{GROUP_SUFFIX[part]}"

    async def outage(self, collection, filters, return_fields=None, *, raise_on_error=False) -> list:
        if filters.get("externalGroupId") == group:
            if raise_on_error:
                raise RuntimeError(f"graph store unavailable {SECRET}")
            return []  # what the providers answer on an error without raise_on_error
        return await real(self, collection, filters, return_fields, raise_on_error=raise_on_error)

    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", outage)
    setattr(gitlab.projects[WEB], PART_ATTR[part], "disabled")
    with caplog.at_level(logging.DEBUG):
        await harness.sync_incomplete(connector)
    assert content(db, part)
    assert removal_notices(notices) == []
    assert any("could not be removed" in p for p in connector.sync_problems)
    failure_line(caplog.records, "gitlab.feature_removal_failed", "internal", logging.WARNING, SECRET)

    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", real)
    await harness.sync(connector)
    assert not content(db, part)
    assert len(removal_notices(notices)) == 1


async def test_a_feature_that_was_never_synced_sends_no_removal_notice(harness, gitlab, db) -> None:
    seed(gitlab)
    gitlab.projects[WEB].issues_access_level = "disabled"
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    assert removal_notices(notices) == []
    assert not connector.sync_problems


async def test_an_empty_repository_logs_no_error_on_a_run(harness, gitlab, db, caplog) -> None:
    """GitLab names a default branch for an empty repository, and the branch is then 404."""
    build_acme(gitlab)
    gitlab.projects[WEB].commits = []
    with caplog.at_level(logging.DEBUG):
        await harness.sync()
    logged_line(caplog.records, logging.DEBUG, "Default branch", "not found")
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    if errors:  # assert_not_logged needs a record; no error line at all is the expected case
        assert_not_logged(errors, "branch")


async def test_a_notice_the_broker_refuses_is_sent_on_a_later_run(harness, gitlab, db, checkpoints) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    notices.failing = 1
    gitlab.projects[WEB].merge_requests_access_level = "disabled"
    await harness.sync(connector)
    assert not db.by_type("PULL_REQUEST")
    assert removal_notices(notices) == []
    assert checkpoints.points.get(f"GITLAB/{WEB}-feature-off:merge requests/") == {"removed": True}

    await harness.sync(connector)
    await harness.sync(connector)
    assert len(removal_notices(notices)) == 1, notices.sent
    assert not connector.sync_problems


async def test_a_notice_that_raises_is_logged_without_its_text_and_retried(harness, gitlab, db, caplog) -> None:
    seed(gitlab)
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)

    async def broken(**kw) -> NotificationOutcome:
        raise RuntimeError(f"broker down {SECRET}")

    connector.notify_and_wait = broken
    gitlab.projects[WEB].merge_requests_access_level = "disabled"
    with caplog.at_level(logging.DEBUG):
        await harness.sync(connector)
    failure_line(caplog.records, "gitlab.feature_notice_failed", "internal", logging.WARNING, SECRET)
    assert not connector.sync_problems

    connector.notify_and_wait = notices
    await harness.sync(connector)
    assert len(removal_notices(notices)) == 1, notices.sent


async def test_a_sign_in_rejected_on_one_project_removes_nothing_from_the_next(harness, gitlab, db) -> None:
    """The run stops once GitLab rejects the sign-in, before the next project's switched-off part is removed."""
    seed(gitlab)
    harness.use_personal_access_token()
    connector, notices = await connector_with_notices(harness)
    await harness.sync(connector)
    api_code = {ext for ext in db.by_type("CODE_FILE") if ext.startswith("/acme/platform/api")}
    assert api_code
    gitlab.projects[API].repository_access_level = "disabled"
    # The last call for the first project is refused, and so is the check that follows it.
    gitlab.hold("GET", rf"^/api/v4/projects/{WEB}/merge_requests$", until=lambda: gitlab.valid_tokens.clear() or True)

    with pytest.raises(ReconnectRequiredError):
        await harness.sync(connector)

    assert {ext for ext in db.by_type("CODE_FILE") if ext.startswith("/acme/platform/api")} == api_code
    assert removal_notices(notices) == []


async def test_a_feature_state_error_keeps_its_text_out_of_the_sync_problem(harness, gitlab, db, caplog,
                                                                             monkeypatch) -> None:
    seed(gitlab)
    connector, _ = await connector_with_notices(harness)

    async def broken(self, project, project_path) -> set[str]:
        raise RuntimeError(f"payload {SECRET}")

    monkeypatch.setattr(ProjectFeatures, "apply", broken)
    with caplog.at_level(logging.DEBUG):
        await harness.sync_incomplete(connector)
    problems = [p for p in connector.sync_problems if p.startswith("features of project")]
    assert problems and not [p for p in problems if SECRET in p], connector.sync_problems
    lines = [r for r in caplog.records if r.getMessage() == "gitlab.feature_states_failed"]
    assert len(lines) == 2  # one per project
    assert_not_logged(lines, SECRET)

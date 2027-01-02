"""Shared fixtures and helpers for github_teams unit tests.

All test modules in this package import from here rather than duplicating
the mock-connector setup (mirrors ``tests/unit/connectors/sources/test_gitlab/conftest.py``).
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.connector.failure_notices import SyncRunState
from app.connectors.sources.github_teams.runtime import RefreshOutcome

# The content-fetch rig (a local smart-HTTP host and a repository) is a fixture here too: test_git_source_content uses it
# as a parameter, which importing it into the test module would shadow (F811).
from tests.unit.connectors.core.content_cache.test_content_fetch import rig  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _no_claim_outlives_its_test() -> Iterator[None]:
    """A cache lease is a process-wide count (``access._LEASES``): each test starts with none, and one a test never gives back
    (a test killed at its time limit, say) fails that test instead of every later test on the same worker."""
    from app.connectors.core.base.content_cache import access as cache_access

    cache_access._LEASES.clear()
    yield
    leaked = {path: count for path, count in cache_access._LEASES.items() if count}
    cache_access._LEASES.clear()
    assert not leaked, f"a test left cache leases held: {leaked}"


def make_mock_connector() -> MagicMock:
    """Build a fully-mocked GitHubTeamsConnector-shaped object.

    Returns a MagicMock whose attributes match every attribute that the
    helper classes (ReposSync, UsersSync, ProjectsSync, IssuesSync, ...)
    access on ``self.c``. Each test file builds its subject under test by
    passing this mock as the constructor argument.
    """
    c = MagicMock()
    c._register_authenticated_identity = AsyncMock()
    c._report_unlinked_people = AsyncMock()
    c.drop_authenticator_link_if_listed = AsyncMock()
    from app.config.constants.arangodb import Connectors

    c.connector_id = "github-conn-1"
    c.connector_name = Connectors.GITHUB_TEAMS.value
    c.batch_size = 5
    c.max_concurrent_batches = 5
    c.sync_filters = None
    c.indexing_filters = None
    c._github_login = None
    c.creator_email = None
    c.created_by = "test-user-1"

    c.logger = MagicMock()
    # The label pass: a run that never reads the labels, and a reindex whose values are written.
    c.label_attributes.attempted = True
    c.label_attributes.record_coverage = AsyncMock()
    c.label_attributes.take_reindexed = MagicMock(return_value=[])
    c.label_attributes.write_claims = AsyncMock(return_value=True)
    c.repos.ref_of = AsyncMock(return_value="main")  # the ref the backfill reads dates at: the branch, or a pinned commit
    c.data_source = MagicMock()
    c.display_name = "GitHub"
    c.run_state = SyncRunState()

    dep = MagicMock()
    dep.org_id = "org-1"
    dep.on_new_app_users = AsyncMock()
    dep.on_new_record_groups = AsyncMock()
    dep.on_new_records = AsyncMock()
    dep.on_new_user_groups = AsyncMock()
    dep.on_record_metadata_update = AsyncMock()
    dep.on_records_moved = AsyncMock()
    dep.on_record_deleted = AsyncMock()
    dep.on_record_group_deleted = AsyncMock()
    dep.remove_open_access_from_record_group = AsyncMock()
    dep.on_records_deleted_cascade = AsyncMock(return_value={"success": True, "failed_records": []})
    dep.get_record_by_external_id = AsyncMock(return_value=None)

    async def records_by_external_ids(connector_id: str, external_ids: list[str]) -> dict:
        # Answers through the single read, so a test that stubs that one stubs both.
        found = {ext: await dep.get_record_by_external_id(connector_id, ext) for ext in dict.fromkeys(external_ids)}
        return {ext: record for ext, record in found.items() if record is not None}

    dep.get_records_by_external_ids = AsyncMock(side_effect=records_by_external_ids)
    dep.get_records_by_parent = AsyncMock(return_value=[])
    dep.get_user_by_user_id = AsyncMock(return_value=None)
    dep.get_all_app_users = AsyncMock(return_value=[])
    dep.migrate_group_to_user_by_external_id = AsyncMock()
    dep.reindex_existing_records = AsyncMock()
    dep.ensure_team_app_edge = AsyncMock()
    dep.withdraw_team_app_edge = AsyncMock()
    dep.get_user_by_source_id = AsyncMock(return_value=None)
    dep.get_records_in_record_group = AsyncMock(return_value=[])
    dep.get_nodes_by_filters = AsyncMock(return_value=[])
    dep.batch_update_nodes = AsyncMock(return_value=True)
    dep.skips_permission_writes = AsyncMock(return_value=False)  # licensed
    c.data_entities_processor = dep

    runtime = MagicMock()
    runtime.ds_call = AsyncMock()
    runtime.search_call = AsyncMock()
    runtime.refresh_token_if_needed = AsyncMock()
    runtime.log_rate_budget = AsyncMock()
    runtime.force_refresh_oauth_token = AsyncMock(return_value=RefreshOutcome.REFRESHED)

    # The real one caches; the mock goes straight through ds_call so a test
    # that dispatches on ``c.data_source.get_repo_by_id`` keeps working.
    async def _get_repo_by_id(repo_id: int) -> object:
        return await runtime.ds_call(c.data_source.get_repo_by_id, repo_id)

    runtime.get_repo_by_id = AsyncMock(side_effect=_get_repo_by_id)
    runtime.forget_repo_lookup = AsyncMock()
    c.runtime = runtime

    rsp = MagicMock()
    rsp.read_sync_point = AsyncMock(return_value=None)
    rsp.update_sync_point = AsyncMock()
    c.record_sync_point = rsp

    c.creator_user_permission = MagicMock(return_value=None)

    # transaction() context manager -> tx_store mock
    tx_store = MagicMock()
    tx_store.get_user_group_by_external_id = AsyncMock(return_value=None)
    tx_store.get_record_group_by_external_id = AsyncMock(return_value=None)
    tx_store.get_records_by_status = AsyncMock(return_value=[])
    tx_store.get_record_by_external_id = AsyncMock(return_value=None)

    class _TxCtx:
        async def __aenter__(self) -> MagicMock:
            return tx_store

        async def __aexit__(self, *exc: object) -> None:
            return None

    data_store_provider = MagicMock()
    data_store_provider.transaction = MagicMock(return_value=_TxCtx())
    c.data_store_provider = data_store_provider
    c.tx_store = tx_store  # convenience handle for assertions in tests

    # Cross-helper calls (e.g. pull_requests -> issues.process_new_records).
    # A bare MagicMock attribute is not awaitable, so these must be AsyncMocks.
    c.issues.process_new_records = AsyncMock(return_value=True)
    c.issues.fetch_issues_batched = AsyncMock()
    c.issues.get_app_user_emails = AsyncMock(return_value={})
    c.milestones.sync_milestones = AsyncMock(return_value=True)
    c.pull_requests.process_pull_request = AsyncMock(return_value=None)
    c.pull_requests.process_pull_request = AsyncMock(return_value=None)
    c.pull_requests._prs_indexing_enabled = MagicMock(return_value=True)
    c.comments.remove_unlinked_attachments = AsyncMock()
    c.comments.settle_stored_attachments = AsyncMock()
    c.projects.failures = []  # sync_all_repos fills it; any entry fails the sync

    # Removal of what left GitHub or the sync's scope (wired by the connector).
    c.repo_scope.remove_out_of_scope = AsyncMock(return_value=True)
    c.repo_scope.remove_empty_orgs = AsyncMock()
    c.record_remover.remove_records = AsyncMock()
    c.record_remover.remove_group = AsyncMock(return_value=0)
    c.issue_reconciler.source_total = AsyncMock(return_value=0)
    c.issue_reconciler.reconcile = AsyncMock(return_value=(0, 0))

    return c


@pytest.fixture(autouse=True)
def _no_reused_github_profiles() -> Iterator[None]:
    """User sync keeps fetched profiles process-wide; start every test without them."""
    from app.connectors.sources.github_teams import users

    users._recent_profiles.clear()
    users._profile_fetch_locks.clear()
    yield
    users._recent_profiles.clear()
    users._profile_fetch_locks.clear()


@pytest.fixture()
def mock_connector() -> MagicMock:
    return make_mock_connector()


# ---------------------------------------------------------------------------
# PyGithub-shaped object builders
# ---------------------------------------------------------------------------

def make_repo(
    *,
    repo_id: int = 1001,
    owner_login: str = "acme",
    owner_id: int = 9001,
    owner_type: str = "Organization",
    name: str = "widgets",
    default_branch: str = "main",
    full_name: str | None = None,
) -> SimpleNamespace:
    """Return a Repository-shaped SimpleNamespace with the attributes the
    connector reads (``id``, ``name``, ``full_name``, ``owner.login``,
    ``owner.id``, ``owner.type``, ``default_branch``, ``html_url``)."""
    fn = full_name or f"{owner_login}/{name}"
    return SimpleNamespace(
        id=repo_id,
        name=name,
        full_name=fn,
        owner=SimpleNamespace(login=owner_login, id=owner_id, type=owner_type),
        default_branch=default_branch,
        html_url=f"https://github.com/{fn}",
    )


def make_named_user(
    *, user_id: int = 1, login: str = "octocat", email: str | None = None,
    permissions: SimpleNamespace | None = None, completed: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id, login=login, email=email, name=login,
        permissions=permissions, completed=completed,
    )


def make_tree_element(path: str, *, sha: str = "sha-abc", entry_type: str = "blob", size: int | None = 100) -> SimpleNamespace:
    return SimpleNamespace(path=path, sha=sha, type=entry_type, size=size, mode="100644")


def make_git_tree(entries: list[SimpleNamespace], *, truncated: bool = False, sha: str = "root-sha") -> SimpleNamespace:
    return SimpleNamespace(tree=entries, truncated=truncated, sha=sha)


def make_compare_file(
    *, filename: str, status: str, previous_filename: str | None = None, sha: str = "sha-x",
) -> SimpleNamespace:
    return SimpleNamespace(filename=filename, status=status, previous_filename=previous_filename, sha=sha)


def make_comparison(files: list[SimpleNamespace], *, status: str = "ahead", total_commits: int = 1) -> SimpleNamespace:
    return SimpleNamespace(files=files, status=status, total_commits=total_commits, commits=[MagicMock() for _ in range(total_commits)])


def ok_response(data: object) -> MagicMock:
    res = MagicMock()
    res.success = True
    res.data = data
    res.error = None
    res.next_cursor = None
    return res


def failed_response(error: str = "error", status_code: int | None = None) -> MagicMock:
    res = MagicMock()
    res.success = False
    res.data = None
    res.error = error
    # Real GitHubResponse carries the HTTP status; callers distinguish a
    # structural 403/404 from a transient failure by it.
    res.status_code = status_code
    res.retry_after_seconds = None
    return res

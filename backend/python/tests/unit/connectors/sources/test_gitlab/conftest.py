"""Shared fixtures and helpers for gitlab unit tests.

All test modules in this package import from here rather than
duplicating the mock-connector setup.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.connector.failure_notices import SyncRunState
from app.connectors.sources.gitlab.runtime import RuntimeHelper

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# ---------------------------------------------------------------------------
# Connector mock factory
# ---------------------------------------------------------------------------

def make_mock_connector() -> MagicMock:
    """Build a fully-mocked GitLabConnector-shaped object.

    Returns a MagicMock whose attributes match every attribute that the
    helper classes (ReposSync, ScopeHelper, UsersSync, …) access on
    ``self.c``.  Each test file builds its subject under test by passing
    this mock as the constructor argument.
    """
    c = MagicMock()
    c._register_authenticated_identity = AsyncMock()
    c.drop_authenticator_link_if_listed = AsyncMock()
    c.connector_id = "gitlab-conn-1"
    c.connector_name = "GITLAB"
    c._gitlab_base_url = "https://gitlab.com"
    c.batch_size = 5
    c.max_concurrent_batches = 5
    c.sync_filters = None
    c.indexing_filters = None
    c._is_admin = False
    c._is_auditor = False
    c._auditor_fallback_warned = False
    c._gitlab_user_id = None
    c._stored_member_emails = {}
    c._project_reader_ids = {}
    c.creator_email = None
    c.created_by = "test-user-1"
    c.run_state = SyncRunState()

    # Bound logger
    c.logger = MagicMock()

    # data_source
    c.data_source = MagicMock()
    c.display_name = "GitLab"

    # data_entities_processor
    dep = MagicMock()
    dep.org_id = "org-1"
    dep.on_new_app_users = AsyncMock()
    dep.get_app_user_links = AsyncMock(return_value=[])
    dep.withdraw_app_user_access = AsyncMock()
    dep.on_new_record_groups = AsyncMock()
    dep.on_new_records = AsyncMock()
    dep.on_record_metadata_update = AsyncMock()
    dep.on_records_moved = AsyncMock()
    dep.on_record_deleted = AsyncMock()
    dep.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    dep.get_records_by_external_ids = AsyncMock(return_value={})
    dep.get_record_by_external_id = AsyncMock(return_value=None)
    dep.get_records_by_parent = AsyncMock(return_value=[])
    dep.get_user_by_user_id = AsyncMock(return_value=None)
    dep.reindex_existing_records = AsyncMock()
    dep.has_stored_permissions = AsyncMock(return_value=False)
    dep.skips_permission_writes = AsyncMock(return_value=False)  # licensed
    dep.note_kept_user_group = AsyncMock()
    c.data_entities_processor = dep

    # runtime helper (used by sync helpers)
    runtime = MagicMock()
    runtime.ds_call = AsyncMock()
    runtime.ds_call_async = AsyncMock()
    runtime.paged_list = AsyncMock()
    runtime.refresh_token_if_needed = AsyncMock()
    runtime.call_with_auth_retry = AsyncMock()
    runtime.force_refresh_oauth_token = AsyncMock(return_value=True)
    c.runtime = runtime

    # The issue and merge request listing reads through runtime.ds_call, so a test
    # stubbing that one call controls what the listing returns.
    async def _listing(method, **kwargs) -> object:
        return await runtime.ds_call(method, **kwargs)

    c.listing = MagicMock()
    c.listing.list = AsyncMock(side_effect=_listing)
    c.deleted_issues = MagicMock(reconcile=AsyncMock())
    c.deleted_merge_requests = MagicMock(reconcile=AsyncMock())
    c.deletion_checks = MagicMock(schedule=MagicMock(), run=AsyncMock())
    c.removed_projects = MagicMock(
        remember=AsyncMock(), moved_or_remove=AsyncMock(return_value=None), remove_unlisted=AsyncMock(),
    )
    c.note_sync_problem = MagicMock()
    c.sync_problems = []

    # record_sync_point
    rsp = MagicMock()
    rsp.read_sync_point = AsyncMock(return_value=None)
    rsp.update_sync_point = AsyncMock()
    c.record_sync_point = rsp
    c.bring_item_keys_in_line = AsyncMock()

    # No stored code records, so the code-id check finds nothing to move; a test that reads the store sets its own.
    stored = MagicMock()
    stored.get_nodes_by_filters = AsyncMock(return_value=[])

    @asynccontextmanager
    async def _transaction(*_: object, **__: object) -> AsyncIterator[MagicMock]:
        yield stored

    c.data_store_provider = MagicMock(transaction=_transaction)

    # datetime_range_from_sync_filter returns (None, None) by default
    c.datetime_range_from_sync_filter = MagicMock(return_value=(None, None))

    # creator_user_permission
    c.creator_user_permission = MagicMock(return_value=None)
    c.creator_token_view_permission = MagicMock(return_value=None)
    c._decide_creator_token_view = AsyncMock()
    c._read_token_account = AsyncMock()
    c.authenticator_email = AsyncMock(return_value=None)
    c._token_account_email = None
    c._token_account_id = None
    c._token_account_read = False
    c._token_account_known = False
    c._user_listing = None
    c._creator_token_view = False
    c._remember_token_ids = AsyncMock()
    c._remembered_token_ids = set()
    c.current_token_ids = MagicMock(return_value=set())
    # Every account the token signs in as is known unless a test says otherwise.
    c.token_ids_known = MagicMock(return_value=True)
    c.retired_token_ids = MagicMock(return_value=set())
    c._remembered_token_addresses = {}
    c.retired_token_addresses = MagicMock(return_value=set())
    c._member_row_emails = {}
    c._project_readers_unknown = set()

    return c


# ---------------------------------------------------------------------------
# pytest fixtures wrapping the factory
# ---------------------------------------------------------------------------

@pytest.fixture()
def mock_connector() -> MagicMock:
    """Pytest fixture that returns a fresh mock connector."""
    return make_mock_connector()


# ---------------------------------------------------------------------------
# Diff / compare response helpers (reused across test files)
# ---------------------------------------------------------------------------

def diff_entry(
    *,
    old_path: str,
    new_path: str,
    deleted_file: bool = False,
    renamed_file: bool = False,
    new_file: bool = False,
) -> dict:
    """Return a dict-shaped GitLab compare diff entry (REST API shape)."""
    return {
        "old_path": old_path,
        "new_path": new_path,
        "deleted_file": deleted_file,
        "renamed_file": renamed_file,
        "new_file": new_file,
    }


def ok_compare(diffs: list) -> MagicMock:
    """Return a successful compare_commits mock response."""
    res = MagicMock()
    res.success = True
    res.data = {"diffs": diffs}
    res.error = None
    return res


def fail_compare(error: str = "not found") -> MagicMock:
    """Return a failed compare_commits mock response."""
    res = MagicMock()
    res.success = False
    res.data = None
    res.error = error
    return res


def tree_entry(
    path: str,
    *,
    name: str | None = None,
    sha: str = "sha-abc",
    entry_type: str = "blob",
) -> dict:
    """Return a repo-tree entry dict (list_repo_tree API shape)."""
    return {
        "path": path,
        "name": name or path.rsplit("/", 1)[-1],
        "id": sha,
        "type": entry_type,
    }


def branch_res(sha: str = "newhead00") -> MagicMock:
    """Return a successful branch-info mock response."""
    res = MagicMock()
    res.success = True
    res.error = None
    res.data = MagicMock()
    res.data.commit = {"id": sha}
    return res


def paged_res(data: list) -> MagicMock:
    """Return a successful paged_list mock response."""
    res = MagicMock()
    res.success = True
    res.data = data
    res.error = None
    return res


def failed_res(error: str = "error", status_code: int | None = None) -> MagicMock:
    """Return a failed paged_list / ds_call mock response."""
    res = MagicMock()
    res.success = False
    res.data = None
    res.error = error
    # Real GitLabResponse carries the source's HTTP status; the streaming paths
    # map it, so a MagicMock auto-attribute here would silently mean "unknown".
    res.status_code = status_code
    return res


@pytest.fixture(autouse=True)
def _reset_deletion_check_state() -> None:
    """The deleted-item check keeps a pace per account and a registry of stored indexes in the process."""
    from app.connectors.sources.gitlab import deleted_work_items, deletion_index

    deleted_work_items._PACERS.clear()
    deletion_index._LRU.clear()


# ---------------------------------------------------------------------------
# Fake clock for rate-limit waits
# ---------------------------------------------------------------------------

class FakeTime:
    """A monotonic clock that only the fake sleep moves, and the list of every wait asked for."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.waits: list[float] = []

    def monotonic(self) -> float:
        return self.now


@pytest.fixture()
def fake_time(monkeypatch: pytest.MonkeyPatch) -> FakeTime:
    """Every ``asyncio.sleep`` returns at once and moves the fake clock by what it was asked."""
    t = FakeTime()
    real_sleep = asyncio.sleep

    async def sleep(seconds: float, result: object = None) -> object:
        t.waits.append(seconds)
        t.now += seconds
        await real_sleep(0)
        return result

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return t


def _runtime(c: MagicMock, fake_time: FakeTime) -> RuntimeHelper:
    runtime = RuntimeHelper(c)
    runtime._monotonic = fake_time.monotonic
    c.runtime = runtime
    return runtime


@pytest.fixture(autouse=True)
def _gitlab_resolves_to_a_public_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Git checks the GitLab host before it connects (``git_destination``); no test here looks a name up. A test of the check
    patches the resolver itself."""
    import ipaddress

    from app.connectors.sources.gitlab import git_destination
    from app.utils.url_fetcher import PublicTarget

    monkeypatch.setattr(
        git_destination, "resolve_public_http_target",
        lambda url, **_: PublicTarget("https", "gitlab.test", 443, (ipaddress.ip_address("198.51.100.7"),)),
    )


@pytest.fixture(autouse=True)
def _api_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """These suites test the API path; the git path has its own (``test_git_sync_gitlab.py`` and the git glsim tests)."""
    monkeypatch.setenv("GITLAB_GIT_MODE", "api")


@pytest.fixture(autouse=True)
def _walk_rules_current(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The routing tests here describe projects last walked under this build's built-in rules: a missing ``walkedRules``
    stamp walks the project once (an upgrade), which ``test_repos_walk_stamp`` covers with the real read."""
    if request.module.__name__.endswith("test_repos_walk_stamp"):
        return
    from app.connectors.sources.gitlab.repos import ReposSync

    monkeypatch.setattr(ReposSync, "_walked_rules_current", AsyncMock(return_value=True))

"""The real GitHub run_sync (Teams and Personal) through the real run_sync_task: a full sync
whose repository step failed unlinks nothing and owes one retry, not one per retry.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import AppStatus, CollectionNames
from app.connectors.core.base.connector import failure_notices
from app.connectors.core.base.connector.failure_notices import SyncRunState
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.github.connector import GithubConnector
from app.connectors.sources.github_teams.connector import (
    GitHubSyncIncompleteError,
    GitHubTeamsConnector,
)

_LOG = logging.getLogger("gh-retry")
CID = "gh-retry-c1"
FULL, INCR = AppStatus.FULL_SYNCING.value, AppStatus.SYNCING.value


def _gp() -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"id": CID, "status": "FULL_SYNCING"})
    gp.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(4, True))
    return gp


def _owed(gp: AsyncMock) -> bool:
    return any(c.args[2].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in gp.update_node.await_args_list)


def _connector(cls, failures: list[str], *, rate_limited: bool = False, users_raise: Exception | None = None):  # noqa: ANN202
    c = cls.__new__(cls)
    c.run_state = SyncRunState()
    c.logger = _LOG
    c.record_sync_point = MagicMock()
    c.data_entities_processor = DataSourceEntitiesProcessor(_LOG, MagicMock(), MagicMock())
    c.repos = MagicMock()
    c.repos.timestamps.cancel = AsyncMock()
    c.runtime = MagicMock()
    c.runtime.refresh_token_if_needed = AsyncMock()
    c.runtime.log_rate_budget = AsyncMock()
    c.users = MagicMock()
    c.users.sync_users = AsyncMock(side_effect=users_raise)
    c.drop_authenticator_link_if_listed = AsyncMock()
    c._register_authenticated_identity = AsyncMock()
    c._require_scope_filter = MagicMock()
    c.creator_email = "a@b.c"
    c.ensure_creator_user_app_relation = AsyncMock()
    c.sync_filters = FilterCollection()
    c.projects = MagicMock()

    async def sync_all_repos() -> None:
        c.projects.failures = list(failures)
        c.data_entities_processor._note_full_sync_seen(CID, CollectionNames.RECORDS.value, "r1")
        if rate_limited:
            c.run_state.rate_limited = True

    c.projects.sync_all_repos = sync_all_repos
    c.projects.failures = []
    c.config_service, c.connector_id = MagicMock(), CID
    return c


async def _run(cls, status: str, **kw) -> dict:
    c = _connector(cls, **kw)
    gp = _gp()
    notices = {"incomplete": 0, "failed": 0}

    async def inc(*_a, **_k) -> None:
        notices["incomplete"] += 1

    async def fl(*_a, **_k) -> None:
        notices["failed"] += 1

    with patch(f"{cls.__module__}.load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection()))), \
            patch.object(failure_notices, "notify_incomplete", inc), \
            patch.object(failure_notices, "notify_sync_failed", fl), \
            patch.object(failure_notices, "note_token_accepted", MagicMock()):
        with pytest.raises(GitHubSyncIncompleteError) as ei:
            await run_sync_task(c, CID, gp, _LOG, start_status=status)
    return {
        "exc": type(ei.value).__name__,
        "owed": _owed(gp),
        "unlinked": gp.unlink_nodes_missed_by_full_sync.await_count,
        **notices,
    }


@pytest.fixture(autouse=True)
def _clean_retry_set():  # noqa: ANN202
    sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.discard(CID)
    yield
    sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.discard(CID)


@pytest.mark.parametrize("cls", [GitHubTeamsConnector, GithubConnector])
async def test_repeated_failing_full_syncs_owe_one_retry_and_unlink_nothing(cls) -> None:
    runs = [await _run(cls, FULL, failures=["org/b did not sync completely"]) for _ in range(4)]
    assert [r["owed"] for r in runs] == [True, False, True, False]
    assert all(r["unlinked"] == 0 for r in runs)
    assert all(r["incomplete"] == 1 and r["failed"] == 0 for r in runs), "one incomplete notice per run"


async def test_a_rate_limited_failing_full_sync_sends_no_notice_and_owes_one_retry() -> None:
    runs = [await _run(GitHubTeamsConnector, FULL, failures=["org/b did not sync completely"], rate_limited=True) for _ in range(3)]
    assert [r["owed"] for r in runs] == [True, False, True]
    assert all(r["incomplete"] == 0 and r["failed"] == 0 for r in runs)

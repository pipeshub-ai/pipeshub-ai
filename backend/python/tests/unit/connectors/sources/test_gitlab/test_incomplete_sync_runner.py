"""The real GitLab run_sync (team and personal) through the real run_sync_task: a full sync
that could not read part of GitLab unlinks nothing and owes one retry, not one per retry.
"""

from __future__ import annotations

import contextlib
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import AppStatus, CollectionNames
from app.connectors.core.base.connector import failure_notices
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.base.connector.failure_notices import (
    SyncIncompleteError,
    SyncRunState,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.gitlab.connector import (
    GitLabConnector,
    GitLabSyncIncompleteError,
)
from app.connectors.sources.gitlab_personal.connector import GitLabPersonalConnector

_LOG = logging.getLogger("gl-retry")
CID = "gl-retry-c1"
FULL = AppStatus.FULL_SYNCING.value


def _gp() -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"id": CID, "status": "FULL_SYNCING"})
    gp.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(4, True))
    return gp


def _owed(gp: AsyncMock) -> bool:
    return any(c.args[2].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in gp.update_node.await_args_list)


def _connector(cls, problems: list[str], *, rate_limited: bool = False):  # noqa: ANN202
    c = cls.__new__(cls)
    c.run_state = SyncRunState()
    c.logger = _LOG
    c.sync_problems = []
    c.record_sync_point = MagicMock()
    c.bring_item_keys_in_line = AsyncMock()
    c.data_entities_processor = DataSourceEntitiesProcessor(_LOG, MagicMock(), MagicMock())
    c.repos = MagicMock()
    c.repos.cancel_timestamp_backfill = AsyncMock()
    c.deletion_checks = MagicMock()
    c.runtime = MagicMock()
    c.runtime.refresh_token_if_needed = AsyncMock()
    c.users = MagicMock()
    c.users.sync_users = AsyncMock()
    c.drop_authenticator_link_if_listed = AsyncMock()
    c.authenticator_email = AsyncMock(return_value="a@b.c")
    c._read_token_account = AsyncMock()
    c._remember_token_ids = AsyncMock()
    c.removing_listed_authenticator_link_on_failure = lambda: contextlib.nullcontext()
    c._register_authenticated_identity = AsyncMock()
    c.creator_email = "a@b.c"
    c.ensure_creator_user_app_relation = AsyncMock()
    c.sync_filters = FilterCollection()
    c.projects = MagicMock()
    c.plan = list(problems)

    async def sync_all_projects() -> None:
        for p in c.plan:
            c.note_sync_problem(p)
        c.data_entities_processor._note_full_sync_seen(CID, CollectionNames.RECORDS.value, "r1")
        if rate_limited:
            c.run_state.rate_limited = True

    c.projects.sync_all_projects = sync_all_projects
    c.config_service, c.connector_id = MagicMock(), CID
    return c


async def _run(cls, status: str, *, connector=None, problems=None, raises: bool = True, **kw) -> dict:
    """Runs ``run_sync_task`` once. ``connector`` reuses an instance (as the connector cache does) with this
    run's ``problems``; ``raises=False`` is a run that must finish without an error."""
    c = connector if connector is not None else _connector(cls, problems or [], **kw)
    if connector is not None:
        c.plan = list(problems or [])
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
        if raises:
            with pytest.raises(GitLabSyncIncompleteError):
                await run_sync_task(c, CID, gp, _LOG, start_status=status)
        else:
            await run_sync_task(c, CID, gp, _LOG, start_status=status)
    return {
        "coverage_complete": c.full_sync_coverage().complete,
        "owed": _owed(gp),
        "unlinked": gp.unlink_nodes_missed_by_full_sync.await_count,
        **notices,
    }


@pytest.fixture(autouse=True)
def _clean_retry_set():  # noqa: ANN202
    sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.discard(CID)
    yield
    sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.discard(CID)


def test_the_incomplete_error_is_the_notice_class_and_the_runner_class() -> None:
    assert issubclass(GitLabSyncIncompleteError, SyncIncompleteError)
    assert issubclass(GitLabSyncIncompleteError, IncompleteSyncError)


@pytest.mark.parametrize("cls", [GitLabConnector, GitLabPersonalConnector])
async def test_repeated_failing_full_syncs_owe_one_retry_and_unlink_nothing(cls) -> None:
    runs = [await _run(cls, FULL, problems=["listing issues of g/p: boom"]) for _ in range(4)]
    assert [r["owed"] for r in runs] == [True, False, True, False]
    assert all(r["unlinked"] == 0 for r in runs)
    assert all(r["incomplete"] == 1 and r["failed"] == 0 for r in runs), "one incomplete notice per run"


async def test_a_rate_limited_failing_full_sync_sends_no_notice_and_owes_one_retry() -> None:
    runs = [await _run(GitLabConnector, FULL, problems=["listing issues of g/p: 429"], rate_limited=True) for _ in range(3)]
    assert [r["owed"] for r in runs] == [True, False, True]
    assert all(r["incomplete"] == 0 and r["failed"] == 0 for r in runs)


@pytest.mark.parametrize("cls", [GitLabConnector, GitLabPersonalConnector])
async def test_a_clean_full_sync_unlinks_once_and_owes_nothing(cls) -> None:
    """Guards the harness: "a failed run unlinked nothing" means something only if a clean run unlinks."""
    r = await _run(cls, FULL, raises=False)
    assert (r["unlinked"], r["owed"], r["incomplete"], r["failed"]) == (1, False, 0, 0)


@pytest.mark.parametrize("cls", [GitLabConnector, GitLabPersonalConnector])
async def test_a_failed_full_sync_unlinks_nothing_and_a_clean_one_between_two_resets_the_retry(cls) -> None:
    c = _connector(cls, [])  # one instance for all three runs
    r1 = await _run(cls, FULL, connector=c, problems=["boom"])
    r2 = await _run(cls, FULL, connector=c, problems=[], raises=False)
    r3 = await _run(cls, FULL, connector=c, problems=["boom"])
    # The unlink count is asserted first: coverage left "complete" would unlink what the run did not read.
    assert [r1["unlinked"], r2["unlinked"], r3["unlinked"]] == [0, 1, 0]
    assert [r1["owed"], r2["owed"], r3["owed"]] == [True, False, True]
    assert [r1["coverage_complete"], r2["coverage_complete"], r3["coverage_complete"]] == [False, True, False]


@pytest.mark.parametrize("cls", [GitLabConnector, GitLabPersonalConnector])
async def test_many_problems_send_one_notice_and_unlink_nothing(cls) -> None:
    r = await _run(cls, FULL, problems=[f"p{i}" for i in range(500)])
    assert (r["unlinked"], r["incomplete"], r["failed"], r["owed"], r["coverage_complete"]) == (0, 1, 0, True, False)


@pytest.mark.parametrize("cls", [GitLabConnector, GitLabPersonalConnector])
async def test_the_owed_flag_picks_full_then_full_then_incremental_and_each_failure_sends_one_notice(cls) -> None:
    """The next run is full only while the last one left a full sync owed, as the finalizer re-issues it."""
    c = _connector(cls, [])
    status, runs = FULL, []
    for _ in range(3):
        r = await _run(cls, status, connector=c, problems=["listing issues of g/p: boom"])
        runs.append((status, r))
        status = FULL if r["owed"] else AppStatus.SYNCING.value
    assert [s for s, _ in runs] == [FULL, FULL, AppStatus.SYNCING.value]
    assert [r["owed"] for _, r in runs] == [True, False, False]
    assert all(r["unlinked"] == 0 for _, r in runs)
    assert all(r["incomplete"] == 1 and r["failed"] == 0 for _, r in runs), "one incomplete notice per run, incremental too"

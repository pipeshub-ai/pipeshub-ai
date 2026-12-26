"""Fixtures for the GitLab connector behaviour tests.

A real ``GitLabConnector`` is built and initialised through its production
path (config lookup, ``GitLabClient.build_from_services``, python-gitlab,
``GitLabDataSource``). The only substitutions are the network, answered by
``FakeGitLab``, and our own stores (records, checkpoints, etcd config and the
token refresh service).
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from gitlab_server_fake import BASE_URL, FakeGitLab
from gitlab_store_fakes import (
    FakeCheckpointStore,
    FakeConfigService,
    FakeDataStore,
    FakeRecordsDb,
    FakeTokenRefresher,
)
from gitlab_world import CONFIG_PATH, CONNECTOR_ID

import app.connectors.sources.gitlab.leavers as leavers_module
import app.connectors.sources.gitlab.repos as repos_module
import app.connectors.sources.gitlab.runtime as runtime_module
import app.connectors.sources.gitlab.users as users_module
import app.ee.permission_sync.gitlab as permission_sync_module
import app.sources.client.gitlab.gitlab as gitlab_client_module
from app.connectors.core.base.token_service.startup_service import startup_service
from app.connectors.core.sync.run_context import reset_run_sync_id, set_run_sync_id
from app.connectors.sources.gitlab.connector import (
    GitLabConnector,
    GitLabSyncIncompleteError,
)
from app.services.notification.types import NotificationOutcome

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator



class _RecordingAsyncio:
    """``asyncio`` for the repos module, with backoff sleeps recorded instead of waited out."""

    def __init__(self, slept: list[float]) -> None:
        self._slept = slept

    async def sleep(self, delay: float, *_: object) -> None:
        self._slept.append(delay)

    def __getattr__(self, name: str) -> object:
        return getattr(asyncio, name)


class Clock:
    """Epoch milliseconds for the member reads and their absence record. Each sync starts ten minutes after the last,
    as scheduled runs do, so two runs' reads never overlap unless a test says so."""

    RUN_GAP_MS = 10 * 60_000

    def __init__(self) -> None:
        self.now = int(time.time() * 1000)

    def __call__(self) -> int:
        self.now += 1
        return self.now

    def advance(self, ms: int) -> None:
        self.now += ms


class GitLabHarness:
    def __init__(self, server: FakeGitLab, db: FakeRecordsDb, checkpoints: FakeCheckpointStore,
                 clock: Clock | None = None) -> None:
        self.server = server
        self.clock = clock or Clock()
        self.db = db
        self.checkpoints = checkpoints
        self.config = FakeConfigService({CONFIG_PATH: {
            "auth": {"authType": "OAUTH", "instanceUrl": BASE_URL},
            "credentials": {"access_token": "token-1", "refresh_token": "refresh-0"},
        }})
        self.connectors: list[GitLabConnector] = []

    @property
    def stored(self) -> dict[str, Any]:
        return self.config.configs[CONFIG_PATH]

    def use_personal_access_token(self, token: str = "token-1") -> None:
        self.stored["auth"] = {"authType": "API_TOKEN", "token": token, "instanceUrl": BASE_URL}
        self.stored.pop("credentials", None)

    def set_sync_filter(self, key: str, operator: str, value: object, filter_type: str = "multiselect") -> None:
        values = self.stored.setdefault("filters", {}).setdefault("sync", {}).setdefault("values", {})
        values[key] = {"operator": operator, "type": filter_type, "value": value}

    def set_indexing_filter(self, key: str, enabled: bool) -> None:
        values = self.stored.setdefault("filters", {}).setdefault("indexing", {}).setdefault("values", {})
        values[key] = {"operator": "is", "type": "boolean", "value": enabled}

    async def connector(self, *, created_by: str = "creator-1") -> GitLabConnector:
        connector = GitLabConnector(
            logging.getLogger("gitlab-behaviour"), self.db, FakeDataStore(self.db),
            self.config, CONNECTOR_ID, "team", created_by,
        )
        connector.record_sync_point = self.checkpoints
        self.connectors.append(connector)
        assert await connector.init(), "connector failed to initialise against the fake GitLab"
        connector.data_source._http_client = httpx.AsyncClient(
            transport=self.server.httpx_transport(), follow_redirects=True,
        )
        return connector

    async def sync(self, connector: GitLabConnector | None = None) -> GitLabConnector:
        connector = connector or await self.connector()
        self.clock.advance(Clock.RUN_GAP_MS)
        await connector.run_sync()
        task = connector._code_file_timestamp_backfill_task
        if task is not None:
            await task
        return connector

    async def sync_incomplete(self, connector: GitLabConnector | None = None) -> GitLabConnector:
        """A sync that could not read part of GitLab: it does the rest, then reports failure."""
        connector = connector or await self.connector()
        self.clock.advance(Clock.RUN_GAP_MS)
        with pytest.raises(GitLabSyncIncompleteError):
            await connector.run_sync()
        task = connector._code_file_timestamp_backfill_task
        if task is not None:
            await task
        return connector

    async def close(self) -> None:
        for connector in self.connectors:
            await connector.cleanup()


@pytest.fixture
def gitlab() -> FakeGitLab:
    return FakeGitLab()


@pytest.fixture
def db() -> FakeRecordsDb:
    return FakeRecordsDb()


@pytest.fixture
def checkpoints() -> FakeCheckpointStore:
    return FakeCheckpointStore()


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """The owner's notices every connector of the test sent."""
    sent: list[dict] = []

    async def notify(self, **kwargs) -> None:
        sent.append(kwargs)

    async def notify_and_wait(self, **kwargs) -> NotificationOutcome:
        sent.append(kwargs)
        return NotificationOutcome.SENT

    monkeypatch.setattr(GitLabConnector, "notify", notify)
    monkeypatch.setattr(GitLabConnector, "notify_and_wait", notify_and_wait)
    return sent


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    for module in (users_module, leavers_module, permission_sync_module):
        monkeypatch.setattr(module, "get_epoch_timestamp_in_ms", clock)
    return clock


@pytest.fixture
async def harness(gitlab: FakeGitLab, db: FakeRecordsDb, checkpoints: FakeCheckpointStore,
                  clock: Clock) -> AsyncIterator[GitLabHarness]:
    h = GitLabHarness(gitlab, db, checkpoints, clock)
    yield h
    await h.close()


@pytest.fixture(autouse=True)
def fake_network(monkeypatch: pytest.MonkeyPatch, gitlab: FakeGitLab) -> None:
    """Every ``requests`` session python-gitlab is given talks to the fake GitLab."""
    real_secure_session = gitlab_client_module._secure_session

    def secure_session(logger: logging.Logger | None = None, *, allow_private: bool | None = None):  # noqa: ANN202
        session = real_secure_session(logger, allow_private=allow_private)
        session.mount("https://", gitlab.requests_adapter())
        session.mount("http://", gitlab.requests_adapter())
        return session

    monkeypatch.setattr(gitlab_client_module, "_secure_session", secure_session)


@pytest.fixture(autouse=True)
def git_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake GitLab serves REST and GraphQL only: file dates take the per-file path (git off), as these behaviours describe."""
    monkeypatch.setenv("GITLAB_GIT_MODE", "api")


@pytest.fixture(autouse=True)
def sdk_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """python-gitlab's rate-limit and retry waits, recorded instead of slept."""
    import gitlab.utils as gitlab_utils

    slept: list[float] = []
    monkeypatch.setattr(gitlab_utils, "time", SimpleNamespace(sleep=slept.append, time=time.time))
    return slept


class _RateWaitClock:
    """``asyncio`` and ``time`` for the runtime module: a rate-limit wait is recorded and moves a fake
    monotonic clock by its length, so the connector's hold on new calls ends as it would have."""

    def __init__(self) -> None:
        self.waits: list[float] = []
        self.now = 1_000.0

    async def sleep(self, delay: float, *_: object) -> None:
        self.waits.append(delay)
        self.now += delay

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name: str) -> object:
        return getattr(asyncio, name)


@pytest.fixture(autouse=True)
def rate_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The runtime's rate-limit waits (on the event loop, not in python-gitlab), recorded instead of waited out."""
    clock = _RateWaitClock()
    monkeypatch.setattr(runtime_module, "asyncio", clock)
    monkeypatch.setattr(runtime_module, "time", SimpleNamespace(monotonic=clock.monotonic, time=time.time))
    return clock.waits


@pytest.fixture
def sync_run() -> Iterator[None]:
    """Run inside a sync run's id, as ``sync_runner`` binds it in production: a rate limit is waited out longer."""
    token = set_run_sync_id("behaviour-run")
    try:
        yield
    finally:
        reset_run_sync_id(token)


@pytest.fixture(autouse=True)
def repo_backoff(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(repos_module, "asyncio", _RecordingAsyncio(slept))
    return slept


@pytest.fixture(autouse=True)
def token_refresher(monkeypatch: pytest.MonkeyPatch, gitlab: FakeGitLab, harness: GitLabHarness) -> FakeTokenRefresher:
    refresher = FakeTokenRefresher(harness.config, CONFIG_PATH, gitlab, new_token="token-2")
    monkeypatch.setattr(startup_service, "_token_refresh_service", refresher)
    return refresher


@pytest.fixture(autouse=True)
def no_deletion_check_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deletion check's own pace (a second or so on gitlab.com) is real time the fake GitLab does not need."""
    from app.connectors.sources.gitlab import deleted_work_items as deletions

    monkeypatch.setattr(deletions, "DELETION_PACE_GITLAB_COM_S", 0.0)
    monkeypatch.setattr(deletions, "DELETION_PACE_OTHER_S", 0.0)
    deletions._PACERS.clear()


@pytest.fixture
def deletion_clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The deletion check's wall clock, moved forward by ``advance(seconds)``: a 404 removes an item only when a second
    one comes at least 15 minutes after it, and these syncs run back to back."""
    from app.connectors.sources.gitlab import deleted_work_items as deletions

    clock = SimpleNamespace(offset_ms=0)
    clock.advance = lambda seconds: setattr(clock, "offset_ms", clock.offset_ms + int(seconds * 1000))
    monkeypatch.setattr(deletions.SYSTEM_CLOCK, "now_ms", lambda: int(time.time() * 1000) + clock.offset_ms)
    return clock


@pytest.fixture(autouse=True)
def _api_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """These suites test the API path; the git path has its own (``test_git_sync_gitlab.py`` and the git glsim tests)."""
    monkeypatch.setenv("GITLAB_GIT_MODE", "api")

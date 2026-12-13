"""A GitLab sync waits out a rate limit and completes, and a walk cut short resumes where it stopped.

The HTTP is mocked at the transport, so the real data source, runtime and walk run: GraphQL through an
``httpx.MockTransport``, REST through python-gitlab over a scripted ``requests`` adapter. Waits go to a fake
clock: nothing here sleeps for real.
"""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import gitlab.utils
import httpx
import pytest
import requests
from fastapi import HTTPException
from gitlab.exceptions import GitlabListError
from requests.structures import CaseInsensitiveDict

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    reset_run_stats,
    reset_run_sync_id,
    set_run_sync_id,
)
from app.connectors.sources.gitlab.repos import ReposSync
from app.connectors.sources.gitlab.runtime import RuntimeHelper
from app.modules.parsers.code_parser.gitattributes import LinguistExclusions
from app.sources.client.gitlab import gitlab as gitlab_client
from app.sources.client.gitlab.gitlab import (
    GitLabClient,
    GitLabClientViaToken,
    GitLabResponse,
    read_rate_limit_headers,
)
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource

from .conftest import make_mock_connector

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.anyio

_PROJECT_ID = 42
_PROJECT_PATH = "acme/big-repo"
_HEAD = "a" * 40
_NEW_HEAD = "b" * 40


# ---------------------------------------------------------------------------
# Time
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


@pytest.fixture()
def in_sync_run() -> Iterator[SyncRunStats]:
    """Inside a sync run, as ``sync_runner`` binds it, with the run's tally."""
    stats = SyncRunStats()
    run_token = set_run_sync_id("run-1")
    stats_token = bind_run_stats(stats)
    try:
        yield stats
    finally:
        reset_run_stats(stats_token)
        reset_run_sync_id(run_token)


def _runtime(c: MagicMock, fake_time: FakeTime) -> RuntimeHelper:
    runtime = RuntimeHelper(c)
    runtime._monotonic = fake_time.monotonic
    c.runtime = runtime
    return runtime


# ---------------------------------------------------------------------------
# GraphQL: the repository walk
# ---------------------------------------------------------------------------

_PAGES: dict[str, tuple[list[str], str | None]] = {
    # cursor -> (blob paths on the page, next cursor)
    "": (["a.py", "b.py"], "c1"),
    "c1": (["c.py", "d.py"], "c2"),
    "c2": (["e.py"], None),
}
_ALL_FILES = ["a.py", "b.py", "c.py", "d.py", "e.py"]


class TreeServer:
    """GitLab's ``/api/graphql`` for one project tree, refusing chosen pages first."""

    def __init__(self, refusals: dict[str, list[dict[str, str]]] | None = None, status: int = 429) -> None:
        self.refusals = {k: list(v) for k, v in (refusals or {}).items()}
        self.status = status
        self.requests: list[tuple[str, str]] = []   # (afterCursor, branch) of every request

    def handle(self, request: httpx.Request) -> httpx.Response:
        variables = json.loads(request.content)["variables"]
        cursor, ref = variables["afterCursor"], variables["branch"]
        self.requests.append((cursor, ref))
        pending = self.refusals.get(cursor)
        if pending:
            return httpx.Response(self.status, headers=pending.pop(0), json={"message": "Retry later"})
        paths, nxt = _PAGES[cursor]
        blobs = [{
            "name": p, "path": p, "sha": f"sha-{p}", "type": "blob",
            "webPath": f"/{_PROJECT_PATH}/-/blob/{ref}/{p}", "webUrl": f"https://gitlab.com/{_PROJECT_PATH}/-/blob/{ref}/{p}",
        } for p in paths]
        body = {"data": {"project": {"repository": {"paginatedTree": {
            "nodes": [{"trees": {"nodes": []}, "blobs": {"nodes": blobs}}],
            "pageInfo": {"hasNextPage": nxt is not None, "endCursor": nxt or ""},
        }}}}}
        return httpx.Response(200, json=body, headers={"RateLimit-Remaining": "1000", "RateLimit-Reset": "0"})


class SyncPoints:
    """The sync-point store: a write merges its fields into the stored point, as every graph store does."""

    def __init__(self) -> None:
        self.points: dict[str, dict[str, Any]] = {}

    async def read_sync_point(self, key: str) -> dict[str, Any]:
        return dict(self.points.get(key, {}))

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self.points.setdefault(key, {}).update(data)

    def only(self) -> dict[str, Any]:
        (point,) = self.points.values()
        return point


class World:
    """One connector over a mocked GitLab: real data source, runtime and walk; records and checkpoints stubbed."""

    def __init__(self, server: TreeServer, fake_time: FakeTime, points: SyncPoints | None = None,
                 head: str = _HEAD) -> None:
        c = make_mock_connector()
        c.record_sync_point = points or SyncPoints()
        ds = GitLabDataSource(MagicMock())
        ds.token = "token"
        ds._http_client = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
        ds.get_branch = MagicMock(return_value=GitLabResponse(success=True, data={"commit": {"id": head}}))
        c.data_source = ds
        c.note_sync_problem = MagicMock()
        _runtime(c, fake_time)
        repos = ReposSync(c)
        self.written: list[str] = []

        async def build(blobs: list[dict], *_a: object, **_k: object) -> bool:
            self.written.extend(b["path"] for b in blobs)
            return True

        repos.build_code_file_records = AsyncMock(side_effect=build)
        repos._persist_folder_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)
        repos._keep_stored_code = AsyncMock()
        repos._load_linguist_exclusions = AsyncMock(return_value=LinguistExclusions())
        repos._record_synced_commit = AsyncMock()
        repos._sync_repo_incremental = AsyncMock(return_value=True)
        self.c, self.repos, self.points = c, repos, c.record_sync_point

    async def sync(self) -> None:
        try:
            await self.repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        finally:
            self.c.runtime.shutdown()
            await self.c.data_source.aclose()


def _waits_near(waits: list[float], *asked: float) -> bool:
    """The waits are what GitLab asked for, plus the 1-2 s the runtime adds, in order."""
    return len(waits) == len(asked) and all(a + 1.0 <= w <= a + 2.0 for w, a in zip(waits, asked, strict=True))


class TestTheWalkWaitsOutTheLimit:
    async def test_a_page_refused_three_times_is_waited_out_and_the_walk_completes(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        """The live failure: page 2 got 429 three times (Retry-After 49, 60, 60) and the walk gave up after its
        third attempt, so the sync failed every run."""
        server = TreeServer({"c1": [{"Retry-After": "49"}, {"Retry-After": "60"}, {"Retry-After": "60"}]})
        world = World(server, fake_time)

        await world.sync()

        assert world.written == _ALL_FILES
        assert [cursor for cursor, _ in server.requests] == ["", "c1", "c1", "c1", "c1", "c2"]
        assert _waits_near(fake_time.waits, 49, 60, 60)
        world.c.note_sync_problem.assert_not_called()
        assert world.c.run_state.rate_limited is False
        assert world.points.only()["last_commit_sha"] == _HEAD
        world.repos._remove_unwalked.assert_awaited_once()
        assert in_sync_run.backoff_wait_s == pytest.approx(sum(fake_time.waits))

    async def test_a_forty_minute_retry_after_is_waited_out_inside_a_sync_run(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        """gitlab.com asked for Retry-After 2452 s; a 60 s cap only spends the attempts on refusals."""
        server = TreeServer({"c1": [{"Retry-After": "2452"}]})
        world = World(server, fake_time)

        await world.sync()

        assert world.written == _ALL_FILES
        assert _waits_near(fake_time.waits, 2452)
        world.c.note_sync_problem.assert_not_called()

    async def test_without_retry_after_the_wait_runs_to_ratelimit_reset(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(gitlab_client, "time", SimpleNamespace(time=lambda: 5_000.0), raising=False)
        server = TreeServer({"c1": [{"RateLimit-Reset": "5300", "RateLimit-Remaining": "0"}]})
        world = World(server, fake_time)

        await world.sync()

        assert world.written == _ALL_FILES
        assert _waits_near(fake_time.waits, 300)

    async def test_a_403_that_names_a_rate_limit_is_waited_out_too(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        server = TreeServer({"c1": [{"Retry-After": "30"}]}, status=403)
        world = World(server, fake_time)

        await world.sync()

        assert world.written == _ALL_FILES
        assert _waits_near(fake_time.waits, 30)


class TestARunCutShortResumes:
    async def test_the_next_run_resumes_from_the_page_the_limit_stopped(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        points = SyncPoints()
        first = World(TreeServer({"c1": [{"Retry-After": "5000"}]}), fake_time, points)

        await first.sync()

        # Longer than a sync run waits: the run stops with what it wrote, and its place.
        assert first.written == ["a.py", "b.py"]
        first.c.note_sync_problem.assert_called_once()
        assert first.c.run_state.rate_limited is True
        place = points.only()
        assert place["walk_cursor"] == "c1" and place["walk_sha"] == _HEAD
        assert "last_commit_sha" not in place

        server = TreeServer()
        second = World(server, fake_time, points)
        await second.sync()

        # The walk reads on at the commit it started on, from the page it reached.
        assert server.requests == [("c1", _HEAD), ("c2", _HEAD)]
        assert second.written == ["c.py", "d.py", "e.py"]
        second.c.note_sync_problem.assert_not_called()
        # The first run's files are kept, not removed as unwalked.
        second.repos._keep_stored_code.assert_awaited_once()
        second.repos._remove_unwalked.assert_not_awaited()
        done = points.only()
        assert done["last_commit_sha"] == _HEAD
        assert done["walk_cursor"] is None and done["walk_sha"] is None

    async def test_a_resumed_walk_catches_up_with_commits_pushed_since(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        points = SyncPoints()
        await World(TreeServer({"c1": [{"Retry-After": "5000"}]}), fake_time, points).sync()
        assert points.only()["walk_cursor"] == "c1"

        server = TreeServer()
        second = World(server, fake_time, points, head=_NEW_HEAD)
        await second.sync()

        # Read on at the commit the walk started on, then compare up to the new head.
        assert server.requests == [("c1", _HEAD), ("c2", _HEAD)]
        second.repos._sync_repo_incremental.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH, _HEAD, _NEW_HEAD)
        assert points.only()["last_commit_sha"] == _NEW_HEAD
        second.c.note_sync_problem.assert_not_called()

    async def test_a_place_the_tree_no_longer_answers_is_forgotten(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        points = SyncPoints()
        await World(TreeServer({"c1": [{"Retry-After": "5000"}]}), fake_time, points).sync()
        assert points.only()["walk_cursor"] == "c1"

        class Refusing(TreeServer):
            def handle(self, request: httpx.Request) -> httpx.Response:
                self.requests.append(("?", "?"))
                return httpx.Response(200, json={"errors": [{"message": "invalid cursor"}]})

        await World(Refusing(), fake_time, points).sync()
        assert points.only()["walk_cursor"] is None

        server = TreeServer()
        await World(server, fake_time, points).sync()
        assert server.requests[0] == ("", "HEAD")

    async def test_a_walk_after_a_finished_sync_keeps_no_place(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        """Only a first walk resumes: after a finished sync a walk owes the removal of what it does not meet,
        which only a whole walk in one run can tell."""
        points = SyncPoints()
        world = World(TreeServer({"c1": [{"Retry-After": "5000"}]}), fake_time, points)
        key = generate_record_sync_point_key(Connectors.GITLAB.value, f"{_PROJECT_ID}-code-repository", "")
        await points.update_sync_point(key, {
            "last_commit_sha": "c" * 40, "project_path": "acme/old-name", "branch": "main",
        })

        await world.sync()

        assert world.points.only().get("walk_cursor") is None


# ---------------------------------------------------------------------------
# Runtime: every call
# ---------------------------------------------------------------------------


class TestEveryCallWaits:
    async def test_outside_a_sync_run_a_long_limit_is_answered_at_once_with_its_wait(self, fake_time: FakeTime) -> None:
        """A stream has someone waiting on it: the 429 goes back with the wait GitLab asked for."""
        c = make_mock_connector()
        runtime = _runtime(c, fake_time)
        limited = GitLabResponse(success=False, error="429", status_code=429, retry_after=2452.0)
        op = AsyncMock(return_value=limited)

        response = await runtime.ds_call_async(op)

        assert response.status_code == 429 and response.retry_after == 2452.0
        assert op.await_count == 1 and fake_time.waits == []

    async def test_a_limit_longer_than_a_sync_run_waits_marks_the_run(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        c = make_mock_connector()
        runtime = _runtime(c, fake_time)
        op = AsyncMock(return_value=GitLabResponse(success=False, error="429", status_code=429, retry_after=5000.0))

        response = await runtime.ds_call_async(op)

        assert response.status_code == 429 and op.await_count == 1
        assert c.run_state.rate_limited is True

    async def test_a_nearly_spent_window_holds_the_next_call_until_it_resets(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        c = make_mock_connector()
        runtime = _runtime(c, fake_time)
        low = GitLabResponse(success=True, data=b"{}", rate_limit_remaining=3, rate_limit_reset_in=30.0)
        sent_at: list[float] = []

        async def op() -> GitLabResponse:
            sent_at.append(fake_time.now)
            return low

        await runtime.ds_call_async(op)
        await runtime.ds_call_async(op)

        assert sent_at[1] - sent_at[0] == pytest.approx(31.0)

    async def test_a_call_under_a_policy_is_sent_once_and_not_held(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        """The deleted-item check paces and waits itself: the runtime leaves its calls alone."""
        from app.connectors.sources.gitlab.runtime import CallPolicy, call_policy

        c = make_mock_connector()
        runtime = _runtime(c, fake_time)
        runtime.hold_calls(100.0)
        op = AsyncMock(return_value=GitLabResponse(success=False, error="429", status_code=429, retry_after=5.0))

        with call_policy(CallPolicy(60.0, lambda: None)):
            response = await runtime.ds_call_async(op)

        assert response.status_code == 429 and op.await_count == 1 and fake_time.waits == []


# ---------------------------------------------------------------------------
# REST: python-gitlab over a scripted transport
# ---------------------------------------------------------------------------


class ScriptedGitLab(requests.adapters.BaseAdapter):
    """Answers each request with the next scripted (status, headers, body), the last one from then on."""

    def __init__(self, answers: list[tuple[int, dict[str, str], Any]]) -> None:
        super().__init__()
        self.answers = list(answers)
        self.urls: list[str] = []

    def send(self, request: requests.PreparedRequest, **_kwargs: Any) -> requests.Response:  # noqa: ANN401
        self.urls.append(str(request.url))
        # The last answer repeats: a limit that is still on keeps refusing.
        status, headers, body = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        response = requests.Response()
        response.status_code = status
        response.headers = CaseInsensitiveDict({"Content-Type": "application/json", **headers})
        response._content = json.dumps(body).encode()
        response.url = str(request.url)
        response.request = request
        response.encoding = "utf-8"
        return response

    def close(self) -> None:
        pass


@pytest.fixture()
def in_thread_rate_limit_retries(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """python-gitlab's own 429 retries, each a ``time.sleep`` in the worker thread: counted, and made instant."""
    retried: list[int] = []
    original = gitlab.utils.Retry.handle_retry_on_status

    def counted(self: gitlab.utils.Retry, status_code: int | None, headers: Any = None, reason: str = "") -> bool:  # noqa: ANN401
        if status_code == 429 and self.obey_rate_limit:
            if self.max_retries != -1 and self.cur_retries >= self.max_retries:
                return False
            retried.append(status_code)
            self.cur_retries += 1
            return True
        return original(self, status_code, headers, reason)

    monkeypatch.setattr(gitlab.utils.Retry, "handle_retry_on_status", counted)
    return retried


def _rest_world(answers: list[tuple[int, dict[str, str], Any]], fake_time: FakeTime) -> tuple[MagicMock, ScriptedGitLab]:
    client = GitLabClientViaToken("token", "https://gitlab.com", 30, retry_transient_errors=True, obey_rate_limit=False)
    client.create_client()
    transport = ScriptedGitLab(answers)
    client.get_sdk().session.mount("https://gitlab.com/", transport)
    c = make_mock_connector()
    c.data_source = GitLabDataSource(GitLabClient(client))
    c.external_client = None
    _runtime(c, fake_time)
    return c, transport


_FILE = {"file_name": "a.py", "file_path": "src/a.py", "encoding": "base64",
         "content": base64.b64encode(b"print(1)\n").decode(), "ref": "HEAD", "blob_id": "x", "size": 9}


class TestRestCalls:
    async def test_a_rest_429_is_waited_out_off_the_worker_thread(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats, in_thread_rate_limit_retries: list[int],
    ) -> None:
        """Before: python-gitlab slept each 429 out in the worker (capped to 60 s, up to ten times), so a
        40-minute limit was retried while still on and the op ran past its 300 s budget while the thread slept on."""
        c, transport = _rest_world([
            (429, {"Retry-After": "2452", "RateLimit-Remaining": "0"}, {"message": "Retry later"}),
            (200, {"RateLimit-Remaining": "1999"}, _FILE),
        ], fake_time)

        try:
            response = await c.runtime.ds_call(c.data_source.get_file_content, project_id=7, file_path="src/a.py")
        finally:
            c.runtime.shutdown()

        assert response.success is True
        assert base64.b64decode(response.data.content) == b"print(1)\n"
        assert in_thread_rate_limit_retries == []             # not slept out inside the worker thread
        assert len(transport.urls) == 2
        assert _waits_near(fake_time.waits, 2452)

    async def test_a_stream_gets_the_429_with_the_wait_gitlab_asked_for(
        self, fake_time: FakeTime, in_thread_rate_limit_retries: list[int],
    ) -> None:
        """Outside a sync run the indexer gets a 429 with Retry-After and holds the connector's records until then,
        instead of a 504 after a 300 s budget."""
        c, _transport = _rest_world([
            (429, {"Retry-After": "2452"}, {"message": "Retry later"}),
        ], fake_time)
        repos = ReposSync(c)
        record = MagicMock(weburl=f"https://gitlab.com/{_PROJECT_PATH}/-/blob/HEAD/src/a.py",
                           file_path="src/a.py", external_record_group_id="7-code-repository", commit_sha=None)

        try:
            with pytest.raises(HTTPException) as raised:
                async for _ in repos._fetch_code_file_content(record):
                    pass
        finally:
            c.runtime.shutdown()

        assert raised.value.status_code == 429
        assert raised.value.headers["Retry-After"] == "2452"
        assert fake_time.waits == []

    async def test_a_listing_refused_part_way_reads_on_from_the_same_page(
        self, fake_time: FakeTime, in_sync_run: SyncRunStats,
    ) -> None:
        c = make_mock_connector()
        runtime = _runtime(c, fake_time)

        class Pages:
            """python-gitlab's list: a page that failed is asked for again by the next ``next()``."""

            def __init__(self) -> None:
                self.items = list(range(5))
                self.refused = False

            def __iter__(self) -> Pages:
                return self

            def __next__(self) -> int:
                if len(self.items) == 2 and not self.refused:
                    self.refused = True
                    raise GitlabListError("429 Too Many Requests", response_code=429)
                if not self.items:
                    raise StopIteration
                return self.items.pop(0)

        runtime.ds_call = AsyncMock(return_value=GitLabResponse(success=True, data=Pages()))

        try:
            result = await runtime.paged_list(MagicMock(), progress_label="members", progress_every=2)
        finally:
            runtime.shutdown()

        assert result.success is True and result.data == [0, 1, 2, 3, 4]
        assert _waits_near(fake_time.waits, 60)   # no header: a minute
        assert c.run_state.rate_limited is False


class TestReadingTheHeaders:
    def test_retry_after_wins(self) -> None:
        signal = read_rate_limit_headers(429, {"Retry-After": "49", "RateLimit-Reset": "1300"}, now=1000.0)
        assert signal.wait == 49.0 and signal.reset_in == 300.0

    def test_ratelimit_reset_when_there_is_no_retry_after(self) -> None:
        assert read_rate_limit_headers(429, {"RateLimit-Reset": "1300"}, now=1000.0).wait == 300.0

    def test_a_plain_403_is_not_a_rate_limit(self) -> None:
        assert read_rate_limit_headers(403, {}, now=1000.0).wait is None
        assert read_rate_limit_headers(403, {"RateLimit-Remaining": "0", "RateLimit-Reset": "1010"}, now=1000.0).wait == 10.0

    def test_a_success_carries_the_remaining_calls(self) -> None:
        signal = read_rate_limit_headers(200, {"RateLimit-Remaining": "7", "RateLimit-Reset": "1030"}, now=1000.0)
        assert signal.wait is None and signal.remaining == 7 and signal.reset_in == 30.0


class TestARateLimitIsAGap:
    def test_a_403_rate_limit_is_a_part_left_unread_not_a_refusal(self) -> None:
        """A plain 403 means not allowed (an answer); a 403 that names a rate limit left that part unread."""
        from app.connectors.sources.gitlab.connector import GitLabConnector

        c = make_mock_connector()
        GitLabConnector.note_failed_read(c, "issues of project 7", GitLabResponse(
            success=False, error="403 Forbidden", status_code=403, retry_after=30.0))
        c.note_sync_problem.assert_called_once()
        assert c.run_state.rate_limited is True

        c = make_mock_connector()
        GitLabConnector.note_failed_read(c, "issues of project 7", GitLabResponse(
            success=False, error="403 Forbidden", status_code=403))
        c.note_sync_problem.assert_not_called()

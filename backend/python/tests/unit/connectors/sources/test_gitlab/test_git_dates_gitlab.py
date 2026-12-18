"""File dates of a GitLab project from its own history (``gitlab/git_dates.py``) and the backfill that uses it.

The walk over real git and the git host is in ``tests/integration/gitlab_simulated/test_gitlab_sim_git_dates*.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.content_cache.types import Budget, RepoKey
from app.connectors.sources.github_teams.git_history import CommitHistory
from app.connectors.sources.gitlab.git_dates import (
    CallBudget,
    DatesHost,
    GitLabCommitHistory,
    GitLabDates,
    UndatedBackoff,
    action_for,
    fold_dates,
    utf8_to_stored,
)
from app.connectors.sources.gitlab.repos import ReposSync
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource
from harness_core.repos import git_cli
from tests.unit.connectors.sources.test_gitlab.conftest import make_mock_connector

if TYPE_CHECKING:
    from pathlib import Path

KEY = RepoKey("org", "conn", "7")
SHA = "a" * 40


def _history(tmp_path: Path) -> GitLabCommitHistory:
    return GitLabCommitHistory(SimpleNamespace(git_bin="git", cache_root=tmp_path))  # type: ignore[arg-type]


def _budget(disk: int = 10 * 1024**3, mem: int = 2 * 1024**3) -> Budget:
    return Budget(disk_bytes=disk, mem_anon_bytes=mem, mem_cache_bytes=0, inodes=1000)


# -- T4: admission ------------------------------------------------------------------------------------------------------
def test_history_admission(tmp_path: Path) -> None:
    h = _history(tmp_path)
    budget = _budget()
    # a size from ``statistics.repository_size`` is in bytes; the shared code counts KB
    h.note_size(KEY, 5 * 1024 * 1024)
    assert h._size_kb(None, KEY, budget) == 5120.0 and KEY not in h.capped
    # no size: the first fetch is admitted, priced inside the disk and memory budget, and noted as capped
    for unknown in (None, 0, -5, True):
        h.note_size(KEY, unknown)  # type: ignore[arg-type]
        size = h._size_kb(None, KEY, budget)
        assert size is not None and size >= 1.0
        assert size * 338.0 <= budget.disk_bytes, "admitted: the fetch's price is inside the disk budget"
        assert size * 338.0 <= budget.mem_anon_bytes + budget.mem_committed
        assert KEY in h.capped
    # an unsized first fetch is not priced at the budget: a history of 256 MiB when the budgets allow it
    h.note_size(KEY, None)
    assert abs(h._size_kb(None, KEY, budget) * 338.0 - 256 * 1024**2) < 1024
    # the memory budget is the tighter one here
    tight = _budget(disk=10 * 1024**3, mem=100 * 1024**2)
    assert h._size_kb(None, KEY, tight) * 338.0 <= 100 * 1024**2
    # the size a finished fetch measured is kept for the next run
    h._learned_kb[KEY] = 777.0
    assert h._size_kb(None, KEY, budget) == 777.0 and KEY not in h.capped
    # a size the caller reads wins over what was learned
    h.note_size(KEY, 2048)
    assert h._size_kb(None, KEY, budget) == 2.0


def test_github_rule_for_an_unknown_size_is_unchanged(tmp_path: Path) -> None:
    """The shared history still refuses to fetch with no size: the cap is GitLab's alone."""
    base = CommitHistory(SimpleNamespace(git_bin="git", cache_root=tmp_path))  # type: ignore[arg-type]
    assert base._size_kb(SimpleNamespace(size=None), KEY, _budget()) is None
    assert base._size_kb(SimpleNamespace(size=0), KEY, _budget()) is None
    assert base._size_kb(SimpleNamespace(size=2048), KEY, _budget()) == 2048.0


# -- the fold -----------------------------------------------------------------------------------------------------------
def test_fold_newest_is_last_modified_oldest_is_created() -> None:
    sightings = [(300, b"a"), (200, b"b"), (None, b"a"), (100, b"a"), (40, b"other")]
    out = fold_dates(sightings, ["a", "b", "never"], utf8_to_stored(["a", "b", "never"]))
    assert out == {"a": (100_000, 300_000), "b": (200_000, 200_000)}


def test_fold_non_utf8_is_matched_through_the_injected_map_not_dropped() -> None:
    raw = b"caf\xe9/y.py"
    sightings = [(20, raw), (10, raw)]
    assert fold_dates(sightings, ["caf/y.py"], utf8_to_stored(["caf/y.py"])) == {}
    assert fold_dates(sightings, ["caf/y.py"], {raw: "caf/y.py"}.get) == {"caf/y.py": (10_000, 20_000)}
    # a stored path nobody asked about is left out
    assert fold_dates(sightings, ["other"], {raw: "caf/y.py"}.get) == {}


def test_combined_seam_falls_back_to_the_plain_name(tmp_path: Path) -> None:
    from app.connectors.sources.gitlab import git_dates

    h = _history(tmp_path)
    token = git_dates._TO_STORED.set({b"caf\xe9/y.py": "caf/y.py"}.get)
    try:
        out = h._fold([(5, b"caf\xe9/y.py"), (5, b"plain.py")], ["caf/y.py", "plain.py"])
    finally:
        git_dates._TO_STORED.reset(token)
    assert out == {"caf/y.py": (5000, 5000), "plain.py": (5000, 5000)}


def test_the_walk_asks_for_the_committer_time_and_no_merge_flag() -> None:
    host = DatesHost(lambda: "https://gitlab.example")
    from app.connectors.sources.github_teams.git_history import log_args

    args = log_args(SHA, host.date_format, host.merge_flag)
    assert args[args.index("log"):] == ["log", "--no-renames", "-z", "--format=%x01%ct", "--name-status", SHA]
    assert host.url_for("g/p") == "https://gitlab.example/g/p.git" and host.basic_user == "oauth2"


# -- the verdict ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("failure", "action"),
    [
        (git_cli.GitFailure("http_status", "429"), "defer"),
        (git_cli.GitFailure("auth", "401"), "api"),
        (git_cli.GitFailure("auth", "403"), "api"),
        (git_cli.GitFailure("not_found"), "api"),
        (git_cli.GitFailure("filter_ignored"), "api"),
        (git_cli.GitFailure("object_format"), "api"),
        (git_cli.GitFailure("disk", "budget"), "api"),
        (git_cli.GitFailure("memory", "budget"), "api"),
        (git_cli.GitFailure("network"), "defer"),
        (git_cli.GitFailure("other", "ConnectionError"), "defer"),
        (None, "api"),
    ],
)
def test_the_verdict_per_failure(failure: git_cli.GitFailure | None, action: str) -> None:
    assert action_for(failure) == action


# -- the budget and the backoff ---------------------------------------------------------------------------------------------
async def test_call_budget_waits_for_room_then_gives_up() -> None:
    now = [0.0]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    budget = CallBudget(per_minute=3, max_wait_s=100.0, clock=lambda: now[0], sleep=sleep)
    assert [await budget.take(1) for _ in range(3)] == [True, True, True]
    assert await budget.take(1) is True and len(slept) == 1 and 59.9 < slept[0] < 60.1  # waited for the first stamp to age out
    budget.new_run()
    budget.spend(2)  # the page walk of one file made two more calls
    assert await budget.take(1) is True and len(slept) == 2

    tight = CallBudget(per_minute=1, max_wait_s=10.0, clock=lambda: now[0], sleep=sleep)
    assert await tight.take(1) is True
    assert await tight.take(1) is False, "a run waits at most max_wait_s for the budget, then leaves the rest undated"


def test_undated_files_are_retried_with_growing_gaps() -> None:
    backoff = UndatedBackoff()
    backoff.record(1, 4)
    seen = [backoff.due(1)]  # skipped (1 run)
    seen.append(backoff.due(1))  # due again
    backoff.record(1, 4)  # left again: 3 skips
    seen += [backoff.due(1), backoff.due(1), backoff.due(1), backoff.due(1)]
    assert seen == [False, True, False, False, False, True]
    backoff.record(1, 0)  # nothing undated: back to the start
    assert backoff.due(1)
    other = UndatedBackoff()
    other.record(2, 1)
    assert other.due(3), "another project is not held back"


# -- the per-file path -----------------------------------------------------------------------------------------------------
def _answer(**data: Any) -> SimpleNamespace:  # noqa: ANN401
    return SimpleNamespace(success=True, data={"capped": False, "calls": 1, **data})


def _fallback_repos(ds_call: Any, *, runtime_extra: dict[str, Any] | None = None, budget: CallBudget | None = None) -> ReposSync:  # noqa: ANN401
    c = make_mock_connector()
    c.runtime = SimpleNamespace(ds_call=ds_call, **(runtime_extra or {}))
    c.data_source = SimpleNamespace(commit_dates_for_path=object())
    repos = ReposSync(c)
    repos._dates = GitLabDates(repos, budget=budget or CallBudget(per_minute=1000))
    return repos


async def test_fallback_leaves_a_file_past_the_page_cap_undated() -> None:
    answers = {
        "short.py": _answer(oldest_committed_date="2020-01-01T00:00:00Z", newest_committed_date="2021-01-01T00:00:00Z"),
        "long.py": _answer(oldest_committed_date=None, newest_committed_date="2021-01-01T00:00:00Z", capped=True, calls=5),
    }
    seen: list[dict[str, Any]] = []

    async def ds_call(_method: object, **kwargs: Any) -> SimpleNamespace:  # noqa: ANN401
        seen.append(kwargs)
        return answers[kwargs["path"]]

    repos = _fallback_repos(ds_call)
    out = await repos._fetch_code_file_timestamps_batch(7, ["short.py", "long.py"])

    assert out["short.py"] == (1577836800000, 1609459200000)
    assert out["long.py"] == (None, None), "the file past the cap is not dated from a middle commit"
    assert {k["max_pages"] for k in seen} == {5}
    assert repos._dates.budget._stamps and len(repos._dates.budget._stamps) == 1 + 1 + 4, "a five-page walk spends five calls"


async def test_fallback_stops_when_the_budget_or_the_account_quota_is_spent() -> None:
    calls = 0

    async def ds_call(_method: object, **kwargs: Any) -> SimpleNamespace:  # noqa: ANN401
        nonlocal calls
        calls += 1
        return _answer(oldest_committed_date="2020-01-01T00:00:00Z", newest_committed_date="2020-01-01T00:00:00Z")

    repos = _fallback_repos(ds_call, budget=CallBudget(per_minute=3, max_wait_s=0.0))
    out = await repos._fetch_code_file_timestamps_batch(7, [f"f{i}.py" for i in range(10)])
    assert calls == 3 and sum(v != (None, None) for v in out.values()) == 3, "the budget caps the calls of a run; the rest waits"

    calls = 0
    repos = _fallback_repos(ds_call, runtime_extra={"paused_for": lambda: 30.0})
    out = await repos._fetch_code_file_timestamps_batch(7, ["x.py"])
    assert calls == 0 and out["x.py"] == (None, None), "a spent account quota stops the per-file path"


# -- the data source's page walk -----------------------------------------------------------------------------------------------
def _page(n: int, *, total_pages: str | None, next_page: str, first_date: str = "2024-01-01T00:00:00Z") -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = [{"committed_date": first_date}] * n
    resp.headers = {k: v for k, v in {"X-Total-Pages": total_pages, "X-Next-Page": next_page}.items() if v is not None}
    return resp


@pytest.fixture
def source() -> tuple[GitLabDataSource, MagicMock]:
    sdk = MagicMock(spec=["auth", "user", "projects", "users", "groups", "http_request"])  # a spec: not taken for a wrapper client
    project = MagicMock()
    project.commits.path = "/projects/1/repository/commits"
    sdk.projects.get.return_value = project
    return GitLabDataSource(sdk, base_url="https://gitlab.example.com/"), sdk


def test_commit_dates_one_page(source: tuple[GitLabDataSource, MagicMock]) -> None:
    ds, sdk = source
    sdk.http_request.return_value = _page(2, total_pages="1", next_page="")
    data = ds.commit_dates_for_path("g/p", "a.py").data
    assert data["capped"] is False and data["calls"] == 1 and data["oldest_committed_date"] == "2024-01-01T00:00:00Z"


def test_commit_dates_total_pages_within_the_cap_reads_the_last_page(source: tuple[GitLabDataSource, MagicMock]) -> None:
    ds, sdk = source
    sdk.http_request.side_effect = [_page(100, total_pages="3", next_page="2"), _page(7, total_pages=None, next_page="", first_date="2019-01-01T00:00:00Z")]
    data = ds.commit_dates_for_path("g/p", "a.py").data
    assert sdk.http_request.call_args_list[1].kwargs["query_data"]["page"] == 3
    assert data["oldest_committed_date"] == "2019-01-01T00:00:00Z" and data["calls"] == 2


def test_commit_dates_a_list_longer_than_the_cap_is_capped_after_cap_pages(source: tuple[GitLabDataSource, MagicMock]) -> None:
    """No ``X-Total-Pages`` (GitLab leaves it out for a long list): pages are followed and the walk stops at the cap; the old rule
    took the 100th newest commit as the oldest."""
    ds, sdk = source
    sdk.http_request.side_effect = [_page(100, total_pages=None, next_page=str(i + 2)) for i in range(10)]
    data = ds.commit_dates_for_path("g/p", "a.py", max_pages=5).data
    assert sdk.http_request.call_count == 5 and data["capped"] is True and data["oldest_committed_date"] is None
    assert data["newest_committed_date"] == "2024-01-01T00:00:00Z"


def test_commit_dates_pages_followed_to_the_end_within_the_cap(source: tuple[GitLabDataSource, MagicMock]) -> None:
    ds, sdk = source
    sdk.http_request.side_effect = [
        _page(100, total_pages=None, next_page="2"), _page(100, total_pages=None, next_page="3"),
        _page(40, total_pages=None, next_page="", first_date="2018-05-05T00:00:00Z"),
    ]
    data = ds.commit_dates_for_path("g/p", "a.py").data
    assert data["capped"] is False and data["calls"] == 3 and data["oldest_committed_date"] == "2018-05-05T00:00:00Z"


def test_total_pages_beyond_the_cap_is_capped_without_reading_them(source: tuple[GitLabDataSource, MagicMock]) -> None:
    ds, sdk = source
    sdk.http_request.return_value = _page(100, total_pages="40", next_page="2")
    data = ds.commit_dates_for_path("g/p", "a.py", max_pages=5).data
    assert sdk.http_request.call_count == 1 and data["capped"] is True


def test_repository_size_in_bytes(source: tuple[GitLabDataSource, MagicMock]) -> None:
    ds, sdk = source
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"statistics": {"repository_size": 12345}}
    sdk.http_request.return_value = resp
    assert ds.get_project_repository_size("g/p").data == 12345
    assert sdk.http_request.call_args.args[1] == "/projects/1" and sdk.http_request.call_args.kwargs["query_data"] == {"statistics": True}
    resp.json.return_value = {"id": 1}
    assert ds.get_project_repository_size("g/p").data is None


# -- the backfill ---------------------------------------------------------------------------------------------------------------
def _node(rid: str, path: str, created: int | None = None, updated: int | None = None) -> dict[str, Any]:
    return {
        "_key": rid, "externalRecordId": f"/g/p/-/blob/HEAD/{path}", "recordName": path.rsplit("/", 1)[-1],
        "webUrl": f"https://gitlab.com/g/p/-/blob/{SHA}/{path}", "sourceCreatedAtTimestamp": created, "sourceLastModifiedTimestamp": updated,
    }


def _backfill_repos(
    nodes: list[dict[str, Any]], outcome: Any, files: list[dict[str, Any]] | None = None,  # noqa: ANN401
    *, files_fail: bool = False,
) -> tuple[ReposSync, MagicMock]:
    from contextlib import asynccontextmanager

    c = make_mock_connector()

    async def get_nodes_by_filters(
        *, collection: str = "", return_fields: list[str] | None = None, raise_on_error: bool = False, **_: object,
    ) -> list[dict[str, Any]]:
        if files_fail and collection == "codeFiles":
            # like the store: a failed read raises only when asked to, and is otherwise an empty answer
            if raise_on_error:
                raise ConnectionError("graph unavailable")
            return []
        # like the store: a node carries only the fields asked for (and a read that names none gets everything)
        found = (files or []) if collection == "codeFiles" else nodes
        return [{f: n[f] for f in return_fields if f in n} if return_fields else dict(n) for n in found]

    tx = MagicMock(
        get_nodes_by_filters=get_nodes_by_filters, get_record_group_by_external_id=AsyncMock(return_value=SimpleNamespace(id="g1")),
    )

    @asynccontextmanager
    async def transaction(*_: object, **__: object):  # noqa: ANN202
        yield tx

    written: list[list[dict[str, Any]]] = []

    async def execute_in_transaction(fn: Any, patches: list[dict[str, Any]]) -> None:  # noqa: ANN401
        written.append(patches)

    c.data_store_provider = MagicMock(transaction=transaction, execute_in_transaction=execute_in_transaction)
    c.runtime.ds_call = AsyncMock(return_value=SimpleNamespace(success=True, data=10_000))
    repos = ReposSync(c)
    repos._get_code_repo_checkpoint = AsyncMock(return_value=(SHA, "g/p", "main"))  # type: ignore[method-assign]
    dates = MagicMock()
    dates.git.key_of.return_value = KEY
    dates.git.enabled = AsyncMock(return_value=True)
    dates.history._walked = {}
    dates.dates_for = AsyncMock(return_value=outcome)
    dates.backoff = UndatedBackoff()
    dates.budget = CallBudget(per_minute=1000)
    repos._dates = dates
    repos._written = written  # type: ignore[attr-defined]
    return repos, c


async def test_a_git_run_makes_no_per_file_date_call_and_rewrites_what_differs() -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    nodes = [_node("r1", "a.py", 5, 6), _node("r2", "b.py", 1, 2), _node("r3", "moved/c.py", 9, 9), _node("r4", "new.py")]
    walked = {"a.py": (5, 6), "b.py": (10, 20), "moved/c.py": (30, 40), "new.py": (50, 60)}
    repos, c = _backfill_repos(nodes, DateOutcome("git", walked))

    await repos._run_code_file_timestamp_backfill(7)

    patches = {p["id"]: p for batch in repos._written for p in batch}  # type: ignore[attr-defined]
    assert set(patches) == {"r2", "r3", "r4"}, "equal dates are not rewritten; a moved file is dated by its current path"
    assert (patches["r2"]["sourceCreatedAtTimestamp"], patches["r2"]["sourceLastModifiedTimestamp"]) == (10, 20)
    assert not c.data_source.commit_dates_for_path.called and not c.data_source.list_commits_for_path.called
    assert c.runtime.ds_call.await_args_list[0].args[0] is c.data_source.get_project_repository_size
    repos._dates.mark_walked.assert_called_once_with(7, "g/p", SHA)  # type: ignore[attr-defined]
    ds_methods = [call.args[0] for call in c.runtime.ds_call.await_args_list]
    assert ds_methods == [c.data_source.get_project_repository_size], "one call per project (its size), none per file"


async def test_a_deferred_history_dates_nothing_and_makes_no_per_file_call() -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    repos, c = _backfill_repos([_node("r1", "a.py")], DateOutcome("defer", reason="http_status:429"))
    await repos._run_code_file_timestamp_backfill(7)
    # ds_call is a mock that never runs the method it is given: what was asked is read from its calls
    asked = [call.args[0] for call in c.runtime.ds_call.await_args_list]
    assert asked == [c.data_source.get_project_repository_size], "a deferral asks for the size only, never a file"
    assert repos._written == []  # type: ignore[attr-defined]


async def test_when_git_cannot_be_used_only_the_undated_files_take_the_api_path() -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    nodes = [_node("r1", "a.py", 1, 2), _node("r2", "b.py")]
    repos, c = _backfill_repos(nodes, DateOutcome("api", reason="auth:403"))
    asked: list[str] = []

    async def ds_call(method: Any, *args: Any, **kwargs: Any) -> SimpleNamespace:  # noqa: ANN401
        if method is c.data_source.get_project_repository_size:
            return SimpleNamespace(success=True, data=None)
        asked.append(kwargs["path"])
        return _answer(oldest_committed_date="2020-01-01T00:00:00Z", newest_committed_date="2021-01-01T00:00:00Z")

    c.runtime.ds_call = ds_call
    await repos._run_code_file_timestamp_backfill(7)

    assert asked == ["b.py"], "a file that already has dates is not asked about on the API path"
    [batch] = repos._written  # type: ignore[attr-defined]
    assert batch[0]["id"] == "r2" and batch[0]["sourceCreatedAtTimestamp"] == 1577836800000


async def test_files_the_api_path_cannot_date_are_retried_after_a_backoff() -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    repos, c = _backfill_repos([_node("r1", "long.py")], DateOutcome("api"))
    calls = 0

    async def ds_call(method: Any, *args: Any, **kwargs: Any) -> SimpleNamespace:  # noqa: ANN401
        nonlocal calls
        if method is c.data_source.get_project_repository_size:
            return SimpleNamespace(success=True, data=None)
        calls += 1
        return _answer(oldest_committed_date=None, newest_committed_date="2021-01-01T00:00:00Z", capped=True, calls=5)

    c.runtime.ds_call = ds_call
    for _ in range(3):
        await repos._run_code_file_timestamp_backfill(7)

    assert calls == 2, "run 1 asks and leaves it undated, run 2 skips (1 run of backoff), run 3 asks again"
    assert repos._written == []  # type: ignore[attr-defined]


@pytest.mark.parametrize("write", [
    AsyncMock(side_effect=RuntimeError("down")),
    AsyncMock(return_value=False),  # a record removed between the read and the update: the store refuses without raising
], ids=["raised", "refused"])
async def test_a_failed_write_does_not_mark_the_head_walked(write: AsyncMock) -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    repos, c = _backfill_repos([_node("r1", "a.py")], DateOutcome("git", {"a.py": (1, 2)}))
    c.data_store_provider.execute_in_transaction = write
    await repos._run_code_file_timestamp_backfill(7)
    repos._dates.mark_walked.assert_not_called()  # type: ignore[attr-defined]


async def test_git_off_makes_no_size_call_and_the_api_path_runs() -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    repos, c = _backfill_repos([_node("r1", "a.py")], DateOutcome("git", {}))
    repos._dates.git.enabled = AsyncMock(return_value=False)
    asked: list[str] = []

    async def ds_call(method: Any, *args: Any, **kwargs: Any) -> SimpleNamespace:  # noqa: ANN401
        asked.append(getattr(method, "__name__", "size" if method is c.data_source.get_project_repository_size else "file"))
        return _answer(oldest_committed_date="2020-01-01T00:00:00Z", newest_committed_date="2020-01-01T00:00:00Z")

    c.runtime.ds_call = ds_call
    await repos._run_code_file_timestamp_backfill(7)

    assert "size" not in asked and asked == ["file"]
    repos._dates.dates_for.assert_not_called()


async def test_the_size_is_asked_once_per_project_for_a_while() -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    repos, c = _backfill_repos([_node("r1", "a.py")], DateOutcome("git", {}))
    for _ in range(3):
        assert await repos._repository_size(7) == 10_000
    assert c.runtime.ds_call.await_count == 1


# -- one record per path, nothing read at a walked head, the memory price, stalls, events --------------------------------
async def test_every_record_of_a_path_is_compared_and_dated() -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    # two records on one path: the first already has the walk's dates, the second has none (and a third a stale date)
    nodes = [_node("r1", "a.py", 10, 20), _node("r2", "a.py"), _node("r3", "a.py", 1, 2)]
    for order in (nodes, list(reversed(nodes))):
        repos, _c = _backfill_repos(order, DateOutcome("git", {"a.py": (10, 20)}))
        await repos._run_code_file_timestamp_backfill(7)
        patches = {p["id"]: p for batch in repos._written for p in batch}  # type: ignore[attr-defined]
        assert set(patches) == {"r2", "r3"}, "every record of the path is compared on its own dates"
        assert all((p["sourceCreatedAtTimestamp"], p["sourceLastModifiedTimestamp"]) == (10, 20) for p in patches.values())


async def test_a_walked_head_reads_nothing_and_makes_no_call_for_a_file_the_walk_cannot_date() -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    repos, c = _backfill_repos([_node("r1", "undatable.py")], DateOutcome("git", {}))
    repos._dates.history._walked = {KEY: SHA}
    reads: list[object] = []
    real = c.data_store_provider.transaction

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def counted(*a: object, **k: object):  # noqa: ANN202
        reads.append(1)
        async with real(*a, **k) as tx:
            yield tx

    c.data_store_provider.transaction = counted
    await repos._run_code_file_timestamp_backfill(7)

    assert c.runtime.ds_call.await_count == 0, "no size call and no per-file call"
    repos._dates.dates_for.assert_not_called()
    assert repos._written == [] and reads == [], "nothing is read from the graph at a walked head"


async def test_the_backfill_reads_only_the_fields_it_uses() -> None:
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    repos, c = _backfill_repos([_node("r1", "a.py")], DateOutcome("git", {"a.py": (1, 2)}))
    seen: dict[str, Any] = {}
    real = repos.c.data_store_provider.transaction

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def watch(*a: object, **k: object):  # noqa: ANN202
        async with real(*a, **k) as tx:
            inner = tx.get_nodes_by_filters

            async def spy(**kwargs: Any) -> Any:  # noqa: ANN401
                seen.update(kwargs)
                return await inner(**kwargs)

            tx.get_nodes_by_filters = spy
            yield tx

    c.data_store_provider.transaction = watch
    await repos._run_code_file_timestamp_backfill(7)
    assert seen["return_fields"] and "sourceCreatedAtTimestamp" in seen["return_fields"] and len(seen["return_fields"]) <= 8
    assert "_key" in seen["return_fields"], "without the key the store returns no record id and nothing can be written"
    assert [p["id"] for batch in repos._written for p in batch] == ["r1"]  # type: ignore[attr-defined]


def test_the_walk_is_priced_from_the_history_it_reads(tmp_path: Path) -> None:
    """Measured on gitlab.com: django history 51.1 MB -> git log 165 MB; k8s 241.9 MB -> 371 MB. The ticket is at least that."""
    h = _history(tmp_path)
    mb = 1024 * 1024
    assert h._expected_anon(1.0, int(51.1 * mb), whole=False) >= 165 * mb
    assert h._expected_anon(1.0, int(241.9 * mb), whole=False) >= 371 * mb
    # before the first fetch the history is priced by the repository's size (an overstatement of about 2x)
    django_kb, k8s_kb = 292_445_311 / 1024, 1_385_508_505 / 1024
    assert h._expected_anon(django_kb, 0, whole=True) >= 165 * mb
    assert h._expected_anon(k8s_kb, 0, whole=True) >= 371 * mb
    # the old GitHub prior (63 B/KB) priced k8s at 85 MB and django at 18 MB
    assert h._expected_anon(k8s_kb, 0, whole=True) > 4 * 85 * mb


def test_github_prices_the_walk_as_before(tmp_path: Path) -> None:
    base = CommitHistory(SimpleNamespace(git_bin="git", cache_root=tmp_path))  # type: ignore[arg-type]
    assert base._expected_anon(1000.0, 0, whole=False) == 63_000
    assert base._expected_anon(1000.0, 0, whole=True) == 338_000


def test_gitlab_history_logs_under_a_gitlab_name_and_github_keeps_its_own(tmp_path: Path) -> None:
    assert _history(tmp_path)._event("walked") == "gitlab.commit_history.walked"
    assert CommitHistory(SimpleNamespace(git_bin="git", cache_root=tmp_path))._event("walked") == "github.commit_history.walked"  # type: ignore[arg-type]


class _StubHistory:
    """What ``dates_for`` reads of the shared history: its answer, the failure it recorded and what it walked."""

    def __init__(self) -> None:
        self.outcome: dict[Any, git_cli.GitFailure] = {}
        self._walked: dict[Any, str] = {}
        self.script: list[Any] = []

    def note_size(self, key: Any, size: Any) -> None:  # noqa: ANN401
        pass

    async def commit_dates(self, repo: Any, head: str, paths: Any, *, to_stored: Any = None) -> Any:  # noqa: ANN401
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        failure, dates = step
        if failure is None:
            self.outcome.clear()
        else:
            self.outcome[KEY] = failure
        return dates


def _dates_with(history: _StubHistory) -> GitLabDates:
    dates = GitLabDates(SimpleNamespace(c=MagicMock()), git=SimpleNamespace(key_of=lambda _pid: KEY))  # type: ignore[arg-type]
    dates._history = history  # type: ignore[assignment]
    dates._token = lambda: "tok"  # type: ignore[method-assign]
    return dates


async def test_a_cancelled_or_backed_off_history_is_offered_to_the_api_path_after_a_few_runs() -> None:
    import asyncio

    h = _StubHistory()
    dates = _dates_with(h)
    skipped = git_cli.GitFailure("other", "skipped")
    h.script = [asyncio.CancelledError(), (skipped, None), (skipped, None), (skipped, None)]
    actions = []
    for _ in range(4):
        try:
            actions.append((await dates.dates_for(7, "g/p", SHA, ["a.py"])).action)
        except asyncio.CancelledError:
            actions.append("cancelled")
    assert actions == ["cancelled", "api", "api", "api"], "a cancel counts as a run that dated nothing; a wait never lasts for good"


async def test_a_rate_limited_history_waits_however_many_runs_it_takes() -> None:
    h = _StubHistory()
    dates = _dates_with(h)
    h.script = [(git_cli.GitFailure("http_status", "429"), None)] + [(git_cli.GitFailure("other", "skipped"), None)] * 5
    actions = [(await dates.dates_for(7, "g/p", SHA, ["a.py"])).action for _ in range(6)]
    assert actions == ["defer"] * 6, "the skipped runs after a 429 keep its reason: a rate limit is never turned into per-file calls"


async def test_a_walk_that_dated_the_files_clears_the_stall() -> None:
    import asyncio

    h = _StubHistory()
    dates = _dates_with(h)
    h.script = [asyncio.CancelledError(), (None, {"a.py": (1, 2)}), (git_cli.GitFailure("other", "skipped"), None)]
    with pytest.raises(asyncio.CancelledError):
        await dates.dates_for(7, "g/p", SHA, ["a.py"])
    assert (await dates.dates_for(7, "g/p", SHA, ["a.py"])).action == "git"
    assert (await dates.dates_for(7, "g/p", SHA, ["a.py"])).action == "defer", "the count started again after the run that dated the files"


async def test_the_history_signs_in_to_the_cache_as_the_listing_does(tmp_path) -> None:
    """The history and the listing share one cache: the same account key and auth type, or each would take it from the other."""
    from app.connectors.sources.gitlab import git_sync as gl

    c = MagicMock(connector_id="conn-1", _gitlab_base_url="https://gitlab.example.com/", _token_account_id=None)
    c.config_service.get_config = AsyncMock(return_value={"auth": {"authType": "API_TOKEN"}})
    read = AsyncMock(side_effect=lambda: setattr(c, "_token_account_id", "42"))
    c._read_token_account = read
    dates = GitLabDates(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]
    git = dates.git

    assert not git._account_resolved()
    await git._retry_login()
    read.assert_awaited_once()
    assert git._account_resolved()
    assert git._account_key() == gl.account_key("https://gitlab.example.com", "42", "conn-1")
    assert await git._stamp_auth() == "API_TOKEN"
    c.config_service.get_config = AsyncMock(side_effect=ConnectionError("down"))
    assert await git._stamp_auth() is None, "an unreadable auth type means no git, not a different account"


async def test_a_sync_that_stores_records_at_the_walked_head_has_them_dated() -> None:
    """A walk at the head already walked (an Exclude entry removed, say) adds records: the next date pass reads the graph again."""
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    repos, c = _backfill_repos([_node("r1", "a.py"), _node("r2", "new.py")], DateOutcome("git", {"a.py": (1, 2), "new.py": (3, 4)}))
    repos._dates.history._walked = {KEY: SHA}
    c.record_sync_point.update_sync_point = AsyncMock()
    repos._record_synced_commit = AsyncMock()  # type: ignore[method-assign]
    repos._evict_settled_packs = AsyncMock()  # type: ignore[method-assign]
    await repos._update_code_repo_checkpoint(7, SHA, "g/p", "main", stamp=False)

    await repos._run_code_file_timestamp_backfill(7)
    repos._dates.dates_for.assert_awaited_once()
    assert sorted(p["id"] for batch in repos._written for p in batch) == ["r1", "r2"]  # type: ignore[attr-defined]


async def test_a_failed_stored_path_read_dates_nothing_and_leaves_the_head_to_retry() -> None:
    """The stored-path read failed: the encoded id is not sent to the history in its place, and the head is not marked walked."""
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    node = {**_node("r1", "a%20b/x.py"), "webUrl": None}
    repos, _c = _backfill_repos([node], DateOutcome("git", {"a%20b/x.py": (1, 2)}), files_fail=True)
    await repos._run_code_file_timestamp_backfill(7)
    repos._dates.dates_for.assert_not_awaited()  # type: ignore[attr-defined]
    repos._dates.mark_walked.assert_not_called()  # type: ignore[attr-defined]
    assert not repos._written  # type: ignore[attr-defined]


async def test_the_history_is_asked_for_the_stored_path_not_one_read_from_an_encoded_id() -> None:
    """A legacy id ``a%20b/x.py`` ends in the file's name, but the file is ``x.py`` in the folder ``a b``: the stored path is used."""
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    node = {**_node("r1", "a%20b/x.py"), "webUrl": None}
    repos, _c = _backfill_repos([node], DateOutcome("git", {"a b/x.py": (1, 2)}), files=[{"_key": "r1", "filePath": "a b/x.py"}])
    await repos._run_code_file_timestamp_backfill(7)
    assert repos._dates.dates_for.await_args.args[3] == ["a b/x.py"]
    assert [p["id"] for batch in repos._written for p in batch] == ["r1"]  # type: ignore[attr-defined]


async def test_a_refused_history_says_why_it_gave_no_dates() -> None:
    h = _StubHistory()
    dates = _dates_with(h)
    refused = git_cli.GitFailure("auth", "403")
    h.script = [(refused, None)]
    outcome = await dates.dates_for(7, "g/p", SHA, ["a.py"])
    assert outcome.action == "api" and outcome.failure == refused


async def test_a_refused_history_drops_the_projects_cached_blobs(tmp_path: Path) -> None:
    """The history and the blob reads share the project's copy: a refusal of the history fetch is a refusal of the project, so a
    later blob read cannot serve cached source the account may no longer read."""
    from app.connectors.core.base.content_cache import layout
    from app.connectors.sources.gitlab.git_dates import DateOutcome

    refused = git_cli.GitFailure("not_found")
    repos, _c = _backfill_repos([_node("r1", "a.py")], DateOutcome("api", reason="not_found:", failure=refused))
    repos.git.configure(cache_root=tmp_path)
    copy = layout.repo_dir(tmp_path, repos.git.key_of(7)) / "content.git"
    copy.mkdir(parents=True)
    assert await repos._dates_from_history(7, (SHA, "g/p"), {"a.py": ["r1"]}, {}) is None, "the per-file path dates the files"
    assert not copy.exists(), "the copy of a project whose history was refused stayed readable"

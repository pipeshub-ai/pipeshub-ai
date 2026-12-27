"""Unit tests for ``app.sources.external.gitlab.gitlab_data_source.GitLabDataSource``."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import requests
from gitlab import Gitlab
from gitlab.exceptions import GitlabHttpError

from app.sources.client.gitlab.gitlab import GitLabReadTimeout
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource
from tests.support.log_capture import logged_line

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_sdk() -> MagicMock:
    # ``spec`` prevents MagicMock from auto-creating ``get_sdk``, which would
    # make ``GitLabDataSource.__init__`` treat the SDK as a wrapper client.
    sdk = MagicMock(spec=["auth", "user", "projects", "users", "groups", "http_request"])
    sdk.user = MagicMock(id=1, username="tester")
    sdk.projects = MagicMock()
    sdk.users = MagicMock()
    sdk.groups = MagicMock()
    return sdk


@pytest.fixture
def data_source(mock_sdk: MagicMock) -> GitLabDataSource:
    return GitLabDataSource(mock_sdk, base_url="https://gitlab.example.com/")


def _make_wrapper_client(sdk: MagicMock, token: str = "test-token") -> MagicMock:
    wrapper = MagicMock()
    wrapper.get_sdk.return_value = sdk
    wrapper.get_token.return_value = token
    return wrapper


# ---------------------------------------------------------------------------
# Construction and helpers
# ---------------------------------------------------------------------------


class TestGitLabDataSourceInit:
    def test_accepts_raw_sdk(self, mock_sdk: MagicMock) -> None:
        ds = GitLabDataSource(mock_sdk)
        assert ds._sdk is mock_sdk
        assert ds.token is None
        assert ds._base_url == "https://gitlab.com"

    def test_accepts_wrapper_client(self, mock_sdk: MagicMock) -> None:
        wrapper = _make_wrapper_client(mock_sdk, token="abc123")
        ds = GitLabDataSource(wrapper, base_url="https://gl.local")
        assert ds._sdk is mock_sdk
        assert ds.token == "abc123"
        assert ds._base_url == "https://gl.local"

    def test_strips_trailing_slash_from_base_url(self, mock_sdk: MagicMock) -> None:
        ds = GitLabDataSource(mock_sdk, base_url="https://gitlab.example.com/")
        assert ds._base_url == "https://gitlab.example.com"


class TestParamsHelper:
    def test_drops_none_values(self) -> None:
        assert GitLabDataSource._params(a=1, b=None, c="x") == {"a": 1, "c": "x"}

    def test_drops_empty_list_and_dict(self) -> None:
        assert GitLabDataSource._params(labels=[], topics={}, search="q") == {"search": "q"}


class TestHttpClientLifecycle:
    async def test_http_client_is_lazy_and_reused(self, data_source: GitLabDataSource) -> None:
        client_a = data_source.http_client
        client_b = data_source.http_client
        assert client_a is client_b
        assert not client_a.is_closed

    async def test_aclose_closes_client(self, data_source: GitLabDataSource) -> None:
        client = data_source.http_client
        await data_source.aclose()
        assert client.is_closed
        assert data_source._http_client is None


# ---------------------------------------------------------------------------
# User / project reads
# ---------------------------------------------------------------------------


class TestGetUser:
    def test_returns_authenticated_user(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        resp = data_source.get_user()
        mock_sdk.auth.assert_called_once()
        assert resp.success is True
        assert resp.data is mock_sdk.user

    def test_fewer_attempts_are_passed_on_to_the_request(self) -> None:
        sdk = Gitlab("https://gitlab.example.com", private_token="t")
        with patch.object(sdk, "http_get", return_value={"id": 7, "username": "ann"}) as http_get:
            resp = GitLabDataSource(sdk).get_user(max_retries=2)
        assert resp.success is True and resp.data.id == 7
        assert http_get.call_args.args == ("/user",) and http_get.call_args.kwargs["max_retries"] == 2

    def test_returns_user_by_id(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        user = MagicMock(id=42)
        mock_sdk.users.get.return_value = user
        resp = data_source.get_user(42)
        mock_sdk.users.get.assert_called_once_with(42)
        assert resp.success is True
        assert resp.data is user

    def test_returns_error_on_exception(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        mock_sdk.auth.side_effect = RuntimeError("auth failed")
        resp = data_source.get_user()
        assert resp.success is False
        assert resp.error == "auth failed"


class TestGetProject:
    def test_returns_project(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        project = MagicMock(id=99)
        mock_sdk.projects.get.return_value = project
        resp = data_source.get_project("group/repo")
        mock_sdk.projects.get.assert_called_once_with("group/repo")
        assert resp.success is True
        assert resp.data is project

    def test_returns_error_instead_of_raising(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        mock_sdk.projects.get.side_effect = Exception("404 Project Not Found")
        resp = data_source.get_project("missing/repo")
        assert resp.success is False
        assert "404" in resp.error


class TestStatusOfAFailure:
    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (GitLabReadTimeout("read timed out"), 504),
            (requests.exceptions.ConnectTimeout("connect timed out"), 504),
            (requests.exceptions.ConnectionError("refused"), None),
            (GitlabHttpError("503: Service Unavailable", response_code=503), 503),
            (RuntimeError("boom"), None),
        ],
        ids=["read-timeout", "connect-timeout", "refused", "answered-503", "other"],
    )
    def test_a_client_timeout_is_a_504_and_an_answer_keeps_its_own(
        self, data_source: GitLabDataSource, mock_sdk: MagicMock, error: Exception, status: int | None,
    ) -> None:
        mock_sdk.projects.get.side_effect = error
        resp = data_source.get_project("group/repo")
        assert resp.success is False
        assert resp.status_code == status


class TestListProjects:
    def test_forwards_filters_and_returns_list(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        projects = [MagicMock(id=1), MagicMock(id=2)]
        mock_sdk.projects.list.return_value = projects
        resp = data_source.list_projects(
            search="foo",
            membership=True,
            min_access_level=10,
            get_all=True,
            iterator=True,
            pagination="keyset",
            order_by="id",
            sort="asc",
        )
        mock_sdk.projects.list.assert_called_once_with(
            get_all=True,
            iterator=True,
            search="foo",
            membership=True,
            min_access_level=10,
            pagination="keyset",
            order_by="id",
            sort="asc",
        )
        assert resp.success is True
        assert resp.data == projects

    def test_returns_error_on_exception(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        mock_sdk.projects.list.side_effect = RuntimeError("rate limited")
        resp = data_source.list_projects()
        assert resp.success is False
        assert resp.error == "rate limited"


class TestListGroupProjects:
    def test_lists_projects_for_group(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        group = MagicMock()
        projects = [MagicMock(id=7)]
        group.projects.list.return_value = projects
        mock_sdk.groups.get.return_value = group

        resp = data_source.list_group_projects(
            "my-group",
            include_subgroups=False,
            search="api",
            iterator=True,
            simple=True,
        )

        mock_sdk.groups.get.assert_called_once_with("my-group", lazy=True)
        group.projects.list.assert_called_once_with(
            get_all=None,
            iterator=True,
            include_subgroups=False,
            search="api",
            simple=True,
        )
        assert resp.success is True
        assert resp.data == projects


class TestUpdateProject:
    def test_saves_only_when_fields_change(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        project = MagicMock()
        mock_sdk.projects.get.return_value = project

        unchanged = data_source.update_project(123)
        project.save.assert_not_called()
        assert unchanged.success is True
        assert unchanged.data is project

        changed = data_source.update_project(123, name="new-name", description="desc")
        assert getattr(project, "name") == "new-name"
        assert getattr(project, "description") == "desc"
        project.save.assert_called_once()
        assert changed.success is True


# ---------------------------------------------------------------------------
# Repository helpers
# ---------------------------------------------------------------------------


class TestCompareCommits:
    def test_returns_compare_payload(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        project = MagicMock()
        compare = {"diffs": [{"old_path": "a.py"}]}
        project.repository_compare.return_value = compare
        mock_sdk.projects.get.return_value = project

        resp = data_source.compare_commits("group/repo", "abc", "def", straight=True)

        project.repository_compare.assert_called_once_with("abc", "def", straight=True)
        assert resp.success is True
        assert resp.data == compare


class TestListCommitsForPath:
    def test_empty_path_returns_zero_count(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        project = MagicMock()
        project.commits.path = "/projects/1/repository/commits"
        mock_sdk.projects.get.return_value = project

        first_resp = MagicMock()
        first_resp.raise_for_status.return_value = None
        first_resp.json.return_value = []
        first_resp.headers = {"X-Total-Pages": "1", "X-Total": "0"}
        mock_sdk.http_request.return_value = first_resp

        resp = data_source.list_commits_for_path("group/repo", "README.md", ref_name="main")

        assert resp.success is True
        assert resp.data == {
            "newest_committed_date": None,
            "oldest_committed_date": None,
            "commit_count": 0,
        }

    def test_single_page_commits(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        project = MagicMock()
        project.commits.path = "/projects/1/repository/commits"
        mock_sdk.projects.get.return_value = project

        newest = {"committed_date": "2024-01-02T00:00:00Z"}
        oldest = {"committed_date": "2024-01-01T00:00:00Z"}
        first_resp = MagicMock()
        first_resp.raise_for_status.return_value = None
        first_resp.json.return_value = [newest, oldest]
        first_resp.headers = {"X-Total-Pages": "1", "X-Total": "2"}
        mock_sdk.http_request.return_value = first_resp

        resp = data_source.list_commits_for_path("group/repo", "src/main.py")

        assert resp.success is True
        assert resp.data["newest_committed_date"] == "2024-01-02T00:00:00Z"
        assert resp.data["oldest_committed_date"] == "2024-01-01T00:00:00Z"
        assert resp.data["commit_count"] == 2

    def test_multi_page_fetches_last_page_for_oldest(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        project = MagicMock()
        project.commits.path = "/projects/1/repository/commits"
        mock_sdk.projects.get.return_value = project

        first_resp = MagicMock()
        first_resp.raise_for_status.return_value = None
        first_resp.json.return_value = [{"committed_date": "2024-06-01T00:00:00Z"}]
        first_resp.headers = {"X-Total-Pages": "3", "X-Total": "250"}

        last_resp = MagicMock()
        last_resp.raise_for_status.return_value = None
        last_resp.json.return_value = [{"committed_date": "2023-01-01T00:00:00Z"}]

        mock_sdk.http_request.side_effect = [first_resp, last_resp]

        resp = data_source.list_commits_for_path("group/repo", "docs/guide.md")

        assert mock_sdk.http_request.call_count == 2
        second_call = mock_sdk.http_request.call_args_list[1]
        assert second_call.kwargs["query_data"]["page"] == 3
        assert resp.success is True
        assert resp.data["oldest_committed_date"] == "2023-01-01T00:00:00Z"
        assert resp.data["commit_count"] == 250

    def test_non_list_payload_returns_error(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        project = MagicMock()
        project.commits.path = "/projects/1/repository/commits"
        mock_sdk.projects.get.return_value = project

        first_resp = MagicMock()
        first_resp.raise_for_status.return_value = None
        first_resp.json.return_value = {"message": "invalid ref"}
        mock_sdk.http_request.return_value = first_resp

        resp = data_source.list_commits_for_path("group/repo", "missing.txt", ref_name="nope")

        assert resp.success is False
        assert resp.error == "invalid ref"


class TestListIssues:
    def test_forwards_datetime_filters(self, data_source: GitLabDataSource, mock_sdk: MagicMock) -> None:
        project = MagicMock()
        issues = [MagicMock(iid=1)]
        project.issues.list.return_value = issues
        mock_sdk.projects.get.return_value = project

        updated_after = datetime(2024, 1, 1, tzinfo=timezone.utc)
        updated_before = datetime(2024, 2, 1, tzinfo=timezone.utc)

        resp = data_source.list_issues(
            "group/repo",
            state="opened",
            labels=["bug"],
            updated_after=updated_after,
            updated_before=updated_before,
            get_all=True,
        )

        project.issues.list.assert_called_once_with(
            get_all=True,
            state="opened",
            labels=["bug"],
            updated_after=updated_after,
            updated_before=updated_before,
        )
        assert resp.success is True
        assert resp.data == issues


# ---------------------------------------------------------------------------
# GraphQL and direct HTTP
# ---------------------------------------------------------------------------


class TestGraphQLMethods:
    async def test_get_repo_entries_g_posts_to_graphql(self, data_source: GitLabDataSource) -> None:
        data_source.token = "gql-token"
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.content = b'{"data":{"project":{"name":"repo"}}}'

        with patch.object(data_source.http_client, "post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            resp = await data_source.get_repo_entries_g("group/repo", ref="main", after_cursor="cursor-1")

        mock_post.assert_awaited_once()
        call_kwargs = mock_post.await_args.kwargs
        assert call_kwargs["headers"]["Authorization"] == "Bearer gql-token"
        assert mock_post.await_args.args[0] == "https://gitlab.example.com/api/graphql"
        variables = call_kwargs["json"]["variables"]
        assert variables == {"fullPath": "group/repo", "branch": "main", "afterCursor": "cursor-1"}
        assert resp.success is True
        assert resp.data == b'{"data":{"project":{"name":"repo"}}}'

    async def test_get_repo_entries_g_selects_folders_and_files_together(
        self, data_source: GitLabDataSource
    ) -> None:
        """One page must carry both node types — walking the stream twice was
        the whole cost this query exists to remove."""
        data_source.token = "gql-token"
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.content = b"{}"

        with patch.object(data_source.http_client, "post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            await data_source.get_repo_entries_g("group/repo")

        query = mock_post.await_args.kwargs["json"]["query"]
        assert "trees {" in query
        assert "blobs {" in query

    async def test_get_repo_entries_g_returns_error_on_failure(
        self, data_source: GitLabDataSource
    ) -> None:
        data_source.token = "gql-token"
        with patch.object(
            data_source.http_client,
            "post",
            new_callable=AsyncMock,
            side_effect=RuntimeError("network down"),
        ):
            resp = await data_source.get_repo_entries_g("group/repo", ref="main")

        assert resp.success is False
        # Type name included: httpx timeout exceptions stringify to "", which
        # previously logged as a bare colon with nothing after it.
        assert resp.error == "RuntimeError: network down"


class TestDirectHttp:
    async def test_get_img_bytes_success(self, data_source: GitLabDataSource) -> None:
        data_source.token = "img-token"
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, content=b"\x89PNG")

        data_source._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        resp = await data_source.get_img_bytes("https://gitlab.example.com/uploads/image.png")

        assert len(seen) == 1
        assert seen[0].headers["Authorization"] == "Bearer img-token"
        assert resp.success is True
        assert resp.data == b"\x89PNG"

    async def test_get_img_bytes_http_status_error(self, data_source: GitLabDataSource) -> None:
        data_source.token = "img-token"
        data_source._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(404)))
        resp = await data_source.get_img_bytes("https://gitlab.example.com/uploads/missing.png")

        assert resp.success is False
        assert "HTTP 404" in resp.error

    async def test_get_img_bytes_stops_reading_past_the_limit(self, data_source: GitLabDataSource) -> None:
        sent = {"bytes": 0}

        async def body() -> AsyncIterator[bytes]:
            for _ in range(64):
                sent["bytes"] += 65536
                yield b"0" * 65536

        data_source._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body())))
        resp = await data_source.get_img_bytes("https://gitlab.example.com/uploads/huge.png", max_bytes=100_000)

        assert resp.success is False and resp.status_code == 413
        assert sent["bytes"] < 4 * 1024 * 1024

    async def test_get_attachment_files_content_streams_chunks(self, data_source: GitLabDataSource) -> None:
        data_source.token = "stream-token"

        async def _aiter_bytes(chunk_size: int = 65536) -> AsyncIterator[bytes]:
            yield b"part-1"
            yield b"part-2"

        mock_response = AsyncMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.aiter_bytes = _aiter_bytes

        mock_stream_ctx = AsyncMock()
        mock_stream_ctx.__aenter__.return_value = mock_response
        mock_stream_ctx.__aexit__.return_value = None

        with patch.object(data_source.http_client, "stream", return_value=mock_stream_ctx) as mock_stream:
            chunks = [
                chunk
                async for chunk in data_source.get_attachment_files_content(
                    "https://gitlab.example.com/uploads/file.bin"
                )
            ]

        mock_stream.assert_called_once()
        headers = mock_stream.call_args.kwargs["headers"]
        assert headers["Accept"] == "application/octet-stream"
        assert chunks == [b"part-1", b"part-2"]


# ---------------------------------------------------------------------------
# Merge request commits and diffs: bounded, read in the calling thread
# ---------------------------------------------------------------------------


class _Paged:
    """A lazy GitLab list: counts the items pulled and reports a total like ``GitlabList``."""

    def __init__(self, items: list, total: int | None) -> None:
        self._items = iter(items)
        self.total = total
        self.pulled = 0

    def __iter__(self) -> _Paged:
        return self

    def __next__(self) -> dict:
        item = next(self._items)
        self.pulled += 1
        return item


def _diff_entry(i: int, size: int = 10) -> dict:
    return {"old_path": f"f{i}", "new_path": f"f{i}", "diff": "x" * size}


class TestMergeRequestReads:
    def _ds(self) -> tuple[GitLabDataSource, MagicMock]:
        sdk = MagicMock(spec=["auth", "user", "projects", "users", "groups", "http_request", "http_list"])
        return GitLabDataSource(sdk, base_url="https://gitlab.example.com/"), sdk

    def test_commits_stop_one_past_the_limit_and_say_there_are_more(self) -> None:
        ds, sdk = self._ds()
        lazy = _Paged([{"id": i} for i in range(10_000)], total=None)
        sdk.projects.get.return_value.mergerequests.get.return_value.commits.return_value = lazy

        res = ds.list_merge_requests_commits(1, 2, limit=250)

        assert res.success and len(res.data["commits"]) == 250 and res.data["more"] is True
        assert lazy.pulled == 251                       # no page beyond the one that shows there is more
        sdk.projects.get.return_value.mergerequests.get.return_value.commits.assert_called_once_with(per_page=100)

    def test_commits_of_a_lazy_list_without_a_total_are_not_lost(self) -> None:
        ds, sdk = self._ds()
        sdk.projects.get.return_value.mergerequests.get.return_value.commits.return_value = _Paged(
            [{"id": i} for i in range(15)], total=None)

        res = ds.list_merge_requests_commits(1, 2)

        assert len(res.data["commits"]) == 15 and res.data["more"] is False

    def test_diffs_keep_300_files_and_name_the_rest_with_gitlabs_total(self) -> None:
        ds, sdk = self._ds()
        sdk.http_list.return_value = _Paged([_diff_entry(i) for i in range(400)], total=400)

        res = ds.list_merge_request_diffs("grp/proj", 7)

        kept = [c for c in res.data["changes"] if not c.get("omitted")]
        named = [c for c in res.data["changes"] if c.get("omitted")]
        assert (len(kept), len(named), res.data["omitted_count"], res.data["truncated"]) == (300, 100, 100, True)
        assert "diff" not in named[0]
        sdk.http_list.assert_called_once_with("/projects/grp%2Fproj/merge_requests/7/diffs", iterator=True, per_page=20)

    def test_diffs_stop_at_the_byte_cap_and_later_small_files_stay_named_only(self) -> None:
        ds, sdk = self._ds()
        sdk.http_list.return_value = _Paged([_diff_entry(0, 60), _diff_entry(1, 60), _diff_entry(2, 5)], total=3)

        res = ds.list_merge_request_diffs(1, 7, max_bytes=100)

        assert [c["new_path"] for c in res.data["changes"] if not c.get("omitted")] == ["f0"]
        assert [c["new_path"] for c in res.data["changes"] if c.get("omitted")] == ["f1", "f2"]

    def test_names_are_capped_and_the_rest_counted_from_the_total(self) -> None:
        ds, sdk = self._ds()
        lazy = _Paged([_diff_entry(i) for i in range(50)], total=9_000)
        sdk.http_list.return_value = lazy

        res = ds.list_merge_request_diffs(1, 7, max_files=2, max_named=10)

        assert len([c for c in res.data["changes"] if c.get("omitted")]) == 10
        assert res.data["omitted_count"] == 9_000 - 2
        assert lazy.pulled < 20                          # the remaining pages are never read

    def test_a_diff_within_the_caps_is_not_marked_truncated(self) -> None:
        ds, sdk = self._ds()
        sdk.http_list.return_value = _Paged([_diff_entry(0)], total=1)

        res = ds.list_merge_request_diffs(1, 7)

        assert res.data == {"changes": [_diff_entry(0)], "truncated": False, "omitted_count": 0, "omitted_exact": True}

    def test_a_named_file_keeps_its_paths_and_flags_and_never_its_patch(self) -> None:
        ds, sdk = self._ds()
        big = {**_diff_entry(1, 500), "renamed_file": True, "old_path": "was/f1", "a_mode": "100644"}
        sdk.http_list.return_value = _Paged([_diff_entry(0, 5), big], total=2)

        res = ds.list_merge_request_diffs(1, 7, max_files=1)

        assert res.data["changes"][1] == {"new_path": "f1", "old_path": "was/f1", "omitted": True, "renamed_file": True}

    def test_a_named_file_keeps_only_the_keys_that_carry_something(self) -> None:
        ds, sdk = self._ds()
        sdk.http_list.return_value = _Paged([_diff_entry(0, 5), _diff_entry(1, 500), {**_diff_entry(2), "new_file": True}],
                                            total=3)

        res = ds.list_merge_request_diffs(1, 7, max_files=1)

        assert res.data["changes"][1:] == [{"new_path": "f1", "omitted": True},
                                           {"new_path": "f2", "omitted": True, "new_file": True}]

    def test_names_have_a_byte_budget_and_the_rest_are_counted(self) -> None:
        ds, sdk = self._ds()
        sdk.http_list.return_value = _Paged(lazy_items(100), total=100)

        res = ds.list_merge_request_diffs(1, 7, max_files=1)
        assert len(res.data["changes"]) == 100            # roomy budget: every name

        sdk.http_list.return_value = _Paged(lazy_items(100), total=100)
        res = ds.list_merge_request_diffs(1, 7, max_files=1, max_name_bytes=2_100)

        named = [c for c in res.data["changes"] if c.get("omitted")]
        assert 0 < len(named) <= 10                        # 2,100 B fits 10 names of 208 B
        assert sum(len(c["new_path"]) + len(c.get("old_path", c["new_path"])) for c in named) <= 2_100
        assert res.data["omitted_count"] == 99 and res.data["omitted_exact"] is True

    def test_without_a_total_a_cut_count_is_a_lower_bound(self) -> None:
        ds, sdk = self._ds()
        sdk.http_list.return_value = _Paged([_diff_entry(i) for i in range(50)], total=None)

        res = ds.list_merge_request_diffs(1, 7, max_files=2, max_named=10)

        assert res.data["omitted_count"] == 11            # 10 named and the one that showed there are more
        assert res.data["omitted_exact"] is False and res.data["truncated"] is True

    def test_without_a_total_a_list_read_to_its_end_is_exact(self) -> None:
        ds, sdk = self._ds()
        sdk.http_list.return_value = _Paged([_diff_entry(i) for i in range(8)], total=None)

        res = ds.list_merge_request_diffs(1, 7, max_files=2, max_named=10)

        assert res.data["omitted_count"] == 6 and res.data["omitted_exact"] is True

    def test_the_old_gitlab_warning_is_logged_once_per_data_source(self, caplog) -> None:
        from gitlab.exceptions import GitlabHttpError

        ds, sdk = self._ds()
        sdk.http_list.side_effect = GitlabHttpError("404 Not Found", response_code=404)
        sdk.projects.get.return_value.mergerequests.get.return_value.changes.return_value = {"changes": []}

        with caplog.at_level("WARNING", logger="app.sources.external.gitlab.gitlab_data_source"):
            for iid in (1, 2, 3):
                assert ds.list_merge_request_diffs(1, iid).success
        logged_line(caplog.records, logging.WARNING, "no /diffs endpoint")

    def test_a_404_after_the_first_page_is_a_failure_not_old_gitlab(self) -> None:
        from gitlab.exceptions import GitlabHttpError

        class _GoneOnPage2(_Paged):
            def __next__(self) -> dict:
                if self.pulled == 20:
                    raise GitlabHttpError("404 Not Found", response_code=404)
                return super().__next__()

        ds, sdk = self._ds()
        sdk.http_list.return_value = _GoneOnPage2([_diff_entry(i) for i in range(50)], total=50)

        res = ds.list_merge_request_diffs(1, 7)

        assert res.success is False and res.status_code == 404
        sdk.projects.get.return_value.mergerequests.get.return_value.changes.assert_not_called()

    def test_once_cancelled_no_further_entry_is_pulled(self) -> None:
        ds, sdk = self._ds()
        paged = _Paged([_diff_entry(i) for i in range(50)], total=50)
        sdk.http_list.return_value = paged

        res = ds.list_merge_request_diffs(1, 7, cancelled=lambda: paged.pulled >= 3)

        assert res.success is False and paged.pulled == 3


def lazy_items(n: int) -> list[dict]:
    return [{"new_path": f"p{i:03d}" + "x" * 100, "old_path": f"p{i:03d}" + "x" * 100, "diff": "d"} for i in range(n)]


class TestCapDiffsAgainstAModel:
    """``_cap_diffs`` against a plain reference model on generated lists. A fresh seed each run, printed on failure;
    ``GITLAB_CAP_SEED=<n>`` replays one."""

    @staticmethod
    def _model(entries: list[dict], total: int | None, max_files: int, max_bytes: int, max_named: int,
               max_name_bytes: int) -> dict:
        kept: list[dict] = []
        used = 0
        i = 0
        while i < len(entries) and len(kept) < max_files:
            size = len((entries[i].get("diff") or "").encode())
            if used + size > max_bytes:
                break
            kept.append(entries[i])
            used += size
            i += 1
        rest = entries[i:]
        named: list[dict] = []
        spent = 0
        for e in rest:
            cost = len((e.get("new_path") or "").encode()) + len((e.get("old_path") or "").encode())
            if len(named) >= max_named or spent + cost > max_name_bytes:
                break
            spent += cost
            name = {"new_path": e.get("new_path") or "", "old_path": e.get("old_path") or "", "omitted": True,
                    "new_file": bool(e.get("new_file")), "deleted_file": bool(e.get("deleted_file")),
                    "renamed_file": bool(e.get("renamed_file"))}
            named.append({k: v for k, v in name.items()
                          if v and not (k == "old_path" and v == name["new_path"]) or k in ("new_path", "omitted")})
        stopped = len(named) < len(rest)
        omitted = len(named) + 1 if stopped else len(rest)
        exact = not stopped
        if isinstance(total, int):
            omitted, exact = max(omitted, total - len(kept)), True
        return {"changes": kept + named, "truncated": omitted > 0, "omitted_count": omitted, "omitted_exact": exact}

    def test_it_matches_the_model_on_generated_lists(self) -> None:
        import os
        import random

        from app.sources.external.gitlab.gitlab_data_source import _cap_diffs

        seed = int(os.environ.get("GITLAB_CAP_SEED") or random.SystemRandom().randrange(2**32))
        rng = random.Random(seed)
        for case in range(1500):
            n = rng.choice([0, 1, 2, 5, 30, 299, 300, 301, 400])
            alphabet = rng.choice(["x", "é", "漢", "xé\U0001f600"])
            entries = [{"new_path": f"p{case}/{i}" + alphabet * rng.choice([0, 3, 40]),
                        "old_path": f"o{case}/{i}", "new_file": rng.random() < 0.1,
                        "diff": None if rng.random() < 0.05 else alphabet * rng.choice([0, 1, 7, 50, 333])}
                       for i in range(n)]
            caps = (rng.choice([1, 3, 300]), rng.choice([0, 10, 999, 2048, 2 * 1024 * 1024]),
                    rng.choice([0, 1, 5, 5000]), rng.choice([0, 40, 400, 1024 * 1024]))
            total = rng.choice([None, n])

            got = _cap_diffs(_Paged(entries, total), *caps)

            assert got == self._model(entries, total, *caps), (seed, case, n, caps, total)

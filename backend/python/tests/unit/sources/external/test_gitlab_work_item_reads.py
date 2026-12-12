"""The GraphQL and REST reads the deleted-item check is built on, against a fake transport.

``work_item_rows`` (a batch of stored iids), ``work_item_page`` (a keyset page) and ``count_work_items``
return what GitLab shows and fail as a whole when the answer cannot be trusted: a failure must never read
as "GitLab shows nothing", because the caller removes the items the answer leaves out.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import httpx
import pytest

from app.sources.external.gitlab import gitlab_data_source as ds_module
from app.sources.external.gitlab.gitlab_data_source import (
    GitLabDataSource,
    WorkItemCount,
    WorkItemPage,
    WorkItemRow,
)

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.anyio

SPECS = Path(__file__).resolve().parents[3] / "integration" / "gitlab_simulated" / "specs"


def _node(iid: int, state: str | None = "active", notes: int = 0) -> dict:
    return {"iid": str(iid), "createdAt": "2026-01-02T03:04:05Z", "updatedAt": "2026-02-03T04:05:06.250Z",
            "userNotesCount": notes, "author": {"state": state} if state else None}


def _source(handler: Callable[[httpx.Request], httpx.Response], token: str = "tok") -> GitLabDataSource:
    ds = GitLabDataSource(MagicMock(spec=["projects"]), base_url="https://gitlab.example.com/")
    ds.token = token
    ds._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ds


def _answering(field: str, value: dict, headers: dict[str, str] | None = None) -> tuple[list[httpx.Request], GitLabDataSource]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": {"projects": {"nodes": [{field: value}]}}}, headers=headers)

    return seen, _source(handler)


def _body(request: httpx.Request) -> dict:
    return json.loads(request.content)


async def test_rows_ask_for_the_iids_of_one_project_and_read_every_field() -> None:
    seen, ds = _answering("issues", {"nodes": [_node(7, "blocked", 3), _node(9, None)]}, {"RateLimit-Remaining": "41"})

    resp = await ds.work_item_rows(42, "issues", [7, 8, 9])

    assert resp.success
    page: WorkItemPage = resp.data
    assert page.remaining == 41 and page.has_next is False
    assert page.rows == [
        WorkItemRow(7, 1767323045000, 1770091506250, 3, "blocked"),
        WorkItemRow(9, 1767323045000, 1770091506250, 0, None),   # an author GitLab no longer has
    ]
    request = seen[0]
    assert str(request.url) == "https://gitlab.example.com/api/graphql"
    assert request.headers["Authorization"] == "Bearer tok"
    assert _body(request)["variables"] == {"ids": ["gid://gitlab/Project/42"], "iids": ["7", "8", "9"]}
    assert _body(request)["query"] == ds_module.work_item_rows_query("issues")


@pytest.mark.parametrize(("kind", "field"), [("issues", "issues"), ("merge_requests", "mergeRequests")])
async def test_each_kind_reads_its_own_field(kind: str, field: str) -> None:
    seen, ds = _answering(field, {"nodes": [_node(1)]})
    assert (await ds.work_item_rows(1, kind, [1])).success
    assert f"{field}(iids: $iids, state: all, first: 100)" in _body(seen[0])["query"]


@pytest.mark.parametrize("iids", [[], list(range(1, 102))])
async def test_a_batch_of_none_or_over_a_hundred_is_refused_without_a_request(iids: list[int]) -> None:
    seen, ds = _answering("issues", {"nodes": []})
    resp = await ds.work_item_rows(1, "issues", iids)
    assert resp.success is False and seen == []


async def test_a_page_sends_the_cursor_and_the_bounds_and_reads_the_next_cursor() -> None:
    seen, ds = _answering("issues", {"pageInfo": {"endCursor": "c2", "hasNextPage": True}, "nodes": [_node(1), _node(2)]})
    after = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

    resp = await ds.work_item_page(42, "issues", "c1", created_after=after, updated_before=datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc))

    assert resp.success
    assert (resp.data.end_cursor, resp.data.has_next, [r.iid for r in resp.data.rows]) == ("c2", True, [1, 2])
    assert _body(seen[0])["variables"] == {
        "ids": ["gid://gitlab/Project/42"], "after": "c1", "createdAfter": "2026-01-01T00:00:00.000000Z", "createdBefore": None,
        "updatedAfter": None, "updatedBefore": "2026-03-01T12:00:00.000000Z"}
    assert "sort: CREATED_ASC, first: 100" in _body(seen[0])["query"]


async def test_the_first_page_has_no_cursor() -> None:
    seen, ds = _answering("mergeRequests", {"pageInfo": {"endCursor": None, "hasNextPage": False}, "nodes": []})
    resp = await ds.work_item_page(42, "merge_requests")
    assert resp.success and resp.data.rows == [] and resp.data.has_next is False
    assert _body(seen[0])["variables"]["after"] is None


async def test_the_count_is_exact_and_asks_with_a_short_timeout() -> None:
    seen, ds = _answering("issues", {"count": 12345}, {"RateLimit-Remaining": "7"})

    resp = await ds.count_work_items(42, "issues", created_before=datetime(2026, 1, 1, tzinfo=timezone.utc))

    assert resp.success and resp.data == WorkItemCount(count=12345, remaining=7)
    assert _body(seen[0])["variables"] == {"ids": ["gid://gitlab/Project/42"], "createdAfter": None,
                                           "createdBefore": "2026-01-01T00:00:00.000000Z"}
    assert seen[0].extensions["timeout"]["read"] == 15.0


async def test_a_batch_read_waits_thirty_seconds() -> None:
    seen, ds = _answering("issues", {"nodes": []})
    await ds.work_item_rows(1, "issues", [1])
    assert seen[0].extensions["timeout"]["read"] == 30.0


async def test_graphql_errors_are_a_failure_even_beside_data() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": [{"message": "Query has complexity of 400"}],
                                         "data": {"projects": {"nodes": [{"issues": {"nodes": []}}]}}})

    resp = await _source(handler).work_item_rows(1, "issues", [1])
    assert resp.success is False and "complexity" in resp.error


async def test_no_project_in_the_answer_is_a_project_not_found_not_an_empty_batch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"projects": {"nodes": []}}})

    for call in (lambda ds: ds.work_item_rows(1, "issues", [1]), lambda ds: ds.work_item_page(1, "issues"),
                 lambda ds: ds.count_work_items(1, "issues")):
        resp = await call(_source(handler))
        assert resp.success is False and resp.status_code == 404 and "Project Not Found" in resp.error


@pytest.mark.parametrize("body", [
    {"data": None},
    {"data": {"projects": None}},
    {"data": {"projects": {"nodes": [{"issues": None}]}}},     # a feature GitLab will not show: not an empty list
    {"data": {"projects": {"nodes": [{}]}}},
    {"data": {"projects": {"nodes": [{"issues": {"nodes": [{"iid": "x"}]}}]}}},   # a row that cannot be read
    {"data": {"projects": {"nodes": [{"issues": {"nodes": [{"iid": "1", "createdAt": "not a time", "updatedAt": "x"}]}}]}}},
    {"data": {"projects": {"nodes": [{"issues": {"nodes": [None]}}]}}},     # a null row: failed, not absent (deleted)
])
async def test_an_answer_that_is_not_the_expected_shape_is_a_failure(body: dict) -> None:
    resp = await _source(lambda request: httpx.Response(200, json=body)).work_item_rows(1, "issues", [1])
    assert resp.success is False and resp.data is None


@pytest.mark.parametrize("bad", [None, -1, "5", True])
async def test_a_count_that_is_not_a_whole_number_is_a_failure(bad: object) -> None:
    _, ds = _answering("issues", {"count": bad})
    assert (await ds.count_work_items(1, "issues")).success is False


async def test_a_5xx_and_a_429_keep_their_status_and_wait_time() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "12"}) if _body(request)["variables"]["iids"] == ["1"] \
            else httpx.Response(503)

    ds = _source(handler)
    limited = await ds.work_item_rows(1, "issues", [1])
    down = await ds.work_item_rows(1, "issues", [2])
    assert (limited.success, limited.status_code, limited.retry_after) == (False, 429, 12.0)
    assert (down.success, down.status_code, down.retry_after) == (False, 503, None)


async def test_a_timeout_and_a_broken_body_are_failures_that_name_themselves() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    timed_out = await _source(slow).count_work_items(1, "issues")
    assert timed_out.success is False and timed_out.error.startswith("ReadTimeout")

    garbled = await _source(lambda request: httpx.Response(200, content=b"<html>")).work_item_rows(1, "issues", [1])
    assert garbled.success is False and garbled.data is None


@pytest.mark.parametrize("method", ["list_issues", "list_merge_requests"])
def test_the_rest_lists_pass_the_iids_filter_to_gitlab(method: str) -> None:
    sdk = MagicMock(spec=["projects"])
    project = sdk.projects.get.return_value
    manager = project.issues if method == "list_issues" else project.mergerequests
    manager.list.return_value = []
    ds = GitLabDataSource(sdk)

    assert getattr(ds, method)(5, state="all", per_page=100, iids=[3, 9]).success
    assert manager.list.call_args.kwargs["iids"] == [3, 9]

    getattr(ds, method)(5, per_page=1)
    assert "iids" not in manager.list.call_args.kwargs      # no filter given: none sent


@pytest.mark.parametrize("shape", ["rows", "page", "page_min100", "page_min10", "page_min1", "count"])
@pytest.mark.parametrize("kind", ["issues", "merge_requests"])
def test_the_queries_are_the_ones_the_simulator_validated(shape: str, kind: str) -> None:
    """The simulator answers only the text it validated against its schema subset: a changed query must change both."""
    build = {"rows": ds_module.work_item_rows_query, "page": ds_module.work_item_page_query,
             "page_min100": lambda k: ds_module.work_item_page_query(k, 100, minimal=True),
             "page_min10": lambda k: ds_module.work_item_page_query(k, 10, minimal=True),
             "page_min1": lambda k: ds_module.work_item_page_query(k, 1, minimal=True),
             "count": ds_module.work_item_count_query}[shape]
    saved = (SPECS / f"work_item_{shape}_{kind}.graphql").read_text()
    assert " ".join(build(kind).split()) == " ".join(saved.split())


@pytest.mark.parametrize("first", [0, 2, 50, 101, -1])
async def test_a_page_size_the_simulator_did_not_validate_is_refused_before_any_call(first: int) -> None:
    with pytest.raises(ValueError):
        ds_module.work_item_page_query("issues", first)
    sent: list[httpx.Request] = []
    ds = GitLabDataSource(MagicMock())
    ds._http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(500)))
    with pytest.raises(ValueError):
        await ds.work_item_page(1, "issues", first=first)
    assert sent == []


def test_the_full_page_text_is_the_one_first_100_shape_and_a_minimal_page_drops_only_the_two_fields() -> None:
    full = ds_module.work_item_page_query("issues")
    assert "first: 100" in full and "userNotesCount" in full and "author { state }" in full
    minimal = ds_module.work_item_page_query("merge_requests", 1, minimal=True)
    assert "first: 1," in minimal and "nodes { iid createdAt updatedAt }" in minimal
    assert "userNotesCount" not in minimal and "author" not in minimal


def test_a_row_of_a_minimal_page_says_it_is_not_full() -> None:
    row = ds_module._work_item_row({"iid": "4", "createdAt": "2026-01-01T00:00:05Z", "updatedAt": "2026-01-01T00:00:06Z"})
    assert (row.iid, row.notes_count, row.author_state, row.full) == (4, 0, None, False)
    assert ds_module._work_item_row({"iid": "4", "createdAt": "2026-01-01T00:00:05Z", "updatedAt": "2026-01-01T00:00:06Z",
                                     "userNotesCount": 2, "author": {"state": "active"}}).full is True


async def test_a_minimal_page_of_ten_sends_that_text_and_reads_rows_that_are_not_full() -> None:
    node = {"iid": "5", "createdAt": "2026-01-02T03:04:05Z", "updatedAt": "2026-02-03T04:05:06Z"}
    seen, ds = _answering("issues", {"pageInfo": {"endCursor": "c", "hasNextPage": True}, "nodes": [node]})

    resp = await ds.work_item_page(42, "issues", "after-1", first=10, minimal=True)

    assert resp.success and resp.data.end_cursor == "c" and resp.data.has_next
    assert [(r.iid, r.full, r.notes_count, r.author_state) for r in resp.data.rows] == [(5, False, 0, None)]
    query = _body(seen[0])["query"]
    assert "first: 10," in query and "nodes { iid createdAt updatedAt }" in query
    assert _body(seen[0])["variables"]["after"] == "after-1"
    # the default is the full first:100 page
    seen2, ds2 = _answering("issues", {"pageInfo": {"endCursor": None, "hasNextPage": False}, "nodes": [_node(1)]})
    assert (await ds2.work_item_page(42, "issues")).data.rows[0].full is True
    assert "first: 100," in _body(seen2[0])["query"]


@pytest.mark.parametrize("info", [None, {}, {"hasNextPage": "yes"}, {"hasNextPage": True, "endCursor": None}])
async def test_a_page_without_usable_paging_is_a_failure_not_the_last_page(info: object) -> None:
    value = {"nodes": [_node(1)]} if info is None else {"pageInfo": info, "nodes": [_node(1)]}
    _, ds = _answering("issues", value)
    resp = await ds.work_item_page(1, "issues")
    assert resp.success is False and resp.data is None

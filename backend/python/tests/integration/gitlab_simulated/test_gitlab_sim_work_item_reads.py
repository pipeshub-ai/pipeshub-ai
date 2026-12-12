"""The data source's work-item reads against the simulator: iid batches, keyset pages, counts and ``x_total_cap``.

Needs no graph store. The simulator answers only GraphQL text it validated against its schema subset, so these
tests also hold the queries to that subset.
"""

from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import pytest
from gitlab import Gitlab

from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource
from tests.integration.gitlab_simulated.glsim import gql
from tests.integration.gitlab_simulated.glsim.model import (
    Behaviour,
    Issue,
    Project,
    User,
    World,
)
from tests.integration.gitlab_simulated.glsim.model import World as Instance
from tests.integration.gitlab_simulated.glsim.server import Server
from tests.integration.gitlab_simulated.helpers import allow_the_simulator

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.anyio


@dataclass
class Rig:
    gl: Instance
    ds: GitLabDataSource
    project: Project
    owner: User
    token: str


def _rig(monkeypatch: pytest.MonkeyPatch, behaviour: Behaviour | None = None) -> Iterator[Rig]:
    allow_the_simulator(monkeypatch)
    gl = World(behaviour)
    owner = gl.add_user("owner", "owner@x.example")
    group = gl.add_group("acme", members={owner: 50})
    project = gl.add_project(group, "widgets", files={"README.md": "# w\n"})
    token = gl.add_token(owner).value
    server = Server(gl)
    url = server.start()
    ds = GitLabDataSource(Gitlab(url, private_token=token), base_url=url)
    ds.token = token
    try:
        yield Rig(gl, ds, project, owner, token)
    finally:
        server.stop()


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    yield from _rig(monkeypatch)


@pytest.fixture
def capped(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    yield from _rig(monkeypatch, Behaviour(x_total_cap=3))


def _issues(r: Rig, n: int) -> list[Issue]:
    return [r.gl.add_issue(r.project, f"issue {i}", author=r.owner) for i in range(n)]


def _no_gaps(r: Rig) -> None:
    assert not r.gl.gaps, r.gl.gaps


async def test_the_queries_validate_against_the_schema_subset() -> None:
    problems = gql.validate_work_item_queries()
    assert len(problems) == 12
    assert {name: p for name, p in problems.items() if p} == {}


def test_a_query_with_a_field_gitlab_lacks_does_not_validate() -> None:
    text = gql.work_item_query_file("rows", "issues").read_text().replace("userNotesCount", "noteCount")
    assert gql.validate_query_text(text)
    text = gql.work_item_query_file("count", "merge_requests").read_text().replace("createdAfter: $createdAfter", "madeAfter: $createdAfter")
    assert gql.validate_query_text(text)


async def test_a_query_the_simulator_did_not_validate_is_a_gap_and_is_refused(rig: Rig) -> None:
    body = json.dumps({"query": "query { projects { nodes { issues { count } } } }", "variables": {}}).encode()
    req = urllib.request.Request(f"{rig.gl.base_url}/api/graphql", body,
                                 {"Authorization": f"Bearer {rig.token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as resp:
        assert json.load(resp)["errors"]
    assert any("other than the ones validated" in g for g in rig.gl.gaps)


async def test_rows_name_only_the_iids_gitlab_shows(rig: Rig) -> None:
    issues = _issues(rig, 5)
    rig.gl.add_note(issues[1], "hello", author=rig.owner)
    rig.gl.add_note(issues[1], "system", author=rig.owner, system=True)
    issues[2].deleted = True

    resp = await rig.ds.work_item_rows(rig.project.id, "issues", [1, 2, 3, 4, 999])

    assert resp.success, resp.error
    rows = {r.iid: r for r in resp.data.rows}
    assert sorted(rows) == [1, 2, 4]            # 3 is deleted, 999 never existed
    assert rows[2].notes_count == 1 and rows[2].author_state == "active"
    assert rows[1].created_ms <= rows[1].updated_ms
    _no_gaps(rig)


async def test_a_blocked_author_is_read_as_blocked(rig: Rig) -> None:
    ghost = rig.gl.add_user("blocked-one", "b@x.example", state="blocked")
    rig.gl.add_issue(rig.project, "by a blocked user", author=ghost)
    resp = await rig.ds.work_item_rows(rig.project.id, "issues", [1])
    assert resp.data.rows[0].author_state == "blocked"


async def test_merge_requests_are_read_the_same_way(rig: Rig) -> None:
    for i in range(3):
        rig.gl.add_mr(rig.project, f"mr {i}", author=rig.owner)
    rows = await rig.ds.work_item_rows(rig.project.id, "merge_requests", [1, 3, 7])
    assert [r.iid for r in rows.data.rows] == [1, 3]
    count = await rig.ds.count_work_items(rig.project.id, "merge_requests")
    assert count.data.count == 3
    _no_gaps(rig)


async def test_the_keyset_walk_visits_every_item_once_in_created_order(rig: Rig) -> None:
    _issues(rig, 230)
    seen: list[int] = []
    cursor: str | None = None
    pages = 0
    while True:
        resp = await rig.ds.work_item_page(rig.project.id, "issues", cursor)
        assert resp.success, resp.error
        pages += 1
        seen += [r.iid for r in resp.data.rows]
        if not resp.data.has_next:
            break
        cursor = resp.data.end_cursor
    assert (pages, seen) == (3, list(range(1, 231)))
    _no_gaps(rig)


async def test_the_walk_honours_the_created_bounds_and_an_item_deleted_mid_walk_is_not_skipped_over(rig: Rig) -> None:
    items = _issues(rig, 150)
    first = await rig.ds.work_item_page(rig.project.id, "issues")
    items[149].deleted = True                    # gone between two pages: the cursor still moves on
    second = await rig.ds.work_item_page(rig.project.id, "issues", first.data.end_cursor)
    assert [r.iid for r in second.data.rows] == list(range(101, 150)) and not second.data.has_next

    start = datetime.fromtimestamp(items[9].created_at, tz=timezone.utc)
    end = datetime.fromtimestamp(items[19].created_at, tz=timezone.utc)
    bounded = await rig.ds.work_item_page(rig.project.id, "issues", created_after=start, created_before=end)
    assert [r.iid for r in bounded.data.rows] == list(range(10, 21))


async def test_the_count_is_exact_where_the_rest_listing_gives_no_total(capped: Rig) -> None:
    _issues(capped, 5)
    listing = capped.ds.list_issues(capped.project.id, per_page=1, iterator=True)
    assert listing.success and listing.data.total is None            # above the cap GitLab leaves x-total out
    count = await capped.ds.count_work_items(capped.project.id, "issues")
    assert count.success and count.data.count == 5


async def test_below_the_cap_the_rest_listing_still_gives_its_total(rig: Rig) -> None:
    _issues(rig, 5)
    listing = rig.ds.list_issues(rig.project.id, per_page=1, iterator=True)
    assert listing.data.total == 5


@pytest.mark.parametrize("kind", ["issues", "merge_requests"])
async def test_the_rest_lists_return_only_the_iids_asked_for(rig: Rig, kind: str) -> None:
    for i in range(6):
        rig.gl.add_issue(rig.project, f"i{i}", author=rig.owner)
        rig.gl.add_mr(rig.project, f"m{i}", author=rig.owner)
    list_ = rig.ds.list_issues if kind == "issues" else rig.ds.list_merge_requests

    resp = list_(rig.project.id, state="all", per_page=100, iids=[2, 5, 99])

    assert resp.success, resp.error
    assert sorted(i.iid for i in resp.data) == [2, 5]
    assert len(list_(rig.project.id, state="all", per_page=100).data) == 6   # without the filter, all
    _no_gaps(rig)


async def test_an_unreadable_project_is_project_not_found(rig: Rig) -> None:
    outsider = rig.gl.add_user("out", "o@x.example")
    rig.project.visibility = "private"
    other = rig.gl.add_token(outsider).value
    ds = GitLabDataSource(Gitlab(rig.gl.base_url, private_token=other), base_url=rig.gl.base_url)
    ds.token = other
    for resp in (await ds.work_item_rows(rig.project.id, "issues", [1]), await ds.work_item_page(rig.project.id, "issues"),
                 await ds.count_work_items(rig.project.id, "issues"), await ds.work_item_rows(987654, "issues", [1])):
        assert resp.success is False and resp.status_code == 404 and "Project Not Found" in resp.error


async def test_a_server_failure_is_a_failure_not_an_empty_answer(rig: Rig) -> None:
    from tests.integration.gitlab_simulated.helpers import fail, on

    _issues(rig, 2)
    fail(rig, on("/api/graphql", "POST"), 503, times=1)
    down = await rig.ds.work_item_rows(rig.project.id, "issues", [1, 2])
    assert (down.success, down.status_code) == (False, 503)
    assert (await rig.ds.work_item_rows(rig.project.id, "issues", [1, 2])).success


async def test_graphql_times_are_whole_seconds_as_on_gitlab_com(rig: Rig) -> None:
    """gitlab.com answers GraphQL ``createdAt``/``updatedAt`` in whole seconds where REST gives milliseconds."""
    items = _issues(rig, 5)
    assert any(i.created_at % 1 for i in items), "the simulator's own clock must tick in milliseconds for this test to mean anything"
    for resp in (await rig.ds.work_item_page(rig.project.id, "issues"),
                 await rig.ds.work_item_rows(rig.project.id, "issues", [1, 2, 3, 4, 5])):
        assert resp.success, resp.error
        assert all(r.created_ms % 1000 == 0 and r.updated_ms % 1000 == 0 for r in resp.data.rows), [r.created_ms for r in resp.data.rows]
    # Truncated, never rounded up: a whole-second row reads at most 999 ms before the REST time the item is stored under.
    rest = {i.iid: i for i in rig.ds.list_issues(rig.project.id, state="all", per_page=100).data}
    page = await rig.ds.work_item_page(rig.project.id, "issues")
    for row in page.data.rows:
        stored_ms = int(datetime.fromisoformat(rest[row.iid].created_at.replace("Z", "+00:00")).timestamp() * 1000)
        assert 0 <= stored_ms - row.created_ms < 1000


async def test_the_updated_bounds_are_inclusive_and_apply_to_the_page_and_the_count(rig: Rig) -> None:
    """Kills a simulator that ignores ``updatedAfter`` or ``updatedBefore`` (on gitlab.com both are inclusive)."""
    items = _issues(rig, 8)
    base = 1_790_000_000
    for n, item in enumerate(items):
        item.updated_at = base + n * 10                    # whole seconds, ten apart: iid n+1
    t = lambda n: datetime.fromtimestamp(base + n * 10, tz=timezone.utc)  # noqa: E731

    after = await rig.ds.work_item_page(rig.project.id, "issues", updated_after=t(5))
    before = await rig.ds.work_item_page(rig.project.id, "issues", updated_before=t(2))
    both = await rig.ds.work_item_page(rig.project.id, "issues", updated_after=t(2), updated_before=t(5))

    assert [r.iid for r in after.data.rows] == [6, 7, 8]
    assert [r.iid for r in before.data.rows] == [1, 2, 3]
    assert [r.iid for r in both.data.rows] == [3, 4, 5, 6]
    _no_gaps(rig)


@pytest.mark.parametrize("kind", ["issues", "merge_requests"])
@pytest.mark.parametrize("first", [100, 10, 1])
async def test_a_minimal_page_walks_every_item_in_pages_of_its_size_and_has_no_notes_or_author(rig: Rig, kind: str, first: int) -> None:
    """The three minimal shapes (ladder steps of the deleted-item check) are served, validated, in the size they name."""
    for i in range(23):
        (rig.gl.add_issue if kind == "issues" else rig.gl.add_mr)(rig.project, f"t{i}", author=rig.owner)
    rig.gl.add_note((rig.project.issues if kind == "issues" else rig.project.mrs)[1], "a note", author=rig.owner)
    seen, cursor, sizes = [], None, []
    for _ in range(30):
        resp = await rig.ds.work_item_page(rig.project.id, kind, cursor, first=first, minimal=True)
        assert resp.success, resp.error
        sizes.append(len(resp.data.rows))
        assert all(not r.full and r.notes_count == 0 and r.author_state is None for r in resp.data.rows)
        seen += [r.iid for r in resp.data.rows]
        if not resp.data.has_next:
            break
        cursor = resp.data.end_cursor
    assert seen == list(range(1, 24)) and max(sizes) == min(first, 23)
    full = await rig.ds.work_item_page(rig.project.id, kind)
    assert [r.full for r in full.data.rows][:1] == [True] and full.data.rows[0].notes_count == 1
    _no_gaps(rig)

"""The text of a deleted comment or project update leaves the indexed text of its issue or project.

Linear moves nothing for it: the ``updatedAt`` of the issue or project stays, and no listing names what was deleted, with
``includeArchived`` or without (seen on a live workspace). The world is ``linear_world``'s: everything but Linear and the
store is the real code.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.sources.linear import source_reconciler
from app.connectors.sources.linear.connector import file_record_id
from app.connectors.sources.linear.discussion import (
    as_listed,
    kept,
    listed_of,
    said_on,
    stamp_of,
    with_stamp,
)
from tests.integration.graph_db.linear_workspace import (
    Comment,
    Issue,
    Project,
    ProjectUpdate,
)
from tests.support.trash_store import LIVE, TRASH
from tests.unit.connectors.sources.linear.linear_world import DAY, LinearWorld

if TYPE_CHECKING:
    from collections.abc import Callable

SECRET = "the locker code is 5519"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinearWorld:
    return LinearWorld(monkeypatch)


def _one_of_two_comments(w: LinearWorld) -> tuple[Issue, Callable[[], object]]:
    issue = w.ws.issue(w.team, "Locker", comments=[Comment(SECRET, w.alice), Comment("noted", w.alice)])
    return issue, lambda: issue.comments.pop(0)


def _the_only_comment(w: LinearWorld) -> tuple[Issue, Callable[[], object]]:
    issue = w.ws.issue(w.team, "Locker", comments=[Comment(SECRET, w.alice)])
    return issue, issue.comments.clear


def _a_comment_of_an_archived_issue(w: LinearWorld) -> tuple[Issue, Callable[[], object]]:
    issue, delete = _one_of_two_comments(w)
    issue.archived_at = w.ws.now
    return issue, delete


def _a_comment_on_a_project(w: LinearWorld) -> tuple[Project, Callable[[], object]]:
    project = w.ws.project("Move", [w.team], comments=[Comment(SECRET, w.alice)])
    return project, project.comments.clear


def _a_project_update(w: LinearWorld) -> tuple[Project, Callable[[], object]]:
    project = w.ws.project("Move", [w.team], updates=[ProjectUpdate(SECRET), ProjectUpdate("on track")])
    return project, lambda: project.updates.pop(0)


def _a_comment_on_a_project_update(w: LinearWorld) -> tuple[Project, Callable[[], object]]:
    project = w.ws.project("Move", [w.team], updates=[ProjectUpdate("on track", [Comment(SECRET, w.alice)])])
    return project, project.updates[0].comments.clear


deleted = pytest.mark.parametrize("said", [
    _one_of_two_comments, _the_only_comment, _a_comment_of_an_archived_issue, _a_comment_on_a_project,
    _a_project_update, _a_comment_on_a_project_update,
])


# ---------------------------------------------------------------------- the text goes

@deleted
async def test_a_normal_sync_takes_the_text_out(world: LinearWorld, said: Callable) -> None:
    item, delete = said(world)
    await world.sync()
    await world.index()
    assert SECRET in world.indexed[item.id]
    updated_at = item.updated_at

    delete()
    await world.sync()

    assert item.updated_at == updated_at, "Linear leaves it alone"
    assert await world.index() == [item.id], "indexed again once"
    assert SECRET not in world.indexed[item.id]

    await world.sync()
    assert await world.index() == [], "nothing changed since"
    assert world.calls("issues") == world.calls("project") == 0, "nothing was read again"


@deleted
async def test_a_full_sync_takes_the_text_out(world: LinearWorld, said: Callable) -> None:
    item, delete = said(world)
    await world.sync()
    await world.index()

    delete()
    await world.full_sync()

    assert await world.index() == [item.id]
    assert SECRET not in world.indexed[item.id]
    await world.full_sync()
    assert await world.index() == []


async def test_a_file_only_the_deleted_comment_linked_goes_too(world: LinearWorld) -> None:
    kept, gone = world.ws.upload("kept.pdf", b"%PDF kept"), world.ws.upload("gone.pdf", b"%PDF gone")
    issue = world.ws.issue(world.team, "Locker", description=f"[kept.pdf]({kept})",
                           comments=[Comment(f"[gone.pdf]({gone})", world.alice)])
    await world.sync()
    await world.index()

    issue.comments.clear()
    await world.sync()

    assert world.trash.where(file_record_id(gone, issue.id)) == TRASH
    assert world.trash.where(file_record_id(kept, issue.id)) == LIVE


async def test_written_and_deleted_between_two_checks_of_a_large_workspace(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check that costs many requests runs once a day. A comment indexed and deleted in between was in neither listing."""
    monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    issue, _ = _one_of_two_comments(world)
    await world.sync()
    await world.sync()      # the first check
    await world.index()
    now = world.ws.tick()
    issue.comments.append(Comment("pasted by mistake", world.alice, created_at=now, updated_at=now))
    await world.sync()
    await world.index()
    assert "pasted by mistake" in world.indexed[issue.id]

    issue.comments.pop()
    await world.sync()
    assert await world.index() == [] and world.calls("commentActivity") == 1, "only the listing of what is new"

    world.ws.tick(DAY)
    await world.sync()
    assert await world.index() == [issue.id]
    assert "pasted by mistake" not in world.indexed[issue.id]


# ---------------------------------------------------------------------- nothing else is indexed again

async def test_a_new_comment_is_indexed_once(world: LinearWorld) -> None:
    issue, _ = _one_of_two_comments(world)
    project, _ = _a_project_update(world)
    await world.sync()
    await world.index()

    now = world.ws.tick()
    issue.comments.append(Comment("later", world.alice, created_at=now, updated_at=now))
    project.updates.append(ProjectUpdate("at risk", created_at=now, updated_at=now))
    await world.sync()

    assert sorted(world.trash.events) == sorted((world.trash.row(i.id)["_key"], "updateRecord") for i in (issue, project))
    await world.index()
    assert "later" in world.indexed[issue.id] and "at risk" in world.indexed[project.id]


async def test_a_comment_edited_before_a_full_sync_is_indexed_by_it(world: LinearWorld) -> None:
    """A full sync forgets since when it has to look for comments."""
    issue, _ = _the_only_comment(world)
    await world.sync()
    await world.index()

    issue.comments[0].body, issue.comments[0].updated_at = "moved to locker 7", world.ws.tick()
    await world.full_sync()

    assert await world.index() == [issue.id]
    assert SECRET not in world.indexed[issue.id] and "locker 7" in world.indexed[issue.id]


async def test_an_issue_that_names_other_comments_than_the_listing_is_read_again_once(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing may leave out what the issue itself names. That is no deletion, and must not cost a read on every sync."""
    issue = world.ws.issue(world.team, "Locker", comments=[Comment("unlisted", world.alice), Comment(SECRET, world.alice)])
    listing = world.ws._root_comments

    def without_the_first(args: dict[str, Any]) -> dict[str, Any]:
        page = listing(args)
        return {**page, "nodes": [n for n in page["nodes"] if n["body"] != "unlisted"]}

    monkeypatch.setattr(world.ws, "_root_comments", without_the_first)
    await world.sync()
    await world.index()

    await world.sync()
    assert (await world.index(), world.calls("issues")) == ([], 1)
    await world.sync()
    assert (await world.index(), world.calls("issues")) == ([], 0)

    issue.comments.pop()
    await world.sync()
    assert await world.index() == [issue.id]
    assert SECRET not in world.indexed[issue.id] and "unlisted" in world.indexed[issue.id]
    for _ in range(2):
        await world.sync()
    assert (await world.index(), world.calls("issues")) == ([], 0)


def _the_listing_leaves_out(w: LinearWorld, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    listing = w.ws._root_comments

    def without_it(args: dict[str, Any]) -> dict[str, Any]:
        page = listing(args)
        return {**page, "nodes": [n for n in page["nodes"] if n["body"] != body]}

    monkeypatch.setattr(w.ws, "_root_comments", without_it)


async def test_a_deleted_comment_the_listing_left_out_is_gone_within_a_day(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the issue itself named it, so the listing stays as it was: such an issue is read again once a day."""
    issue, delete = _one_of_two_comments(world)
    _the_listing_leaves_out(world, monkeypatch, SECRET)
    await world.sync()
    await world.index()
    await world.sync()
    world.restart()
    await world.sync()
    assert (await world.index(), world.calls("issues")) == ([], 0), "nor does a restart have it read again"
    assert SECRET in world.indexed[issue.id]

    delete()
    world.ws.tick(DAY)
    await world.sync()

    assert await world.index() == [issue.id]
    assert SECRET not in world.indexed[issue.id] and "noted" in world.indexed[issue.id]
    for _ in range(2):
        world.ws.tick(DAY)
        await world.sync()
        assert (await world.index(), world.calls("issues")) == ([], 0), "the issue and the listing name the same now"


async def test_of_many_issues_the_listing_leaves_a_comment_out_of_some_are_read_a_day_and_each_has_its_turn(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.connectors.sources.linear.source_reconciler.LEFT_OUT_READS_A_DAY", 2)
    of = [_one_of_two_comments(world) for _ in range(5)]
    _the_listing_leaves_out(world, monkeypatch, SECRET)
    await world.sync()
    await world.index()
    await world.sync()
    for _, delete in of:
        delete()

    gone: list[str] = []
    for _ in range(3):
        world.ws.tick(DAY)
        await world.sync()
        gone += (today := await world.index())
        assert 1 <= len(today) <= 2
        await world.sync()
        assert await world.index() == [], "once a day"

    assert sorted(gone) == sorted(issue.id for issue, _ in of)
    assert not any(SECRET in world.indexed[issue.id] for issue, _ in of)


@pytest.mark.parametrize("days", [1, 3])
async def test_each_has_its_turn_however_many_days_lie_between_two_syncs(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch, days: int,
) -> None:
    """Six of them, two a day: with the third sync all have been read, each once."""
    monkeypatch.setattr("app.connectors.sources.linear.source_reconciler.LEFT_OUT_READS_A_DAY", 2)
    issues = [_one_of_two_comments(world)[0].id for _ in range(6)]
    _the_listing_leaves_out(world, monkeypatch, SECRET)
    await world.sync()
    await world.index()
    await world.sync()
    read: list[str] = []
    refresh = world.connector._refresh_issues
    monkeypatch.setattr(
        world.connector, "_refresh_issues", lambda ids, *args, **kwargs: read.extend(ids) or refresh(ids, *args, **kwargs))

    for _ in range(3):
        world.ws.tick(days * DAY)
        await world.sync()

    assert sorted(read) == sorted(issues)
    assert await world.index() == [], "nothing was deleted"


async def test_a_project_the_listing_leaves_a_comment_out_of_is_indexed_again_only_when_it_says_something_else(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its revision ends with what its links and grants are compared by."""
    project = world.ws.project("Move", [world.team], comments=[Comment(SECRET, world.alice), Comment("noted", world.alice)])
    _the_listing_leaves_out(world, monkeypatch, SECRET)
    await world.sync()
    await world.index()
    await world.sync()

    for _ in range(3):
        world.ws.tick(DAY)
        await world.sync()
        assert await world.index() == []
        assert world.calls("project") == 1, "read once a day"
        await world.sync()
        assert (await world.index(), world.calls("project")) == ([], 0)

    project.comments.pop(0)
    world.ws.tick(DAY)
    await world.sync()
    assert await world.index() == [project.id]
    assert SECRET not in world.indexed[project.id] and "noted" in world.indexed[project.id]


async def test_a_full_sync_indexes_nothing_again_for_a_comment_the_listing_leaves_out(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_of_two_comments(world)
    world.ws.project("Move", [world.team], comments=[Comment(SECRET, world.alice), Comment("noted", world.alice)])
    _the_listing_leaves_out(world, monkeypatch, SECRET)
    await world.sync()
    await world.index()
    await world.sync()

    await world.full_sync()
    assert await world.index() == []


async def test_an_issue_the_date_filter_leaves_out_is_not_read(world: LinearWorld) -> None:
    issue, delete = _one_of_two_comments(world)
    await world.sync()
    await world.index()
    world.filters["created"] = {
        "operator": "is_after", "type": "datetime", "value": {"start": world.ws.tick(), "end": None}}
    await world.full_sync()

    delete()
    await world.sync()

    assert (await world.index(), world.calls("issues")) == ([], 0)
    assert world.trash.where(issue.id) == LIVE


# ---------------------------------------------------------------------- records an older version stored

@deleted
async def test_after_an_update_the_next_deletion_is_seen(world: LinearWorld, said: Callable) -> None:
    item, delete = said(world)
    await world.sync()
    await world.index()
    world.stored_by_an_older_version()

    await world.sync()
    assert await world.index() == [], "an update alone indexes nothing again"

    delete()
    await world.sync()
    assert await world.index() == [item.id]
    assert SECRET not in world.indexed[item.id]


async def test_a_full_sync_after_an_update_clears_what_was_deleted_before_it(world: LinearWorld) -> None:
    issue, delete = _the_only_comment(world)
    other, _ = _one_of_two_comments(world)
    await world.sync()
    await world.index()
    world.stored_by_an_older_version()
    delete()

    await world.sync()
    assert await world.index() == [], "nothing says that this one ever had a comment"
    await world.full_sync()

    assert sorted(await world.index()) == sorted([issue.id, other.id]), "each is read once more, to be sure of its text"
    assert SECRET not in world.indexed[issue.id]
    await world.full_sync()
    assert await world.index() == []


# ---------------------------------------------------------------------- when Linear fails

@pytest.mark.parametrize("failing, when", [
    ("issues", lambda _variables: True),                                  # the read of the issue
    ("commentactivity", lambda variables: "filter" not in variables),     # the listing to compare with
])
async def test_what_could_not_be_read_is_tried_again(
    world: LinearWorld, failing: str, when: Callable[[dict[str, Any]], bool],
) -> None:
    issue, delete = _one_of_two_comments(world)
    await world.sync()
    await world.index()
    before = world.revision(issue.id)

    delete()
    world.ws.failing[failing] = when
    await world.sync(trouble=True)
    assert await world.index() == [] and world.revision(issue.id) == before

    del world.ws.failing[failing]
    await world.sync()
    assert await world.index() == [issue.id]
    assert SECRET not in world.indexed[issue.id]


@pytest.mark.parametrize("failing", ["another team", "its own team"])
async def test_a_team_that_cannot_be_read_from_the_beginning_stops_no_check(world: LinearWorld, failing: str) -> None:
    """It is read from the beginning in every sync until that succeeds."""
    issue, delete = _one_of_two_comments(world)
    await world.sync()
    await world.index()
    delete()
    team = world.team
    if failing == "another team":
        team = world.ws.team("NEW", members=[world.me])
        world.ws.issue(team, "First")
    else:
        world.trash.graph.sync_points.clear()
    world.ws.failing["issues"] = lambda variables: team.id in str(variables["filter"])

    for _ in range(2):
        await world.sync(trouble=True)

    assert await world.index() == [issue.id]
    assert SECRET not in world.indexed[issue.id]


async def test_an_issue_linear_leaves_out_of_its_answer_is_asked_for_again(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue, delete = _one_of_two_comments(world)
    await world.sync()
    await world.index()
    delete()
    answer = world.ws._root_issues
    with monkeypatch.context() as once:
        once.setattr(world.ws, "_root_issues", lambda args: {**answer(args), "nodes": []} if "id" in args["filter"] else answer(args))
        await world.sync()
    assert await world.index() == []

    await world.sync()

    assert await world.index() == [issue.id]
    assert SECRET not in world.indexed[issue.id]


async def test_one_that_cannot_be_read_does_not_hold_the_others(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.connectors.sources.linear.connector.ISSUE_REFRESH_BATCH", 1)
    first, delete_first = _one_of_two_comments(world)
    second, delete_second = _one_of_two_comments(world)
    await world.sync()
    await world.index()

    delete_first()
    delete_second()
    world.ws.failing["issues"] = lambda variables: first.id in str(variables)
    await world.sync(trouble=True)

    assert await world.index() == [second.id]


# ---------------------------------------------------------------------- the stamp

def test_the_stamp_needs_every_list_read_to_its_end() -> None:
    comments = {"nodes": [{"id": "c2", "updatedAt": "t2"}, {"id": "c1", "updatedAt": "t1"}]}
    assert said_on({"comments": comments}) == {"c1@t1", "c2@t2"}
    assert with_stamp("5", {"comments": comments}) == with_stamp("5", {"comments": {"nodes": comments["nodes"][::-1]}})
    for unread in ({}, {"comments": None}, {"comments": {**comments, "pageInfo": {"hasNextPage": True}}},
                   {"comments": comments, "projectUpdates": {"nodes": [{"id": "u1"}]}}):
        assert said_on(unread) is None
        assert with_stamp("5", unread) == "5"
    assert with_stamp(None, {"comments": comments}) is None


def test_the_listing_s_stamp_stands_beside_the_text_s_own() -> None:
    listed, later = "0" * 16, "1" * 16
    assert stamp_of("5") is stamp_of("5:aaaa:bbbb") is stamp_of("5:caaa:bbbb") is stamp_of(None) is None
    # A project's revision goes on with what its links and grants are compared by.
    for rest in ("", ":aaaa:bbbb"):
        own = with_stamp("5", {"comments": {"nodes": []}}) + rest
        assert as_listed(f"5{rest}", listed) == as_listed(f"5:c~{later}{rest}", listed) == f"5:c~{listed}{rest}"
        assert as_listed(own, listed) == as_listed(as_listed(own, later), listed) == f"5:c={stamp_of(own)}~{listed}{rest}"
        assert (stamp_of(as_listed(own, listed)), listed_of(as_listed(own, listed)), listed_of(own)) == (stamp_of(own), listed, None)
        assert (stamp_of(f"5:c~{listed}{rest}"), listed_of(f"5:c~{listed}{rest}")) == (listed, listed)

        # Read again, it keeps the listing it was compared with for as long as it says the same.
        assert kept(as_listed(own, listed), own) == as_listed(own, listed)
        for stored, read in ((as_listed(own, listed), f"6{own[1:]}"), (f"5:c~{listed}{rest}", own), (own, own), (None, own), (own, None)):
            assert kept(stored, read) == read

"""An issue or project that leaves the sync goes with the next normal sync, with what hangs on it, as after a full sync.

It leaves when it moves to a team the sync does not cover, or is edited after the end of the date filter. No listing of
the synced teams names it as gone: Linear's team filter also returns what is in their sub-teams (seen on a live
workspace), and a search that stops at the end of the filter does not return it at all. What stays by mistake keeps its
old readers. The world is ``linear_world``'s: everything but Linear and the store is the real code.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.linear import source_reconciler
from app.connectors.sources.linear.connector import file_record_id
from app.connectors.sources.linear.cycles import (
    cycle_external_id,
    cycles_sync_point_key,
)
from tests.integration.graph_db.linear_workspace import (
    Attachment,
    Comment,
    Document,
    Issue,
    Link,
    Project,
    Team,
)
from tests.support.trash_store import LIVE, TRASH
from tests.unit.connectors.sources.linear.linear_world import DAY, LinearWorld

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinearWorld:
    return LinearWorld(monkeypatch)


@pytest.fixture(params=["checked with every sync", "checked once a day"])
def size(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """The check that lists every id runs with each sync, or once a day where that is expensive."""
    if request.param != "checked with every sync":
        monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    return request.param


def _issue(w: LinearWorld, team: Team | None = None, title: str = "Salary bands", parent: Issue | None = None) -> tuple[Issue, list[str]]:
    """An issue with a document, an attachment and two linked files, and the ids of the five records."""
    in_text, in_comment = w.ws.upload("plan.pdf", b"%PDF plan"), w.ws.upload("photo.pdf", b"%PDF photo")
    issue = w.ws.issue(
        team or w.team, title, description=f"[plan.pdf]({in_text})", parent=parent,
        comments=[Comment(f"[photo.pdf]({in_comment})", w.alice)], documents=[Document("Spec", "the spec")],
        attachments=[Attachment("PR", "https://git.example/1")])
    return issue, [issue.id, issue.documents[0].id, issue.attachments[0].id,
                   file_record_id(in_text, issue.id), file_record_id(in_comment, issue.id)]


def _project(w: LinearWorld, *teams: Team) -> tuple[Project, list[str]]:
    in_text = w.ws.upload("budget.pdf", b"%PDF budget")
    project = w.ws.project(
        "Pay review", list(teams), content=f"[budget.pdf]({in_text})", documents=[Document("Plan", "the plan")],
        links=[Link("Board", "https://board.example")])
    return project, [project.id, project.documents[0].id, project.links[0].id, file_record_id(in_text, project.id)]


def _only(w: LinearWorld, *teams: Team) -> None:
    w.filters["team_ids"] = {"operator": "in", "value": [t.id for t in teams], "type": "list"}


def _until(w: LinearWorld, days: int) -> None:
    w.filters["modified"] = {"operator": "is_before", "value": {"start": None, "end": w.ws.now + days * DAY}, "type": "datetime"}


def _where(w: LinearWorld, ids: list[str]) -> set[str | None]:
    return {w.trash.where(i) for i in ids}


def _filed_under(w: LinearWorld, ids: list[str]) -> set[str]:
    return {w.trash.row(i)["externalGroupId"] for i in ids}


def _reached_through(w: LinearWorld, external_id: str) -> str:
    """The team whose readers read the record: up from what it takes its access from, all of it live."""
    seen = []
    while w.trash.row(external_id) is not None if external_id not in {t.id for t in w.ws.teams} else False:
        assert w.trash.where(external_id) == LIVE, f"{external_id} is in the trash, under it is {seen}"
        seen.append(external_id)
        (external_id,) = w.trash.inherits_from(external_id)
    return next(t.key for t in w.ws.teams if t.id == external_id)


def _above(w: LinearWorld, external_id: str) -> tuple[str, str]:
    """The key and the collection of what the record takes its access from."""
    node = f"{CollectionNames.RECORDS.value}/{w.trash.row(external_id)['_key']}"
    (edge,) = w.trash.graph.get_edges_from_node(node, CollectionNames.INHERIT_PERMISSIONS.value)
    collection, _, key = edge["_to"].partition("/")
    return key, collection


async def _synced(w: LinearWorld) -> None:
    await w.sync()
    await w.sync()      # in a large workspace, the first check of all
    await w.index()


# ---------------------------------------------------------------------- to a team outside the sync

OUTSIDE: dict[str, Callable[[LinearWorld], Team]] = {
    "private sub-team": lambda w: w.ws.team("SUB", visibility="private", parent=w.team, members=[w.me]),
    "public sub-team": lambda w: w.ws.team("SUB", parent=w.team, members=[w.me]),
    "sub-team of a sub-team": lambda w: w.ws.team(
        "DEEP", visibility="private", parent=w.ws.team("SUB", parent=w.team, members=[w.me]), members=[w.me]),
    "another team": lambda w: w.ws.team("OPS", visibility="private", members=[w.me]),
}


@pytest.mark.parametrize("ends", [None, 1, 400])
@pytest.mark.parametrize("to", OUTSIDE)
async def test_an_issue_that_moves_out_goes_with_everything(world: LinearWorld, size: str, to: str, ends: int | None) -> None:
    outside = OUTSIDE[to](world)
    _only(world, world.team)
    if ends:
        _until(world, ends)
    issue, ids = _issue(world)
    part, part_ids = _issue(world, title="Part", parent=issue)
    kept, kept_ids = _issue(world, title="Kept")
    await _synced(world)
    world.ws.tick(2 * DAY)
    if size == "checked once a day":
        await world.sync()      # today's check is over

    world.ws.move(issue, outside)
    await world.sync()

    assert part.team is outside
    assert _where(world, [*ids, *part_ids]) == {TRASH}
    assert _where(world, kept_ids) == {LIVE}
    assert await world.index() == []


async def test_a_sub_issue_linear_does_not_mark_as_changed_goes_too(world: LinearWorld) -> None:
    outside = OUTSIDE["private sub-team"](world)
    _only(world, world.team)
    issue, ids = _issue(world)
    part, part_ids = _issue(world, title="Part", parent=issue)
    await _synced(world)

    issue.team = part.team = outside
    await world.sync()

    assert _where(world, [*ids, *part_ids]) == {TRASH}


@pytest.mark.parametrize("ends", [None, 1])
@pytest.mark.parametrize("to", OUTSIDE)
async def test_a_project_that_moves_out_goes_with_everything(world: LinearWorld, to: str, ends: int | None) -> None:
    outside = OUTSIDE[to](world)
    _only(world, world.team)
    if ends:
        _until(world, ends)
    project, ids = _project(world, world.team)
    kept, kept_ids = _project(world, world.team, outside)
    await _synced(world)
    world.ws.tick(2 * DAY)

    world.ws.change(project, teams=[outside])
    await world.sync()

    assert _where(world, ids) == {TRASH}
    assert _where(world, kept_ids) == {LIVE}


@pytest.mark.parametrize("ends", [None, 1])
@pytest.mark.parametrize("to", OUTSIDE)
async def test_a_project_that_loses_its_last_synced_team_goes(world: LinearWorld, to: str, ends: int | None) -> None:
    """Linear does not mark the project as changed, and its own listing for the synced team may still return it."""
    outside = OUTSIDE[to](world)
    _only(world, world.team)
    if ends:
        _until(world, ends)
    project, ids = _project(world, world.team, outside)
    await _synced(world)
    world.ws.tick(2 * DAY)

    project.teams = [outside]
    await world.sync()

    assert _where(world, ids) == {TRASH}


async def test_what_is_written_there_is_never_stored(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The documents are read before the check that takes the issue and the project away."""
    outside = OUTSIDE["private sub-team"](world)
    _only(world, world.team)
    issue, _ = _issue(world)
    project, _ = _project(world, world.team)
    await _synced(world)
    world.ws.move(issue, outside)
    world.ws.change(project, teams=[outside])
    now = world.ws.tick()
    for item in (issue, project):
        item.documents.append(Document("Names", "who earns what", created_at=now, updated_at=now))
    stored: list[str] = []
    save = world.trash.processor.on_new_records

    async def spy(records: list[tuple[Any, list[Any]]]) -> object:
        stored.extend(r.external_record_id for r, _ in records)
        return await save(records)

    monkeypatch.setattr(world.trash.processor, "on_new_records", spy)
    await world.sync()

    assert not {issue.documents[-1].id, project.documents[-1].id} & set(stored)
    assert world.trash.where(issue.id) == world.trash.where(project.id) == TRASH


# ---------------------------------------------------------------------- to another synced team

@pytest.mark.parametrize("ends", [None, 400])
async def test_an_issue_that_moves_within_the_sync_is_filed_there(world: LinearWorld, size: str, ends: int | None) -> None:
    sec = world.ws.team("SEC", visibility="private", members=[world.me])
    if ends:
        _until(world, ends)
    issue, ids = _issue(world)
    await _synced(world)

    world.ws.move(issue, sec)
    await world.sync()

    assert _where(world, ids) == {LIVE} and _filed_under(world, ids) == {sec.id}


@pytest.mark.parametrize("ends", [None, 1])
async def test_one_stored_under_the_wrong_team_is_put_right(world: LinearWorld, ends: int | None) -> None:
    """Nothing says that it changed: a sub-issue that went along, or a move the search for changes left out before."""
    sec = world.ws.team("SEC", visibility="private", members=[world.me])
    if ends:
        _until(world, ends)
    issue, ids = _issue(world)
    project, project_ids = _project(world, world.team)
    await _synced(world)
    world.ws.tick(2 * DAY)
    changed_at = world.ws.now
    issue.team, project.teams = sec, [sec]
    if ends:
        issue.updated_at = project.updated_at = changed_at
        world.ws.tick()
        for point in world.trash.graph.sync_points.values():      # the searches for changes are past it
            if point.get("last_sync_time"):
                point["last_sync_time"] = world.ws.now

    await world.sync()

    if ends:
        assert _where(world, [*ids, *project_ids]) == {TRASH}, "edited after the end"
    else:
        assert _where(world, [*ids, *project_ids]) == {LIVE} and _filed_under(world, [*ids, *project_ids]) == {sec.id}
        assert world.team.id not in world.trash.readers(project.id)


# ---------------------------------------------------------------------- past the end of the date filter

@pytest.mark.parametrize("change", ["moved", "a file taken out", "a team taken off"])
async def test_what_is_edited_after_the_end_goes_with_everything(world: LinearWorld, size: str, change: str) -> None:
    """Whatever the edit was: a full sync does not read it any more either."""
    sec = world.ws.team("SEC", visibility="private", members=[world.me])
    _until(world, 1)
    issue, ids = _issue(world)
    project, project_ids = _project(world, world.team, sec)
    kept, kept_ids = _issue(world, title="Kept")
    kept_project, kept_project_ids = _project(world, world.team, sec)
    await _synced(world)
    world.ws.tick(2 * DAY)

    if change == "moved":
        world.ws.move(issue, sec)
    else:
        world.ws.change(issue, description="nothing linked any more")
    world.ws.change(project, **({"teams": [sec]} if change != "a file taken out" else {"content": "nothing linked"}))
    await world.sync()

    assert _where(world, [*ids, *project_ids]) == {TRASH}
    assert _where(world, [*kept_ids, *kept_project_ids]) == {LIVE}
    await world.index()
    await world.sync()
    assert _where(world, [*ids, *project_ids]) == {TRASH} and await world.index() == [], "it does not come back"


async def test_an_end_that_is_still_to_come_changes_nothing(world: LinearWorld) -> None:
    _until(world, 5)
    issue, ids = _issue(world)
    await _synced(world)
    world.ws.change(issue, title="New title")
    await world.sync()
    assert "New title" in world.trash.row(issue.id)["recordName"] and _where(world, ids) == {LIVE}

    world.ws.tick(6 * DAY)
    await world.sync()
    assert _where(world, ids) == {LIVE}, "last edited before the end"
    world.ws.change(issue, title="Too late")
    await world.sync()
    assert _where(world, ids) == {TRASH}


async def test_a_comment_after_the_end_reaches_an_issue_inside_the_window(world: LinearWorld) -> None:
    """It does not move the issue's own date, so a full sync reads the issue, with the comment."""
    _until(world, 1)
    issue, ids = _issue(world)
    await _synced(world)
    now = world.ws.tick(2 * DAY)
    issue.comments.append(Comment("written later", world.alice, created_at=now, updated_at=now))

    await world.sync()

    assert await world.index() == [issue.id] and "written later" in world.indexed[issue.id]
    assert _where(world, ids) == {LIVE}


# ---------------------------------------------------------------------- the sub-issues that stay

def _three_levels(w: LinearWorld) -> dict[str, Issue]:
    top = _issue(w, title="Top")[0]
    middle = _issue(w, title="Middle", parent=top)[0]
    return {"top": top, "middle": middle, "low": _issue(w, title="Low", parent=middle)[0]}


@pytest.mark.parametrize("leaving", [["top"], ["middle"], ["top", "middle"], ["middle", "top"]])
@pytest.mark.parametrize("how", ["edited after the end", "moved out"])
async def test_sub_issues_inside_the_sync_keep_their_readers(
    world: LinearWorld, size: str, how: str, leaving: list[str],
) -> None:
    outside = OUTSIDE["private sub-team"](world)
    _only(world, world.team)
    if how == "edited after the end":
        _until(world, 1)
    levels = _three_levels(world)
    await _synced(world)
    world.ws.tick(2 * DAY)

    for name in leaving:
        world.ws.change(levels[name], **({"team": outside} if how == "moved out" else {"title": f"{name}, edited"}))
    await world.sync()

    for name, issue in levels.items():
        assert world.trash.where(issue.id) == (TRASH if name in leaving else LIVE), name
        if name not in leaving:
            for external_id in (issue.id, issue.documents[0].id):
                assert _reached_through(world, external_id) == world.team.key, name


@pytest.mark.parametrize("how", ["edited after the end", "moved out"])
async def test_a_sub_issue_read_again_while_its_parent_is_away(world: LinearWorld, how: str) -> None:
    """A full sync and a comment read it again. Under a parent in the trash nobody could read it."""
    outside = OUTSIDE["private sub-team"](world)
    _only(world, world.team)
    if how == "edited after the end":
        _until(world, 1)
    levels = _three_levels(world)
    await _synced(world)
    now = world.ws.tick(2 * DAY)
    world.ws.change(levels["middle"], **({"team": outside} if how == "moved out" else {"title": "edited"}))
    await world.sync()

    levels["low"].comments.append(Comment("read me again", world.alice, created_at=now, updated_at=world.ws.now))
    await world.sync()
    assert "read me again" in world.indexed.get(levels["low"].id, "") or levels["low"].id in await world.index()
    assert _reached_through(world, levels["low"].id) == world.team.key

    await world.full_sync()
    assert world.trash.where(levels["middle"].id) == TRASH
    assert _reached_through(world, levels["low"].id) == _reached_through(world, levels["low"].documents[0].id) == world.team.key


async def test_one_edited_with_its_parent_around_the_end(world: LinearWorld) -> None:
    """Both changed since the last sync: the sub-issue still before the end, its parent after it. They share a page."""
    levels = _three_levels(world)
    _until(world, 1)
    await _synced(world)
    world.ws.change(levels["low"], title="In time")
    world.ws.tick(2 * DAY)
    world.ws.change(levels["middle"], title="Too late")

    await world.sync()

    assert world.trash.where(levels["middle"].id) == TRASH
    assert "In time" in world.trash.row(levels["low"].id)["recordName"]
    assert _reached_through(world, levels["low"].id) == world.team.key


async def test_the_parent_comes_back(world: LinearWorld) -> None:
    outside = OUTSIDE["private sub-team"](world)
    _only(world, world.team)
    levels = _three_levels(world)
    top, middle, low = levels.values()
    await _synced(world)
    world.ws.change(middle, team=outside)
    await world.sync()
    assert world.trash.inherits_from(low.id) == {top.id}

    world.ws.change(middle, team=world.team)
    await world.sync()
    assert world.trash.inherits_from(middle.id) == {top.id}
    assert _reached_through(world, middle.id) == _reached_through(world, low.id) == world.team.key

    await world.full_sync()
    assert world.trash.inherits_from(low.id) == {middle.id}


@pytest.fixture
def two_teams(world: LinearWorld) -> tuple[Team, Team, Team]:
    """Two private teams with nobody in common, and one the filter leaves out."""
    ops, sec = (world.ws.team(key, visibility="private", members=[world.me]) for key in ("OPS", "SEC"))
    outside = world.ws.team("OUT", members=[world.me])
    _only(world, world.team, ops, sec)
    return ops, sec, outside


@pytest.mark.parametrize("away", ["in a team outside the sync", "outside the date window"])
@pytest.mark.parametrize("first", ["OPS", "SEC", "ENG"])
async def test_a_stub_lends_no_access_to_a_sub_issue_of_another_team(
    world: LinearWorld, two_teams: tuple[Team, Team, Team], first: str, away: str,
) -> None:
    """A parent the sync does not cover stands here as a stub, filed under the team of the sub-issue stored first. That
    team, or everybody when it is public, must not read the sub-issues of the others."""
    teams = {t.key: t for t in (world.team, *two_teams)}
    parent = _issue(world, teams["OPS" if away == "outside the date window" else "OUT"], "Parent")[0]
    above = _issue(world, parent.team, "Above")[0]
    parent.parent = above
    if away == "outside the date window":
        world.ws.tick(2 * DAY)
        world.filters["created"] = {"operator": "is_after", "value": {"start": world.ws.now, "end": None}, "type": "datetime"}
    parts = {key: _issue(world, teams[key], f"Part in {key}", parent=parent)[0]
             for key in sorted(("OPS", "SEC", "ENG"), key=lambda k: k != first)}
    # The one stored first is alone in the first sync; the others arrive with the next, or with a full one.
    later = [p for key, p in parts.items() if key != first]
    world.ws.issues = [i for i in world.ws.issues if i not in later]
    await world.sync()
    assert world.trash.row(parent.id)["externalGroupId"] == teams[first].id
    world.ws.issues += later
    now = world.ws.tick()
    for part in later:
        part.created_at = part.updated_at = now

    for sync in (world.sync, world.sync, world.full_sync):
        await sync()
        for key, part in parts.items():
            for external_id in (part.id, part.documents[0].id, part.attachments[0].id):
                assert _reached_through(world, external_id) == key


async def test_a_sub_issue_two_levels_under_a_stub(world: LinearWorld, two_teams: tuple[Team, Team, Team]) -> None:
    """Its own parent is there in full, in the team the stub is filed under."""
    ops, sec, outside = two_teams
    top = _issue(world, outside, "Outside")[0]
    middle = _issue(world, ops, "In OPS", parent=top)[0]
    low = _issue(world, sec, "In SEC", parent=middle)[0]
    for sync in (world.sync, world.sync, world.full_sync):
        await sync()
        assert (_reached_through(world, middle.id), _reached_through(world, low.id)) == ("OPS", "SEC")
        assert _reached_through(world, low.documents[0].id) == "SEC"


@pytest.mark.parametrize("wrong", ["the sub-issue", "the stub above it"])
async def test_one_stored_under_a_stub_of_another_team_is_put_right(
    world: LinearWorld, two_teams: tuple[Team, Team, Team], wrong: str,
) -> None:
    """As it was stored before: nothing changes in Linear, and the next check finds it."""
    ops, sec, outside = two_teams
    above, other = _issue(world, outside, "Above")[0], _issue(world, outside, "Other")[0]
    parent = _issue(world, outside, "Parent", parent=above)[0]
    first = _issue(world, ops, "In OPS", parent=parent)[0]
    second = _issue(world, sec, "In SEC", parent=other)[0]
    await world.sync()
    assert _reached_through(world, first.id) == "OPS" and _reached_through(world, second.id) == "SEC"

    child, stub = (first, other) if wrong == "the sub-issue" else (parent, other)
    (child if child is not first else first).parent = other
    row = world.trash.row(child.id)
    row["externalParentId"] = stub.id
    world.trash.graph.delete_edge(CollectionNames.INHERIT_PERMISSIONS.value, row["_key"], CollectionNames.RECORDS.value,
                                  *_above(world, child.id))
    world.trash.graph.add_edge(CollectionNames.INHERIT_PERMISSIONS.value, {
        "_from": f"{CollectionNames.RECORDS.value}/{row['_key']}",
        "_to": f"{CollectionNames.RECORDS.value}/{world.trash.row(stub.id)['_key']}"})
    assert _reached_through(world, first.id) == "SEC", "OPS's issue, read by SEC"

    for _ in range(2):
        await world.sync()
        assert _reached_through(world, first.id) == "OPS" and _reached_through(world, second.id) == "SEC"
    assert not {"issues", "issue"} & set(world.ws.operations), "read again without a reason"


@pytest.mark.parametrize("read_again", ["by a comment", "by an edit", "by a full sync"])
async def test_a_stub_between_two_teams_keeps_the_access_of_its_own(
    world: LinearWorld, two_teams: tuple[Team, Team, Team], read_again: str,
) -> None:
    """The top issue is there in full, its sub-issue in a team outside the sync, and the lowest in another synced team.
    Each write of the lowest one writes the stub above it too."""
    ops, sec, outside = two_teams
    top = _issue(world, ops, "Top")[0]
    middle = _issue(world, outside, "Middle", parent=top)[0]
    low = _issue(world, sec, "Low", parent=middle)[0]
    await world.sync()
    for _ in range(2):
        now = world.ws.tick()
        if read_again == "by a comment":
            low.comments.append(Comment("news", world.alice, created_at=now, updated_at=now))
        elif read_again == "by an edit":
            world.ws.change(low, title=low.title + "!")
        await (world.full_sync() if read_again == "by a full sync" else world.sync())
        assert (_reached_through(world, top.id), _reached_through(world, low.id)) == ("OPS", "SEC")
        assert _reached_through(world, low.documents[0].id) == "SEC"
        assert world.trash.row(middle.id)["isPlaceholder"] is True


@pytest.mark.parametrize("linear_gives_it", [True, False])
async def test_a_stub_stored_under_another_team_is_put_right_once(
    world: LinearWorld, two_teams: tuple[Team, Team, Team], *, linear_gives_it: bool,
) -> None:
    """As it was stored before, with the access already lost. Nothing changes in Linear."""
    ops, sec, outside = two_teams
    top = _issue(world, ops, "Top")[0]
    middle = _issue(world, outside, "Middle", parent=top)[0]
    low = _issue(world, sec, "Low", parent=middle)[0]
    await world.sync()
    row = world.trash.row(middle.id)
    row["externalParentId"] = top.id
    world.trash.graph.delete_edge(CollectionNames.INHERIT_PERMISSIONS.value, row["_key"], CollectionNames.RECORDS.value,
                                  *_above(world, middle.id))
    if not linear_gives_it:
        world.ws.failing["issues"] = lambda variables: middle.id in str(variables)
        world.ws.failing["issue"] = lambda _: True

    await world.sync()
    assert _reached_through(world, low.id) == _reached_through(world, low.documents[0].id) == "SEC"

    await world.sync()
    assert not {"issues", "issue"} & set(world.ws.operations), "asked for again without a reason"


async def test_a_stand_in_for_a_parent_stays(world: LinearWorld) -> None:
    """The parent was past the end before the first sync: its sub-issue hangs under a stub without content."""
    parent, _ = _issue(world, title="Parent")
    child, _ = _issue(world, title="Child", parent=parent)
    _until(world, 1)
    world.ws.tick(2 * DAY)
    world.ws.change(parent, title="Edited before the first sync")
    await _synced(world)
    assert world.trash.row(parent.id)["isPlaceholder"] is True

    world.ws.change(parent, title="And again")
    await world.sync()

    assert world.trash.row(parent.id)["isPlaceholder"] is True
    assert _reached_through(world, child.id) == world.team.key


@pytest.mark.parametrize("synced", [True, False])
async def test_a_cycle_belongs_to_its_own_team(world: LinearWorld, *, synced: bool) -> None:
    """The names and dates of a private sub-team's cycles are not for the readers of the team above it. Records stored
    under that team before are put right."""
    sub = OUTSIDE["private sub-team"](world)
    if not synced:
        _only(world, world.team)
    own, theirs = world.ws.cycle(world.team, name="Ours"), world.ws.cycle(sub, name="Layoffs")
    await world.sync()
    assert _filed_under(world, [cycle_external_id(own.id)]) == {world.team.id}
    assert world.trash.where(cycle_external_id(theirs.id)) == (LIVE if synced else None)

    if synced:
        assert _filed_under(world, [cycle_external_id(theirs.id)]) == {sub.id}
        world.trash.row(cycle_external_id(theirs.id))["externalGroupId"] = world.team.id
    (point,) = [p for key, p in world.trash.graph.sync_points.items() if cycles_sync_point_key(world.team.id) in key]
    point["ids"] = json.dumps([cycle_external_id(own.id), cycle_external_id(theirs.id)])      # listed there before
    for _ in range(2):
        await world.sync()
        assert world.trash.where(cycle_external_id(own.id)) == LIVE
        if synced:
            assert world.trash.where(cycle_external_id(theirs.id)) == LIVE
            assert _filed_under(world, [cycle_external_id(theirs.id)]) == {sub.id}


# ---------------------------------------------------------------------- what it costs, and failures

async def test_a_quiet_sync_asks_for_nothing_more(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    OUTSIDE["private sub-team"](world)
    _only(world, world.team)
    _until(world, 1)
    _issue(world)
    _project(world, world.team)
    await _synced(world)
    world.ws.tick(2 * DAY)
    await world.sync()
    assert world.calls("issueIds") == 2, "whether anything changed in the team, and every id"
    assert not {"issues", "project", "issuechildren"} & set(world.ws.operations)

    monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    world.ws.tick(DAY)
    await world.sync()
    await world.sync()
    assert world.calls("issueIds") == 2, "whether anything changed in the team, and what changed anywhere"
    assert world.calls("attachmentIds") == 0


async def test_one_that_moves_while_the_daily_check_runs(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its page was listed before it moved. The check takes long, and the next one is a day away."""
    monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    outside = OUTSIDE["private sub-team"](world)
    _only(world, world.team)
    issue, ids = _issue(world)
    await _synced(world)
    world.ws.tick(DAY)

    def moves(_: dict[str, Any]) -> bool:      # the attachments are listed after the issues
        if issue.team is not outside:
            world.ws.move(issue, outside)
            world.ws.tick(DAY // 24)
        return False

    world.ws.failing["attachmentids"] = moves
    await world.sync()
    assert issue.team is outside and _where(world, ids) == {LIVE}

    await world.sync()
    assert world.calls("attachmentIds") == 0, "not another check"
    assert _where(world, ids) == {TRASH}


async def test_a_look_that_fails_is_made_again(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    other = OUTSIDE["another team"](world)
    _only(world, world.team)
    issue, ids = _issue(world)
    await _synced(world)
    world.ws.move(issue, other)
    world.ws.failing["issueids"] = lambda variables: "team" not in variables["filter"]
    await world.sync(trouble=True)
    assert _where(world, ids) == {LIVE}

    del world.ws.failing["issueids"]
    await world.sync()
    assert _where(world, ids) == {TRASH}


async def test_a_reindex_takes_out_what_was_edited_after_the_end(world: LinearWorld) -> None:
    _until(world, 1)
    issue, ids = _issue(world)
    await _synced(world)
    world.ws.tick(2 * DAY)
    world.ws.change(issue, title="Too late")
    record = await world.trash.processor.get_record_by_external_id(world.trash.connector_id, issue.id)

    assert await world.connector._check_and_fetch_updated_record(record) is None

    assert _where(world, ids) == {TRASH}
    assert CollectionNames.RECORDS.value in world.trash.graph.collections

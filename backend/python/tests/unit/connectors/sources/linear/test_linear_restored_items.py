"""What is restored from Linear's trash comes back with the next sync, with all that belongs to it and the access of now.

A restore moves no ``updatedAt`` (seen on a live workspace, for issues, projects and documents), so no listing of what
changed names the item. The world is ``linear_world``'s: everything but Linear and the store is the real code.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.sources.linear import connector as connector_module
from app.connectors.sources.linear import source_reconciler
from app.connectors.sources.linear.api_gateway import LinearRateLimited
from app.connectors.sources.linear.connector import file_record_id
from tests.integration.graph_db.linear_workspace import (
    Attachment,
    Comment,
    Document,
    Issue,
    Link,
    Project,
)
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract
from tests.unit.connectors.sources.linear.linear_world import DAY, LinearWorld

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

READS = {"issues", "issuechildren", "project"}      # what a sync asks for to read an item again


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinearWorld:
    return LinearWorld(monkeypatch)


def _full_issue(w: LinearWorld, title: str = "Locker") -> tuple[Issue, list[str]]:
    """An issue with a document, an attachment and two linked files, and the ids of the five records."""
    in_text, in_comment = w.ws.upload("plan.pdf", b"%PDF plan"), w.ws.upload("photo.pdf", b"%PDF photo")
    issue = w.ws.issue(
        w.team, title, description=f"[plan.pdf]({in_text})", comments=[Comment(f"[photo.pdf]({in_comment})", w.alice)],
        documents=[Document("Spec", "the spec")], attachments=[Attachment("PR", "https://git.example/1")])
    return issue, [issue.id, issue.documents[0].id, issue.attachments[0].id,
                   file_record_id(in_text, issue.id), file_record_id(in_comment, issue.id)]


def _full_project(w: LinearWorld) -> tuple[Project, list[str]]:
    in_text = w.ws.upload("budget.pdf", b"%PDF budget")
    project = w.ws.project(
        "Move", [w.team], content=f"[budget.pdf]({in_text})", documents=[Document("Plan", "the plan")],
        links=[Link("Board", "https://board.example")])
    return project, [project.id, project.documents[0].id, project.links[0].id, file_record_id(in_text, project.id)]


# ---------------------------------------------------------------------- the contract every connector keeps

class _Source:
    version_step = 0

    def __init__(self, world: LinearWorld, item: str, *trashed: Issue | Project | Document, restored: int | None = None) -> None:
        """``trashed`` goes in this order; the first ``restored`` of them come back, all by default."""
        self.world, self.trash, self.item, self._trashed, self._restored = world, world.trash, item, trashed, restored

    async def sync(self) -> None:
        await self.world.sync()

    def delete(self) -> None:
        for item in self._trashed:
            self.world.ws.trash(item)

    def restore(self) -> None:
        for item in self._trashed[:self._restored]:
            self.world.ws.restore(item)


def _of_an_issue(n: int) -> Callable[[LinearWorld], _Source]:
    def build(w: LinearWorld) -> _Source:
        issue, ids = _full_issue(w)
        return _Source(w, ids[n], issue)
    return build


def _of_a_project(n: int) -> Callable[[LinearWorld], _Source]:
    def build(w: LinearWorld) -> _Source:
        project, ids = _full_project(w)
        return _Source(w, ids[n], project)
    return build


def _sub_issue(*, alone: bool) -> Callable[[LinearWorld], _Source]:
    def build(w: LinearWorld) -> _Source:
        parent = w.ws.issue(w.team, "Epic")
        child = w.ws.issue(w.team, "Part", parent=parent)
        return _Source(w, child.id, child, parent, restored=1 if alone else None)
    return build


def _document_alone(on: Callable[[LinearWorld], tuple[Any, list[str]]]) -> Callable[[LinearWorld], _Source]:
    def build(w: LinearWorld) -> _Source:
        document = on(w)[0].documents[0]
        return _Source(w, document.id, document)
    return build


THEMSELVES: dict[str, Callable[[LinearWorld], _Source]] = {
    "issue": _of_an_issue(0),
    "sub-issue, its parent still in the trash": _sub_issue(alone=True),
    "document of an issue": _document_alone(_full_issue),
    "document of a project": _document_alone(_full_project),
    "project": _of_a_project(0),
}
WITH_ANOTHER: dict[str, Callable[[LinearWorld], _Source]] = {
    "document of the issue": _of_an_issue(1),
    "attachment of the issue": _of_an_issue(2),
    "file of the issue": _of_an_issue(3),
    "file of a comment": _of_an_issue(4),
    "sub-issue with its parent": _sub_issue(alone=False),
    "document of the project": _of_a_project(1),
    "link of the project": _of_a_project(2),
    "file of the project": _of_a_project(3),
}


class TestRestored(RestoredItemContract):
    @pytest.fixture(params=THEMSELVES)
    def source(self, request: pytest.FixtureRequest, world: LinearWorld) -> _Source:
        return THEMSELVES[request.param](world)


class TestRestoredWithWhatItBelongsTo(RestoredItemContract):
    @pytest.fixture(params=WITH_ANOTHER)
    def source(self, request: pytest.FixtureRequest, world: LinearWorld) -> _Source:
        return WITH_ANOTHER[request.param](world)

    async def test_one_a_person_deleted_stays_in_the_trash(self, source: _Source) -> None:
        """What it belongs to comes back, and is indexed; this one is not."""
        await self.deleted_at_the_source(source)
        source.trash.deleted_by_user(source.item)

        source.restore()
        await source.sync()

        assert source.trash.where(source.item) == TRASH
        assert source.trash.events and not source.trash.indexed_again(source.item)


# ---------------------------------------------------------------------- one sync, once, and nothing else

@pytest.mark.parametrize("build", [_full_issue, _full_project])
async def test_everything_comes_back_with_one_sync_and_is_indexed_once(
    world: LinearWorld, build: Callable[[LinearWorld], tuple[Any, list[str]]],
) -> None:
    item, ids = build(world)
    other, _ = _full_issue(world, "Next to it")
    await world.sync()
    await world.index()
    world.ws.trash(item)
    await world.sync()
    assert {world.trash.where(i) for i in ids} == {TRASH}

    world.ws.restore(item)
    await world.sync()

    assert {world.trash.where(i) for i in ids} == {LIVE}
    assert sorted(await world.index()) == sorted(ids), "each once, and nothing that was there"
    assert world.trash.inherits_from(ids[1]) == {item.id}
    for _ in range(2):
        await world.sync()
        assert await world.index() == [] and not READS & set(world.ws.operations), "read again without a reason"


async def test_a_sync_that_finds_nothing_missing_reads_nothing(world: LinearWorld) -> None:
    """With items in Linear's trash, archived ones, sub-issues, and items outside the synced teams' reach."""
    kept, _ = _full_issue(world)
    parent = world.ws.issue(world.team, "Epic", documents=[Document("Notes", "n")])
    world.ws.issue(world.team, "Part", parent=parent).archived_at = world.ws.now
    _full_project(world)[0].archived_at = world.ws.now
    await world.sync()
    world.ws.trash(parent)
    world.ws.trash(kept.documents[0])
    hidden = world.ws.team("HID", visibility="private", members=[world.alice])
    world.ws.issue(hidden, "Not ours", documents=[Document("Not ours", "n")])
    await world.sync()

    for _ in range(3):
        await world.sync()
        assert not READS & set(world.ws.operations), world.ws.operations
        assert world.calls("attachmentIds") == world.calls("documentIds") == world.calls("projectIds") == 1
        assert world.calls("issueIds") == 2, "whether anything changed in the team, and the ids"


# ---------------------------------------------------------------------- what was never stored

async def test_an_issue_in_the_trash_since_before_the_first_sync(world: LinearWorld) -> None:
    issue, ids = _full_issue(world)
    _full_issue(world, "Next to it")
    world.ws.trash(issue)
    await world.sync()
    assert {world.trash.where(i) for i in ids} == {None}

    world.ws.restore(issue)
    await world.sync()

    assert {world.trash.where(i) for i in ids} == {LIVE}


@pytest.mark.parametrize("build", [_full_issue, _full_project])
async def test_a_document_written_and_trashed_between_two_syncs(
    world: LinearWorld, build: Callable[[LinearWorld], tuple[Any, list[str]]],
) -> None:
    item, _ = build(world)
    await world.sync()
    now = world.ws.tick()
    document = Document("Draft", "a draft", created_at=now, updated_at=now)
    item.documents.append(document)
    world.ws.trash(document)
    await world.sync()
    assert world.trash.where(document.id) is None

    world.ws.restore(document)
    await world.sync()

    assert world.trash.where(document.id) == LIVE
    assert world.trash.inherits_from(document.id) == {item.id}


async def test_one_whose_record_was_deleted_for_good(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the trash switched off a delete leaves no record."""
    issue, ids = _full_issue(world)
    _full_issue(world, "Next to it")
    await world.sync()
    world.ws.trash(issue)
    await world.sync()
    records = world.trash.graph.collections["records"]
    for external_id in ids:
        del records[world.trash.row(external_id)["_key"]]

    world.ws.restore(issue)
    await world.sync()

    assert {world.trash.where(i) for i in ids} == {LIVE}


# ---------------------------------------------------------------------- sub-issues

async def test_a_sub_issue_hangs_under_its_parent_again(world: LinearWorld) -> None:
    """Restored alone, it hangs under its team: nobody can open what is in the trash, nor what takes its access from it."""
    parent = world.ws.issue(world.team, "Epic")
    child = world.ws.issue(world.team, "Part", parent=parent)
    await world.sync()
    assert world.trash.inherits_from(child.id) == {parent.id}
    world.ws.trash(child)
    world.ws.trash(parent)
    await world.sync()

    world.ws.restore(child)
    await world.sync()
    assert (world.trash.where(child.id), world.trash.where(parent.id)) == (LIVE, TRASH)
    assert world.trash.inherits_from(child.id) == {world.team.id}
    await world.index()

    world.ws.restore(parent)
    await world.sync()
    assert (world.trash.where(child.id), world.trash.where(parent.id)) == (LIVE, LIVE)
    assert world.trash.inherits_from(child.id) == {parent.id} and world.trash.children(parent.id) == [child.id]
    assert await world.index() == [parent.id], "the sub-issue says what it said"


async def test_an_archived_sub_issue_that_never_left(world: LinearWorld) -> None:
    """Trashing an issue leaves its archived sub-issues where they are."""
    parent = world.ws.issue(world.team, "Epic")
    child = world.ws.issue(world.team, "Part", parent=parent)
    child.archived_at = world.ws.now
    await world.sync()
    world.ws.trash(parent)
    await world.sync()
    assert world.trash.inherits_from(child.id) == {world.team.id}

    world.ws.restore(parent)
    await world.sync()

    assert world.trash.inherits_from(child.id) == {parent.id}


@pytest.mark.parametrize("cut_off_by", ["a failed read", "a spent allowance", "a failed read, then a restart"])
async def test_a_sub_issue_not_read_with_its_parent_hangs_under_it_with_the_next_sync(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch, cut_off_by: str,
) -> None:
    """The parent is stored by then, so no pass finds it to be missing again."""
    parent = world.ws.issue(world.team, "Epic")
    child = world.ws.issue(world.team, "Part", parent=parent)
    child.archived_at = world.ws.now
    await world.sync()
    world.ws.trash(parent)
    await world.sync()
    world.ws.restore(parent)

    async def spent(*_: object) -> None:
        raise LinearRateLimited("spent")

    if cut_off_by == "a spent allowance":
        with monkeypatch.context() as m:
            m.setattr(world.connector, "_rehang_sub_issues", spent)
            with pytest.raises(LinearRateLimited):
                await world.sync()
    else:
        world.ws.failing["issueids"] = lambda variables: "parent" in str(variables)
        await world.sync()
        del world.ws.failing["issueids"]
    assert world.trash.where(parent.id) == LIVE and world.trash.inherits_from(child.id) == {world.team.id}

    if cut_off_by.endswith("a restart"):
        world.restart()
    await world.sync()
    assert world.trash.inherits_from(child.id) == {parent.id}
    await world.sync()
    assert READS.isdisjoint(world.ws.operations), "it is done once"


@pytest.mark.parametrize("parent_first", [True, False])
async def test_a_sub_issue_read_before_or_after_its_parent(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch, *, parent_first: bool,
) -> None:
    monkeypatch.setattr(connector_module, "ISSUE_REFRESH_BATCH", 1)      # each issue is read on its own, by its id
    parent = world.ws.issue(world.team, "Epic")
    child = world.ws.issue(world.team, "Part", parent=parent)
    parent.id, child.id = ("a", "b") if parent_first else ("b", "a")
    await world.sync()
    for item in (child, parent):
        world.ws.trash(item)
    await world.sync()
    for item in (child, parent):
        world.ws.restore(item)
    await world.sync()

    assert {world.trash.where(i.id) for i in (child, parent)} == {LIVE}
    assert world.trash.inherits_from(child.id) == {parent.id}
    assert world.trash.inherits_from(parent.id) == {world.team.id}


# ---------------------------------------------------------------------- only what may come back, with the access of now

async def test_one_the_date_filter_leaves_out_stays_away(world: LinearWorld) -> None:
    old, old_ids = _full_issue(world, "Old")
    project, project_ids = _full_project(world)
    world.ws.tick(10 * DAY)
    recent, recent_ids = _full_issue(world, "Recent")
    await world.sync()
    for item in (old, project, recent):
        world.ws.trash(item)
    await world.sync()

    world.filters["created"] = {"operator": "is_after", "value": {"start": world.ws.now - 5 * DAY, "end": None},
                                "type": "datetime"}
    for item in (old, project, recent):
        world.ws.restore(item)
    await world.sync()

    assert {world.trash.where(i) for i in recent_ids} == {LIVE}
    assert {world.trash.where(i) for i in [*old_ids, *project_ids]} == {TRASH}


async def test_an_issue_that_left_for_a_team_outside_the_sync_brings_nothing_back(world: LinearWorld) -> None:
    """Its document, attachment and files stay in the trash with it, and one written there is not stored."""
    issue, ids = _full_issue(world)
    _full_issue(world, "Next to it")
    await world.sync()
    hidden = world.ws.team("HID", visibility="private", members=[world.alice])
    world.ws.move(issue, hidden)
    await world.sync()
    assert {world.trash.where(i) for i in ids} == {TRASH}
    hidden.members.append(world.me)      # the connected account sees it; the filter leaves the team out
    world.filters["team_ids"] = {"operator": "in", "value": [world.team.id], "type": "list"}

    now = world.ws.tick()
    for part in (*issue.documents, *issue.attachments):
        part.updated_at = now
    issue.documents.append(Document("Written there", "secret", created_at=now, updated_at=now))
    for _ in range(3):
        await world.sync()
        assert {world.trash.where(i) for i in ids} == {TRASH}
        assert world.trash.where(issue.documents[-1].id) is None


async def test_one_restored_into_another_team_is_filed_there(world: LinearWorld) -> None:
    issue, ids = _full_issue(world)
    other = world.ws.team("OPS", visibility="private", members=[world.me])
    await world.sync()
    world.ws.trash(issue)
    await world.sync()

    issue.team = other
    world.ws.restore(issue)
    await world.sync()

    assert {world.trash.where(i) for i in ids} == {LIVE}
    assert {world.trash.row(i)["externalGroupId"] for i in ids} == {other.id}
    assert world.trash.inherits_from(issue.id) == {other.id}


# ---------------------------------------------------------------------- a project of several teams

@pytest.mark.parametrize("gone", ["deleted", "hidden"])
async def test_a_project_stays_with_its_other_team_when_its_home_team_goes(world: LinearWorld, gone: str) -> None:
    """Everything filed under a team is removed with it, also a project another synced team still has."""
    # A new project is filed under its first synced team by id.
    home, ops = sorted((world.ws.team("HOME", members=[world.me]), world.ws.team("OPS", members=[world.me])),
                       key=lambda t: t.id)
    project, ids = _full_project(world)
    project.teams = [home, ops]
    await world.sync()
    assert world.trash.row(project.id)["externalGroupId"] == home.id
    await world.index()

    if gone == "deleted":
        world.ws.teams.remove(home)
        project.teams = [ops]
    else:
        home.visibility, home.members = "private", []
    await world.sync()

    assert {world.trash.where(i) for i in ids} == {LIVE}
    assert {world.trash.row(i)["externalGroupId"] for i in ids} == {ops.id}
    assert world.trash.readers(project.id) & {home.id} == set()
    await world.index()
    await world.sync()
    assert await world.index() == [] and world.calls("project") == 0


async def test_a_project_keeps_its_team_when_a_team_that_sorts_first_joins_it(world: LinearWorld) -> None:
    """Linear names no lead team for a project, so the stored home is kept: a re-sync does not move a project, and
    everything under it, to another team."""
    first, second = sorted((world.ws.team("A", members=[world.me]), world.ws.team("B", members=[world.me])),
                           key=lambda t: t.id)
    project, ids = _full_project(world)
    project.teams = [second]
    await world.sync()
    assert {world.trash.row(i)["externalGroupId"] for i in ids} == {second.id}

    project.teams, project.updated_at = [first, second], world.ws.tick()
    for _ in range(2):
        await world.sync()
        assert {world.trash.where(i) for i in ids} == {LIVE}
        assert {world.trash.row(i)["externalGroupId"] for i in ids} == {second.id}


async def test_a_project_left_with_a_team_outside_the_sync_stays_away(world: LinearWorld) -> None:
    home, outside = world.ws.team("HOME", members=[world.me]), world.ws.team("OUT", members=[world.me])
    world.filters["team_ids"] = {"operator": "in", "value": [world.team.id, home.id], "type": "list"}
    project, ids = _full_project(world)
    project.teams = [home, outside]
    await world.sync()
    assert {world.trash.where(i) for i in ids} == {LIVE}

    world.ws.teams.remove(home)
    project.teams = [outside]
    for _ in range(2):
        await world.sync()
        assert {world.trash.where(i) for i in ids} == {TRASH} and world.calls("project") == 0


# ---------------------------------------------------------------------- large workspaces, a new team, and failures

async def test_in_a_large_workspace_it_is_back_within_a_day(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass that lists every id runs once a day when it is expensive, also when a restore waits."""
    issue, ids = _full_issue(world)
    _full_issue(world, "Next to it")
    await world.sync()
    world.ws.trash(issue)
    await world.sync()
    monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    world.ws.restore(issue)

    await world.sync()
    assert world.trash.where(issue.id) == TRASH
    assert world.calls("issueIds") == 2, "whether the team changed, and what changed anywhere"

    world.ws.tick(DAY)
    await world.sync()
    assert {world.trash.where(i) for i in ids} == {LIVE}


@pytest.mark.parametrize("linear_fails", [False, True])
async def test_a_restored_parent_comes_with_its_new_sub_issue(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch, *, linear_fails: bool,
) -> None:
    """In a large workspace, long before the daily check: until its parents are back nobody could read the sub-issue."""
    top, top_ids = _full_issue(world, "Top")
    middle, middle_ids = _full_issue(world, "Middle")
    middle.parent = top
    await world.sync()
    for item in (middle, top):
        world.ws.trash(item)
    await world.sync()
    monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    for item in (middle, top):
        world.ws.restore(item)
    child = world.ws.issue(world.team, "New", parent=middle)
    if linear_fails:
        world.ws.failing["issues"] = lambda variables: middle.id in str(variables.get("filter"))

    await world.sync()
    assert world.calls("attachmentIds") == 0, "without the daily check"
    if linear_fails:
        assert world.trash.where(middle.id) == TRASH, "the sync goes on without it"
        return
    assert {world.trash.where(i) for i in [*top_ids, *middle_ids, child.id]} == {LIVE}
    assert [world.trash.inherits_from(i.id) for i in (child, middle, top)] == [{middle.id}, {top.id}, {world.team.id}]


async def test_a_restored_parent_that_comes_with_a_new_sub_issue_gets_the_old_one_back(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An archived sub-issue stays where it is when its parent is trashed, and nothing changes on it. It went to the team."""
    parent = world.ws.issue(world.team, "Epic")
    old = world.ws.issue(world.team, "Old", parent=parent)
    old.archived_at = world.ws.now
    await world.sync()
    world.ws.trash(parent)
    await world.sync()
    assert world.trash.inherits_from(old.id) == {world.team.id}
    monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    world.ws.restore(parent)
    new = world.ws.issue(world.team, "New", parent=parent)

    await world.sync()

    assert world.calls("attachmentIds") == 0, "without the daily check"
    assert [world.trash.inherits_from(i.id) for i in (new, old)] == [{parent.id}, {parent.id}]


async def test_a_new_team_does_not_hold_up_the_others(world: LinearWorld) -> None:
    """A sync that reads a new team from the beginning reads what is missing in the other teams too."""
    issue, ids = _full_issue(world)
    _full_issue(world, "Next to it")
    await world.sync()
    world.ws.trash(issue)
    await world.sync()

    new = world.ws.team("NEW", members=[world.me])
    world.ws.issue(new, "First")
    world.ws.restore(issue)
    await world.sync()

    assert {world.trash.where(i) for i in ids} == {LIVE}


async def test_a_team_read_only_in_part_is_not_read_twice(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its first listing broke off. The rest is not missing: the listing goes on where it stopped."""
    monkeypatch.setattr(world.connector, "_fetch_issues_for_team_batch",
                        partial(world.connector._fetch_issues_for_team_batch, batch_size=1))
    issues = [world.ws.issue(world.team, f"Issue {n}") for n in range(4)]
    asked: list[dict[str, Any]] = []
    world.ws.failing["issues"] = lambda variables: asked.append(variables) or variables.get("after") == "2"
    await world.sync(trouble=True)
    assert sorted(world.trash.where(i.id) or "" for i in issues) == ["", "", LIVE, LIVE]
    assert not [v for v in asked if "id" in v["filter"]], "an issue asked for by its id"

    del world.ws.failing["issues"]
    await world.sync()
    assert {world.trash.where(i.id) for i in issues} == {LIVE}


async def test_one_that_cannot_be_read_does_not_hold_the_others(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody is told with every sync: an issue Linear cannot give would ring for ever. The next pass tries again."""
    monkeypatch.setattr(connector_module, "ISSUE_REFRESH_BATCH", 1)
    pairs = [_full_issue(world, f"Issue {n}") for n in range(3)]
    await world.sync()
    for issue, _ in pairs:
        world.ws.trash(issue)
    await world.sync()
    for issue, _ in pairs:
        world.ws.restore(issue)
    bad = sorted(issue.id for issue, _ in pairs)[0]
    world.ws.failing["issues"] = lambda variables: bad in str(variables)

    await world.sync()
    assert {i.id for i, ids in pairs if {world.trash.where(x) for x in ids} == {LIVE}} == {i.id for i, _ in pairs} - {bad}

    del world.ws.failing["issues"]
    await world.sync()
    assert {world.trash.where(x) for _, ids in pairs for x in ids} == {LIVE}


async def test_children_that_could_not_be_read_come_with_the_next_sync(world: LinearWorld) -> None:
    issue, ids = _full_issue(world)
    _full_issue(world, "Next to it")
    await world.sync()
    world.ws.trash(issue)
    await world.sync()
    world.ws.restore(issue)
    world.ws.failing["issuechildren"] = lambda _: True
    await world.sync()
    assert world.trash.where(issue.id) == LIVE and world.trash.where(ids[1]) == TRASH

    del world.ws.failing["issuechildren"]
    await world.sync()
    assert {world.trash.where(i) for i in ids} == {LIVE}


async def test_a_spent_allowance_leaves_the_rest_to_the_next_sync(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also in a large workspace, whose next pass is a day away; and what was read is not read again."""
    monkeypatch.setattr(connector_module, "ISSUE_REFRESH_BATCH", 1)
    issues = [world.ws.issue(world.team, f"Issue {n}") for n in range(4)]
    await world.sync()
    for issue in issues:
        world.ws.trash(issue)
    await world.sync()
    for issue in issues:
        world.ws.restore(issue)
    monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    world.ws.tick(DAY)
    read: list[str] = []
    refresh: Callable[..., Awaitable[None]] = world.connector._refresh_issues

    async def limited(ids: list[str], *args: object, **options: object) -> None:
        if ids and len(read) == 2:
            raise LinearRateLimited("spent")
        read.extend(ids)
        await refresh(ids, *args, **options)

    monkeypatch.setattr(world.connector, "_refresh_issues", limited)
    with pytest.raises(LinearRateLimited):
        await world.sync()
    assert sorted(world.trash.where(i.id) for i in issues) == [LIVE, LIVE, TRASH, TRASH]

    monkeypatch.setattr(world.connector, "_refresh_issues", refresh)
    await world.sync()
    assert {world.trash.where(i.id) for i in issues} == {LIVE}
    assert world.calls("issues") == 2, "the two that were left"
    assert world.calls("attachmentIds") == 0, "without another pass"

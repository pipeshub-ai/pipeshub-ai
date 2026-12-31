"""Where find_records differs from the reference, or once did. Each test says what the person should be told.
A new difference gets a test here that is expected to fail (``xfail``, ``strict``) and an exemption by name beside the
comparison. The day find_records is corrected the test passes, which fails the run, and the two go together."""

from __future__ import annotations

import pytest

from tests.unit.modules.dashboards import worlds
from tests.unit.modules.dashboards.find_records import ask
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w


async def test_a_child_that_is_also_named_as_a_parent_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    epic, story, task = worlds.tickets("item", 3)
    story.parent, task.parent = epic.id, story.id
    records, request = [epic, story, task], t.Request(w.ADMIN)
    below_epic, below_story, below_both = (
        t.Tile(t.NUMBER, ({"field": "parent", "in": [r.id for r in named]},))
        for named in ((epic,), (story,), (epic, story)))
    apart = [(await ask(monkeypatch, records, tile, request))[1].total for tile in (below_epic, below_story)]
    _, together = await ask(monkeypatch, records, below_both, request)
    assert together.total == sum(apart)


@pytest.mark.parametrize("by", ["labels", "state_category"])
async def test_the_groups_and_the_records_in_none_add_up_to_the_total(by: str, monkeypatch: pytest.MonkeyPatch) -> None:
    records = worlds.tickets("ticket", 3, labels=("alpha",)) + [w.as_file(r) for r in worlds.tickets("file", 2)]
    _, result = await ask(monkeypatch, records, t.Tile(t.BAR, by=by), t.Request(w.ADMIN))
    assert result.total == 5
    assert sum(g.count for g in (*result.groups, *result.unassigned)) == 5


@pytest.mark.xfail(strict=True, reason="a container the person is not shown takes part when it is named beside one they are")
async def test_a_container_that_is_not_shown_counts_as_one_that_does_not_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    hidden = f"c-{w.SENTINEL}"
    records = [*worlds.tickets("team", 2), *worlds.tickets("theirs", 3, container=hidden, direct=frozenset({w.RESTRICTED}))]
    counted = [(await ask(monkeypatch, records, t.Tile(t.NUMBER, ({"field": "container", "in": ["c-team", beside]},)),
                          t.Request(w.RESTRICTED)))[1].total for beside in (hidden, "c-nothing")]
    assert counted[0] == counted[1] == 2


async def test_a_record_of_an_app_that_is_off_is_not_spoken_of(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asked what lies below a demo record while the demo is off, the answer is that of an id that names nothing."""
    world = worlds.SPECIAL["demo switched off"]
    demo = next(r for r in world.records if r.app == w.DEMO_APP)
    below = t.Tile(t.NUMBER, ({"inside": {"id": demo.id, "depth": 1}},))
    text, _ = await ask(monkeypatch, world.records, below, world.request)
    assert demo.name not in text

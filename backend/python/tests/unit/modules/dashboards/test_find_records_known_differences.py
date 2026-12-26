"""Where find_records differs from the reference today. Each test says what the person should be told and is expected to
fail; the day find_records is corrected it passes, which fails the run (``strict``), and the test's marker goes together
with its exemption in ``test_reference_equals_find_records.known_difference``."""

from __future__ import annotations

import pytest

from tests.unit.modules.dashboards import worlds
from tests.unit.modules.dashboards.find_records import ask
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="a named parent is never counted as a child of another named parent")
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
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="grouped by labels or state category, a record that is no ticket is in no group and not told")
async def test_the_groups_and_the_records_in_none_add_up_to_the_total(by: str, monkeypatch: pytest.MonkeyPatch) -> None:
    records = worlds.tickets("ticket", 3, labels=("alpha",)) + [w.as_file(r) for r in worlds.tickets("file", 2)]
    _, result = await ask(monkeypatch, records, t.Tile(t.BAR, by=by), t.Request(w.ADMIN))
    assert result.total == 5
    assert sum(g.count for g in (*result.groups, *result.unassigned)) == 5


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="a named parent is checked for access, not for the apps the request leaves in")
async def test_a_record_of_an_app_that_is_off_is_not_spoken_of(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asked what lies below a demo record while the demo is off, the answer is that of an id that names nothing."""
    world = worlds.SPECIAL["demo switched off"]
    demo = next(r for r in world.records if r.app == w.DEMO_APP)
    below = t.Tile(t.NUMBER, ({"inside": {"id": demo.id, "depth": 1}},))
    text, _ = await ask(monkeypatch, world.records, below, world.request)
    assert demo.name not in text

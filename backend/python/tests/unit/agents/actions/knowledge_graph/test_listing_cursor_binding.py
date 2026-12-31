"""The cursor of an entity listing continues only the listing that printed it, for the person it was printed for.

Three surfaces print one: ``find_records_by_entity``, ``find_records_by_person`` and
``POST /search/entities/neighbors``. Any other cursor is refused with one sentence, and walking the pages lists every
readable record once, in order.
"""
from __future__ import annotations

import ast
import base64
import json
import os
import random
import re
import subprocess
import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import entity_filters
from app.agents.actions.knowledge_graph.ops.entity_records import (
    execute_find_records_by_entity,
)
from app.agents.actions.knowledge_graph.ops.people import execute_find_records_by_person
from app.agents.actions.knowledge_graph.ops.values import _BoundarySealer
from app.modules.retrieval import entity_permissions as ep
from app.modules.retrieval.listing_cursor import CursorSealer, ListingCursor
from app.modules.retrieval.selection_scope import SelectionScope
from app.services.graph_db.interface.graph_db_provider import PEOPLE_FILTER_KEY
from harness_core.kernel.core.stall import RoundCall, StallState, next_stall, stalled
from tests.support.cursor_config import cursor_config
from tests.unit.agents.actions.knowledge_graph.listing_cursor_world import (
    CONTEXT,
    PRIYA,
    SURFACES,
    TOPIC,
    World,
    by_entity,
    by_person,
    by_route,
    walk,
    wire,
    with_second_node,
)

KEYS = [f"r{i}" for i in range(9)]
WORLD = World(KEYS, set(KEYS))
FEB = {"source_updated_after_ms": 1_738_368_000_000}
MARCH = {"source_updated_after_ms": 1_740_787_200_000}


@pytest.fixture(autouse=True)
def _wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    wire(monkeypatch)


@pytest.fixture(params=SURFACES)
def ask(request: pytest.FixtureRequest) -> Any:  # noqa: ANN401
    return SURFACES[request.param]


def _altered(cursor: str) -> list[str]:
    """One character changed at the start, the middle and the end; one dropped; one added."""
    changed = [
        cursor[:i] + ("A" if cursor[i] != "A" else "B") + cursor[i + 1:] for i in (0, len(cursor) // 2, len(cursor) - 1)
    ]
    return [*changed, cursor[:-1], cursor + "A"]


def _refused(answers: list[Any]) -> None:
    assert not any(a.ok or a.listed or a.cursor for a in answers), [a.text for a in answers if a.ok]
    assert len({a.text for a in answers}) == 1, "one sentence for every refusal"
    assert "Invalid cursor" in answers[0].text and "omit it to start from the first page" in answers[0].text


async def test_a_cursor_no_page_printed_is_refused(ask: Any) -> None:  # noqa: ANN401
    first = await ask(WORLD)
    assert first.listed == KEYS[:2]
    envelope = json.dumps({"offset": 2})
    made_up = [
        "0", "2", "4", " 2 ", "-1", "x", "9" * 48, envelope, base64.b64encode(envelope.encode()).decode(),
        "A" * 48, *_altered(first.cursor),
    ]
    _refused([await ask(WORLD, cursor) for cursor in made_up])


async def test_a_cursor_of_another_question_or_person_is_refused(ask: Any) -> None:  # noqa: ANN401
    cursor = (await ask(WORLD)).cursor
    _refused([
        await ask(WORLD.of(user_key="someone-else"), cursor),
        await ask(WORLD.of(org_id="org-2"), cursor),
        await ask(WORLD.of(record_level_app_ids=frozenset({"jira-1", "jira-2"})), cursor),
        await ask(WORLD, (await ask(WORLD.of(record_level_app_ids=frozenset({"jira-1", "jira-2"})))).cursor),
        await ask(WORLD.of(declared_limit=(("jira-1",),)), cursor),
        await ask(WORLD, cursor, other=True),
        await ask(WORLD, cursor, record_types=["TICKET"]),
        await ask(WORLD, (await ask(WORLD, record_types=["TICKET"])).cursor),
        await ask(World(KEYS, set(KEYS), secret="another-secret"), cursor),
    ])
    assert (await ask(WORLD, cursor)).listed == KEYS[2:4], "its own question still continues"


@pytest.mark.parametrize("ask", [by_entity, by_person], ids=["entity tool", "person tool"])
async def test_a_cursor_of_other_dates_is_refused(ask: Any) -> None:  # noqa: ANN401
    undated, feb = (await ask(WORLD)).cursor, (await ask(WORLD.dated(FEB))).cursor
    _refused([
        await ask(WORLD.dated(FEB), undated), await ask(WORLD, feb), await ask(WORLD.dated(MARCH), feb),
        await ask(WORLD, "2"),
    ])
    assert (await ask(WORLD.dated(FEB), feb)).listed == KEYS[2:4]


async def test_a_cursor_of_the_other_listing_or_other_roles_is_refused() -> None:
    of_entity, of_person = (await by_entity(WORLD)).cursor, (await by_person(WORLD)).cursor
    _refused([
        await by_person(WORLD, of_entity), await by_entity(WORLD, of_person),
        await by_person(WORLD, of_person, roles=["assignee"]),
    ])


async def test_a_cursor_sent_for_a_person_who_is_not_one_match_is_refused() -> None:
    async def asked(person: str, cursor: str | None) -> tuple[bool, str]:
        return await execute_find_records_by_person(WORLD.state(), person, limit=2, cursor=cursor)

    cursor = (await by_person(WORLD)).cursor
    two_people = World(KEYS, set(KEYS))
    twins = [{**PRIYA, "id": f"twin-{n}", "email": f"twin{n}@x.io", "fullName": "Twin"} for n in range(2)]
    two_people.graph.find_users = AsyncMock(return_value=twins)
    two = await execute_find_records_by_person(two_people.state(), "Twin", limit=2, cursor=cursor)
    for ok, text in (await asked("nobody at all", cursor), two):
        assert not ok
        assert "Invalid cursor" in text
    # Without a cursor each still gets its own answer.
    for ok, text in (await asked("nobody at all", None),
                     await execute_find_records_by_person(two_people.state(), "Twin", limit=2)):
        assert ok
        assert "Invalid cursor" not in text


async def test_the_value_tools_cursor_and_a_long_text_are_refused() -> None:
    of_values = await _BoundarySealer(WORLD.state(), "org-1", "user-1").seal((0, -5, "r1"))
    _refused([await ask(WORLD, c) for ask in (by_entity, by_person) for c in (of_values, of_values[1:], "A" * 4096)])


async def test_the_route_and_the_entity_tool_ask_the_same_question() -> None:
    assert (await by_route(WORLD, (await by_entity(WORLD)).cursor)).listed == KEYS[2:4]


async def test_a_cursor_fits_the_route_limit(ask: Any) -> None:  # noqa: ANN401
    many = World(keys := [f"r{i}" for i in range(400)], set(keys))
    cursors = [page.cursor for page in await walk(ask, many, limit=40) if page.cursor]
    assert len(cursors) == 9 and {len(c) for c in cursors} == {48}


async def test_the_entity_tools_next_call_repeats_its_record_types() -> None:
    page = await by_entity(WORLD, record_types=["ticket"])
    assert f'entity_type="topic", record_types=["TICKET"], cursor="{page.cursor}")' in page.text
    assert "record_types" not in (await by_entity(WORLD)).text.split("More records may exist")[1]


async def test_without_a_secret_a_page_with_a_next_one_fails(ask: Any) -> None:  # noqa: ANN401
    keyless = World(KEYS, set(KEYS), secret=None)
    page = await ask(keyless)
    assert not page.ok and "try again" in page.text and not page.listed
    assert (await ask(keyless, limit=20)).listed == KEYS, "the only page needs no cursor"


async def test_the_page_length_can_change_between_pages(ask: Any) -> None:  # noqa: ANN401
    assert (await ask(WORLD, (await ask(WORLD)).cursor, limit=5)).listed == KEYS[2:7]


@pytest.mark.parametrize("seed", range(40))
async def test_walking_generated_worlds_lists_every_readable_record_once(
    ask: Any, seed: int, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    """Small windows and a small scan bound: a page ends on its limit or on the bound."""
    rnd = random.Random(seed)
    keys = [f"r{i}" for i in range(rnd.randint(1, 60))]
    share = rnd.choice([0.05, 0.3, 0.7, 1.0])
    readable = {k for k in keys if rnd.random() < share} or {rnd.choice(keys)}
    window = rnd.randint(1, 9)
    monkeypatch.setattr(ep, "LISTING_WINDOW_MIN", window)
    monkeypatch.setattr(ep, "LISTING_WINDOW_MAX", window)
    for listing in (ep.list_accessible_entity_records, ep._list_ref_records):
        monkeypatch.setitem(listing.__kwdefaults__, "max_scan", rnd.randint(1, 12))
    pages = await walk(ask, World(keys, readable), limit=rnd.randint(1, 6))
    assert [k for page in pages for k in page.listed] == [k for k in keys if k in readable]


async def test_a_page_that_ends_at_the_scan_bound_continues(monkeypatch: pytest.MonkeyPatch) -> None:
    for listing in (ep.list_accessible_entity_records, ep._list_ref_records):
        monkeypatch.setitem(listing.__kwdefaults__, "max_scan", 3)
    world = World(KEYS, {"r0", "r8"})
    for ask, empty in ((by_person, 1), (by_route, 1), (by_entity, 0)):   # the entity tool fills its page
        pages = await walk(ask, world)
        assert [page.listed for page in pages if page.listed] == [["r0"], ["r8"]]
        assert sum(not page.listed and page.cursor is not None for page in pages) == empty, ask


# ---------------------------------------------------------------- the turn's limit, as declared

def _graph() -> Any:  # noqa: ANN401
    graph = AsyncMock()
    graph.get_entity_access_context.return_value = {
        "user_key": "ukey", "apps": [{"id": "jira-1", "name": "Jira", "type": "JIRA"}], "record_group_ids": [],
    }
    return graph


async def _context(monkeypatch: pytest.MonkeyPatch, records: list[str], **asked: Any) -> ep.EntityAccessContext:  # noqa: ANN401
    """A new request's context; its limit resolves to ``records`` today."""
    scope = SelectionScope(records={r: (f"v-{r}", "jira-1") for r in records})
    monkeypatch.setattr(ep, "_row_scopes", AsyncMock(return_value=(scope,)))
    return await ep.get_entity_access_context(_graph(), org_id="org-1", user_id="user-1", **asked)


async def test_a_walk_goes_on_when_its_selection_gains_a_record_and_ends_when_the_selection_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def cursors(context: ep.EntityAccessContext) -> ListingCursor:
        return ListingCursor.of_entity(cursor_config(), context, entity_id="t1", entity_type="topic", record_types=None)

    folder = {"filters": {"records": ["folder-1"]}, "source_ids": ["jira-1"]}
    issued = await cursors(await _context(monkeypatch, ["a"], **folder)).seal(7)
    assert await cursors(await _context(monkeypatch, ["a", "b"], **folder)).open(issued) == 7
    for other in (
        {**folder, "filters": {"records": ["folder-2"]}}, {**folder, "source_ids": ["jira-1", "kb-1"]},
        {"source_ids": ["jira-1"]},
    ):
        with pytest.raises(ValueError, match="Invalid cursor"):
            await cursors(await _context(monkeypatch, ["a"], **other)).open(issued)


async def test_the_turns_people_are_part_of_the_question(monkeypatch: pytest.MonkeyPatch) -> None:
    """``self`` is the person who asks, also when the agent reads as itself for everyone."""
    monkeypatch.setattr(entity_filters, "turn_people_scope", AsyncMock(return_value=SelectionScope()))

    async def cursors(clause: str, who: str) -> ListingCursor:
        state = {**WORLD.state(), "filters": {PEOPLE_FILTER_KEY: [{"people": [clause]}]}, "user_info": {"userId": who}}
        context = await entity_filters.load_entity_access_context(state)
        return ListingCursor.of_entity(cursor_config(), context, entity_id="t1", entity_type="topic", record_types=None)

    issued = await (await cursors("self", "ann")).seal(3)
    assert await (await cursors("self", "ann")).open(issued) == 3
    for clause, who in (("priya", "ann"), ("self", "bob")):
        with pytest.raises(ValueError, match="Invalid cursor"):
            await (await cursors(clause, who)).open(issued)


async def test_a_cursor_is_one_persons_when_the_agent_reads_as_itself(ask: Any) -> None:  # noqa: ANN401
    ann, bob = (
        World(KEYS, set(KEYS), more_state={"user_id": who, "user_info": {"userId": who}, "knowledge_user_id": "svc"})
        for who in ("ann", "bob")
    )
    nobody = World(KEYS, set(KEYS), more_state={"user_id": None, "knowledge_user_id": "svc"})
    cursor = (await ask(ann)).cursor
    _refused([await ask(bob, cursor), await ask(nobody, cursor)])
    assert (await ask(ann, cursor)).listed == KEYS[2:4]


# ---------------------------------------------------------------- the next call a page prints

_TOOLS = {
    "knowledgegraph__find_records_by_entity": execute_find_records_by_entity,
    "knowledgegraph__find_records_by_person": execute_find_records_by_person,
}


async def _every_page(world: World, tool: Any, **asked: Any) -> list[str]:  # noqa: ANN401
    """The records of every page, each later one asked for with exactly the call the one before printed."""
    listed: list[str] = []
    for _ in range(len(world.keys) + 2):
        ok, text = await tool(world.state(), **asked)
        assert ok, text
        listed += re.findall(r"record_id=([\w-]+)", text)
        if not (printed := re.search(r"(?:More records may exist|Continue with): (.*)", text)):
            return listed
        call = ast.parse(printed[1], mode="eval").body
        assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
        tool, asked = _TOOLS[call.func.id], {k.arg: ast.literal_eval(k.value) for k in call.keywords}
    raise AssertionError("the listing never ran out of pages")


@pytest.mark.parametrize("second_node", [False, True], ids=["one node", "two nodes"])
@pytest.mark.parametrize("asked", ["Priya Shah", "  priya   SHAH ", PRIYA["email"], "PRIYA@x.io", "me", "Myself"])
async def test_the_printed_next_call_lists_on_however_the_person_was_asked(asked: str, second_node: bool) -> None:
    world = with_second_node(World(KEYS, set(KEYS))) if second_node else World(KEYS, set(KEYS))
    for more in ({}, {"roles": ["author"], "record_types": ["ticket"]}):
        assert await _every_page(world, execute_find_records_by_person, person=asked, limit=2, **more) == KEYS


async def test_the_printed_next_call_continues_after_the_scan_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    for listing in (ep.list_accessible_entity_records, ep._list_ref_records):
        monkeypatch.setitem(listing.__kwdefaults__, "max_scan", 3)
    world = with_second_node(World(KEYS, {"r0", "r8"}))
    assert await _every_page(world, execute_find_records_by_person, person="Priya Shah", limit=2) == ["r0", "r8"]


async def test_a_name_with_quotes_is_repeated_as_asked() -> None:
    world = World(KEYS, set(KEYS))
    world.graph.find_users = AsyncMock(side_effect=lambda _org, q, **_: [PRIYA] if q == 'Priya "P" O\'Shah \\ Ñ' else [])
    assert await _every_page(world, execute_find_records_by_person, person='Priya "P" O\'Shah \\ Ñ', limit=4) == KEYS


async def test_the_printed_next_call_repeats_the_record_types_as_asked() -> None:
    world = World(KEYS, set(KEYS))
    for more in ({}, {"record_types": ["ticket", "FILE"]}, {"record_types": ['a "b"', "it's", "Ü"]}):
        assert await _every_page(
            world, execute_find_records_by_entity, entity_id=TOPIC, entity_type="Topic", limit=2, **more,
        ) == KEYS
        assert await _every_page(world, execute_find_records_by_person, person=PRIYA["email"], limit=2, **more) == KEYS


# ---------------------------------------------------------------- no progress

async def test_asking_the_same_page_again_and_again_still_counts_as_no_progress(ask: Any) -> None:  # noqa: ANN401
    state = StallState()
    for _ in range(6):
        state = next_stall(state, [RoundCall("find", "same", False, (await ask(WORLD)).text)])
    assert stalled(state)


async def test_a_long_walk_is_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    for listing in (ep.list_accessible_entity_records, ep._list_ref_records):
        monkeypatch.setitem(listing.__kwdefaults__, "max_scan", 2)
    world = World(keys := [f"r{i}" for i in range(24)], {keys[0], keys[-1]})
    for ask in (by_person, by_route):
        state, asked, empty = StallState(), "", 0
        for page in await walk(ask, world, limit=1):
            state = next_stall(state, [RoundCall("find", asked, False, page.text)])
            empty += not page.listed
            assert not stalled(state), (ask, asked)
            asked = f"with {page.cursor}"
        assert empty > 6


# ---------------------------------------------------------------- what is refused, and what fails

async def test_a_change_of_any_one_character_is_refused(ask: Any) -> None:  # noqa: ANN401
    good = (await ask(WORLD)).cursor
    changed = [good[:i] + ("A" if good[i] != "A" else "B") + good[i + 1:] for i in range(len(good))]
    turned = [good[::-1], good.swapcase(), good[24:] + good[:24], base64.urlsafe_b64decode(good).hex()[:64], "é" * 48]
    _refused([await ask(WORLD, cursor) for cursor in [*changed, *turned]])


async def test_a_key_that_cannot_be_read_fails_the_page_the_same_way(ask: Any) -> None:  # noqa: ANN401
    good = (await ask(WORLD)).cursor
    down = MagicMock(get_config=AsyncMock(side_effect=RuntimeError("store down")))
    odd = MagicMock(get_config=AsyncMock(return_value="not a mapping"))
    pages = [
        await ask(World(KEYS, set(KEYS), more_state={"config_service": config}), cursor)
        for config in (down, odd, cursor_config(None)) for cursor in (None, good)
    ]
    assert not any(page.ok or page.listed for page in pages)
    assert len({page.text for page in pages}) == 1 and "Invalid cursor" not in pages[0].text


def test_another_process_continues_the_page() -> None:
    code = """
import asyncio, sys
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.listing_cursor import ListingCursor
from tests.support.cursor_config import cursor_config
context = EntityAccessContext(org_id="o", user_key="u", app_level_app_ids=frozenset("abc"),
    record_level_app_ids=frozenset("xyz"), record_group_ids=frozenset(), app_names={})
cursors = ListingCursor.of_person(cursor_config(), context, nodes={("users", "1"), ("people", "2")},
    edge_types=frozenset({"A", "B", "C"}), record_types={"X", "Y", "Z"})
print(asyncio.run(cursors.open(sys.argv[1]) if sys.argv[1:] else cursors.seal(77)))
"""

    def run(seed: str, *args: str) -> str:
        done = subprocess.run(
            [sys.executable, "-c", code, *args], env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True, text=True, check=True,
        )
        return done.stdout.split()[-1]

    assert run("2", run("1")) == "77"


async def test_a_cursor_of_the_same_id_under_another_type_is_refused() -> None:
    def cursors(entity_type: str) -> ListingCursor:
        return ListingCursor.of_entity(cursor_config(), CONTEXT, entity_id="same", entity_type=entity_type, record_types=None)

    with pytest.raises(ValueError, match="Invalid cursor"):
        await cursors("department").open(await cursors("topic").seal(3))


async def test_a_sealer_opens_only_its_own_label_and_binding() -> None:
    sealed = await CursorSealer(cursor_config(), b"one", b"question").seal(b"place")
    assert await CursorSealer(cursor_config(), b"one", b"question").unseal(sealed) == b"place"
    for label, bound_to in ((b"two", b"question"), (b"one", b"another")):
        with pytest.raises(ValueError, match="Invalid cursor"):
            await CursorSealer(cursor_config(), label, bound_to).unseal(sealed)


async def test_a_malformed_cursor_is_refused_before_the_person_is_looked_up() -> None:
    world = World(KEYS, set(KEYS))
    ok, text = await execute_find_records_by_person(world.state(), "Priya Shah", cursor="2")
    assert not ok and "Invalid cursor" in text
    world.graph.find_users.assert_not_awaited()
    world.graph.find_people.assert_not_awaited()


async def test_a_question_that_cannot_be_written_down_fails_the_page(ask: Any) -> None:  # noqa: ANN401
    page = await ask(WORLD.of(declared_limit=({"jira-1"},)))
    assert not page.ok and not page.listed and "try again" in page.text


async def test_the_order_and_case_of_the_record_types_do_not_end_a_walk(ask: Any) -> None:  # noqa: ANN401
    cursor = (await ask(WORLD, record_types=["file", "TICKET"])).cursor
    assert (await ask(WORLD, cursor, record_types=["ticket", "FILE", "FILE"])).listed == KEYS[2:4]


async def test_a_walk_goes_on_when_the_list_changed(ask: Any) -> None:  # noqa: ANN401
    cursor = (await ask(WORLD)).cursor
    for keys in (["new", *KEYS], KEYS[1:]):
        assert (await ask(World(keys, set(keys)), cursor)).ok


@pytest.mark.parametrize("seed", range(15))
async def test_every_page_continues_further_on(
    ask: Any, seed: int, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    places: list[int] = []
    seal = ListingCursor.seal

    async def noted(self: ListingCursor, offset: int | None) -> str | None:
        places.extend([] if offset is None else [offset])
        return await seal(self, offset)

    monkeypatch.setattr(ListingCursor, "seal", noted)
    rnd = random.Random(seed)
    monkeypatch.setattr(ep, "LISTING_WINDOW_MIN", rnd.randint(1, 5))
    monkeypatch.setattr(ep, "LISTING_WINDOW_MAX", 5)
    for listing in (ep.list_accessible_entity_records, ep._list_ref_records):
        monkeypatch.setitem(listing.__kwdefaults__, "max_scan", rnd.randint(1, 6))
    keys = [f"r{i}" for i in range(rnd.randint(10, 40))]
    await walk(ask, World(keys, {k for k in keys if rnd.random() < 0.2} | {keys[-1]}), limit=rnd.randint(1, 4))
    assert places and places == sorted(set(places))

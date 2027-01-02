"""A store may leave a source out of what it says a user reaches: it lists one whose records it can only check one by one, or
says that there is more without naming it. Every knowledge tool then says that something may be missing, whether it found
nothing or listed all it found, and claims no total. Without either, no tool says anything of it."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app as app_package
from app.agents.actions.knowledge_graph.ops import (
    co_mentions,
    entity_discovery,
    entity_filters,
    entity_records,
    entity_search,
    people,
    values,
)
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.actions.knowledge_graph.ops import search as search_op
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    ENTITY_INDEX_CACHE_KEY,
    RECORD_SCOPED_ENTITY_CACHE_KEY,
    SOURCES_LEFT_OUT_NOTE,
)
from app.modules.named_entities.linking.records import NameRecords, RecordScope
from app.modules.named_entities.linking.service import LinkStatus
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityRecordPage,
    RecordCount,
)
from app.modules.retrieval.record_query import policy
from app.modules.retrieval.record_query.text_step import RankedWithin, TextOutcome
from tests.support.cursor_config import cursor_config, printed_cursor
from tests.unit.agents.actions.knowledge_graph import test_co_mentions as co
from tests.unit.agents.actions.knowledge_graph import test_entity_search as by_names
from tests.unit.agents.actions.knowledge_graph import (
    test_find_records_by_value as by_value,
)
from tests.unit.agents.actions.knowledge_graph import test_find_records_text as texts
from tests.unit.agents.actions.knowledge_graph import test_search_title_hits as titles
from tests.unit.agents.actions.knowledge_graph import test_timeline as dated
from tests.unit.agents.actions.knowledge_graph.policy_fakes import full_mode

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

APP, FAR = "app-1", "far-1"
CONTEXT = EntityAccessContext(
    org_id="org", user_key="uk", app_level_app_ids=frozenset({APP}), record_level_app_ids=frozenset(),
    record_group_ids=frozenset(), app_names={APP: "Invoices"},
)
# What a store may say beside the sources it read (``IGraphDBProvider.get_entity_access_context``).
GAPS = {
    "a source read record by record": {"by_record_app_ids": frozenset({FAR}), "app_names": {APP: "Invoices", FAR: "Far Archive"}},
    "one it gives no name for": {"by_record_app_ids": frozenset({FAR})},
    "more, without saying which": {"left_out": True},
}
_EMPTY = EntityRecordPage(records=[], next_offset=None)
_LOADING = (co_mentions, entity_search, search_op, op, values, entity_records, people, entity_discovery)
_REAL = [module.load_entity_access_context for module in _LOADING]
ANN = {"id": "u-ann", "fullName": "Ann Lee", "email": "ann@x.io"}
NAMESAKE = {"id": "u-ann2", "fullName": "Ann Lee", "email": "ann.lee@y.io"}


@pytest.fixture(autouse=True, scope="module")
def _the_next_file_loads_the_real_context() -> Iterator[None]:
    """Once every patch of this file is undone: a stand-in that stays would be the context of whatever runs next."""
    yield
    assert [module.load_entity_access_context for module in _LOADING] == _REAL


def _rows(count: int) -> list[dict[str, Any]]:
    return [{"_key": f"r{i}", "recordName": f"doc {i}", "recordType": "FILE", "connectorId": APP, "virtualRecordId": f"v{i}"}
            for i in range(count)]


def _state(**extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"org_id": "org", "user_id": "u1", "user_email": "me@x.io", "graph_provider": AsyncMock(),
            "config_service": cursor_config(), **extra}


class World:
    """The context every tool loads, and the answers of the stages behind it, which are tested elsewhere."""

    def __init__(self, patcher: pytest.MonkeyPatch, context: EntityAccessContext) -> None:
        self.context, self.patch = context, patcher
        patcher.setattr(entity_filters, "get_entity_access_context", AsyncMock(return_value=context))
        for module in _LOADING:
            patcher.setattr(module, "load_entity_access_context", AsyncMock(return_value=context))
            if hasattr(module, "resolve_frontend_url"):
                patcher.setattr(module, "resolve_frontend_url", AsyncMock(return_value=None))
        for module in (co_mentions, entity_search, values, entity_records):
            patcher.setattr(module, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))

    # ---- by person --------------------------------------------------------------------------------------------------
    async def by_person(self, pages: dict[str, EntityRecordPage], users: list[dict[str, Any]], **args: Any) -> str:  # noqa: ANN401
        async def offsets(_graph: object, _context: object, groups: list[list[tuple[str, str]]], **_: object) -> list[int | None]:
            return [0 if ids[0][1] in pages else None for ids in groups]

        self.patch.setattr(people, "list_accessible_person_records",
                           AsyncMock(side_effect=lambda *_, nodes, **__: pages.get(nodes[0][1], _EMPTY)))
        self.patch.setattr(people, "readable_person_offsets", offsets)
        state = _state()
        state["graph_provider"].find_users = AsyncMock(return_value=users)
        state["graph_provider"].find_people = AsyncMock(return_value=[])
        ok, text = await people.execute_find_records_by_person(state, "Ann Lee", **args)
        assert ok
        return text

    async def a_persons_records(self) -> str:
        return await self.by_person({"u-ann": EntityRecordPage(records=_rows(2), next_offset=None)}, [ANN])

    async def nobody_by_the_name(self) -> str:
        return await self.by_person({}, [])

    async def nothing_yet_in_a_persons_listing(self) -> str:
        pages = {"u-ann": EntityRecordPage(records=[], next_offset=7)}
        text = await self.by_person(pages, [ANN])
        assert "Continue with: " in text
        return text

    async def namesakes(self) -> str:
        page = EntityRecordPage(records=_rows(1), next_offset=None)
        return await self.by_person({"u-ann": page, "u-ann2": page}, [ANN, NAMESAKE])

    async def past_a_persons_last_page(self) -> str:
        pages = {"u-ann": EntityRecordPage(records=_rows(1), next_offset=7)}
        cursor = printed_cursor(await self.by_person(pages, [ANN]))
        return await self.by_person({"u-ann": _EMPTY}, [ANN], cursor=cursor)

    # ---- by entity --------------------------------------------------------------------------------------------------
    async def by_entity(self, page: EntityRecordPage, *, alias: bool = False, **args: Any) -> str:  # noqa: ANN401
        self.patch.setattr(entity_records, "list_accessible_entity_records", AsyncMock(return_value=page))
        self.patch.setattr(entity_records, "first_readable_offsets", AsyncMock(return_value={}))
        self.patch.setattr(entity_records, "count_accessible_entity_records",
                           AsyncMock(return_value=RecordCount(frozenset({"r0", "r1", "r2"}), exact=True)))
        family = [{"id": "e-2", "name": "Acme", "kind": "organization"}] if alias else []
        self.patch.setattr(entity_records, "_linked_aliases", AsyncMock(return_value=family))
        self.patch.setattr(entity_records, "readable_names", AsyncMock(return_value={}))
        ok, text = await entity_records.execute_find_records_by_entity(
            _state(), "e-1", entity_type="named_entity" if alias else "topic", **args)
        assert ok
        return text

    async def an_entitys_records(self) -> str:
        return await self.by_entity(EntityRecordPage(records=_rows(2), next_offset=None))

    async def an_entity_with_an_alias(self) -> str:
        text = await self.by_entity(EntityRecordPage(records=_rows(2), next_offset=None), alias=True)
        assert "learned alias" in text and "counting stopped" not in text
        return text

    async def no_record_of_an_entity(self) -> str:
        return await self.by_entity(_EMPTY)

    async def past_an_entitys_last_page(self) -> str:
        cursor = printed_cursor(await self.by_entity(EntityRecordPage(records=_rows(1), next_offset=7)))
        return await self.by_entity(_EMPTY, cursor=cursor)

    # ---- mentioned together ------------------------------------------------------------------------------------------
    async def together(self, count: int, **args: Any) -> str:  # noqa: ANN401
        self.patch.setattr(co_mentions, "list_accessible_entity_records", AsyncMock(return_value=EntityRecordPage(
            records=[co._record(f"r{i + 1}") for i in range(count)], next_offset=None)))
        self.patch.setattr(co_mentions, "first_readable_offsets", AsyncMock(return_value={}))
        self.patch.setattr(co_mentions, "readable_names", AsyncMock(return_value={}))
        self.patch.setattr(co_mentions, "record_line", lambda record, *_: f"- {record['_key']}")
        state = {**co._state(), ENTITY_INDEX_CACHE_KEY: {co.ACME: {"type": "named_entity", "name": "Acme"}}}
        ok, text = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[co.ACME], **args)
        assert ok
        return text

    async def mentioned_together(self) -> str:
        return await self.together(3)

    async def nothing_of_this_kind_mentioned_together(self) -> str:
        return await self.together(3, kinds=["location"])

    async def no_record_to_be_mentioned_in(self) -> str:
        return await self.together(0)

    # ---- by value ---------------------------------------------------------------------------------------------------
    async def by_value(self, count: int, *, ok: bool = True, **args: Any) -> str:  # noqa: ANN401
        said, text = await values.execute_find_records_by_value(
            by_value._state(by_value._graph(by_value._rows(count))), kinds=["date"], **args)
        assert said is ok
        return text

    async def records_with_a_value(self) -> str:
        return await self.by_value(3)

    async def no_record_with_a_value(self) -> str:
        return await self.by_value(0)

    async def past_the_last_value(self) -> str:
        return await self.by_value(1, cursor="1:r999")

    async def a_value_in_no_source_read(self) -> str:
        return await self.by_value(3, source_ids=["elsewhere"])

    async def a_value_of_a_name_nobody_has(self) -> str:
        by_value._linker(self.patch, "not_found")
        return await self.by_value(3, ok=False, name="Lum")

    # ---- entities ---------------------------------------------------------------------------------------------------
    async def find_entities(self, *names: str) -> str:
        from app.modules.retrieval.entity_permissions import EntityHit

        self.patch.setattr(entity_discovery, "search_entities_for_user", AsyncMock(return_value=[
            EntityHit(entity_id=n, entity_type="topic", name=n, score=0.9, records=_rows(1), more_records=False) for n in names]))
        store = MagicMock(dense_similarities=AsyncMock(side_effect=lambda _query, found: [0.9 for _ in found]))
        ok, text = await entity_discovery.execute_search_entities(
            _state(entity_vector_store=store), "planning", entity_types=["topic"])
        payload = json.loads(text)
        assert ok and len(payload["results"]) == len(names)
        assert payload.get("incomplete", False) is (SOURCES_LEFT_OUT_NOTE in text)
        return text

    async def entities_by_name(self) -> str:
        return await self.find_entities("Planning")

    async def no_entity_by_name(self) -> str:
        return await self.find_entities()

    async def by_names(self, scope: RecordScope, *, found: bool) -> str:
        class Linker:
            def __init__(self, *_: object) -> None:
                pass

            async def link(self, *_: object, **__: object) -> object:
                return by_names._linking(by_names._result(
                    "Acme", LinkStatus.MATCHED if found else LinkStatus.NOT_FOUND,
                    accepted=[by_names._candidate("e-1", "Acme")] if found else ()))

        async def search(_state: object, _query: str, **kwargs: Any) -> str:  # noqa: ANN401
            return kwargs["preamble"] + "PASSAGES"

        self.patch.setattr(entity_search, "EntityLinker", Linker)
        self.patch.setattr(entity_search, "readable_records", AsyncMock(return_value=scope))
        self.patch.setattr(entity_search, "execute_search", search)
        return str(await entity_search.execute_search_by_entities(by_names._state(), mentions=[{"name": "Acme"}]))

    async def records_naming_an_entity(self) -> str:
        return await self.by_names(RecordScope(
            per_name=[NameRecords("Acme", ["r1"], True)], record_ids=["r1"], virtual_record_ids=["v1"], together={},
            record_names={"r1": "Plan"}), found=True)

    async def no_record_naming_an_entity(self) -> str:
        return await self.by_names(RecordScope(
            per_name=[NameRecords("Acme", [], True)], record_ids=[], virtual_record_ids=[], together={}, record_names={}), found=False)

    # ---- inside an entity, and by title ------------------------------------------------------------------------------
    async def inside(self, count: int, tool: Callable[..., Awaitable[Any]], **state: Any) -> str:  # noqa: ANN401
        self.patch.setattr(entity_records, "list_accessible_entity_records",
                           AsyncMock(return_value=EntityRecordPage(records=_rows(count), next_offset=None)))
        return str(await tool({RECORD_SCOPED_ENTITY_CACHE_KEY: {"grp": "record_group"}, **state}))

    @staticmethod
    async def _content(extra: dict[str, Any]) -> Any:  # noqa: ANN401
        result, _, _ = await titles._search(titles._found(), None, state_extra={**extra, "entity_vector_store": None}, entity_ids=["grp"])
        return result

    async def a_search_inside_an_entity(self) -> str:
        return await self.inside(1, self._content)

    async def a_search_inside_an_entity_without_records(self) -> str:
        return await self.inside(0, self._content)

    @staticmethod
    async def _timeline(extra: dict[str, Any]) -> Any:  # noqa: ANN401
        corpus = dated._Corpus({"v0": "2026-04-09"})
        return await dated._run(corpus, dated._state(corpus, **extra), entity_ids=["grp"], start="2026-03-01", end="2026-05-31")

    async def a_timeline_inside_an_entity(self) -> str:
        return await self.inside(1, self._timeline)

    async def a_timeline_inside_an_entity_without_records(self) -> str:
        return await self.inside(0, self._timeline)

    # ---- find_records, where no query runs ----------------------------------------------------------------------------
    async def text_only(self, *ranked: str) -> str:
        async def step(*_: object, **__: object) -> TextOutcome:
            return TextOutcome(ranked=list(ranked), ranked_within=RankedWithin.SCOPE)

        async def admitted(_provider: object, _context: object, ids: list[str]) -> frozenset[str]:
            return frozenset(ids)

        self.patch.setattr(op, "run_text_step", step)
        self.patch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
        self.patch.setattr(access_module, "admitted_node_ids", admitted)
        state = texts._state_with_search()
        state["graph_provider"].get_record_query_rows = AsyncMock(
            return_value=[{"_key": r, "recordName": "Refund policy"} for r in ranked])
        ok, text = await op.execute_find_records(state, text={"about": "refund policy"})
        assert ok
        return text

    async def a_text_that_finds_records(self) -> str:
        return await self.text_only("r9")

    async def a_text_that_finds_none(self) -> str:
        return await self.text_only()

    async def a_name_in_a_query(self, *shown: dict[str, Any]) -> str:
        self.patch.setattr(people, "match_people", AsyncMock(return_value=[([p], 0) for p in shown]))
        self.patch.setattr(op, "similar_members", AsyncMock(return_value=""))
        ok, text = await op.execute_find_records(
            texts._state_with_search(), where=[{"person": {"name": "Ann Lee", "role": "author"}}])
        assert ok
        return text

    async def a_query_naming_nobody(self) -> str:
        return await self.a_name_in_a_query()

    async def a_query_naming_several(self) -> str:
        return await self.a_name_in_a_query(ANN, NAMESAKE)


ANSWERS = [
    World.a_persons_records, World.nobody_by_the_name, World.namesakes, World.past_a_persons_last_page,
    World.nothing_yet_in_a_persons_listing,
    World.an_entitys_records, World.an_entity_with_an_alias, World.no_record_of_an_entity, World.past_an_entitys_last_page,
    World.mentioned_together, World.nothing_of_this_kind_mentioned_together, World.no_record_to_be_mentioned_in,
    World.records_with_a_value, World.no_record_with_a_value, World.past_the_last_value, World.a_value_in_no_source_read,
    World.a_value_of_a_name_nobody_has, World.entities_by_name, World.no_entity_by_name,
    World.records_naming_an_entity, World.no_record_naming_an_entity,
    World.a_search_inside_an_entity, World.a_search_inside_an_entity_without_records,
    World.a_timeline_inside_an_entity, World.a_timeline_inside_an_entity_without_records,
    World.a_text_that_finds_records, World.a_text_that_finds_none, World.a_query_naming_nobody, World.a_query_naming_several,
]
# What says that the answer is all there is.
WHOLE = ("That is all", " in all", "over all", "mentioned in all", "use that for a count")


@pytest.mark.parametrize("gap", GAPS.values(), ids=GAPS)
@pytest.mark.parametrize("answer", ANSWERS, ids=lambda a: a.__name__)
async def test_it_says_that_something_may_be_missing_and_not_what(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[World], Awaitable[str]], gap: dict[str, Any],
) -> None:
    text = await answer(World(monkeypatch, replace(CONTEXT, **gap)))
    assert text.count(SOURCES_LEFT_OUT_NOTE) == 1, text
    assert not [claim for claim in WHOLE if claim in text], text
    assert FAR not in text and "Far Archive" not in text


@pytest.mark.parametrize("answer", ANSWERS, ids=lambda a: a.__name__)
async def test_it_says_nothing_of_it_when_every_source_is_read(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[World], Awaitable[str]],
) -> None:
    assert SOURCES_LEFT_OUT_NOTE not in await answer(World(monkeypatch, CONTEXT))


@pytest.mark.parametrize("found", [True, False])
async def test_a_search_says_when_titles_were_not_looked_up_everywhere(monkeypatch: pytest.MonkeyPatch, found: bool) -> None:
    """The content of a search is read by its own access: only the names of records not indexed yet may be missing."""
    async def said(context: EntityAccessContext, *matches: object) -> str:
        with monkeypatch.context() as patcher:
            _loading(patcher, context)
            result, _, rendering = await titles._search(titles._found() if found else titles._empty(), list(matches))
            rendering.lookup.assert_awaited_once()
        return str(result)

    note = search_op.TITLE_SOURCES_LEFT_OUT_NOTE
    assert note not in await said(CONTEXT)
    for gap in GAPS.values():
        context = replace(CONTEXT, **gap)
        assert (await said(context)).count(note) == 1
        assert (await said(context, titles._match())).count(note) == 1


def _loading(patcher: pytest.MonkeyPatch, context: EntityAccessContext) -> None:
    """The search reads ``context``: on the rendering's own stack, which is undone in the order it was built."""
    entered = titles._Rendering.__enter__

    def enter(rendering: titles._Rendering) -> titles._Rendering:
        entered(rendering)
        rendering.stack.enter_context(patch.object(search_op, "load_entity_access_context", AsyncMock(return_value=context)))
        return rendering

    patcher.setattr(titles._Rendering, "__enter__", enter)


async def test_a_failed_title_lookup_says_only_that(monkeypatch: pytest.MonkeyPatch) -> None:
    """That note already says that a record may exist though it is not listed."""
    with monkeypatch.context() as patcher:
        _loading(patcher, replace(CONTEXT, left_out=True))
        result, _, _ = await titles._search(titles._found(), RuntimeError("down"))
    assert search_op.TITLE_LOOKUP_GAP_NOTE in result and search_op.TITLE_SOURCES_LEFT_OUT_NOTE not in result


def test_a_count_that_stopped_still_says_it() -> None:
    assert {policy.SOURCES_LEFT_OUT, policy.SOURCES_LEFT_OUT_NO_BOUND} <= policy.SHOWN_WHEN_STOPPED


# A module that loads the context and does not say what it leaves out, and why that is right.
SILENT = {
    "agents/actions/knowledge_graph/ops/people_args.py": "its people come from the search's own readable records, not through the context",
    "api/routes/search.py": "answers records found by title beside a search, and says nothing when it has none",
    "modules/graph_view/policy_knowledge.py": "hidden and missing get one answer, so nothing may be said beside it",
}
SAYS = ("leaves_out", "left_out", "reach_notes", "reading_by_record")


def test_every_module_that_loads_the_context_says_what_it_leaves_out() -> None:
    root = Path(app_package.__path__[0])
    loads: dict[str, bool] = {}
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "_entity_access_context(" not in source or "services/graph_db" in path.as_posix():
            continue
        tree = ast.parse(source)
        called = {getattr(n.func, "id", None) for n in ast.walk(tree) if isinstance(n, ast.Call)}
        if called & {"get_entity_access_context", "load_entity_access_context"}:
            names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | called
            loads[path.relative_to(root).as_posix()] = bool(names & set(SAYS))
    assert len(loads) > 10, "the search for callers found too few"
    assert {path for path, says in loads.items() if not says} == set(SILENT)

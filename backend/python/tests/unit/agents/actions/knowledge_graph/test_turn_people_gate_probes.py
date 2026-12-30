"""Adversarial and differential cases for the turn's people gate (``turn_people.ids_by_turn_people``).

The gate keeps a content record only when the turn's people scope names it, or when it is a live record of the turn's org
(not a placeholder or internal) whose own person edges match the clauses, asked about directly
(``get_record_ids_matching``); it keeps the org's folders, record groups and apps; it refuses every other id. These cases feed it large and hostile batches, odd records and odd store answers, and compare it with a
plain reference model of that rule over generated worlds (fixed seeds, so a failure replays).

The fixtures (records, edges, orgs, the engine and the store's people lookup) are ``test_turn_people_tools``'s.
"""
from __future__ import annotations

import math
import random
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.knowledge_graph.ops import turn_people
from app.core import org_context
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.record_filter import budget
from app.services.graph_db.common.utils import RECORDS_MATCHING_MAX_IDS
from tests.unit.agents.actions.knowledge_graph import test_turn_people_tools as kg

SEED = 20261219


@pytest.fixture
def predicate(monkeypatch: pytest.MonkeyPatch) -> kg.FakePeoplePredicate:
    monkeypatch.setattr("app.modules.retrieval.people_filter.resolve_people_refs", kg._refs)
    return kg.FakePeoplePredicate()


@pytest.fixture(autouse=True)
def _fixtures_restored() -> Any:  # noqa: ANN401
    """The cases add records, edges and orgs to the shared fixture tables; each starts and ends with the originals."""
    tables = (kg.RECORD_NODES, kg._UNINDEXED_EDGES, kg._ORG_OF)
    saved = [dict(t) for t in tables]
    yield
    for table, copy in zip(tables, saved, strict=True):
        table.clear()
        table.update(copy)


def _async(fn: Any) -> Any:  # noqa: ANN401
    async def run(*args: Any) -> Any:  # noqa: ANN401
        return fn(*args)
    return run


class Spy:
    """A store read that records each batch's size and the org bound while it ran."""

    def __init__(self, inner: Any) -> None:  # noqa: ANN401
        self.inner, self.sizes, self.bound = inner, [], []

    async def __call__(self, *args: Any) -> Any:  # noqa: ANN401
        self.sizes.append(len(args[-1]))
        self.bound.append(org_context.bound_org_id())
        return await self.inner(*args)


def _bulk(n: int, rnd: random.Random) -> tuple[list[str], set[str]]:
    """``n`` unindexed records of org-1 (Dominic wrote every other one), ``n`` of org-2 that Dominic's id wrote there,
    and ``n`` guessed ids, shuffled. Returns the ids and the org-1 records Dominic wrote."""
    ids, mine = [], set()
    for k in range(n):
        rid, oid = f"bulk-u-{k}", f"bulk-o-{k}"
        kg.RECORD_NODES[rid] = kg._pending(rid, rnd.choice(["QUEUED", "AUTO_INDEX_OFF", "NOT_STARTED", "FAILED"]))
        author = kg.DOMINIC if k % 2 == 0 else kg.ROBERT
        kg._UNINDEXED_EDGES[rid] = [("AUTHORED_BY", author)]
        if author == kg.DOMINIC:
            mine.add(rid)
        kg.RECORD_NODES[oid] = kg._pending(oid)
        kg._ORG_OF[oid] = "org-2"
        kg._UNINDEXED_EDGES[oid] = [("AUTHORED_BY", kg.DOMINIC)]
        ids += [rid, oid, f"bulk-g-{k}"]
    rnd.shuffle(ids)
    return ids, mine


class TestLargeAndHostileBatches:
    async def test_a_mixed_large_batch_is_paged_inside_the_org_and_admits_only_its_own_matches(
        self, predicate: kg.FakePeoplePredicate,
    ) -> None:
        rnd = random.Random(SEED)
        size = budget.page_size()
        n = size * 2 + 17
        ids, mine = _bulk(n, rnd)
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        kinds = Spy(_async(kg._org_node_kinds))
        state["graph_provider"].org_node_kinds = kinds
        held = await turn_people.ids_by_turn_people(
            state, state["graph_provider"], "org-1", [*ids, *ids[:10], "", kg.DOM_REC],
        )
        assert held == mine | {kg.DOM_REC}
        assert max(kinds.sizes) <= size
        assert len(kinds.sizes) == math.ceil(3 * n / size)
        assert set(kinds.bound) == {"org-1"}
        assert {org for org, _, _ in predicate.calls} == {"org-1"}
        assert {bound for _, bound, _ in predicate.calls} == {"org-1"}
        assert max(len(asked) for _, _, asked in predicate.calls) <= RECORDS_MATCHING_MAX_IDS
        # Rows are read only for the ids the store named as this org's records.
        read = {i for call in state["graph_provider"].get_nodes_by_field_in.await_args_list for i in call.args[2]}
        assert not any(i.startswith(("bulk-o-", "bulk-g-")) for i in read)

    async def test_round_trips_do_not_grow_with_the_ids(self, predicate: kg.FakePeoplePredicate) -> None:
        ids, _ = _bulk(300, random.Random(SEED + 1))
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", ids)
        graph = state["graph_provider"]
        assert graph.org_node_kinds.await_count == 1
        assert graph.get_nodes_by_field_in.await_count == 1
        # Only this org's records the scope misses are asked about (300 here), never another org's or a guessed id.
        assert len(predicate.calls) == math.ceil(300 / RECORDS_MATCHING_MAX_IDS)
        assert not any(i.startswith(("bulk-o-", "bulk-g-")) for _, _, asked in predicate.calls for i in asked)

    async def test_an_unbound_call_binds_the_turns_org_for_every_read(self, predicate: kg.FakePeoplePredicate) -> None:
        assert org_context.bound_org_id() is None
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        kinds = Spy(_async(kg._org_node_kinds))
        state["graph_provider"].org_node_kinds = kinds
        await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [kg.Q_DOM, kg.R_ORG2])
        assert kinds.bound == ["org-1"]
        assert [bound for _, bound, _ in predicate.calls] == ["org-1"]


class TestOddRecordsAndOddAnswers:
    @pytest.mark.parametrize("extra", [{"isInternal": True}, {"isPlaceholder": True}, {"isDeleted": True}])
    async def test_an_odd_unindexed_record_is_not_admitted(self, predicate: kg.FakePeoplePredicate, extra: dict) -> None:
        kg.RECORD_NODES["odd"] = {**kg._pending("odd"), **extra}
        kg._UNINDEXED_EDGES["odd"] = [("AUTHORED_BY", kg.DOMINIC)]
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", ["odd"]) == set()

    async def test_a_store_naming_unasked_ids_or_odd_kinds_admits_nothing_extra(self, predicate: kg.FakePeoplePredicate) -> None:
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        state["graph_provider"].org_node_kinds = AsyncMock(
            return_value={"zz": "apps", "x": "users", "y": "people", kg.ROB_REC: "records"},
        )
        held = await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", ["x", "y", kg.ROB_REC])
        assert held == set()

    async def test_a_record_the_store_named_whose_row_is_gone_is_refused(self, predicate: kg.FakePeoplePredicate) -> None:
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        state["graph_provider"].org_node_kinds = AsyncMock(return_value={"vanished": "records"})
        assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", ["vanished"]) == set()

    async def test_a_self_clause_resolves_as_the_token_user_not_the_knowledge_identity(
        self, predicate: kg.FakePeoplePredicate, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: list[str] = []

        async def refs(graph: Any, *, org_id: str, user_id: str, clauses: list[dict]) -> Any:  # noqa: ANN401
            seen.append(user_id)
            return await kg._refs(graph, org_id=org_id, user_id=user_id, clauses=[{"roles": ["author"], "ids": [kg.DOMINIC]}])

        monkeypatch.setattr("app.modules.retrieval.people_filter.resolve_people_refs", refs)
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        state["user_info"] = {"userId": "token-user"}
        state["knowledge_user_id"] = "service-agent-identity"
        await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [kg.Q_DOM])
        assert seen == ["token-user"]

    async def test_hits_never_read_the_scope_again(self, predicate: kg.FakePeoplePredicate) -> None:
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        for _ in range(5):
            assert await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [kg.DOM_REC]) == {kg.DOM_REC}
        assert len(state["retrieval_service"].calls) == 1


# ---------------------------------------------------------------------------
# Differential: the gate against a reference model of its rule, over generated worlds
# ---------------------------------------------------------------------------

_STATUSES = ["NOT_STARTED", "QUEUED", "IN_PROGRESS", "AUTO_INDEX_OFF", "FAILED", "COMPLETED", "EMPTY",
             "PASSWORD_PROTECTED", "queued", None]
_ENGINE = {kg.DOMINIC: {kg.DOM_REC}, kg.ROBERT: {kg.ROB_REC}}  # the indexed records each wrote (``FakeRecordFilter``)
_FIXED = [kg.DOM_REC, kg.ROB_REC, "r-rob2", "folder-1", kg.JIRA, "rg-1", "kb-1", kg.Q_DOM, kg.Q_ROB, kg.Q_OTHER_ORG,
          kg.Q_GONE, kg.Q_STUB, kg.Q_EMPTY, kg.Q_NO_STATUS, kg.R_ORG2, kg.F_ORG2, "app-of-org-2", "guessed-1", "guessed-2",
          f"{kg.Q_DOM}\x00", "' OR 1=1 --"]


def _generate(rnd: random.Random, world: int) -> list[str]:
    """Up to 12 records of org-1 or org-2 with random status, flags and author; returns their ids."""
    made = []
    for k in range(rnd.randint(0, 12)):
        rid = f"gen-{world}-{k}"
        row: dict[str, Any] = {"id": rid, "isFile": rnd.random() > 0.15, "mimeType": "text/html",
                               "indexingStatus": rnd.choice(_STATUSES)}
        for flag in ("isDeleted", "isPlaceholder", "isInternal"):
            if rnd.random() < 0.1:
                row[flag] = True
        kg.RECORD_NODES[rid] = row
        if rnd.random() < 0.3:
            kg._ORG_OF[rid] = "org-2"
        author = rnd.choice([kg.DOMINIC, kg.ROBERT, None])
        kg._UNINDEXED_EDGES[rid] = [("AUTHORED_BY", author)] if author else []
        made.append(rid)
    return made


def _expected(person: str | None, ids: list[str]) -> set[str] | None:
    """The rule, plainly: None without people; else the org-1 ids that are the engine's records for the person, an
    org-1 app or record group, a live org-1 folder, or a live org-1 record (not a placeholder or internal, whatever its
    indexing status) that the person wrote."""
    if person is None:
        return None
    kept = set()
    for i in ids:
        row = kg.RECORD_NODES.get(i)
        if i in _ENGINE.get(person, set()) or i in kg.ORG_CONTAINERS:
            kept.add(i)
            continue
        if row is None or kg._ORG_OF.get(i, "org-1") != "org-1" or row.get("isDeleted"):
            continue
        if row.get("isFile") is False:
            kept.add(i)
        elif (not row.get("isPlaceholder") and not row.get("isInternal")
              and ("AUTHORED_BY", person) in kg._UNINDEXED_EDGES.get(i, [])):
            kept.add(i)
    return kept


@pytest.mark.parametrize("world", range(40))
async def test_the_gate_matches_the_reference_model(predicate: kg.FakePeoplePredicate, world: int) -> None:
    rnd = random.Random(SEED * 100 + world)
    generated = _generate(rnd, world)
    pool = [*_FIXED, *generated]
    person = rnd.choice([kg.DOMINIC, kg.ROBERT, kg.NOBODY, None])
    ids = rnd.sample(pool, rnd.randint(1, len(pool)))
    state = kg._unindexed_state(person, predicate)
    held = await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", ids)
    assert held == _expected(person, ids), (world, person, sorted(ids))


# ---------------------------------------------------------------------------
# Each tool under the turn's people shows a subset of what it shows without them (the filter only narrows)
# ---------------------------------------------------------------------------

_TOOL_FIXED = [kg.DOM_REC, kg.ROB_REC, "folder-1", kg.JIRA, "rg-1", kg.Q_DOM, kg.Q_ROB, kg.Q_OTHER_ORG, kg.Q_GONE,
               kg.Q_STUB, kg.Q_EMPTY, kg.Q_NO_STATUS, kg.R_ORG2, kg.F_ORG2, "guessed-1"]


def _shown(text: str, ids: list[str]) -> set[str]:
    import re

    return {i for i in ids if re.search(rf"(?<![\w-]){re.escape(i)}(?![\w-])", text)}


async def _list_files(state: dict, ids: list[str]) -> set[str]:
    from types import SimpleNamespace
    from unittest.mock import patch

    items = [SimpleNamespace(nodeType=SimpleNamespace(value="folder" if i in ("folder-1", kg.F_ORG2) else "record"),
                             id=i, name=f"Name {i}") for i in ids]
    with patch("app.connectors.sources.localKB.handlers.knowledge_hub_service.KnowledgeHubService.get_nodes",
               new=AsyncMock(return_value=SimpleNamespace(success=True, error=None, total=len(items), items=items))):
        ok, text = await kg.KnowledgeGraph(state=state).list_files(limit=100)
    return _shown(text, ids) if ok else set()


async def _navigate(state: dict, ids: list[str]) -> set[str]:
    from unittest.mock import patch

    items = [kg._item(i, "folder" if i in ("folder-1", kg.F_ORG2) else "record") for i in ids]
    with patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
               new=AsyncMock(return_value=kg._hub(items))):
        ok, text = await kg.KnowledgeGraph(state=state).navigate(limit=100)
    return _shown(text, ids) if ok else set()


async def _fetch_record(state: dict, ids: list[str]) -> set[str]:
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    reader = MagicMock()
    reader.coroutine = AsyncMock(return_value={"ok": False, "not_available_ids": []})
    graph = state["graph_provider"]
    context = SimpleNamespace(
        model_name="gpt-4", org_id="org-1", user_id="user-1", graph_provider=graph, full_records_fetched=set(),
        tool_state=state, is_multimodal_llm=False, context_length=128_000, query="", retrieval_service=None,
    )
    with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=reader), patch(
        "app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None,
    ):
        await kg.execute_fetch_record(context=context, virtual_records={}, citation_ref_mapper=MagicMock(),
                                      record_ids=ids)
    return set(reader.coroutine.await_args.kwargs["record_ids"]) if reader.coroutine.await_args else set()


async def _lookup(state: dict, ids: list[str]) -> set[str]:
    # lookup_record keeps the ids it resolved through this check (as navigate opens one and fetch_record reads one).
    return await kg.ids_within_scope(state, state["graph_provider"], "ukey", "org-1", ids)


@pytest.mark.parametrize("tool", [_fetch_record, _list_files, _navigate, _lookup], ids=lambda f: f.__name__[1:])
@pytest.mark.parametrize("world", range(12))
async def test_a_tool_under_the_people_shows_a_subset_of_what_it_shows_without_them(
    predicate: kg.FakePeoplePredicate, world: int, tool: Any,  # noqa: ANN401
) -> None:
    rnd = random.Random(SEED * 1000 + world)
    pool = [*_TOOL_FIXED, *_generate(rnd, world)]
    ids = rnd.sample(pool, rnd.randint(1, len(pool)))
    person = rnd.choice([kg.DOMINIC, kg.ROBERT, kg.NOBODY])
    unfiltered = await tool(kg._unindexed_state(None, predicate), ids)
    filtered = await tool(kg._unindexed_state(person, predicate), ids)
    assert filtered <= unfiltered, (world, person, sorted(filtered - unfiltered))
    # Not vacuous: an unindexed record by the person that the tool shows unfiltered is shown under the people too.
    by_person = {i for i in unfiltered if kg.RECORD_NODES.get(i, {}).get("indexingStatus") not in (None, "COMPLETED")
                 and _expected(person, [i]) == {i}}
    assert by_person <= filtered, (world, person, sorted(by_person - filtered))


# ---------------------------------------------------------------------------
# Faults part-way through the paged reads, and concurrent calls in one turn (promoted from QA's Recheck 6 probes)
# ---------------------------------------------------------------------------


class _FailOnCall:
    def __init__(self, inner: Any, fail_on: int) -> None:  # noqa: ANN401
        self.inner, self.fail_on, self.n = inner, fail_on, 0

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        self.n += 1
        if self.n == self.fail_on:
            raise RuntimeError("store went away mid-page")
        return await self.inner(*args, **kwargs)


class TestFaultsAndConcurrency:
    async def test_a_lookup_that_fails_on_a_later_page_admits_nothing(self, predicate: kg.FakePeoplePredicate) -> None:
        ids, _ = _bulk(RECORDS_MATCHING_MAX_IDS * 3, random.Random(SEED + 1))
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        state["graph_provider"].get_record_ids_matching = _FailOnCall(predicate, 2)
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", ids)

    async def test_a_kinds_read_that_fails_on_a_later_page_admits_nothing(self, predicate: kg.FakePeoplePredicate) -> None:
        ids, _ = _bulk(min(budget.page_size(), turn_people.KINDS_PAGE_MAX) * 2, random.Random(SEED + 2))
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        state["graph_provider"].org_node_kinds = _FailOnCall(_async(kg._org_node_kinds), 2)
        with pytest.raises(PermissionVerificationUnavailableError):
            await turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", [*ids, kg.DOM_REC])
        assert predicate.calls == []

    @pytest.mark.parametrize("in_one_call", [False, True])
    async def test_concurrent_calls_of_one_turn_each_get_their_own_answer(
        self, predicate: kg.FakePeoplePredicate, in_one_call: bool,
    ) -> None:
        import asyncio
        import contextlib

        ids, mine = _bulk(150, random.Random(SEED + 3))
        state = kg._unindexed_state(kg.DOMINIC, predicate)
        chunks = [ids[k::4] for k in range(4)]
        with turn_people.one_tool_call() if in_one_call else contextlib.nullcontext():
            answers = await asyncio.gather(*(
                turn_people.ids_by_turn_people(state, state["graph_provider"], "org-1", chunk) for chunk in chunks
            ))
        for chunk, held in zip(chunks, answers, strict=True):
            assert held == mine & set(chunk)

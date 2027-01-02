"""``find_records`` on PERSON and REFERENCE attributes: ``in`` takes what a person filter takes (``me``, an email, a
full name, ids from ``search_entities``) or record ids from an earlier result; an answer names people and records and
never shows a stored account or external id. A key the asker may not see fails closed before any person or record is
looked up."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import people as people_op
from app.agents.actions.knowledge_graph.ops import record_attributes as ra
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.actions.knowledge_graph.ops.entity_filters import ENTITY_INDEX_CACHE_KEY
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.config.constants.arangodb import Connectors
from app.models import entities
from app.modules.attributes.coverage import INDEXED
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.record_query import attribute_refs, engine, policy
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.policy import RECORDS_TAKE_IDS
from app.modules.retrieval.record_query.recall import RecallCheck
from app.utils import clock
from app.utils.clock import use_clock
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state
from tests.unit.modules.retrieval.test_record_query_attributes import (
    CONTEXT,
    JIRA,
    NOW,
    _definition,
    _row,
)
from tests.unit.modules.retrieval.test_record_query_person_reference import (
    PeopleProvider,
)

#: The resolver as shipped, kept before the ``world`` fixture replaces it with a stand-in.
REAL_MATCH_PEOPLE = people_op.match_people
NOT_RESOLVED = ('"{name}" was not resolved for Owners. Names and emails resolve only for people linked by a role to a '
                "record you can open. To see who this field names on records you can open, group by it.")

OWNERS = _definition(f"{JIRA}/customfield_owners", "Owners", AttributeType.PERSON, cardinality=Cardinality.MANY)
RELATED = _definition(f"{JIRA}/customfield_related", "Related", AttributeType.REFERENCE, cardinality=Cardinality.MANY)
#: Restricted per user at the source: invisible to everyone, as a key that does not exist.
APPROVERS = _definition(f"{JIRA}/customfield_approvers", "Approvers", AttributeType.PERSON,
                        cardinality=Cardinality.MANY, visibility=Visibility.RESTRICTED)
EVERY = [OWNERS, RELATED, APPROVERS]
PLAN, SECRET = "11111111-2222-4333-8444-555555555555", "99999999-2222-4333-8444-555555555555"
TARGETS = {PLAN: ("EXT-10", "Launch plan"), SECRET: ("EXT-11", "Secret merger")}
ALICE = [{"id": "alice", "collection": "users", "name": "Alice Able", "email": "alice@example.com"}]
ALICE_TWO = [{"id": "alice2", "collection": "users", "name": "Alice Able", "email": "alice.two@example.com"}]
#: A stored form: ``u:``, ``e:`` or ``x:`` starting a word, followed by its id.
STORED_FORM = re.compile(r"(?<![A-Za-z])[uex]:[^\s\"]")
STORED_IDS = ("acc-", "EXT-1", "bot-1")


def _world() -> list[dict[str, Any]]:
    return [
        _row(1, {OWNERS.key: ["u:acc-me"], APPROVERS.key: ["u:acc-alice"]}),
        _row(2, {OWNERS.key: ["u:acc-alice", "u:acc-bob"]}),
        _row(3, {OWNERS.key: ["u:bot-1"], RELATED.key: ["x:EXT-10", "x:EXT-11"]}),
        _row(4, None),
    ]


@pytest.fixture(autouse=True)
def _jira_writes_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """These questions ask about a Jira connector whose values are written: its keys answer only while it is listed."""
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from tests.unit.modules.retrieval import (
        test_record_query_person_reference as fixtures,
    )

    monkeypatch.setattr(fixtures, "TARGETS", {PLAN: TARGETS[PLAN], SECRET: TARGETS[SECRET]})
    provider = PeopleProvider(_world())
    readable = {"r001", "r002", "r003", "r004", PLAN}

    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in readable)

    async def load(connector_id: str) -> dict[str, str]:
        return {d.key: INDEXED for d in EVERY if d.connector_id == connector_id}

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        return ra.Catalog(attr.visible(EVERY, context.app_ids), EVERY, load)

    matches: dict[str, list[list[dict[str, Any]]]] = {"Alice Able": [ALICE], "alice@example.com": [ALICE]}
    asked: list[str] = []

    async def match(_state: object, _graph: object, _context: object, word: str, **kw: Any) -> list[Any]:  # noqa: ANN401
        asked.append(word)
        return [(group, 0) for group in matches.get(word, [])]

    for module in (engine, access_module, attribute_refs):
        monkeypatch.setattr(module, "admitted_node_ids", admitted)
    monkeypatch.setattr(attribute_refs, "UNRESOLVED_ACCOUNTS", {})
    monkeypatch.setattr(people_op, "match_people", match)
    monkeypatch.setattr(op, "load_catalog", catalog)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=CONTEXT))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    monkeypatch.setattr(op, "_caller_note", AsyncMock(return_value=""))
    monkeypatch.setattr(op, "similar_members", AsyncMock(return_value=""))
    state = _state()
    state["graph_provider"] = provider
    state["current_time"] = "2026-12-20T10:00:00+00:00"
    state["timezone"] = "UTC"
    return {"state": state, "provider": provider, "matches": matches, "asked": asked}


async def _find(world: dict[str, Any], **kw: Any) -> tuple[bool, str]:  # noqa: ANN401
    with use_clock(NOW):
        return await op.execute_find_records(world["state"], **kw)


def _rows(text: str) -> dict[str, dict[str, Any]]:
    return {(r := json.loads(ln[2:]))["title"]: r.get("attributes", {}) for ln in text.splitlines() if ln.startswith("- {")}


def _no_stored_form(text: str) -> None:
    assert not STORED_FORM.search(text), text
    for stored in STORED_IDS:
        assert stored not in text, (stored, text)


def _holder_checks_only(world: dict[str, Any]) -> bool:
    """Nothing was scanned but the check that a readable record holds the key, which a reply before the scan waits
    for: a key-only prune, never one with the values a question resolved."""
    return all(p.keys() == {"attributes"} and all(not e["values"] for e in p["attributes"])
               for p in world["provider"].pushed)


def _applied(text: str) -> str:
    return next(ln for ln in text.splitlines() if ln.startswith("Conditions as applied: "))


@pytest.mark.parametrize("word", ["Alice Able", "alice@example.com", "alice"])
async def test_a_person_by_name_email_or_id_matches_their_records_and_the_words_stay_as_asked(
    world: dict[str, Any], word: str,
) -> None:
    ok, text = await _find(world, where=[{"field": OWNERS.key, "in": [word]}], limit=5)
    assert ok, text
    assert list(_rows(text)) == ["Issue 2"]
    assert f'"in":["{word}"]' in _applied(text)
    assert "Alice Able" in json.dumps(_rows(text)["Issue 2"][OWNERS.label])
    _no_stored_form(text)


async def test_me_matches_the_askers_own_account(world: dict[str, Any]) -> None:
    ok, text = await _find(world, where=[{"field": OWNERS.key, "in": ["me"]}], limit=5)
    assert ok and list(_rows(text)) == ["Issue 1"]
    assert world["asked"] == []  # never looked up by name
    _no_stored_form(text)


async def test_a_name_of_two_people_asks_which_one(world: dict[str, Any]) -> None:
    world["matches"]["Alice Able"] = [ALICE, ALICE_TWO]
    ok, text = await _find(world, where=[{"field": OWNERS.key, "in": ["Alice Able"]}])
    assert ok and text.startswith('Several people match "Alice Able":')
    assert "knowledgegraph__find_records again" in text
    assert _holder_checks_only(world)


async def test_a_name_of_nobody_readable_is_said_and_nothing_runs(world: dict[str, Any]) -> None:
    ok, text = await _find(world, where=[{"field": OWNERS.key, "in": ["Zed Nobody"]}])
    assert (ok, text) == (True, NOT_RESOLVED.format(name="Zed Nobody"))
    assert _holder_checks_only(world)


async def test_a_grouping_names_people_and_never_an_account(world: dict[str, Any]) -> None:
    ok, text = await _find(world, where=[{"field": OWNERS.key, "missing": False}], group_by={"field": OWNERS.key},
                           limit=0)
    assert ok, text
    assert "- Alice Able (alice@example.com): 1" in text
    assert f"- {attr.UNNAMED_PERSON}: 1" in text  # the bot: nobody known here
    _no_stored_form(text)


async def test_describe_says_what_in_takes_and_shows_no_stored_value(world: dict[str, Any]) -> None:
    ok, text = await _find(world, describe=[OWNERS.key, RELATED.key], limit=0)
    assert ok, text
    owners = next(ln for ln in text.splitlines() if ln.startswith("Owners (person"))
    assert ra.TAKES[AttributeType.PERSON] in owners and "Alice Able" in owners
    assert ra.TAKES[AttributeType.REFERENCE] in next(ln for ln in text.splitlines() if ln.startswith("Related (reference"))
    _no_stored_form(text)


async def test_a_reference_takes_record_ids_and_a_target_the_asker_cannot_read_stays_opaque(
    world: dict[str, Any],
) -> None:
    ok, text = await _find(world, where=[{"field": RELATED.key, "in": [PLAN]}], limit=5)
    assert ok and _rows(text) == {"Issue 3": {RELATED.label: ["Launch plan", attr.UNNAMED_RECORD]}}
    assert "Secret merger" not in text and SECRET not in text
    ok, text = await _find(world, where=[{"field": RELATED.key, "in": [SECRET]}], limit=5)
    assert ok and "Total: 0 " in text and "Secret merger" not in text
    _no_stored_form(text)
    ok, text = await _find(world, where=[{"field": RELATED.key, "in": ["Launch plan"]}])
    assert text == RECORDS_TAKE_IDS.format(condition=RELATED.label)


@pytest.mark.parametrize("condition", [{"in": ["Alice Able"]}, {"in": ["me"]}, {"missing": False}])
async def test_a_restricted_key_fails_closed_before_any_person_or_record_is_looked_up(
    world: dict[str, Any], condition: dict[str, Any],
) -> None:
    ok, text = await _find(world, where=[{"field": APPROVERS.key, **condition}])
    absent = f"{JIRA}/customfield_nothing"
    _, nothing = await _find(world, where=[{"field": absent, **condition}])
    assert (ok, text) == (False, nothing.replace(absent, APPROVERS.key))
    assert world["asked"] == [] and world["provider"].account_reads == [] and world["provider"].pushed == []


async def test_one_word_of_a_required_in_that_names_nobody_leaves_the_others(world: dict[str, Any]) -> None:
    """The words of one "in" are alternatives: Zed names nobody, Alice still counts."""
    ok, text = await _find(world, where=[{"field": OWNERS.key, "in": ["Alice Able", "Zed Nobody"]}], limit=5)
    assert ok and list(_rows(text)) == ["Issue 2"], text
    assert '"in":["Alice Able","Zed Nobody"]' in _applied(text)


@pytest.mark.parametrize("args", [
    {"where": [{"field": OWNERS.key, "in": ["Alice Able"]}]},
    {"where": [{"field": OWNERS.key, "missing": False}]},
    {"group_by": {"field": OWNERS.key}, "limit": 0},
    {"describe": [OWNERS.key], "limit": 0},
])
async def test_a_mode_that_offers_no_people_takes_no_people_attribute(
    world: dict[str, Any], args: dict[str, Any],
) -> None:
    world["state"][KNOWLEDGE_GRAPH_POLICY_STATE_KEY] = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.TAXONOMY, record_query=True)
    ok, text = await _find(world, **args)
    assert (ok, text) == (False, op.PEOPLE_NOT_ALLOWED_MSG)
    assert world["asked"] == [] and world["provider"].account_reads == [] and _holder_checks_only(world)


async def test_a_mode_that_offers_no_people_still_takes_a_record_attribute(world: dict[str, Any]) -> None:
    world["state"][KNOWLEDGE_GRAPH_POLICY_STATE_KEY] = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.TAXONOMY, record_query=True)
    ok, text = await _find(world, where=[{"field": RELATED.key, "in": [PLAN]}], limit=5)
    assert ok and list(_rows(text)) == ["Issue 3"], text


async def test_words_whose_people_reach_the_node_limit_are_refused_not_read_as_names(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read of ids cut at the limit would drop an id the asker gave, and that id would then be looked up as a name."""
    monkeypatch.setattr(op, "MAX_PERSON_NODES", 1)
    ok, text = await _find(world, where=[{"field": OWNERS.key, "in": ["alice"]}], limit=5)
    assert (ok, text) == (False, engine.TOO_MANY_PEOPLE_MSG)
    assert _holder_checks_only(world)


@pytest.mark.parametrize(("field", "words", "taxonomy"), [
    (OWNERS.key, ["Alice Able"], True),  # the people policy's refusal
    (OWNERS.key, ["Zed Nobody"], False),  # a name of nobody
    (RELATED.key, ["not an id"], False),  # a record asked by name
    (OWNERS.key, ["alice"], False),  # ids whose people reach the node limit
])
async def test_an_early_reply_on_a_key_no_readable_record_holds_answers_as_one_that_does_not_exist(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, field: str, words: list[str], taxonomy: bool,
) -> None:
    """Only r004, which holds no attribute, is readable: no reply may tell a key in the catalog from a missing one."""
    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k == "r004")

    for module in (engine, access_module, attribute_refs):
        monkeypatch.setattr(module, "admitted_node_ids", admitted)
    monkeypatch.setattr(op, "MAX_PERSON_NODES", 1)
    if taxonomy:
        world["state"][KNOWLEDGE_GRAPH_POLICY_STATE_KEY] = KnowledgeGraphPolicy(
            mode=KnowledgeGraphMode.TAXONOMY, record_query=True)
    absent = f"{JIRA}/customfield_nothing"
    _, nothing = await _find(world, where=[{"field": absent, "in": words}])
    assert await _find(world, where=[{"field": field, "in": words}]) == (False, nothing.replace(absent, field))


async def test_a_mode_that_offers_no_people_finds_no_people_attribute_by_name(world: dict[str, Any]) -> None:
    """A describe by name reads as one of a name no attribute has: it never shows the people a key names."""
    world["state"][KNOWLEDGE_GRAPH_POLICY_STATE_KEY] = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.TAXONOMY, record_query=True)
    ok, text = await _find(world, describe=["Owners"], limit=0)
    assert ok, text
    assert 'No attribute named like "Owners"' in text, text
    assert "Alice Able" not in text and OWNERS.key not in text
    ok, text = await _find(world, describe=["Related"], limit=0)
    assert ok and RELATED.key in text, text


async def test_a_summary_found_by_name_says_when_its_people_may_be_counted_apart(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(attribute_refs, "MAX_IDENTITY_VALUES", 1)
    ok, text = await _find(world, describe=["Owners"], limit=0)
    assert ok and OWNERS.key in text, text
    line = next(ln for ln in text.splitlines() if OWNERS.key in ln)
    assert policy.PEOPLE_COUNTED_APART in line, line


async def test_a_key_the_store_now_types_as_people_is_not_found_by_name_where_people_are_not_offered(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cached copy calls the key a keyword; the stored one, read before any value is used, a people attribute."""
    cached = [dataclasses.replace(OWNERS, type=AttributeType.KEYWORD, cardinality=Cardinality.MANY), RELATED, APPROVERS]

    async def coverage(connector_id: str) -> dict[str, str]:
        return {d.key: INDEXED for d in EVERY if d.connector_id == connector_id}

    async def stored(_scopes: Any) -> list[Any]:  # noqa: ANN401
        return list(EVERY)

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        return ra.Catalog(attr.visible(cached, context.app_ids), cached, coverage, load_scopes=stored,
                          readable=frozenset(context.app_ids))

    monkeypatch.setattr(op, "load_catalog", catalog)
    world["state"][KNOWLEDGE_GRAPH_POLICY_STATE_KEY] = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.TAXONOMY, record_query=True)
    ok, text = await _find(world, describe=["Owners"], limit=0)
    assert ok, text
    assert "Alice Able" not in text and OWNERS.key not in text, text


async def test_a_question_that_matched_nothing_reads_no_values_of_a_people_or_record_key(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Their values are never listed as ones to retry with, so they are never read: a read that fails cannot fail it."""
    read: list[str] = []

    async def holders(_state: object, _context: object, _catalog: object, key: str, **kw: Any) -> Any:  # noqa: ANN401
        read.append(key)
        raise attribute_refs.TooManyPeople(1)

    async def load(connector_id: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr(ra, "holders", holders)
    catalog = ra.Catalog(attr.visible(EVERY, CONTEXT.app_ids), EVERY, load)
    query = RecordQuery.model_validate({"where": [{"field": OWNERS.key, "in": ["alice"]},
                                                  {"field": RELATED.key, "in": [PLAN]}]})
    assert await ra.unmatched_value_lines(world["state"], CONTEXT, catalog, query, apps=None, anchor=None,
                                          correlation_id="q") == []
    assert read == []


async def test_resolving_the_words_of_a_people_key_stops_at_the_question_deadline(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def stalls(*_a: Any, **_k: Any) -> list[Any]:  # noqa: ANN401
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(people_op, "match_people", stalls)
    monkeypatch.setattr(op, "question_deadline", lambda: clock.monotonic() + 0.05)
    assert await _find(world, where=[{"field": OWNERS.key, "in": ["Zed Nobody"]}]) == (False, op.LOOKUP_FAILED_MSG)


async def test_ranked_rows_and_possible_matches_show_people_by_name(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows listed beside the page (the text step's ranking, the recall check's possible matches) are named as the
    page is: a person known here is never shown as one who is not."""
    async def ranked(_state: object, context: Any, query: Any, result: Any, _qid: str) -> list[dict[str, Any]]:  # noqa: ANN401
        rows = [engine.row_view(r, context.app_names, query) for r in result.matched_rows]
        result.ranked = rows
        return rows

    async def recall(_graph: object, _context: object, result: Any, _task: object, **_kw: Any) -> Any:  # noqa: ANN401
        return RecallCheck(ran=True, possible=list(result.matched_rows))

    monkeypatch.setattr(op, "_run_text", ranked)
    monkeypatch.setattr(op, "_no_recall", lambda _q: False)
    monkeypatch.setattr(op, "start_search", lambda *_a, **_k: None)
    monkeypatch.setattr(op, "finish_recall", recall)
    monkeypatch.setattr(op.judge_module, "JUDGE_ENABLED", False)
    ok, text = await _find(world, where=[{"field": OWNERS.key, "in": ["alice"]}], text={"about": "launch"}, limit=5)
    assert ok, text
    assert attr.UNNAMED_PERSON not in text, text
    assert text.count("Alice Able") >= 3, text
    _no_stored_form(text)


@pytest.mark.parametrize("name", ["Alice Able", "Zed Nobody"])
async def test_a_name_that_resolves_to_nobody_readable_answers_alike_whether_or_not_the_person_exists(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    """Through the shipped resolver: Alice is in the directory but linked by a role to no record the asker can open,
    Zed is in no directory at all. Neither answer tells them apart, required or inside an any_of."""
    provider = world["provider"]

    async def find_users(_org: str, asked: str, **_kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{"id": "alice", "fullName": "Alice Able", "email": "alice@example.com"}] if asked == "Alice Able" else []

    async def find_people(_org: str, _asked: str, **_kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return []

    async def no_role_records(_graph: object, _context: object, groups: list[Any], **_kw: Any) -> list[None]:  # noqa: ANN401
        return [None for _ in groups]

    provider.find_users, provider.find_people = find_users, find_people
    monkeypatch.setattr(people_op, "match_people", REAL_MATCH_PEOPLE)
    monkeypatch.setattr(people_op, "readable_person_offsets", no_role_records)
    assert await _find(world, where=[{"field": OWNERS.key, "in": [name]}]) == (True, NOT_RESOLVED.format(name=name))
    ok, text = await _find(world, where=[{"any_of": [{"field": OWNERS.key, "in": [name]},
                                                     {"field": "priority", "in": ["LOW"]}]}], limit=5)
    assert ok and NOT_RESOLVED.format(name=name) in text, text


def _possible_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    async def recall(_graph: object, _context: object, result: Any, _task: object, **_kw: Any) -> Any:  # noqa: ANN401
        return RecallCheck(ran=True, possible=list(result.matched_rows))

    async def no_ranking(*_a: Any) -> list[Any]:  # noqa: ANN401
        return []

    monkeypatch.setattr(op, "_run_text", no_ranking)
    monkeypatch.setattr(op, "_no_recall", lambda _q: False)
    monkeypatch.setattr(op, "start_search", lambda *_a, **_k: None)
    monkeypatch.setattr(op, "finish_recall", recall)


async def test_the_judge_reads_a_possible_match_with_its_people_named(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As the answer would show it: a judge that read the person as unknown could drop a row the answer names."""
    read: list[Any] = []

    async def judge(_model: object, _conditions: object, candidates: list[Any], **_kw: Any) -> Any:  # noqa: ANN401
        read.extend(candidates)
        return op.JudgeOutcome(error="stand-in")

    _possible_matches(monkeypatch)
    monkeypatch.setattr(op.judge_module, "JUDGE_ENABLED", True)
    monkeypatch.setattr(op.judge_module, "judge", judge)
    ok, text = await _find(world, where=[{"field": OWNERS.key, "in": ["alice"]}], text={"about": "launch"}, limit=5)
    assert ok, text
    assert read and "Alice Able" in json.dumps([c.known for c in read]), [c.known for c in read]
    assert attr.UNNAMED_PERSON not in json.dumps([c.known for c in read])


async def test_a_possible_match_that_cannot_be_named_leaves_the_exact_answer(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recall check is advisory: naming its rows failing says it did not run, and keeps the total and the page."""
    calls: list[int] = []

    async def fails(_graph: object, _context: object, _binding: object, views: list[Any]) -> list[Any]:
        calls.append(len(views))
        raise op.EntityAccessError("Record query failed")

    _possible_matches(monkeypatch)
    monkeypatch.setattr(op.judge_module, "JUDGE_ENABLED", False)
    monkeypatch.setattr(attribute_refs, "name_views", fails)
    ok, text = await _find(world, where=[{"field": OWNERS.key, "in": ["alice"]}], text={"about": "launch"}, limit=5)
    assert ok and calls, text
    assert "Total: 1 matching records you can open" in text and "Alice Able" in text, text
    assert op.RECALL_DID_NOT_RUN in text and "Possible matches" not in text, text


async def _judged_conditions(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, condition: dict[str, Any]) -> str:
    conditions: list[str] = []

    async def judge(_model: object, given: str, _candidates: list[Any], **_kw: Any) -> Any:  # noqa: ANN401
        conditions.append(given)
        return op.JudgeOutcome(error="stand-in")

    _possible_matches(monkeypatch)
    monkeypatch.setattr(op.judge_module, "JUDGE_ENABLED", True)
    monkeypatch.setattr(op.judge_module, "judge", judge)
    ok, text = await _find(world, where=[condition], text={"about": "launch"}, limit=5)
    assert ok and len(conditions) == 1, text
    return conditions[0]


async def test_the_judge_reads_me_on_a_people_key_as_the_asker(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unnamed, the judge would read a passage naming the asker as naming someone else and drop the match."""
    conditions = await _judged_conditions(world, monkeypatch, {"field": OWNERS.key, "in": ["me"]})
    assert '"in":["me"]' in conditions and 'person "me" is you' in conditions, conditions


async def test_the_judge_reads_a_person_id_by_the_name_search_entities_gave(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named as a person condition's remembered ids are (``current_entity_name``); an id no search returned stays."""
    world["state"][ENTITY_INDEX_CACHE_KEY] = {"alice": {"type": "person", "name": "Alice Able"}}
    seen: list[str] = []

    async def current(_state: object, _context: object, entity_id: str, _type: str, name: str, **_kw: Any) -> str:  # noqa: ANN401
        seen.append(entity_id)
        return name

    monkeypatch.setattr(op, "current_entity_name", current)
    conditions = await _judged_conditions(world, monkeypatch, {"field": OWNERS.key, "in": ["alice"]})
    assert seen == ["alice"] and "alice is Alice Able" in conditions, conditions


async def test_the_judge_reads_a_record_id_by_its_title_only_when_the_asker_can_open_it(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    conditions = await _judged_conditions(world, monkeypatch, {"field": RELATED.key, "in": [PLAN, SECRET]})
    assert f"{PLAN} is Launch plan" in conditions, conditions
    assert "Secret merger" not in conditions and f"{SECRET} is" not in conditions, conditions


async def test_a_title_read_that_fails_leaves_the_judge_with_the_ids_as_asked(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fails(*_a: Any, **_k: Any) -> dict[str, str]:  # noqa: ANN401
        raise RuntimeError("store down")

    monkeypatch.setattr(attribute_refs, "readable_titles", fails)
    conditions = await _judged_conditions(world, monkeypatch, {"field": RELATED.key, "in": [PLAN]})
    assert PLAN in conditions and "Launch plan" not in conditions, conditions

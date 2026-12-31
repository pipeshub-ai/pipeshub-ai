"""A record whose type never carries a field a condition reads (labels on a file) is settled: outside the condition with and
without a negation, counted on its own, never told as not judged. What may still turn out to match stays unknown, and no
match is gained or lost by it. What each type carries is written down here again, apart from the table the code reads."""

from __future__ import annotations

import itertools
import random
from collections import Counter
from typing import Any

import pytest

from app.models.entities import RecordType
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import (
    NOT_KEPT,
    VALUE_UNKNOWN,
    evaluate,
    may_be_in_another_group,
    settle,
    unassigned,
)
from app.modules.retrieval.record_query.model import (
    AllOf,
    AnyOf,
    FieldCondition,
    Not,
    RecordQuery,
)

LISTS = {"labels": "labels", "component": "components", "release": "fixVersions", "iteration": "iterations"}
NAMES = (*LISTS, "state_category")
TYPES = [*(t.value for t in RecordType), "A_NEW_TYPE", None]
TICKETS, PROJECTS = {"TICKET", "CASE", "TASK"}, {"PROJECT", "RELEASE", "ITERATION"}
NOT_READ = {"labels": {"MAIL", "GROUP_MAIL"}, "state_category": {"DEAL", "COMMENT", "INLINE_COMMENT"}}
# What a pull request's node holds of the five, and the types that carry each besides tickets.
PULL_REQUEST_HOLDS = {"labels", "state_category"}
NOT_SAID = {"OTHERS", "A_NEW_TYPE", None}
WANTED = {"state_category": "done", "content_state": "current"}


def held_by_node(name: str, row: dict[str, Any]) -> bool:
    return bool(row.get("ticket") or (name == "state_category" and row.get("project"))
                or (name in PULL_REQUEST_HOLDS and row.get("pullRequest")))


def never(name: str, row: dict[str, Any]) -> bool:
    if held_by_node(name, row):
        return False
    kind = row["recordType"]
    carries = TICKETS | (PROJECTS if name == "state_category" else set()) | (
        {"PULL_REQUEST"} if name in PULL_REQUEST_HOLDS else set())
    return kind not in carries | NOT_READ.get(name, set()) | NOT_SAID


def record(kind: str | None, key: str = "r", **fields: object) -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": kind, "connectorName": "S", "createdAt": 0, "updatedAt": 0,
            "people": [], "organizations": [], "links": [], "extractionStatus": "COMPLETED", **fields}


def ticket(key: str, **fields: object) -> dict[str, Any]:
    return record("TICKET", key, ticket={"labels": ["x"], "stateCategory": "done", "components": [], "fixVersions": [],
                                         "iterations": [], **fields})


def asks(name: str) -> dict[str, Any]:
    return {"field": name, "in": [WANTED.get(name, "x")]}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate({"limit": 0, **kw})


def result(rows: list[dict[str, Any]], *where: dict[str, Any], **kw: object) -> Any:  # noqa: ANN401
    return engine._result(q(where=list(where), **kw), rows, approximate=False, app_names={})


# -- a tile with a file and a page beside the tickets


@pytest.mark.parametrize("negated", [False, True])
@pytest.mark.parametrize(("name", "settled", "open_"), [
    ("labels", ["FILE", "CONFLUENCE_PAGE", "MESSAGE", "COMMENT", "DEAL", "PROJECT"], ["PULL_REQUEST", "MAIL"]),
    ("state_category", ["FILE", "CONFLUENCE_PAGE", "MESSAGE", "MAIL"], ["COMMENT", "DEAL"]),
])
def test_a_count_is_exact_beside_records_that_never_have_the_field_and_names_those_that_may(
    name: str, settled: list[str], open_: list[str], negated: bool,
) -> None:
    where = {"not": asks(name)} if negated else asks(name)
    tickets = [ticket("wanted"), ticket("other", labels=["y"], stateCategory="open")]
    exact = result([*tickets, *(record(k, k) for k in settled)], where, group_by={"month": "created"})
    assert (exact.total, exact.unknown, exact.unjudged, exact.lacking) == (1, {}, 0, {})
    assert exact.never_carried == {name: len(settled)} and exact.other_groups_at_least is False
    for kind in open_:
        found = result([*tickets, record("FILE", "f"), record(kind, kind)], where, group_by={"month": "created"})
        assert (found.total, found.unknown, found.unjudged, found.never_carried) == (1, {name: 1}, 1, {name: 1}), kind
        assert found.other_groups_at_least is True


def test_a_record_without_a_stored_content_state_stays_not_judged_whatever_its_type_carries() -> None:
    """Most sources do not state it, so a file that has none is neither archived nor known not to be: no type is without one."""
    rows = [record(k, str(k), contentState=None) for k in ("FILE", "CONFLUENCE_PAGE", "TICKET", None)]
    for where in ({"field": "content_state", "in": ["current"]}, {"not": {"field": "content_state", "in": ["archived"]}}):
        found = result(rows, where)
        assert (found.total, found.unknown, found.unjudged) == (0, {"content_state": 4}, 4), where
        assert (found.lacking, found.never_carried) == ({}, {}), where
    stated = [record("FILE", "stated", contentState="current")]
    assert result(stated, group_by={"field": "content_state"}).other_groups_at_least is False
    assert result([*stated, *rows], group_by={"field": "content_state"}).other_groups_at_least is True


def test_a_file_that_never_has_labels_is_settled_whatever_else_is_not_known_of_it() -> None:
    about = {"organization": {"ids": ["acme"]}}
    unread = record("FILE", "f", extractionStatus="NOT_STARTED")
    for where in ([asks("labels"), about], [about, {"not": asks("labels")}], [{"all_of": [about, asks("labels")]}],
                  [{"any_of": [asks("labels"), asks("release")]}, about]):
        found = result([unread], *where)
        assert (found.total, found.unknown, found.unjudged) == (0, {}, 0), where
        assert found.never_carried["labels"] == 1 and found.not_classified == [], where


@pytest.mark.parametrize("where", [
    {"not": {"all_of": [{"field": "labels", "in": ["x"]}, {"organization": {"ids": ["acme"]}}]}},
    {"any_of": [{"field": "labels", "in": ["x"]}, {"organization": {"ids": ["acme"]}}]},
])
def test_a_file_that_may_still_match_by_another_condition_stays_unknown_for_that_reason_alone(where: dict[str, Any]) -> None:
    found = result([record("FILE", "f", extractionStatus="NOT_STARTED")], where)
    assert (found.total, found.unknown, found.unjudged, found.never_carried) == (0, {"classification": 1}, 1, {})
    assert len(found.not_classified) == 1


def test_each_field_that_settles_a_record_is_told() -> None:
    found = result([record("FILE")], asks("labels"), {"not": asks("component")}, {"any_of": [asks("release"), asks("iteration")]})
    assert found.never_carried == dict.fromkeys(("labels", "component", "release", "iteration"), 1)
    assert (found.total, found.unjudged) == (0, 0)


def test_only_the_fields_that_settle_a_record_are_told() -> None:
    """Whether the file is about Acme is not known yet, so the second condition may still hold and settles nothing."""
    found = result([record("FILE", extractionStatus="NOT_STARTED")], asks("labels"),
                   {"any_of": [asks("component"), {"organization": {"ids": ["acme"]}}]})
    assert (found.never_carried, found.unknown, found.unjudged) == ({"labels": 1}, {}, 0)


@pytest.mark.parametrize("kinds", [("MAIL", "COMMENT"), ("COMMENT", "MAIL")])
def test_the_fields_not_kept_are_told_in_one_order_whatever_record_came_first(kinds: tuple[str, str]) -> None:
    """A mail is settled by the state and a comment by its labels; the other field of each is stored and not read."""
    query = q(where=[asks("state_category"), asks("labels")])
    found = engine._result(query, [record(k, k) for k in kinds], approximate=False, app_names={})
    assert list(found.never_carried.items()) == [("labels", 1), ("state_category", 1)]


def test_the_field_an_extension_reads_beside_iterations_follows_the_same_rule() -> None:
    where = [FieldCondition.model_validate({"field": "iteration_id", "in": ["s-1"]})]
    assert settle(where, record("FILE")).never_carried == {"iteration_id"}
    assert settle(where, record("TICKET")).unknown_fields == {"iteration_id"}


# -- conditions and groupings


@pytest.mark.parametrize("node", [None, "ticket", "project", "pullRequest", "deal"])
@pytest.mark.parametrize("kind", TYPES)
def test_a_condition_and_a_grouping_say_the_same_of_a_record_without_a_value(kind: str | None, node: str | None) -> None:
    row = record(kind, **({node: {"status": "no category maps this"}} if node else {}))
    for name in NAMES:
        verdict, negated = settle(q(where=[asks(name)]).where, row), settle(q(where=[{"not": asks(name)}]).where, row)
        assert verdict == negated
        by = q(group_by={"field": name})
        [line] = unassigned(by, [row])
        if never(name, row):
            assert (verdict.value, verdict.never_carried, verdict.unknown_fields) == (False, {name}, set()), name
            assert (line.key, line.label) == (NOT_KEPT, f"(no {name} kept)") and not may_be_in_another_group(by, row), name
        else:
            assert (verdict.value, verdict.never_carried, verdict.unknown_fields) == (None, set(), {name}), name
            assert may_be_in_another_group(by, row), name
            if name == "state_category" and node in ("ticket", "project", "pullRequest"):
                assert line.label == "no state category: status 'no category maps this'"
            else:
                read = held_by_node(name, row) or kind not in NOT_READ.get(name, set()) | NOT_SAID
                assert (line.key, line.label) == (
                    VALUE_UNKNOWN, f"unknown ({name} not stored)" if read else f"unknown ({name} not stored or not read)"), name


# -- generated queries


def any_record(rng: random.Random, i: int) -> dict[str, Any]:
    row = record(rng.choice(TYPES), f"r{i}", extractionStatus=rng.choice(["NOT_STARTED", "COMPLETED", "FAILED"]),
                 organizations=rng.choice([[], [], [{"id": "acme", "name": "Acme"}]]), contentState=rng.choice([None, "current", "archived"]))
    node = ("ticket" if row["recordType"] in TICKETS else "project" if row["recordType"] in PROJECTS
            else {"PULL_REQUEST": "pullRequest", "DEAL": "deal"}.get(row["recordType"]))
    if rng.random() < 0.05:
        node = "ticket"
    if node and rng.random() < 0.75:
        row[node] = {"status": rng.choice(["OPEN", "DONE", None]), "stateCategory": rng.choice(["done", "open", None]),
                     "dueAt": rng.choice([None, 1]),
                     **{p: rng.choice([[], ["x"], ["y"], ["x", "y"], None]) for p in LISTS.values()}}
    return row


def any_condition(rng: random.Random, depth: int) -> dict[str, Any]:
    kind = rng.random()
    if depth == 0 or kind < 0.4:
        return rng.choice([*(asks(n) for n in (*NAMES, "content_state")), {"field": "due", "from": "1970-01-01"}, {"organization": {"ids": ["acme"]}},
                           {"field": "record_type", "in": rng.sample([t.value for t in RecordType], 8)}])
    if kind < 0.65:
        return {"not": any_condition(rng, depth - 1)}
    return {rng.choice(["any_of", "all_of"]): [any_condition(rng, depth - 1) for _ in range(rng.randint(2, 3))]}


def outcomes(cond: Any, row: dict[str, Any]) -> set[str]:  # noqa: ANN401
    """Everything ``cond`` can still turn out to say of ``row``: match, miss, or outside for a field its type never carries.
    Outside stays outside under a negation; beside others the deciding one wins, then outside."""
    if isinstance(cond, Not):
        return {{"match": "miss", "miss": "match", "outside": "outside"}[o] for o in outcomes(cond.not_, row)}
    if isinstance(cond, (AllOf, AnyOf)):
        parts = [outcomes(c, row) for c in (cond.all_of if isinstance(cond, AllOf) else cond.any_of)]
        decides, else_ = ("miss", "match") if isinstance(cond, AllOf) else ("match", "miss")
        return {decides if decides in told else "outside" if "outside" in told else else_ for told in itertools.product(*parts)}
    if isinstance(cond, FieldCondition) and cond.field in NAMES and never(cond.field, row):
        return {"outside"}
    if isinstance(cond, FieldCondition) and cond.field == "content_state" and row["contentState"] is None:
        return {"match", "miss"}
    said = evaluate(cond, row).value
    return {"match", "miss"} if said is None else {"match"} if said else {"miss"}


def leaves(cond: Any) -> list[Any]:  # noqa: ANN401
    if isinstance(cond, Not):
        return leaves(cond.not_)
    if isinstance(cond, (AllOf, AnyOf)):
        return [x for c in (cond.all_of if isinstance(cond, AllOf) else cond.any_of) for x in leaves(c)]
    return [cond]


@pytest.mark.parametrize("seed", range(40))
def test_generated_queries_match_only_what_can_be_nothing_else_and_never_settle_what_may_match(seed: int) -> None:
    rng = random.Random(seed)
    seen: Counter[str] = Counter()
    for _ in range(25):
        rows = [any_record(rng, i) for i in range(rng.randint(5, 20))]
        query = q(where=[any_condition(rng, 3) for _ in range(rng.randint(1, 3))])
        whole = AllOf(all_of=query.where)
        found = engine._result(query, rows, approximate=False, app_names={})
        can_be = {r["_key"]: outcomes(whole, r) for r in rows}
        assert found.matched_ids == {k for k, o in can_be.items() if o == {"match"}}
        assert found.total == len(found.matched_ids)
        not_judged, reasons, never_carried = set(), Counter(), Counter()
        for row in rows:
            verdict = settle(query.where, row)
            if verdict.value is None:
                not_judged.add(row["_key"])
                assert verdict.unknown_fields and not {n for n in verdict.unknown_fields if n in NAMES and never(n, row)}
            else:
                assert "match" not in can_be[row["_key"]] or verdict.value is True
            assert all(never(n, row) for n in verdict.never_carried)
            assert not verdict.never_carried or "outside" in can_be[row["_key"]]
            if all(len(outcomes(leaf, row)) == 1 for leaf in leaves(whole)):
                assert verdict.value is not None
            # One of the conditions that must hold can only be outside, with nothing open below it.
            settled = any(outcomes(c, row) == {"outside"} and all(len(outcomes(x, row)) == 1 for x in leaves(c)) for c in query.where)
            assert not settled or verdict.value is False
            reasons.update(verdict.unknown_fields)
            never_carried.update(verdict.never_carried)
        assert (found.unjudged, found.unknown, found.never_carried) == (len(not_judged), reasons, never_carried)
        seen.update(matched=found.total, unjudged=found.unjudged, never_carried=sum(never_carried.values()))
    assert min(seen[k] for k in ("matched", "unjudged", "never_carried")) > 0

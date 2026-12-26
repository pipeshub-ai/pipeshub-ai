"""Permission and policy edges of the record query engine (``docs/record-query.md``): what the scan cap counts,
what a link to an unreadable record reveals, what a request without people and companies is shown, and the
copies of one document in a too-broad mention."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine, recall
from app.modules.retrieval.record_query.evaluate import field_value
from app.modules.retrieval.record_query.model import RecordQuery, RecordQueryResult
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)
from tests.unit.modules.retrieval.test_record_query_engine import (
    CONTEXT,
    FakeProvider,
    _row,
)
from tests.unit.modules.retrieval.test_record_query_mentions import _Graph, _hit


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    allowed: set[str] = set()

    async def admitted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in allowed)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    return allowed


# The scan cap counts what the user can read ---------------------------------------------------------------


async def test_one_readable_record_among_many_unreadable_candidates_is_exact(readable: set[str]) -> None:
    """The newest 200 candidates are all unreadable, so a scan capped at 200 candidates would have said
    "approximate" and so told that at least 200 records the user cannot read match."""
    rows = [_row(i, assignee="ravi") for i in range(300)]
    readable.add("r000")
    provider = FakeProvider(rows)
    result = await engine.run_record_query(provider, CONTEXT, q(), scan_cap=200, window=100)
    assert (result.total, result.approximate, result.stopped) == (1, False, None)
    assert provider.scans == 2, "the capped scan was read again with a larger candidate cap"
    assert [r["record_id"] for r in result.rows] == ["r000"]


async def test_the_cap_applies_to_admitted_records(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(300)]
    readable.update(r["_key"] for r in rows)
    result = await engine.run_record_query(FakeProvider(rows), CONTEXT, q(), scan_cap=200, window=100)
    assert (result.total, result.approximate, result.stopped) == (200, True, "limit")


async def test_a_deadline_stop_is_incomplete_not_a_claim_of_more_matches(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(5)]
    readable.update(r["_key"] for r in rows)
    result = await engine.run_record_query(FakeProvider(rows), CONTEXT, q(), window=1, deadline_seconds=0.0)
    assert result.approximate and result.stopped == "incomplete" and result.total == 1
    result.rows = []
    ok_text = op.render(q(), result)
    assert "incomplete" in ok_text and "lower bound" in ok_text and "more" not in ok_text.split("\n")[0].split("lower bound")[0]


async def test_a_stop_among_only_unreadable_candidates_reads_as_found_nothing(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(40)]
    result = await engine.run_record_query(FakeProvider(rows), CONTEXT, q(), scan_cap=10, window=5)
    assert (result.total, result.approximate, result.stopped) == (0, False, None)


# A link to a record the user cannot read ------------------------------------------------------------------


def _linked(rows: list[dict[str, Any]], target: str) -> None:
    for row in rows:
        row["links"] = [{"id": target, "relation": "RELATED"}]


async def test_a_link_to_an_unreadable_record_behaves_as_a_link_to_none(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(3)]
    _linked(rows, "secret")
    readable.update(r["_key"] for r in rows)  # the linked records are readable; "secret" is not
    provider = FakeProvider(rows)
    unreadable = await engine.run_record_query(provider, CONTEXT, q(where=[{"linked_to": {"ids": ["secret"]}}]))
    nonexistent_provider = FakeProvider([])
    nothing = await engine.run_record_query(nonexistent_provider, CONTEXT, q(where=[{"linked_to": {"ids": ["nope"]}}]))
    assert unreadable.model_dump() == nothing.model_dump() and unreadable.total == 0
    assert provider.calls == [], "the scan was never seeded from the unreadable id"


async def test_a_link_to_a_readable_record_lists_the_records_linking_to_it(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(3)]
    _linked(rows, "doc")
    readable.update([r["_key"] for r in rows] + ["doc"])
    provider = FakeProvider(rows)
    pushed: list[Any] = []
    original = provider.get_record_query_candidates

    async def spy(org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        pushed.append(kw["pushdown"].get("links"))
        return await original(org_id, **kw)

    provider.get_record_query_candidates = spy  # type: ignore[method-assign]
    ids = ["doc", "secret"]
    result = await engine.run_record_query(provider, CONTEXT, q(where=[{"linked_to": {"ids": ids}}]))
    assert pushed == [[{"ids": ["doc"], "relation": None}]]
    assert result.total == 3


# What a request without people and companies is shown ------------------------------------------------------


async def test_a_taxonomy_request_hydrates_no_person_or_organisation_into_its_rows(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(3)]
    readable.update(r["_key"] for r in rows)
    result = await engine.run_record_query(FakeProvider(rows), CONTEXT, q(), people_and_companies=False)
    assert result.total == 3 and result.rows
    for view in result.rows:
        assert "people" not in view and "organizations" not in view
    full = await engine.run_record_query(FakeProvider(rows), CONTEXT, q(), people_and_companies=True)
    assert all("people" in view and "organizations" in view for view in full.rows)


async def test_a_taxonomy_find_records_prints_no_name(readable: set[str], monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row(i, assignee="ravi") for i in range(2)]
    readable.update(r["_key"] for r in rows)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=CONTEXT))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    outputs = {}
    for mode in (KnowledgeGraphMode.TAXONOMY, KnowledgeGraphMode.FULL):
        state = {"graph_provider": FakeProvider(rows), "user_id": "u",
                 KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=mode, record_query=True)}
        ok, text = await op.execute_find_records(state, limit=5)
        assert ok
        outputs[mode] = text
    assert "Ravi" not in outputs[KnowledgeGraphMode.TAXONOMY] and "Orrin" not in outputs[KnowledgeGraphMode.TAXONOMY]
    assert "Ravi" in outputs[KnowledgeGraphMode.FULL] and "Orrin" in outputs[KnowledgeGraphMode.FULL]


class _RecallGraph:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = {r["_key"]: r for r in rows}

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        return RecordCandidates([CandidateKey(k, 1) for k in kw["pushdown"]["records"][0] if k in self.rows])

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, **kw: Any) -> list[dict]:  # noqa: ANN401
        record_ids = list(admitted.ids)
        return [dict(self.rows[i]) for i in record_ids]


@pytest.mark.parametrize("people", [False, True])
async def test_a_possible_match_carries_people_only_when_the_policy_has_them(readable: set[str], people: bool) -> None:
    row = {**_row(1, assignee="ravi"), "virtualRecordId": "v1", "ticket": None}
    readable.add(row["_key"])
    query = q(where=[{"field": "status", "in": ["OPEN"]}])
    result = RecordQueryResult(total=0, connector_ids=["zd"], resolved_query=query)
    check = await recall.reconcile(_RecallGraph([row]), CONTEXT, result, [row["_key"]], people_and_companies=people)
    (possible,) = check.possible
    assert ("people" in possible) is people and ("organizations" in possible) is people


# Other edges --------------------------------------------------------------------------------------------


def test_a_close_date_that_is_not_a_date_is_unknown_not_an_error() -> None:
    assert field_value({"deal": {"closeDate": "2026-03-04"}}, "close_date") is not None
    for stored in ("sometime in March", "03/04/2026", "2026-13-45"):
        assert field_value({"deal": {"closeDate": stored}}, "close_date") is None


@pytest.mark.parametrize("where", [
    [{"field": "container", "in": ["private-group"]}],
    [{"entity": {"type": "record_group", "id": "private-group"}}],
])
def test_a_container_the_user_cannot_reach_lists_only_app_level_connectors(where: list[Any]) -> None:
    context = EntityAccessContext(
        org_id="org", user_key="u", app_level_app_ids=frozenset({"kb"}), record_level_app_ids=frozenset({"zd"}),
        record_group_ids=frozenset({"other"}), app_names={},
    )
    assert engine._connector_ids(context, q(where=where)) == ["kb"]
    assert engine._connector_ids(context, q()) == ["kb", "zd"]


async def test_two_readable_copies_of_one_document_both_match_a_too_broad_mention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``get_accessible_virtual_record_ids`` names one record per virtual record id; the document's other readable
    copy is a record of its own and counts."""
    graph = _Graph([_hit("a"), _hit("b")], truncated=True, readable=frozenset({"a", "b"}))
    graph.hits[1]["virtualRecordId"] = graph.hits[0]["virtualRecordId"] = "v-doc"

    async def accessible(user_id: str, org_id: str, filters: Any, **kw: Any) -> dict[str, str]:  # noqa: ANN401
        return {"v-doc": "a"}

    async def copies(virtual_record_id: str, *_: Any, **__: Any) -> list[str]:  # noqa: ANN401
        return ["a", "b"] if virtual_record_id == "v-doc" else []

    graph.get_accessible_virtual_record_ids = accessible  # type: ignore[method-assign]
    graph.get_records_by_virtual_record_id = copies  # type: ignore[attr-defined]
    graph.hits = [graph.hits[0]]  # the named-entity lookup within ["a"] finds the one representative

    async def admitted(provider: Any, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in {"a", "b"})

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    result = await engine.run_record_query(graph, CONTEXT, q(where=[{"mentions": {"kind": "date"}}]), user_id="u1")
    assert result.matched_ids == {"a", "b"} and result.total == 2


@pytest.mark.parametrize("role", ["assignee", "reporter", "creator"])
def test_a_role_named_as_a_field_points_to_the_person_condition(role: str) -> None:
    with pytest.raises(ValidationError) as caught:
        q(where=[{"field": role, "in": ["Ann"]}])
    message = str(caught.value)
    assert f"unknown field {role!r}" in message
    assert '"person": {"name": ' in message and f'"role": "{role}"' in message


def test_a_role_named_in_a_group_by_points_to_person_role() -> None:
    with pytest.raises(ValidationError) as caught:
        q(group_by={"field": "Assignee"})
    assert '"person_role": "assignee"' in str(caught.value)


def test_a_name_that_is_no_role_gets_no_person_hint() -> None:
    with pytest.raises(ValidationError) as caught:
        q(where=[{"field": "colour", "in": ["red"]}])
    assert "person" not in str(caught.value).split("fields:")[0]

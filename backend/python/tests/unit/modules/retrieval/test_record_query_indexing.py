"""A record's indexing never decides whether the record query counts it: the filter and its count run over every live,
real record the asker may read, and indexing moves only what is said about text. The stores' own candidate filter is
tested on real stores in ``tests/integration/graph_db/test_record_query_queryable_real_backends.py``."""

from __future__ import annotations

import random
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import ProgressStatus
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityAccessError,
)
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import NO_TEXT, NOT_CLASSIFIED
from app.modules.retrieval.record_query.model import (
    PhraseCount,
    RecordQuery,
    RecordQueryResult,
)
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)
from app.services.graph_db.common.record_visibility import is_queryable_record
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.not_indexed import is_index_pending

JIRA = "jira1"
ORG = "org"
CONTEXT = EntityAccessContext(
    org_id=ORG, user_key="u", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({JIRA}),
    record_group_ids=frozenset(), app_names={JIRA: "Jira"},
)
COMPLETED = ProgressStatus.COMPLETED.value
NEVER = (ProgressStatus.FAILED.value, ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, ProgressStatus.EMPTY.value)


def _ticket(i: int, *, priority: str = "HIGH", status: str = COMPLETED, copy: bool | None = None,
            extraction: str = "COMPLETED", **doc: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "_key": f"r{i:03d}", "orgId": ORG, "recordName": f"Issue {i}", "recordType": "TICKET", "connectorName": "JIRA",
        "connectorId": JIRA, "recordGroupId": "proj", "createdAt": 1_000_000 - i, "updatedAt": 1_000_000 - i,
        "ticket": {"status": "OPEN", "priority": priority}, "people": [], "organizations": [], "links": [],
        "entities": [], "indexingStatus": status, "hasIndexedCopy": copy, "extractionStatus": extraction,
        "virtualRecordId": f"v{i}" if status == COMPLETED else None, "contentRev": "cr", "mimeType": "text/plain",
        **doc,
    }


class StoreLike:
    """Candidates as the stores give them: queryable records of the asker's connectors, newest first, not yet
    permission-checked."""

    def __init__(self, docs: list[dict[str, Any]], *, fail: bool = False) -> None:
        self.docs, self.fail = docs, fail

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        if self.fail:
            raise RuntimeError("store down")
        rows = [d for d in self.docs if is_queryable_record(d, org_id) and d["connectorId"] in kw["connector_ids"]]
        rows.sort(key=lambda r: (-r["updatedAt"], r["_key"]))
        return RecordCandidates([CandidateKey(r["_key"], r["updatedAt"]) for r in rows[: kw["scan_cap"]]],
                                capped=len(rows) > kw["scan_cap"])

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        record_ids = list(admitted.ids)
        by_id = {d["_key"]: d for d in self.docs}
        return [dict(by_id[i]) for i in record_ids if i in by_id]


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    allowed: set[str] = set()

    async def admitted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in allowed)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    return allowed


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


HIGH = q(where=[{"field": "priority", "in": ["HIGH"]}])


def _synced_world() -> list[dict[str, Any]]:
    """259 tickets synced with fields and grants, 24 of them indexed; 53 are high priority, 4 of those indexed."""
    docs = []
    pending = [ProgressStatus.NOT_STARTED.value, ProgressStatus.QUEUED.value, ProgressStatus.IN_PROGRESS.value]
    for i in range(259):
        high = i < 53
        indexed = i in range(4) or i in range(53, 73)
        status = COMPLETED if indexed else (NEVER[i % 3] if high and i % 7 == 0 else pending[i % 3])
        docs.append(_ticket(i, priority="HIGH" if high else "LOW", status=status))
    return docs


async def test_every_synced_record_the_asker_may_read_is_counted_however_far_indexing_has_got(
    readable: set[str],
) -> None:
    docs = _synced_world()
    readable.update(d["_key"] for d in docs)
    result = await engine.run_record_query(StoreLike(docs), CONTEXT, HIGH)
    high = [d for d in docs if d["ticket"]["priority"] == "HIGH"]
    never = sum(1 for d in high if d["indexingStatus"] in NEVER)
    assert (result.total, result.approximate) == (53, False)
    assert (result.text_pending, result.text_never) == (53 - 4 - never, never)
    assert result.no_searchable_text == 49
    assert never > 0


def _flip(docs: list[dict[str, Any]], rng: random.Random) -> list[dict[str, Any]]:
    statuses = [s.value for s in ProgressStatus]
    out = []
    for d in docs:
        status = rng.choice(statuses)
        out.append({**d, "indexingStatus": status, "hasIndexedCopy": rng.choice([True, None, False]),
                    "virtualRecordId": rng.choice([None, d["virtualRecordId"] or "vx"])})
    return out


@pytest.mark.parametrize("seed", range(6))
async def test_indexing_moves_only_what_is_said_about_text(readable: set[str], seed: int) -> None:
    rng = random.Random(seed)
    docs = _synced_world()
    readable.update(d["_key"] for d in docs)
    queries = [HIGH, q(where=[{"field": "priority", "in": ["HIGH"]}], group_by={"field": "priority"}, limit=50),
               q(group_by={"field": "priority"}, limit=20), q(limit=50)]
    for query in queries:
        before = await engine.run_record_query(StoreLike(docs), CONTEXT, query)
        after = await engine.run_record_query(StoreLike(_flip(docs, rng)), CONTEXT, query)
        assert after.total == before.total and after.approximate == before.approximate
        assert [(g.label, g.count) for g in after.groups] == [(g.label, g.count) for g in before.groups]
        assert (after.value, after.value_missing) == (before.value, before.value_missing)
        assert [r["record_id"] for r in after.rows] == [r["record_id"] for r in before.rows]


async def test_matches_the_asker_cannot_read_move_neither_the_total_nor_the_text_counts(readable: set[str]) -> None:
    docs = _synced_world()
    readable.update(d["_key"] for d in docs)
    hidden = [_ticket(1000 + i, status=s) for i, s in enumerate([COMPLETED, *NEVER, "QUEUED"] * 6)]
    alone = await engine.run_record_query(StoreLike(docs), CONTEXT, HIGH)
    beside = await engine.run_record_query(StoreLike(docs + hidden), CONTEXT, HIGH)
    assert (beside.total, beside.text_pending, beside.text_never) == (alone.total, alone.text_pending, alone.text_never)


@pytest.mark.parametrize("status", NEVER)
async def test_a_record_indexing_will_not_reach_counts_in_the_filter_and_as_one_that_cannot_be_indexed(
    readable: set[str], status: str,
) -> None:
    docs = [_ticket(0, status=status, extraction="NOT_STARTED"), _ticket(1, status="QUEUED", extraction="NOT_STARTED"),
            _ticket(2, extraction="NOT_STARTED")]
    readable.update(d["_key"] for d in docs)
    result = await engine.run_record_query(StoreLike(docs), CONTEXT, HIGH)
    assert (result.total, result.text_never, result.text_pending) == (3, 1, 1)
    assert {d["_key"] for d in result.not_classified} == {"r001", "r002"}
    topic = await engine.run_record_query(StoreLike(docs), CONTEXT, q(where=[{"entity": {"type": "topic", "id": "t"}}]))
    assert (topic.total, topic.unknown) == (0, {NOT_CLASSIFIED: 2, NO_TEXT: 1})
    text = op.render(q(where=[{"entity": {"type": "topic", "id": "t"}}]), topic)
    assert "1 records with no text to classify" in text
    assert "Most records here are not classified" not in op.render(
        q(where=[{"entity": {"type": "topic", "id": "t"}}]),
        topic.model_copy(update={"unknown": {NO_TEXT: 50}}))


@pytest.mark.parametrize("flag", ["isPlaceholder", "isInternal", "isDeleted"])
async def test_a_record_that_is_no_real_live_record_is_never_counted(readable: set[str], flag: str) -> None:
    docs = [_ticket(0, **{flag: True})]
    readable.add("r000")
    result = await engine.run_record_query(StoreLike(docs), CONTEXT, HIGH)
    assert result.total == 0


async def test_a_store_that_fails_is_a_failed_query_never_an_empty_answer(readable: set[str]) -> None:
    with pytest.raises(EntityAccessError):
        await engine.run_record_query(StoreLike(_synced_world(), fail=True), CONTEXT, HIGH)


async def test_each_row_says_whether_its_text_is_searchable(readable: set[str]) -> None:
    docs = [_ticket(0), _ticket(1, status="QUEUED"), _ticket(2, status="FAILED", copy=True)]
    readable.update(d["_key"] for d in docs)
    result = await engine.run_record_query(StoreLike(docs), CONTEXT, q(limit=5))
    assert {r["record_id"]: (r["indexed"], r["indexing_status"]) for r in result.rows} == {
        "r000": (True, COMPLETED), "r001": (False, "QUEUED"), "r002": (True, "FAILED")}


# --- what is said ----------------------------------------------------------------------------------------------------


def _counted(total: int, pending: int, never: int, **kw: Any) -> RecordQueryResult:  # noqa: ANN401
    return RecordQueryResult(total=total, text_pending=pending, text_never=never, no_searchable_text=pending + never, **kw)


def _why(pending: int, never: int) -> str:
    return f"{pending} still indexing, {never} not being indexed"


def test_a_filter_only_answer_says_how_many_matches_are_not_searchable_yet_after_the_total() -> None:
    lines = op.render(HIGH, _counted(53, 45, 4)).splitlines()
    total = next(i for i, line in enumerate(lines) if line.startswith("Total: 53 matching records"))
    assert lines[total + 1] == op.NOT_SEARCHABLE_YET.format(n=49, m=53, why=_why(45, 4))
    assert "exact" in lines[total]
    assert not any("not searchable" in line for line in op.render(HIGH, _counted(53, 0, 0)).splitlines())


def test_text_lines_count_among_the_searchable_matches_and_never_call_that_the_total() -> None:
    query = q(where=[{"field": "priority", "in": ["HIGH"]}], text={"about": "login", "phrases": ["timeout"]})
    result = _counted(53, 45, 4, text_step="ranked", ranked_within="filter",
                      contains=[PhraseCount(phrase="timeout", count=3, complete=True)])
    text = op.render(query, result)
    assert "Total: 53 matching records" in text
    assert op.TEXT_CHECKED_ON.format(s=4, m=53, n=49, why=_why(45, 4)) in text
    assert "3 among the 4 matches searchable by text" in text
    # What was checked and what could not be add up to the total.
    assert 4 + result.no_searchable_text == result.total


def test_with_no_searchable_match_the_text_step_says_so_and_never_that_none_contain() -> None:
    query = q(where=[{"field": "priority", "in": ["HIGH"]}], text={"about": "login", "phrases": ["timeout"]})
    text = op.render(query, _counted(53, 49, 4, text_step="did_not_run", text_step_reason="no_searchable_text"))
    assert op.NONE_SEARCHABLE_YET.format(m=53) in text
    assert "Contains" not in text and " 0 " not in text.replace("Total: 53", "")


# --- the record query's own filter -----------------------------------------------------------------------------------

_INDEXING_TERMS = ("indexingStatus", "hasIndexedCopy", "$completed", "@completed", "virtualRecordId")


@pytest.mark.parametrize("query", [HIGH, q(where=[{"field": "source", "in": ["JIRA"]}]), q(limit=5),
                                   q(where=[{"field": "created", "from": "2026-01-01"}])])
def test_the_record_query_candidate_filter_holds_no_indexing_term_and_search_keeps_its_own(query: RecordQuery) -> None:
    pushed = pushdown(query)
    neo = Neo4jProvider(logger=None, config_service=None)  # type: ignore[arg-type]
    cypher = neo._record_query_cypher(pushed)
    unhinted = neo._record_query_cypher(pushed, hinted=False)
    aql = ArangoHTTPProvider(None, None)._record_query_aql(pushed)  # type: ignore[arg-type]
    for built in (cypher, unhinted, aql):
        assert built is not None
        assert not [t for t in _INDEXING_TERMS if t in built[0]], built[0]
    assert "isPlaceholder" in cypher[0] and "isInternal" in cypher[0]
    assert "isPlaceholder" in aql[0] and "isInternal" in aql[0]
    assert "indexingStatus" in Neo4jProvider._ENTITY_CANDIDATE_RECORD_FILTER


def test_the_python_twin_admits_what_the_ruling_names() -> None:
    base = _ticket(0)
    assert is_queryable_record(base, ORG)
    for status in ProgressStatus:
        assert is_queryable_record({**base, "indexingStatus": status.value, "virtualRecordId": None}, ORG)
    assert not is_queryable_record({**base, "orgId": "other"}, ORG)
    for flag in ("isDeleted", "isPlaceholder", "isInternal"):
        assert not is_queryable_record({**base, flag: True}, ORG)
        assert is_queryable_record({**base, flag: False}, ORG)
    assert not is_index_pending(COMPLETED)


def test_a_negated_answer_says_it_includes_records_with_no_value_and_lacking_is_apart_from_not_known() -> None:
    query = q(where=[{"not": {"field": "due", "to": "2026-12-19"}}])
    result = RecordQueryResult(total=5, included_without_value={"due": 3}, lacking={"priority": 2},
                               unknown={"points": 4})
    lines = op.render(query, result).splitlines()
    assert "Included because a negated condition matches a record with no value: 3 with no due." in lines
    assert "Not matched, because the record holds no value for the field: 2 lack priority" in lines
    assert any(line.startswith("Not counted, because the value is not known yet") and "4 with points unknown" in line
               for line in lines)


@pytest.mark.parametrize("status", [ProgressStatus.PAUSED.value, ProgressStatus.SKIPPED.value])
async def test_a_paused_or_skipped_record_is_counted_as_not_being_indexed(readable: set[str], status: str) -> None:
    docs = [_ticket(0, status=status), _ticket(1, status="QUEUED")]
    readable.update(d["_key"] for d in docs)
    result = await engine.run_record_query(StoreLike(docs), CONTEXT, HIGH)
    assert (result.text_pending, result.text_never) == (1, 1)
    assert "1 still indexing, 1 not being indexed" in op.render(HIGH, result)
    assert "cannot be indexed)" not in op.render(HIGH, result)


async def test_a_row_with_no_indexing_status_is_neither_still_indexing_nor_not_being_indexed(readable: set[str]) -> None:
    docs = [_ticket(0, status=None), _ticket(1, status="QUEUED"), _ticket(2)]
    readable.update(d["_key"] for d in docs)
    result = await engine.run_record_query(StoreLike(docs), CONTEXT, HIGH)
    assert (result.text_pending, result.text_never, result.text_unstated, result.no_searchable_text) == (1, 0, 1, 2)
    assert "2 of 3 matched records are not searchable by text yet (1 still indexing, 0 not being indexed, 1 with no " \
           "indexing status)." in op.render(HIGH, result)


async def test_nothing_searchable_runs_no_text_search(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def search(*_a: object, **_k: object) -> None:
        calls.append("search")

    monkeypatch.setattr(op, "run_text_step", search)
    query = q(where=[{"field": "priority", "in": ["HIGH"]}], text={"phrases": ["timeout"]})
    result = RecordQueryResult(total=1, matched_rows=[_ticket(0, status="QUEUED")], text_pending=1, no_searchable_text=1)
    rows = await op._run_text({"retrieval_service": object()}, CONTEXT, query, result, "q")
    assert rows == [] and calls == [] and result.text_step == "did_not_run"


def test_the_neo4j_record_query_filter_holds_the_org_term_and_the_flat_live_term() -> None:
    cypher, _ = Neo4jProvider(logger=None, config_service=None)._record_query_cypher(pushdown(HIGH))  # type: ignore[arg-type]
    assert "rec.orgId = $org_id" in cypher and "coalesce(rec.isDeleted, false) <> true" in cypher
    assert "rec.isDeleted IS NULL OR" not in cypher

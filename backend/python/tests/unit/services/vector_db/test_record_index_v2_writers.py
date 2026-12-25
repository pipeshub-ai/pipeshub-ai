"""Static and pure checks of the record index's document v2 writers on PostgreSQL and OpenSearch. Their behaviour
against real stores is in ``tests/integration/record_index/``."""

from __future__ import annotations

import ast
import inspect

import pytest

from app.services.vector_db.opensearch import record_index as os_index
from app.services.vector_db.pgvector import record_index as pg_index
from app.services.vector_db.record_index import ATTRIBUTE_PART_FIELDS, MAX_FENCE
from tests.unit.modules.record_index.conformance import doc

_AGG_BODY_KEYS = ("field", "script")
#: Shard-local bucket aggregations spelt like a terms query (``{"<name>": {"field": …}}``); a body that names a field
#: or cannot be read is one.
_FIELD_AGGREGATIONS = ("terms", "significant_terms", "significant_text", "rare_terms")
#: Bucket aggregations no query shares a name with: flagged whatever their body.
_ALWAYS_AGGREGATIONS = ("multi_terms",)


def _pairs(node: ast.AST) -> list[tuple[str | None, ast.AST]] | None:
    """The key/value pairs of a dict literal or of ``dict(...)`` with keywords; None for anything else."""
    if isinstance(node, ast.Dict):
        return [(k.value if isinstance(k, ast.Constant) and isinstance(k.value, str) else None, v)
                for k, v in zip(node.keys, node.values, strict=True)]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        return [(kw.arg, kw.value) for kw in node.keywords]
    return None


def _unreadable(node: ast.AST) -> bool:
    """A body whose keys cannot be read here: a variable, a call, or a literal that unpacks another mapping."""
    if isinstance(node, ast.Dict):
        return any(k is None for k in node.keys)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        return bool(node.args) or any(kw.arg is None for kw in node.keywords)
    return True


def terms_aggregations(source: str) -> list[int]:
    """Lines of shard-local bucket aggregations: ``multi_terms`` in any form, and ``terms``, ``significant_terms``,
    ``significant_text`` or ``rare_terms`` whose body names a ``field`` or ``script`` or cannot be read statically (a
    variable, a call, an unpacked mapping: a ``field`` added to it later is then caught too). A terms *query* names the
    field as its key in a literal body, and is allowed. Dict literals and ``dict(...)`` are both read, wherever the dict
    is built or assigned. A ``terms`` value source inside a ``composite`` aggregation's ``sources`` is allowed: it pages
    exactly.

    Not caught statically: a literal body whose ``field`` key is itself a variable (``{"terms": {key: "attr_kw"}}``
    reads as a terms query), and request bodies built from strings or loaded from data."""
    found: list[int] = []

    def walk(node: ast.AST, in_sources: bool) -> None:
        pairs = _pairs(node)
        if pairs is None:
            for child in ast.iter_child_nodes(node):
                walk(child, in_sources)
            return
        for key, value in pairs:
            body = _pairs(value)
            if key in _ALWAYS_AGGREGATIONS:
                found.append(node.lineno)
            elif key in _FIELD_AGGREGATIONS and not (in_sources and key == "terms") and (
                    _unreadable(value) or any(k in _AGG_BODY_KEYS for k, _ in body or ())):
                found.append(node.lineno)
            if key == "composite" and body is not None:
                for k, v in body:
                    walk(v, k == "sources")
                continue
            walk(value, in_sources)

    walk(ast.parse(source), False)
    return found


def test_the_opensearch_record_index_has_no_terms_aggregation() -> None:
    """A ``terms`` aggregation was inexact on one shard at a million documents: group-bys and facets of the record
    index use composite aggregations with after-key paging."""
    assert terms_aggregations(inspect.getsource(os_index)) == []


@pytest.mark.parametrize("planted", [
    'body = {"size": 0, "aggs": {"by": {"terms": {"field": "attr_kw"}}}}\n',
    'body = {}\nbody["aggs"] = {"by": {"terms": {"field": "attr_kw"}}}\n',
    'body = dict(size=0, aggs={"by": {"terms": {"field": "attr_kw"}}})\n',
    'AGG = {"by": {"terms": {"field": "attr_kw", "size": 10}}}\nbody = {"aggs": AGG}\n',
    'AGG = {"by": dict(terms=dict(field="attr_kw"))}\n',
    'AGG = {"by": {"terms": {"script": {"source": "doc.x"}}}}\n',
    'body = {"aggs": {"c": {"composite": {"sources": []}, "aggs": {"t": {"terms": {"field": "attr_kw"}}}}}}\n',
    'AGG = {"by": {"significant_terms": {"field": "attr_kw"}}}\n',
    'AGG = {"by": {"significant_text": {"field": "title"}}}\n',
    'AGG = {"by": {"rare_terms": {"field": "attr_kw"}}}\n',
    'AGG = {"by": {"multi_terms": {"terms": [{"field": "attr_kw"}, {"field": "recordType"}]}}}\n',
    'AGG = {"by": dict(multi_terms=dict(terms=[]))}\n',
    'body = {"field": "attr_kw"}\nAGG = {"by": {"terms": body}}\n',
    'body = {}\nAGG = {"by": {"terms": body}}\nbody["field"] = "attr_kw"\n',
    'base = {"size": 10}\nAGG = {"by": {"terms": {**base, "size": 5}}}\n',
    'AGG = {"by": {"rare_terms": make_body()}}\n',
], ids=["literal", "subscript", "dict_call", "constant", "dict_keywords", "script", "under_a_composite_not_a_source",
        "significant_terms", "significant_text", "rare_terms", "multi_terms", "multi_terms_dict_call", "body_from_a_variable",
        "field_added_later", "unpacked_body", "body_from_a_call"])
def test_the_guard_finds_a_terms_aggregation(planted: str) -> None:
    assert terms_aggregations(planted) != []


@pytest.mark.parametrize("allowed", [
    'q = {"query": {"terms": {"orgId": ["a"]}}}\n',
    'body = {"aggs": {"by": {"composite": {"sources": [{"k": {"terms": {"field": "attr_kw"}}}], "size": 100}}}}\n',
    'body = {"aggs": {"by": dict(composite=dict(sources=[{"k": dict(terms=dict(field="attr_kw"))}]))}}\n',
    'q = {"query": {"terms": {ORG_FIELD: org_ids}}}\n',
], ids=["terms_query", "composite_source", "composite_source_dict_call", "terms_query_on_a_named_field"])
def test_the_guard_allows_a_terms_query_and_a_composite_source(allowed: str) -> None:
    assert terms_aggregations(allowed) == []


def test_the_typed_values_follow_the_keyword_terms_and_the_numbers() -> None:
    d = doc("a" * 24, "r1", rev=1, kw=["status=open", "team=core", "team=infra"])
    part = dict(d.attributes) | {"attr_num": [{"k": "points", "v": 3}], "attr_date": [{"k": "due", "v": 1_700_000_000_000}]}
    assert pg_index.typed_values(part) == {"k": {"status": ["open"], "team": ["core", "infra"]},
                                           "n": {"points": [3]}, "d": {"due": [1_700_000_000_000]}}


def test_a_keyword_filter_has_one_form() -> None:
    assert pg_index.keyword_terms(2) == "attr_kw && $2::text[]"


def test_every_attribute_field_is_written_by_the_postgres_statement() -> None:
    columns = set(pg_index._COLUMN_FIELDS)
    assert columns | set(pg_index._PART_FIELDS) == set(ATTRIBUTE_PART_FIELDS)
    assert not columns & set(pg_index._PART_FIELDS)
    row = pg_index._row(doc("a" * 24, "r1", rev=1, kw=["a=1"]), None)
    assert row["scope"] is None and set(row["part"]) == set(pg_index._PART_FIELDS)


@pytest.mark.parametrize("module", [pg_index, os_index], ids=["pgvector", "opensearch"])
def test_a_tombstone_is_at_the_absolute_top_and_keeps_no_value(module) -> None:
    t = module.tombstone("a" * 24, "c", "r1", 5)
    assert t.fence == MAX_FENCE and t.attributes["tombstone"] is True and t.attributes["deletedAt"] == 5
    assert t.attributes["doc_hash"] == "" and all(v is None for k, v in t.attributes.items() if k not in ("fence", "tombstone", "deletedAt", "doc_hash"))


def test_the_opensearch_update_replaces_exactly_the_attribute_part_and_upserts_only_with_a_scope() -> None:
    d = doc("a" * 24, "r1", rev=3, kw=["a=1"])
    head, body = os_index._update(d, None, repair=False)
    assert head["update"]["_id"] == f"{'a' * 24}:r1" and "upsert" not in body
    assert set(body["script"]["params"]["a"]) == set(ATTRIBUTE_PART_FIELDS)
    _, inserting = os_index._update(d, {"scopeStamp": "legacy"}, repair=True)
    assert inserting["upsert"]["scopeStamp"] == "legacy" and inserting["upsert"]["orgId"] == "a" * 24
    assert inserting["script"]["params"]["repair"] is True


class _FakeOpenSearch:
    """Answers each delete by query with the next scripted answer, and mget with a fixed answer."""

    def __init__(self, answers: list[dict], mget: dict | None = None) -> None:
        self.answers, self.calls, self._mget = list(answers), [], mget or {"docs": []}
        self.indices = self

    async def refresh(self, **_: object) -> dict:
        return {}

    async def delete_by_query(self, **kwargs: object) -> dict:
        self.calls.append(kwargs)
        return self.answers.pop(0)

    async def mget(self, **_: object) -> dict:
        return self._mget


def _os_writer(fake: _FakeOpenSearch) -> os_index.OpenSearchRecordIndexWriter:
    return os_index.OpenSearchRecordIndexWriter(lambda: fake)


@pytest.mark.parametrize("answer", [
    {"deleted": 3, "version_conflicts": 0, "failures": [{"status": 503}], "timed_out": False},
    {"deleted": 3, "version_conflicts": 0, "failures": [], "timed_out": True},
], ids=["failures", "timed_out"])
async def test_an_opensearch_purge_that_left_documents_raises_instead_of_counting(answer: dict) -> None:
    with pytest.raises(os_index.PurgeNotFinished):
        await _os_writer(_FakeOpenSearch([answer])).purge("a" * 24, None)
    with pytest.raises(os_index.PurgeNotFinished):
        await _os_writer(_FakeOpenSearch([answer])).collect_tombstones("a" * 24, "c", deleted_before_ms=1, limit=10)


async def test_an_opensearch_purge_runs_again_after_conflicts_and_raises_when_they_never_stop() -> None:
    clean = {"deleted": 4, "version_conflicts": 0, "failures": [], "timed_out": False}
    raced = {"deleted": 2, "version_conflicts": 5, "failures": [], "timed_out": False}
    fake = _FakeOpenSearch([raced, clean])
    assert await _os_writer(fake).purge("a" * 24, "c") == 6 and len(fake.calls) == 2
    fake = _FakeOpenSearch([raced] * os_index.OS_PURGE_PASSES)
    with pytest.raises(os_index.PurgeNotFinished):
        await _os_writer(fake).purge("a" * 24, "c")
    assert len(fake.calls) == os_index.OS_PURGE_PASSES


async def test_an_opensearch_tombstone_collection_after_conflicts_asks_only_for_what_is_left_of_its_limit() -> None:
    fake = _FakeOpenSearch([{"deleted": 6, "version_conflicts": 1, "failures": [], "timed_out": False},
                            {"deleted": 4, "version_conflicts": 0, "failures": [], "timed_out": False}])
    assert await _os_writer(fake).collect_tombstones("a" * 24, "c", deleted_before_ms=1, limit=10) == 10
    assert [c["max_docs"] for c in fake.calls] == [10, 4]


async def test_an_opensearch_read_raises_on_a_document_the_store_could_not_answer_for() -> None:
    fake = _FakeOpenSearch([], mget={"docs": [{"_id": "x:r1", "error": {"type": "no_shard_available_action_exception"}}]})
    with pytest.raises(os_index.RecordIndexReadError):
        await _os_writer(fake).read("a" * 24, ["r1"])


@pytest.mark.parametrize("module", [pg_index, os_index], ids=["pgvector", "opensearch"])
def test_a_write_for_another_connector_takes_over_only_an_older_or_equal_live_document(module) -> None:
    moving = doc("a" * 24, "r1", rev=3, connector="conn-b")
    assert module.takes_over(("conn-a", moving.fence), moving)
    assert module.takes_over(("conn-a", moving.fence - 1), moving)
    assert not module.takes_over(("conn-a", moving.fence + 1), moving), "a stale write for the new connector"
    assert not module.takes_over(("conn-a", MAX_FENCE), moving), "a hard delete stays final"
    assert not module.takes_over(("conn-b", moving.fence - 1), moving), "the same connector is a plain update"
    gone = module.tombstone("a" * 24, "conn-b", "r1", 5)
    assert not module.takes_over(("conn-a", 1), gone), "a tombstone is written in place, whoever holds the document"


def test_the_postgres_statement_takes_a_document_over_before_it_inserts_and_never_updates_another_connectors() -> None:
    write = pg_index._WRITE
    assert write.index("tk AS (UPDATE") < write.index("ins AS (INSERT") < write.index("upd AS (UPDATE")
    assert "connector_id = n.connector_id, scope = n.scope" in write
    assert "NOT IN (SELECT record_id FROM tk)" in write
    assert write.count(pg_index._SAME.format(s="EXCLUDED")) == 1 and write.count(pg_index._SAME.format(s="n")) == 1


class _FakeBulk:
    """mget answers from ``stored``; bulk answers each update with ``result`` and records what was sent."""

    def __init__(self, stored: dict[str, dict], result: str) -> None:
        self.stored, self.result, self.sent = stored, result, []

    async def mget(self, **kwargs: object) -> dict:
        ids = kwargs["body"]["ids"]  # type: ignore[index]
        return {"docs": [{"_id": i, "found": i in self.stored, "_source": self.stored.get(i, {})} for i in ids]}

    async def bulk(self, **kwargs: object) -> dict:
        body = kwargs["body"]
        self.sent.append(body)
        return {"items": [{"update": {"result": self.result, "status": 200}} for _ in body[::2]]}  # type: ignore[index]


async def test_an_opensearch_write_for_another_connector_sends_its_whole_document_and_counts_as_an_insert() -> None:
    org = "a" * 24
    moving = doc(org, "r1", rev=3, kw=["a=1"], connector="conn-b")
    fake = _FakeBulk({f"{org}:r1": {"connectorId": "conn-a", "fence": moving.fence - 1}}, "updated")
    asked: list[tuple[str, list[str]]] = []

    async def scope(org_id: str, connector_id: str, record_ids: list[str]) -> dict:
        asked.append((connector_id, list(record_ids)))
        return {rid: {"scopeFence": -1} for rid in record_ids}

    out = await os_index.OpenSearchRecordIndexWriter(lambda: fake).upsert_attributes_fenced([moving], insert_scope=scope)
    assert asked == [("conn-b", ["r1"])]
    params = fake.sent[0][1]["script"]["params"]
    assert params["c"] == "conn-b" and params["d"]["connectorId"] == "conn-b" and params["d"]["scopeFence"] == -1
    assert out.written == {"r1"} and out.inserted == {"r1"}


async def test_an_opensearch_no_op_is_superseded_only_when_the_stored_fence_is_at_least_the_write() -> None:
    """Between the no-op and the read that proves it, another write of the same connector can replace the document with a
    lower fence (a takeover and its return): ownership alone proves nothing."""
    org = "a" * 24
    write = doc(org, "r1", rev=3, kw=["a=1"])
    fake = _FakeBulk({f"{org}:r1": {"connectorId": "conn-a", "fence": write.fence - 1}}, "noop")
    writer = os_index.OpenSearchRecordIndexWriter(lambda: fake)
    out = await writer.upsert_attributes_fenced([write], insert_scope=lambda *a: {})  # type: ignore[arg-type,return-value]
    assert out.unproven == {"r1"} and not out.superseded
    fake.stored[f"{org}:r1"] = {"connectorId": "conn-a", "fence": write.fence}
    assert (await writer.upsert_attributes_fenced([write], insert_scope=lambda *a: {})).superseded == {"r1"}  # type: ignore[arg-type,return-value]


async def test_an_opensearch_write_refused_for_a_document_that_moved_away_since_the_read_is_unproven() -> None:
    org = "a" * 24
    write = doc(org, "r1", rev=3, kw=["a=1"])
    fake = _FakeBulk({f"{org}:r1": {"connectorId": "conn-a", "fence": write.fence - 1}}, "noop")
    writer = os_index.OpenSearchRecordIndexWriter(lambda: fake)
    real_bulk = fake.bulk

    async def moved_then_bulk(**kwargs: object) -> dict:
        fake.stored[f"{org}:r1"] = {"connectorId": "conn-b", "fence": write.fence - 1}
        return await real_bulk(**kwargs)

    fake.bulk = moved_then_bulk  # type: ignore[method-assign]
    out = await writer.upsert_attributes_fenced([write], insert_scope=lambda *a: {})  # type: ignore[arg-type,return-value]
    assert out.unproven == {"r1"} and not out.superseded
    fake.stored[f"{org}:r1"] = {"connectorId": "conn-a", "fence": write.fence + 1}
    fake.bulk = real_bulk  # type: ignore[method-assign]
    assert (await writer.upsert_attributes_fenced([write], insert_scope=lambda *a: {})).superseded == {"r1"}  # type: ignore[arg-type,return-value]

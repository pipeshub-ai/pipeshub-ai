"""The Qdrant record index (``qdrant/record_index.py``) without a server: filters, index settings and write outcomes."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from qdrant_client.http.models import Filter, NestedCondition

from app.services.vector_db import scope_expr as sx
from app.services.vector_db.filters import ScopeFilter
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.qdrant import record_index as qri
from app.services.vector_db.qdrant.qdrant import QdrantService
from app.services.vector_db.record_index import (
    AllOf,
    AnyOf,
    DateRange,
    KeywordIn,
    NoneOf,
    NumberRange,
    RecordIndexDocument,
    RecordIndexQuery,
)

SCOPE = ScopeFilter(current=frozenset({"jira-1"}), readable_groups=frozenset({"g1"}), version=5, generation=0)


def _dump(obj: Any) -> Any:  # noqa: ANN401
    return obj.model_dump(exclude_none=True, by_alias=True) if hasattr(obj, "model_dump") else obj


def test_access_fields_keep_their_hnsw_links_and_attributes_do_not() -> None:
    links = {name for name, _, hnsw in qri.PAYLOAD_INDEXES if hnsw}
    assert {"orgId", "connectorIds", "recordGroupIds", "rootRecordGroupIds", "aclScope", "pathIds", "scopeStamp"} <= links
    assert not links & {"attr_kw", "attr_num[].k", "attr_num[].v", "attr_date[].k", "attr_date[].v", "recordId"}


def test_every_index_is_on_disk_and_the_hnsw_flag_is_sent_only_where_the_server_takes_it() -> None:
    assert qri.index_schema("keyword", hnsw=False, hnsw_flag=True) == {"type": "keyword", "on_disk": True, "enable_hnsw": False}
    assert "enable_hnsw" not in qri.index_schema("keyword", hnsw=False, hnsw_flag=False)
    assert qri.index_schema("integer", hnsw=True, hnsw_flag=True)["range"] is True
    assert qri._parse_version("1.20.0") >= qri.HNSW_FLAG_MIN_SERVER > qri._parse_version("v1.15.5")


def test_the_org_field_is_a_plain_keyword_index_with_its_filter_links() -> None:
    (org,) = [(kind, hnsw) for name, kind, hnsw in qri.PAYLOAD_INDEXES if name == "orgId"]
    assert org == ("keyword", True)
    for hnsw_flag in (True, False):
        schema = qri.index_schema("keyword", hnsw=True, hnsw_flag=hnsw_flag)
        assert schema["type"] == "keyword" and set(schema) <= {"type", "on_disk", "enable_hnsw"}


def test_a_number_range_matches_key_and_value_in_one_element() -> None:
    cond = qri.condition_to_qdrant(NumberRange("jira-1/c1", gte=3, lte=8))
    assert isinstance(cond, NestedCondition)
    nested = _dump(cond)["nested"]
    assert nested["key"] == "attr_num"
    must = nested["filter"]["must"]
    assert must[0] == {"key": "k", "match": {"value": "jira-1/c1"}}
    assert must[1]["key"] == "v" and must[1]["range"] == {"gte": 3.0, "lte": 8.0}
    assert _dump(qri.condition_to_qdrant(DateRange("created", gte=1)))["nested"]["key"] == "attr_date"


def test_keywords_and_boolean_trees_translate() -> None:
    kw = _dump(qri.condition_to_qdrant(KeywordIn("status", ("DONE", "CLOSED"))))
    assert kw == {"key": "attr_kw", "match": {"any": ["status=DONE", "status=CLOSED"]}}
    tree = qri.condition_to_qdrant(AllOf((KeywordIn("a", ("1",)), AnyOf((KeywordIn("b", ("2",)),)), NoneOf((KeywordIn("c", ("3",)),)))))
    dumped = _dump(tree)
    assert len(dumped["must"]) == 3 and "should" in dumped["must"][1] and "must_not" in dumped["must"][2]


def test_any_of_nothing_matches_nothing_not_everything() -> None:
    cond = _dump(qri.condition_to_qdrant(AnyOf(())))
    assert cond == {"key": "orgId", "match": {"any": []}}


def test_every_query_is_held_to_its_org_schema_and_scope() -> None:
    flt = qri.query_filter(RecordIndexQuery("org", SCOPE, KeywordIn("status", ("DONE",)), ("jira-1",)))
    assert isinstance(flt, Filter)
    must = _dump(flt)["must"]
    assert must[0] == {"key": "orgId", "match": {"value": "org"}}
    assert must[1]["key"] == "schemaVersion"
    assert "must" in must[2]  # the scope tree
    assert must[3]["key"] == "connectorIds" and must[4]["key"] == "attr_kw"


def test_a_scope_that_trusts_nothing_admits_nothing() -> None:
    flt = _dump(qri.query_filter(RecordIndexQuery("org", ScopeFilter(generation=-1))))
    assert flt["must"][2] == {"key": "metadata.orgId", "match": {"any": []}}



def _scope_tree_admits(query: RecordIndexQuery, payload: dict[str, Any]) -> bool:
    """Whether the scope clause of the query's Qdrant filter admits ``payload``, read back from the filter sent."""
    return _evaluate(_dump(qri.query_filter(query))["must"][2], payload)


def _evaluate(cond: dict[str, Any], payload: dict[str, Any]) -> bool:
    if "key" in cond:
        got = payload.get(cond["key"])
        values = set(map(str, got if isinstance(got, list) else [] if got is None else [got]))
        match = cond["match"]
        if "value" in match:
            return str(match["value"]) in values
        if "any" in match:
            return bool(values & set(map(str, match["any"])))
        return bool(values - set(map(str, match["except"])))
    return (all(_evaluate(c, payload) for c in cond.get("must") or [])
            and (not cond.get("should") or any(_evaluate(c, payload) for c in cond["should"]))
            and not any(_evaluate(c, payload) for c in cond.get("must_not") or []))


_TRUSTED = {"scopeFieldsVersion": 5, "scopeGeneration": 0}


@pytest.mark.parametrize("payload", [
    {"connectorIds": ["jira-1"], "recordGroupIds": ["g2"], "scopeStamp": "legacy", **_TRUSTED},
    {"connectorIds": ["jira-1"], "recordGroupIds": ["g2"]},
    {"connectorIds": ["slack-9"], "recordGroupIds": ["g2"], "scopeStamp": "container", **_TRUSTED},
    {"connectorIds": ["jira-1"], "recordGroupIds": ["g2"], "scopeStamp": "container", "scopeFieldsVersion": 4, "scopeGeneration": 0},
], ids=["legacy-stamp", "never-stamped", "connector-not-current", "old-version"])
def test_a_deferring_scope_does_not_admit_a_point_its_stamps_do_not_decide(payload: dict[str, Any]) -> None:
    # The search path builds its scope with defer=True; this index has no other permission arm to fall back on.
    deferring = replace(SCOPE, defer=True)
    assert _scope_tree_admits(RecordIndexQuery("org", deferring), payload) is False
    assert _evaluate(_dump(qri.QdrantUtils.scope_node(sx.admits(deferring))), payload) is True  # the trap a search relies on


def test_a_deferring_scope_still_admits_what_its_stamps_grant() -> None:
    readable = {"connectorIds": ["jira-1"], "recordGroupIds": ["g1"], "scopeStamp": "container", **_TRUSTED}
    assert _scope_tree_admits(RecordIndexQuery("org", replace(SCOPE, defer=True)), readable) is True
    assert _scope_tree_admits(RecordIndexQuery("org", SCOPE), {**readable, "recordGroupIds": ["g2"]}) is False


def test_a_deferring_scope_that_trusts_nothing_admits_nothing() -> None:
    query = RecordIndexQuery("org", ScopeFilter(generation=-1, defer=True))
    assert query.scope.defer is False
    assert _dump(qri.query_filter(query))["must"][2] == {"key": "metadata.orgId", "match": {"any": []}}

class _Http:
    def __init__(self, status: str, version: str = "1.20.0") -> None:
        self.status = status
        self.version = version
        self.requests: list[tuple[str, str, Any]] = []

    async def request(self, *, type_: type, method: str, url: str, json: Any = None) -> dict:  # noqa: ANN401
        self.requests.append((method, url, json))
        if "/points/batch" in url:      # one status per operation
            return {"result": [{"status": self.status} for _ in json["operations"]]}
        return {"result": {"status": self.status}}


class _Client:
    def __init__(self, status: str, version: str = "1.20.0") -> None:
        self.http = type("H", (), {"client": _Http(status, version)})()
        self.created: list[dict] = []
        self.version = version
        self.held: set[str] = set()
        #: the stored ``insertId`` of each point that is there once the write has run: None for this write's own insert, another value for
        #: a concurrent insert that won
        self.stored: dict[str, str | None] = {}
        self.retrieves: list[dict[str, Any]] = []

    async def info(self) -> Any:  # noqa: ANN401
        if not self.version:
            raise ConnectionError("no answer")
        return type("VersionInfo", (), {"version": self.version})()

    async def create_collection(self, **kw: Any) -> None:  # noqa: ANN401
        self.created.append(kw)

    async def retrieve(self, *, ids: list[str], **kw: Any) -> list[Any]:  # noqa: ANN401
        self.retrieves.append({"ids": ids, **kw})
        if kw.get("with_payload"):
            mine = {p["id"]: p["payload"].get("insertId") for _, _, body in self.http.client.requests
                    for op in (body or {}).get("operations", []) if "upsert" in op for p in op["upsert"]["points"]}
            return [type("P", (), {"id": i, "payload": {"insertId": mine.get(i) if self.stored[i] is None else self.stored[i]}})()
                    for i in ids if i in self.stored]
        return [type("P", (), {"id": i})() for i in ids if i in self.held]


class _Service:
    def __init__(self, status: str, version: str = "1.20.0") -> None:
        self.client = _Client(status, version)
        self.version_reads = 0

    async def server_version(self) -> str | None:
        # The store's own reader, over this fake client: the index must not read the version some other way.
        self.version_reads += 1
        return await QdrantService.server_version(self)  # type: ignore[arg-type]

    async def collection_exists(self, name: str) -> bool:
        return False

    def get_service_client(self) -> _Client:
        return self.client


def _doc() -> RecordIndexDocument:
    return RecordIndexDocument("org", "r1", 2, "jira-1", "JIRA", "TICKET", ["status=DONE"])


def test_only_a_completed_write_counts_as_written() -> None:
    done = asyncio.run(qri.QdrantRecordIndex(_Service("completed")).upsert([_doc()], fence=1))  # type: ignore[arg-type]
    assert done.completed and done.written == 1
    pending = asyncio.run(qri.QdrantRecordIndex(_Service("wait_timeout")).upsert([_doc()], fence=1))  # type: ignore[arg-type]
    assert not pending.completed and pending.written == 0 and pending.status == "wait_timeout"
    acked = asyncio.run(qri.QdrantRecordIndex(_Service("acknowledged")).delete("org", ["r1"]))  # type: ignore[arg-type]
    assert not acked.completed


def test_a_write_waits_and_names_its_timeout_and_points_have_no_vector() -> None:
    service = _Service("completed")
    asyncio.run(qri.QdrantRecordIndex(service).upsert([_doc()], fence=1))  # type: ignore[arg-type]
    method, url, body = service.client.http.client.requests[0]
    assert method == "POST" and url.split("?")[0].endswith("/points/batch") and "wait=true" in url and f"timeout={qri.WRITE_WAIT_SECONDS}" in url
    (insert,) = body["operations"]
    point = insert["upsert"]["points"][0]
    assert insert["upsert"]["update_mode"] == "insert_only"
    assert point["vector"] == {} and point["id"] == qri.point_id("org", "r1") and point["payload"]["scopeFence"] == 1


def test_a_document_already_there_takes_its_attributes_and_keeps_its_scope_part() -> None:
    service = _Service("completed")
    service.client.held.add(qri.point_id("org", "r1"))
    doc = _doc()
    doc.access = {"scopeStamp": "container", "connectorIds": ["jira-1"]}
    asyncio.run(qri.QdrantRecordIndex(service).upsert([doc], fence=1))  # type: ignore[arg-type]
    (attributes,) = service.client.http.client.requests[0][2]["operations"]
    assert attributes["set_payload"]["points"] == [qri.point_id("org", "r1")]
    assert attributes["set_payload"]["payload"]["attr_kw"] == ["status=DONE"]
    assert not {"scopeStamp", "connectorIds", "scopeFence"} & set(attributes["set_payload"]["payload"])      # owned by the scope jobs


def test_a_scope_write_held_to_a_read_requires_the_fence_and_insert_the_read_saw() -> None:
    service = _Service("completed")
    seen = {"r1": {"scopeFence": 7, "insertId": "t1"}, "r2": {}}
    asyncio.run(qri.QdrantRecordIndex(service).write_scope(  # type: ignore[arg-type]
        "org", {"r1": {"scopeStamp": "legacy"}, "r2": {"scopeStamp": "legacy"}, "r3": {"scopeStamp": "legacy"}}, fence=None, unchanged=seen))
    operations = service.client.http.client.requests[0][2]["operations"]
    musts = [op["set_payload"]["filter"]["must"] for op in operations]
    assert len(operations) == 2      # r3 had no document in the read: one inserted since is its writer's
    assert {"key": "scopeFence", "match": {"value": 7}} in musts[0] and {"key": "insertId", "match": {"value": "t1"}} in musts[0]
    assert {"is_empty": {"key": "scopeFence"}} in musts[1] and {"is_empty": {"key": "insertId"}} in musts[1]
    assert all("scopeFence" not in op["set_payload"]["payload"] for op in operations)


def test_point_ids_are_stable_and_differ_by_org() -> None:
    assert qri.point_id("org", "r1") == qri.point_id("org", "r1") != qri.point_id("org2", "r1")


def test_a_store_without_a_record_index_says_so() -> None:
    assert IVectorDBService.record_index(object()) is None  # type: ignore[arg-type]


def test_the_collection_gets_one_optimizer_thread_and_the_hnsw_flag_follows_the_server_version() -> None:
    # "" is a server that does not answer info(): it gets the schema every version accepts
    for version, flagged in (("1.20.0", True), ("1.15.5", False), ("", False)):
        service = _Service("completed", version)
        index = qri.QdrantRecordIndex(service)  # type: ignore[arg-type]
        asyncio.run(index.ensure_collection())
        assert service.version_reads == 1, "the version is read through QdrantService.server_version"
        created = service.client.created[0]
        assert created["vectors_config"] == {} and created["optimizers_config"].max_optimization_threads == 1
        schemas = [body["field_schema"] for method, url, body in service.client.http.client.requests if "/index" in url]
        assert len(schemas) == len(qri.PAYLOAD_INDEXES)
        assert all(("enable_hnsw" in s) is flagged for s in schemas)
        assert all(s["on_disk"] for s in schemas)
        asyncio.run(index.ensure_collection())
        assert service.version_reads == 1, "and only once per index"


class _Counted:
    def __init__(self, n: int) -> None:
        self.count = n


def test_an_orgs_erase_deletes_and_counts_by_its_org_field_alone() -> None:
    service = _Service("completed")
    service.collection_exists = _exists(True)  # type: ignore[method-assign]
    counted: list[Any] = []

    async def count(**kw: Any) -> _Counted:  # noqa: ANN401
        counted.append(kw)
        return _Counted(4)

    service.client.count = count  # type: ignore[attr-defined]
    index = qri.QdrantRecordIndex(service)  # type: ignore[arg-type]
    done = asyncio.run(index.delete_org("org"))
    assert done.completed
    method, url, body = service.client.http.client.requests[0]
    assert method == "POST" and "/points/delete?wait=true" in url and f"timeout={qri.WRITE_WAIT_SECONDS}" in url
    assert body == {"filter": {"must": [{"key": "orgId", "match": {"value": "org"}}]}}
    assert asyncio.run(index.count_org("org")) == 4
    assert counted[0]["exact"] is True
    assert _dump(counted[0]["count_filter"]) == {"must": [{"key": "orgId", "match": {"value": "org"}}]}


def test_an_orgs_erase_of_a_collection_never_made_has_nothing_to_do() -> None:
    service = _Service("completed")
    index = qri.QdrantRecordIndex(service)  # type: ignore[arg-type]
    assert asyncio.run(index.delete_org("org")).completed
    assert asyncio.run(index.count_org("org")) == 0
    assert service.client.http.client.requests == []


def test_an_orgs_erase_needs_an_org() -> None:
    import pytest

    index = qri.QdrantRecordIndex(_Service("completed"))  # type: ignore[arg-type]
    for call in (index.delete_org, index.count_org):
        with pytest.raises(ValueError):
            asyncio.run(call(""))


def _exists(value: bool) -> Any:  # noqa: ANN401
    async def exists(name: str) -> bool:
        return value

    return exists


def test_a_document_another_writer_inserted_first_still_takes_this_writers_attributes() -> None:
    """Both writers found the document absent; the other one's insert landed first, so `insert_only` kept its document. This write's
    attributes still land (its scope part does not: it belongs to the writer that inserted), and only then is the write completed."""
    service = _Service("completed")
    pid = qri.point_id("org", "r1")
    service.client.stored[pid] = "theirs"      # the other writer's insert
    doc = _doc()
    doc.access = {"scopeStamp": "container", "connectorIds": ["jira-1"]}
    outcome = asyncio.run(qri.QdrantRecordIndex(service).upsert([doc], fence=9))  # type: ignore[arg-type]
    assert outcome.completed and outcome.written == 1 and outcome.inserted == frozenset()      # not this write's to settle
    first, second = (r[2]["operations"] for r in service.client.http.client.requests)
    assert first[0]["upsert"]["update_mode"] == "insert_only"
    (attributes,) = second
    assert attributes["set_payload"]["points"] == [pid] and attributes["set_payload"]["payload"]["attr_kw"] == ["status=DONE"]
    assert not {"scopeStamp", "connectorIds", "scopeFence"} & set(attributes["set_payload"]["payload"])


def test_a_document_this_write_inserted_is_read_back_once_and_written_once() -> None:
    service = _Service("completed")
    pid = qri.point_id("org", "r1")
    service.client.stored[pid] = None      # this write's own insert landed
    outcome = asyncio.run(qri.QdrantRecordIndex(service).upsert([_doc()], fence=9))  # type: ignore[arg-type]
    assert outcome.completed and outcome.inserted == {"r1"}
    assert len(service.client.http.client.requests) == 1 and len(service.client.retrieves) == 2


def test_an_insert_another_writer_won_with_the_same_fence_is_still_told_from_this_writes_own() -> None:
    """Two writers can take the same microsecond as their fence: the token each insert carries, not the fence, says whose insert landed."""
    service = _Service("completed")
    pid = qri.point_id("org", "r1")
    service.client.stored[pid] = "theirs"      # inserted first, by a writer whose fence is this one's too
    outcome = asyncio.run(qri.QdrantRecordIndex(service).upsert([_doc()], fence=9))  # type: ignore[arg-type]
    assert outcome.completed and outcome.inserted == frozenset()
    first, second = (r[2]["operations"] for r in service.client.http.client.requests)
    assert first[0]["upsert"]["points"][0]["payload"]["scopeFence"] == 9 and first[0]["upsert"]["points"][0]["payload"]["insertId"]
    assert second[0]["set_payload"]["points"] == [pid]      # its attributes still land


def test_the_attributes_of_a_lost_insert_still_applying_leave_the_write_not_completed() -> None:
    service = _Service("completed")
    service.client.stored[qri.point_id("org", "r1")] = "theirs"
    index = qri.QdrantRecordIndex(service)  # type: ignore[arg-type]
    http = service.client.http.client
    real = http.request

    async def second_times_out(**kw: Any) -> Any:  # noqa: ANN401
        answer = await real(**kw)
        if len(http.requests) == 2:
            return {"result": [{"status": "wait_timeout"}]}
        return answer

    http.request = second_times_out
    outcome = asyncio.run(index.upsert([_doc()], fence=9))
    assert not outcome.completed and outcome.written == 0

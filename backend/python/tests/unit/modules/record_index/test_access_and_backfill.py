"""Access fields (``record_index.access``) and the resumable backfill (``record_index.backfill``)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.modules.record_index.access import resolve_access
from app.modules.record_index.backfill import RecordIndexBackfill, RunStatus
from app.modules.record_index.stores import InMemoryCheckpointStore
from app.services.permissions.projector import Projection
from app.services.permissions.scope_fields import ScopeFields, Stamp
from app.services.vector_db.record_index import WriteOutcome

ORG = "org"


def _doc(key: str, group: str = "g1", **over: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"_key": key, "orgId": ORG, "connectorId": "jira-1", "connectorName": "JIRA", "recordGroupId": group,
            "version": 2, **over}


class _Projector:
    """``groups`` are the record groups each container stamp was decided on; by default the one ``_doc`` gives."""

    def __init__(self, fields: dict[str, ScopeFields] | None = None, *, refused: set[str] = frozenset(),
                 skipped: set[str] = frozenset(), fail: bool = False, groups: dict[str, tuple[str, ...]] | None = None,
                 roots: dict[str, tuple[str, ...]] | None = None) -> None:
        self.fields, self.refused, self.skipped, self.fail = fields or {}, refused, skipped, fail
        self.groups, self.roots = groups or {}, roots or {}

    async def project(self, org_id: str, app_id: str, record_ids: list[str]) -> dict[str, Projection]:
        if self.fail:
            raise RuntimeError("graph down")
        out = {}
        for rid in record_ids:
            if rid in self.skipped:
                out[rid] = Projection(rid, ScopeFields.legacy(), skipped=True)
            elif rid in self.refused:
                out[rid] = Projection(rid, ScopeFields.legacy(), refused=True, reason="rule: nope")
            else:
                out[rid] = Projection(rid, self.fields.get(rid, ScopeFields.container()), groups=self.groups.get(rid, ("g1",)),
                                      roots=self.roots.get(rid, ("g1",)))
        return out


class _Graph:
    def __init__(self, docs: list[dict[str, Any]], *, shared: dict[str, list[str]] | None = None,
                 edge_failures: set[str] = frozenset()) -> None:
        self.docs = {d["_key"]: d for d in docs}
        self.shared = shared or {}
        self.edge_failures = edge_failures
        self.deleted: set[str] = set()
        self.record_read_fails = False

    async def get_edges_from_node(self, node_id: str, edge_collection: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        key = node_id.split("/", 1)[1]
        if key in self.edge_failures:
            raise ConnectionError("lost")
        own = self.docs[key]["recordGroupId"]
        return [{"_to": f"recordGroups/{g}"} for g in [own, *self.shared.get(key, [])]]

    async def page_records_for_vector_membership_backfill(self, connector_id: str, after: str | None, limit: int) -> list[dict]:
        keys = sorted(k for k in self.docs if after is None or k > after)[:limit]
        return [{"_key": k, "orgId": ORG, "isDeleted": k in self.deleted} for k in keys]

    async def get_records_by_record_ids(self, ids: list[str], org_id: str, *, raise_on_error: bool = False) -> list[dict[str, Any]]:
        if self.record_read_fails:
            # As the providers do: a failed read answers [] unless the caller asks for the error.
            if raise_on_error:
                raise ConnectionError("lost")
            return []
        return [self.docs[i] for i in ids if i in self.docs and i not in self.deleted]

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, pushdown: dict) -> list[dict[str, Any]]:  # noqa: ANN401
        record_ids = list(admitted.ids)
        return [{"_key": i, "recordType": "TICKET", "connectorName": "JIRA", "connectorId": "jira-1",
                 "recordGroupId": self.docs[i]["recordGroupId"], "createdAt": 0, "updatedAt": 0,
                 "version": self.docs[i]["version"],
                 "sourceAttributes": '{"jira-1/c1": 3}', "ticket": {"status": "DONE"}}
                for i in record_ids if i in self.docs]


class _Index:
    def __init__(self, pending_calls: set[int] = frozenset()) -> None:
        self.docs: dict[str, Any] = {}
        self.calls = 0
        self.pending_calls = pending_calls
        self.ensured = 0

    async def ensure_collection(self) -> None:
        self.ensured += 1

    async def upsert(self, documents: list[Any]) -> WriteOutcome:
        self.calls += 1
        if self.calls in self.pending_calls:
            return WriteOutcome(completed=False, status="wait_timeout")
        for d in documents:
            self.docs[d.record_id] = d
        return WriteOutcome(completed=True, written=len(documents), status="completed")

    async def delete(self, org_id: str, record_ids: list[str]) -> WriteOutcome:
        for r in record_ids:
            self.docs.pop(r, None)
        return WriteOutcome(completed=True, written=len(record_ids), status="completed")


def _run(coro: Any) -> Any:  # noqa: ANN401
    return asyncio.run(coro)


def test_a_container_record_carries_its_groups_and_no_scope_ids() -> None:
    graph = _Graph([_doc("r1")], shared={"r1": ["g9"]})
    out = _run(resolve_access(graph, ORG, [graph.docs["r1"]], projector=_Projector(groups={"r1": ("g9", "g1")})))
    p = out.payloads["r1"]
    assert p["connectorIds"] == ["jira-1"] and p["recordGroupIds"] == ["g1", "g9"]
    assert p["scopeStamp"] == "container" and p["aclScope"] == [] and p["pathIds"] == []
    assert not out.legacy


def test_a_record_with_its_own_grants_carries_its_scope() -> None:
    fields = ScopeFields(Stamp.OVERRIDE, acl_scope=("r1", "scope-7"))
    graph = _Graph([_doc("r1")])
    out = _run(resolve_access(graph, ORG, [graph.docs["r1"]], projector=_Projector({"r1": fields})))
    assert out.payloads["r1"]["scopeStamp"] == "override"
    assert out.payloads["r1"]["aclScope"] == ["r1", "scope-7"]


@pytest.mark.parametrize("case", ["refused", "edges_fail", "projector_fails"])
def test_what_cannot_be_stamped_exactly_is_written_legacy(case: str) -> None:
    graph = _Graph([_doc("r1"), _doc("r2")], edge_failures={"r1"} if case == "edges_fail" else set())
    projector = _Projector(refused={"r1"} if case == "refused" else set(), fail=case == "projector_fails")
    out = _run(resolve_access(graph, ORG, list(graph.docs.values()), projector=projector))
    assert out.payloads["r1"]["scopeStamp"] == "legacy" and "r1" in out.legacy
    if case != "projector_fails":
        assert out.payloads["r2"]["scopeStamp"] == "container" and "r2" not in out.legacy


def test_a_container_stamp_decided_on_other_groups_than_the_membership_read_is_written_legacy() -> None:
    """The record moved from g1 to the private g2 between the membership read and the projection's: g1 with g2's
    container stamp would admit g1's readers."""
    graph = _Graph([_doc("r1"), _doc("r2")])
    out = _run(resolve_access(graph, ORG, list(graph.docs.values()), projector=_Projector(groups={"r1": ("g2",)})))
    assert out.payloads["r1"]["scopeStamp"] == "legacy" and "r1" in out.legacy
    assert out.payloads["r1"]["recordGroupIds"] == ["g1"]
    assert out.payloads["r2"]["scopeStamp"] == "container" and "r2" not in out.legacy


def test_a_container_stamp_decided_under_another_root_than_the_record_stores_is_written_legacy() -> None:
    """The thread group g1 moved from the channel c-old to the private c-new between the record read and the projection's:
    c-old with c-new's container stamp would admit c-old's readers through the root arm."""
    graph = _Graph([_doc("r1", rootRecordGroupId="c-old"), _doc("r2", rootRecordGroupId="c-new")])
    projector = _Projector(roots={"r1": ("c-new",), "r2": ("c-new",)})
    out = _run(resolve_access(graph, ORG, list(graph.docs.values()), projector=projector))
    assert out.payloads["r1"]["scopeStamp"] == "legacy" and "r1" in out.legacy
    assert out.payloads["r2"]["scopeStamp"] == "container" and "r2" not in out.legacy
    assert out.payloads["r2"]["rootRecordGroupIds"] == ["c-new"]


def test_a_path_stamp_keeps_its_stamp_whatever_the_groups() -> None:
    fields = ScopeFields(Stamp.OVERRIDE, acl_scope=("r1", "scope-7"))
    graph = _Graph([_doc("r1")])
    out = _run(resolve_access(graph, ORG, [graph.docs["r1"]], projector=_Projector({"r1": fields}, groups={"r1": ("g2",)})))
    assert out.payloads["r1"]["scopeStamp"] == "override" and not out.legacy


def test_a_record_with_no_point_to_hold_is_skipped() -> None:
    graph = _Graph([_doc("r1")])
    out = _run(resolve_access(graph, ORG, [graph.docs["r1"]], projector=_Projector(skipped={"r1"})))
    assert out.skipped == {"r1"} and "r1" not in out.payloads


def _backfill(graph: _Graph, index: _Index, checkpoints: InMemoryCheckpointStore, **kw: Any) -> RecordIndexBackfill:  # noqa: ANN401
    from app.modules.record_index.catalog import (
        AttributeCatalog,
        AttributeDefinition,
        AttributeType,
    )

    catalog = AttributeCatalog(ORG)
    catalog.add([AttributeDefinition(key="jira-1/c1", label="Points", type=AttributeType.NUMBER,
                                     connector_name="JIRA", connector_id="jira-1")])
    return RecordIndexBackfill(graph, index, checkpoints, catalog=catalog, projector=_Projector(), **kw)  # type: ignore[arg-type]


def test_an_interrupted_backfill_resumes_where_it_stopped_and_writes_each_record_once() -> None:
    graph = _Graph([_doc(f"r{i:02d}") for i in range(7)])
    index, checkpoints = _Index(), InMemoryCheckpointStore()
    job = _backfill(graph, index, checkpoints, page_size=2, max_pages=2)

    first = _run(job.run_connector(ORG, "jira-1"))
    assert first.status is RunStatus.UNFINISHED and first.after == "r03" and set(index.docs) == {"r00", "r01", "r02", "r03"}
    assert checkpoints.saved[(ORG, "jira-1")] == {"after": "r03", "done": False}

    second = _run(job.run_connector(ORG, "jira-1"))
    assert second.status is RunStatus.DONE and set(index.docs) == {f"r{i:02d}" for i in range(7)}
    assert checkpoints.saved[(ORG, "jira-1")]["done"] is True
    assert index.calls == 4  # four pages, none written twice

    third = _run(job.run_connector(ORG, "jira-1"))
    assert third.status is RunStatus.DONE and index.calls == 4


def test_a_write_still_applying_keeps_the_checkpoint_and_the_page_is_written_again() -> None:
    graph = _Graph([_doc(f"r{i}") for i in range(4)])
    index, checkpoints = _Index(pending_calls={2}), InMemoryCheckpointStore()
    job = _backfill(graph, index, checkpoints, page_size=2)

    first = _run(job.run_connector(ORG, "jira-1"))
    assert first.status is RunStatus.WRITE_PENDING
    assert checkpoints.saved[(ORG, "jira-1")] == {"after": "r1", "done": False}
    second = _run(job.run_connector(ORG, "jira-1"))
    assert second.status is RunStatus.DONE and set(index.docs) == {"r0", "r1", "r2", "r3"}


def test_a_restart_whose_first_page_is_still_applying_is_retried_by_the_next_run() -> None:
    graph = _Graph([_doc(f"r{i}") for i in range(4)])
    index, checkpoints = _Index(pending_calls={3}), InMemoryCheckpointStore()
    job = _backfill(graph, index, checkpoints, page_size=2)
    assert _run(job.run_connector(ORG, "jira-1")).status is RunStatus.DONE
    assert checkpoints.saved[(ORG, "jira-1")]["done"] is True

    graph.docs["r0"]["version"] = 3
    restarted = _run(job.run_connector(ORG, "jira-1", restart=True))
    assert restarted.status is RunStatus.WRITE_PENDING
    assert checkpoints.saved[(ORG, "jira-1")] == {"after": None, "done": False}

    retried = _run(job.run_connector(ORG, "jira-1"))
    assert retried.status is RunStatus.DONE and retried.pages == 2
    assert index.docs["r0"].record_version == 3


def test_documents_carry_the_record_version_and_source_attributes() -> None:
    graph = _Graph([_doc("r1")])
    index = _Index()
    _run(_backfill(graph, index, InMemoryCheckpointStore()).run_connector(ORG, "jira-1"))
    doc = index.docs["r1"]
    assert doc.record_version == 2
    assert {"k": "jira-1/c1", "v": 3.0} in doc.attr_num and "status=DONE" in doc.attr_kw


def test_a_deleted_record_loses_its_document_on_a_restart() -> None:
    graph = _Graph([_doc("r1"), _doc("r2")])
    index, checkpoints = _Index(), InMemoryCheckpointStore()
    job = _backfill(graph, index, checkpoints)
    _run(job.run_connector(ORG, "jira-1"))
    graph.deleted.add("r2")
    report = _run(job.run_connector(ORG, "jira-1", restart=True))
    assert set(index.docs) == {"r1"} and report.deleted == 1


def test_a_failed_record_read_deletes_no_document_and_does_not_advance_the_checkpoint() -> None:
    graph = _Graph([_doc("r1"), _doc("r2")])
    index, checkpoints = _Index(), InMemoryCheckpointStore()
    job = _backfill(graph, index, checkpoints)
    _run(job.run_connector(ORG, "jira-1"))
    graph.record_read_fails = True
    with pytest.raises(ConnectionError):
        _run(job.run_connector(ORG, "jira-1", restart=True))
    assert set(index.docs) == {"r1", "r2"}
    assert checkpoints.saved[(ORG, "jira-1")] == {"after": None, "done": False}  # the restart is still to do


def test_without_a_projector_one_is_built_from_the_graphs_stamp_view(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.record_index import access

    built: list[object] = []

    class _Built(_Projector):
        def __init__(self, stamp_graph: object) -> None:
            super().__init__()
            built.append(stamp_graph)

    graph = _Graph([_doc("r1")])
    stamp_view = object()
    graph.permission_stamp_graph = lambda: stamp_view  # type: ignore[attr-defined]
    monkeypatch.setattr(access, "ScopeProjector", _Built)
    out = _run(resolve_access(graph, ORG, [graph.docs["r1"]]))
    assert built == [stamp_view] and out.payloads["r1"]["scopeStamp"] == "container"


def test_a_graph_store_that_cannot_serve_record_query_rows_is_refused_before_any_write() -> None:
    from app.modules.record_index.backfill import BackfillUnavailable

    graph = _Graph([])
    graph.serves = lambda method: method != "get_record_query_rows"  # type: ignore[attr-defined]
    with pytest.raises(BackfillUnavailable, match="does not serve get_record_query_rows"):
        RecordIndexBackfill(graph, _Index(), InMemoryCheckpointStore())  # type: ignore[arg-type]

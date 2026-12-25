"""Access fields (``record_index.access``) and the resumable backfill (``record_index.backfill``)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.modules.record_index.access import resolve_access
from app.modules.record_index.backfill import RecordIndexBackfill, RunStatus
from app.modules.record_index.stores import InMemoryCheckpointStore
from app.services.permissions.projector import Projection
from app.services.permissions.scope_fields import (
    SCOPE_FIELDS_VERSION,
    ScopeFields,
    Stamp,
    current_scope_generation,
)
from app.services.vector_db.record_index import WriteOutcome
from tests.support.in_memory_record_index import InMemoryRecordIndex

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
        self.apps: dict[str, dict[str, Any]] = {"jira-1": {"_key": "jira-1", "scopeProjectionGeneration": 3}}

    async def get_document(self, key: str, collection: str, **_: Any) -> dict[str, Any] | None:  # noqa: ANN401
        assert collection == "apps"
        return dict(self.apps[key]) if key in self.apps else None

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
        self.fences: list[int] = []
        self.scope_writes: list[tuple[dict[str, Any], int | None]] = []
        self.scope_write_pending = False
        #: run inside `upsert` before the documents land (a change, and its whole rewrite, between the second structure read and the insert)
        self.on_upsert: Any = None

    async def ensure_collection(self) -> None:
        self.ensured += 1

    async def upsert(self, documents: list[Any], *, fence: int) -> WriteOutcome:
        self.calls += 1
        self.fences.append(fence)
        if self.on_upsert is not None:
            self.on_upsert()
        if self.calls in self.pending_calls:
            return WriteOutcome(completed=False, status="wait_timeout")
        inserted = frozenset(d.record_id for d in documents if d.record_id not in self.docs)
        for d in documents:
            self.docs[d.record_id] = d
        return WriteOutcome(completed=True, written=len(documents), status="completed", inserted=inserted)

    async def write_scope(self, org_id: str, payloads: dict[str, dict[str, Any]], *, fence: int | None,
                          insert_id: str | None = None, unchanged: Any = None) -> WriteOutcome:  # noqa: ANN401
        self.scope_writes.append((dict(payloads), fence))
        if self.scope_write_pending:
            return WriteOutcome(completed=False, status="wait_timeout")
        for record_id, payload in payloads.items():
            if record_id in self.docs:
                self.docs[record_id].access = {**self.docs[record_id].access, **payload}
        return WriteOutcome(completed=True, written=len(payloads), status="completed")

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


class _CommitsDuringProjection(_Projector):
    """A structural change commits while the page's stamps are computed (between the writer's two reads of the app document)."""

    def __init__(self, graph: _Graph, change: dict[str, Any]) -> None:
        super().__init__()
        self.graph, self.change = graph, change

    async def project(self, org_id: str, app_id: str, record_ids: list[str]) -> dict[str, Projection]:
        self.graph.apps["jira-1"].update(self.change)
        return await super().project(org_id, app_id, record_ids)


def _stamps(index: _Index) -> dict[str, str]:
    """The stamp, or "stale" for the stale marker (no stamp of any version: the sweep stamps it)."""
    return {k: "stale" if d.access["scopeFieldsVersion"] == 0 else d.access["scopeStamp"] for k, d in index.docs.items()}


@pytest.mark.parametrize("change", [{"scopeProjectionGeneration": 4}, {"scopeProjectionUnsafe": 99}, {"scopeProjectionPendingRoots": '{"r0": 4}'}],
                         ids=["generation_moved", "unsafe_mark_written", "root_registered"])
def test_a_page_whose_connector_changed_while_its_stamps_were_computed_is_inserted_stale(change: dict[str, Any]) -> None:
    graph = _Graph([_doc("r0"), _doc("r1")])
    index, checkpoints = _Index(), InMemoryCheckpointStore()
    job = RecordIndexBackfill(graph, index, checkpoints, projector=_CommitsDuringProjection(graph, change))  # type: ignore[arg-type]
    report = _run(job.run_connector(ORG, "jira-1"))
    assert report.status is RunStatus.DONE and _stamps(index) == {"r0": "stale", "r1": "stale"}
    assert report.unsettled == 2 and report.legacy == 0
    assert all(d.access["recordGroupIds"] == ["g1"] for d in index.docs.values())      # the membership is still written


def test_a_page_of_a_connector_with_a_root_pending_is_inserted_stale_and_one_settled_is_trusted() -> None:
    graph = _Graph([_doc("r0")])
    graph.apps["jira-1"]["scopeProjectionPendingRoots"] = '{"r9": 3}'
    index = _Index()
    report = _run(RecordIndexBackfill(graph, index, InMemoryCheckpointStore(), projector=_Projector()).run_connector(ORG, "jira-1"))  # type: ignore[arg-type]
    assert _stamps(index) == {"r0": "stale"} and report.unsettled == 1
    graph.apps["jira-1"].pop("scopeProjectionPendingRoots")
    index = _Index()
    report = _run(RecordIndexBackfill(graph, index, InMemoryCheckpointStore(), projector=_Projector(), now=lambda: 1234).run_connector(ORG, "jira-1"))  # type: ignore[arg-type]
    assert _stamps(index) == {"r0": "container"} and report.unsettled == 0 and index.fences == [1234]


@pytest.mark.parametrize("app", [{"_key": "jira-1", "scopeProjectionGeneration": "x"},
                                 {"_key": "jira-1", "scopeProjectionGeneration": 3, "scopeProjectionPendingRoots": "{not json"},
                                 {"_key": "jira-1", "scopeProjectionGeneration": 3, "scopeProjectionUnsafe": "x"}],
                         ids=["generation_unreadable", "pending_unreadable", "unsafe_mark_unreadable"])
def test_an_app_document_that_cannot_say_what_changed_gives_the_stale_marker_never_a_trusted_stamp(app: dict[str, Any]) -> None:
    graph = _Graph([_doc("r0")])
    graph.apps["jira-1"] = app
    index = _Index()
    _run(RecordIndexBackfill(graph, index, InMemoryCheckpointStore(), projector=_Projector()).run_connector(ORG, "jira-1"))  # type: ignore[arg-type]
    assert _stamps(index) == {"r0": "stale"}


@pytest.mark.parametrize("change", [{"scopeProjectionGeneration": 4}, {"scopeProjectionUnsafe": 99}, {"scopeProjectionPendingRoots": '{"r0": 4}'},
                                    {"scopeProjectionGeneration": "x"}],
                         ids=["generation_moved", "unsafe_mark_written", "root_registered", "generation_unreadable"])
def test_a_change_that_commits_after_the_second_structure_read_and_before_the_insert_leaves_the_page_stale(change: dict[str, Any]) -> None:
    """Both structure reads agree, then a change commits (and its rewrite, which finds no document yet, finishes) before the insert lands:
    the inserted stamps were computed before the change and nothing else will redo them, so the page ends on the stale marker."""
    graph = _Graph([_doc("r0"), _doc("r1")])
    index, checkpoints = _Index(), InMemoryCheckpointStore()
    index.on_upsert = lambda: graph.apps["jira-1"].update(change)
    report = _run(RecordIndexBackfill(graph, index, checkpoints, projector=_Projector()).run_connector(ORG, "jira-1"))  # type: ignore[arg-type]
    assert report.status is RunStatus.DONE and _stamps(index) == {"r0": "stale", "r1": "stale"}
    assert report.unsettled == 2
    assert index.scope_writes == []      # the stamps are never settled


def test_a_settle_still_applying_leaves_the_documents_on_the_marker_and_the_page_moves_on() -> None:
    graph = _Graph([_doc("r0")])
    index, checkpoints = _Index(), InMemoryCheckpointStore()
    index.scope_write_pending = True
    report = _run(RecordIndexBackfill(graph, index, checkpoints, projector=_Projector()).run_connector(ORG, "jira-1"))  # type: ignore[arg-type]
    assert report.status is RunStatus.DONE and report.unsettled == 1 and _stamps(index) == {"r0": "stale"}
    assert _run(checkpoints.load(ORG, "jira-1"))["done"] is True      # a retry would leave the scope part of a document already there alone


def test_a_page_the_structure_held_still_through_the_insert_settles_its_stamps_just_above_the_inserts_fence() -> None:
    graph = _Graph([_doc("r0")])
    index = _Index()
    report = _run(RecordIndexBackfill(graph, index, InMemoryCheckpointStore(), projector=_Projector(), now=lambda: 1234)  # type: ignore[arg-type]
                  .run_connector(ORG, "jira-1"))
    assert _stamps(index) == {"r0": "container"} and report.unsettled == 0
    assert index.fences == [1234] and [(sorted(p), fence) for p, fence in index.scope_writes] == [(["r0"], 1235)]


class _MovingProjector(_Projector):
    """Stamps from the structure generation the graph is at: `container` at 3, an override from 4 on (the change moved the records)."""

    def __init__(self, graph: _Graph) -> None:
        super().__init__()
        self.graph = graph

    async def project(self, org_id: str, app_id: str, record_ids: list[str]) -> dict[str, Projection]:
        self.fields = {r: ScopeFields(Stamp.OVERRIDE, acl_scope=(r, "moved")) for r in record_ids} \
            if self.graph.apps["jira-1"]["scopeProjectionGeneration"] > 3 else {}
        return await super().project(org_id, app_id, record_ids)


class _FlakyIndex(InMemoryRecordIndex):
    """`write_scope` accepts and does not finish while ``stuck`` (a wait timeout); ``after_upsert`` runs once the insert has landed."""

    def __init__(self) -> None:
        super().__init__()
        self.stuck = False
        self.after_upsert: Any = None

    async def upsert(self, documents: Any, *, fence: int) -> WriteOutcome:  # noqa: ANN401
        outcome = await super().upsert(documents, fence=fence)
        if self.after_upsert is not None:
            hook, self.after_upsert = self.after_upsert, None
            await hook(fence)
        return outcome

    async def write_scope(self, org_id: str, payloads: Any, *, fence: int | None,  # noqa: ANN401
                          insert_id: str | None = None, unchanged: Any = None) -> WriteOutcome:  # noqa: ANN401
        if self.stuck:
            return WriteOutcome(completed=False, status="wait_timeout")
        return await super().write_scope(org_id, payloads, fence=fence, insert_id=insert_id, unchanged=unchanged)


def _stored(index: InMemoryRecordIndex, record_id: str) -> str:
    held = index.docs[(ORG, record_id)]
    return "stale" if held["scopeFieldsVersion"] == 0 else f"{held['scopeStamp']}:{','.join(sorted(held['aclScope']))}"


def test_a_page_interrupted_after_a_change_landed_under_its_insert_is_never_retried_into_the_old_stamp() -> None:
    """A change commits after the second structure read and its rewrite finishes before the insert, so the insert holds a stamp from before
    it; the run stops before that is undone. The retry finds the document there (its scope part is left alone) and every structure read
    agrees: the document must still be on the marker, for the sweep to redo, and not on the stamp from before the change."""
    graph = _Graph([_doc("r0")])
    index, checkpoints = _FlakyIndex(), InMemoryCheckpointStore()

    async def change(_fence: int) -> None:
        graph.apps["jira-1"]["scopeProjectionGeneration"] = 4
        index.stuck = True

    index.after_upsert = change
    job = RecordIndexBackfill(graph, index, checkpoints, projector=_MovingProjector(graph))  # type: ignore[arg-type]
    _run(job.run_connector(ORG, "jira-1"))
    index.stuck = False
    retry = _run(job.run_connector(ORG, "jira-1"))
    assert retry.status is RunStatus.DONE
    assert _stored(index, "r0") == "stale"
    assert _run(index.unstamped_ids(ORG, "jira-1", version=SCOPE_FIELDS_VERSION, generation=current_scope_generation(), limit=10)) == ["r0"]


def test_a_stamp_a_scope_job_wrote_after_the_insert_is_kept_by_the_backfill() -> None:
    """A change commits once the insert has landed and its rewrite finds the document and stamps it exactly, from a later read: the
    backfill's third structure read sees the change, and must leave that stamp as the rewrite wrote it."""
    graph = _Graph([_doc("r0")])
    index = _FlakyIndex()

    async def change_and_rewrite(fence: int) -> None:
        graph.apps["jira-1"]["scopeProjectionGeneration"] = 4
        exact = ScopeFields(Stamp.OVERRIDE, acl_scope=("r0", "moved")).to_payload()
        assert (await index.write_scope(ORG, {"r0": exact}, fence=fence + 1_000)).completed

    index.after_upsert = change_and_rewrite
    report = _run(RecordIndexBackfill(graph, index, InMemoryCheckpointStore(), projector=_MovingProjector(graph))  # type: ignore[arg-type]
                  .run_connector(ORG, "jira-1"))
    assert report.status is RunStatus.DONE
    assert _stored(index, "r0") == "override:moved,r0"


def test_a_settle_never_lands_on_a_document_a_scope_job_stamped_between_the_third_read_and_it() -> None:
    graph = _Graph([_doc("r0")])
    index = _FlakyIndex()
    exact = ScopeFields(Stamp.OVERRIDE, acl_scope=("r0", "later")).to_payload()
    real_write = index.write_scope

    async def rewrite_first(org_id: str, payloads: Any, *, fence: int | None, insert_id: str | None = None) -> WriteOutcome:  # noqa: ANN401
        index.write_scope = real_write
        assert (await real_write(ORG, {"r0": exact}, fence=fence)).completed      # a read after the insert's fence: the same or later
        return await real_write(org_id, payloads, fence=fence, insert_id=insert_id)

    index.write_scope = rewrite_first
    _run(RecordIndexBackfill(graph, index, InMemoryCheckpointStore(), projector=_Projector()).run_connector(ORG, "jira-1"))  # type: ignore[arg-type]
    assert _stored(index, "r0") == "override:later,r0"


def _unstamped(index: InMemoryRecordIndex) -> list[str]:
    return _run(index.unstamped_ids(ORG, "jira-1", version=SCOPE_FIELDS_VERSION, generation=current_scope_generation(), limit=10))


def test_a_record_whose_access_could_not_be_read_is_left_for_the_sweep_not_settled_as_refused() -> None:
    """A failed permission read is no decision: settled as a refusal at the current version, no sweep would read it again and a rerun
    writes attributes alone, so the record would stay hidden after the graph recovered."""
    graph = _Graph([_doc("r0")])
    index = _FlakyIndex()
    report = _run(RecordIndexBackfill(graph, index, InMemoryCheckpointStore(), projector=_Projector(fail=True))  # type: ignore[arg-type]
                  .run_connector(ORG, "jira-1"))
    assert report.status is RunStatus.DONE and report.legacy == 1
    assert _stored(index, "r0") == "stale" and _unstamped(index) == ["r0"]


def test_a_record_the_stamp_rules_refuse_is_settled_as_a_decision() -> None:
    graph = _Graph([_doc("r0")])
    index = _FlakyIndex()
    _run(RecordIndexBackfill(graph, index, InMemoryCheckpointStore(), projector=_Projector(refused={"r0"}))  # type: ignore[arg-type]
         .run_connector(ORG, "jira-1"))
    assert index.docs[(ORG, "r0")]["scopeStamp"] == "legacy" and _unstamped(index) == []


def test_a_settle_never_lands_on_another_writers_insert_that_replaced_this_one() -> None:
    """Another page deletes the document once it is inserted and a delayed one inserts it again, from an older read at a lower fence: the
    settle's fence admits that document, but it is not this call's insert, and its scope part is not what this page read."""
    graph = _Graph([_doc("r0")])
    index = _FlakyIndex()
    inserted: list[Any] = []
    real_upsert = index.upsert

    async def capture(documents: Any, *, fence: int) -> WriteOutcome:  # noqa: ANN401
        inserted.extend(documents)
        return await real_upsert(documents, fence=fence)

    async def replace_it(fence: int) -> None:
        assert (await index.delete(ORG, ["r0"])).completed
        assert (await InMemoryRecordIndex.upsert(index, inserted, fence=fence - 100)).inserted == {"r0"}

    index.upsert = capture  # type: ignore[method-assign]
    index.after_upsert = replace_it
    report = _run(RecordIndexBackfill(graph, index, InMemoryCheckpointStore(), projector=_Projector())  # type: ignore[arg-type]
                  .run_connector(ORG, "jira-1"))
    assert report.status is RunStatus.DONE
    assert _stored(index, "r0") == "stale"


def test_a_third_structure_read_that_fails_after_the_insert_leaves_the_documents_on_the_marker_through_the_retry() -> None:
    graph = _Graph([_doc("r0")])
    index, checkpoints = _FlakyIndex(), InMemoryCheckpointStore()
    reads, real = [], graph.get_document

    async def third_fails(key: str, collection: str, **kw: Any) -> dict[str, Any] | None:  # noqa: ANN401
        reads.append(key)
        if len(reads) == 3:
            raise ConnectionError("lost")
        return await real(key, collection, **kw)

    graph.get_document = third_fails  # type: ignore[method-assign]
    job = RecordIndexBackfill(graph, index, checkpoints, projector=_Projector())  # type: ignore[arg-type]
    with pytest.raises(ConnectionError):
        _run(job.run_connector(ORG, "jira-1"))
    assert _stored(index, "r0") == "stale" and _run(checkpoints.load(ORG, "jira-1")) == {}
    assert _run(job.run_connector(ORG, "jira-1")).status is RunStatus.DONE
    assert _stored(index, "r0") == "stale"      # the retry finds the document there and leaves its scope part to the sweep

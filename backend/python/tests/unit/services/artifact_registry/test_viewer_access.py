"""`ArtifactViewerAccess` (SS0): a reader who does not own an artifact sees it only
while one of its versions is known to be made from records that are all readable by them."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from app.models.entities import RecordType
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.viewer_access import (
    ArtifactViewerAccess,
    artifact_viewer_access,
    is_artifact_record,
)
from app.services.graph_db.interface.record_access import RECORD_ACCESS_METHODS
from tests.support.record_access import InMemoryRecordAccess

from .fakes import stored_provenance

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

VIEWER = Actor(org_id="org-1", user_id="u-viewer")
OWNER = Actor(org_id="org-1", user_id="u-owner")


class Graph:
    """`sources`: what the one version of each artifact is known to be made from; an artifact it leaves out is as those
    from before that was recorded."""

    def __init__(self, sources: Mapping[str, Collection[str] | None] | None = None, *, fail: bool = False) -> None:
        self.fail = fail
        self.sources = dict(sources or {})
        self.artifacts_read: list[list[str]] = []
        self.records: dict[str, Any] = {
            "art-1": SimpleNamespace(id="art-1", org_id="org-1", record_type=RecordType.ARTIFACT),
            "art-2": SimpleNamespace(id="art-2", org_id="org-1", record_type=RecordType.ARTIFACT),
            "art-other-org": SimpleNamespace(id="art-other-org", org_id="org-2", record_type=RecordType.ARTIFACT),
            "kb-open": SimpleNamespace(id="kb-open", org_id="org-1", record_type=RecordType.FILE),
            "kb-closed": SimpleNamespace(id="kb-closed", org_id="org-1", record_type=RecordType.FILE),
        }
        self.acl = {("u-viewer", "kb-open")}
        self.edges = {("key-u-owner", "art-1"): "OWNER", ("key-u-viewer", "art-1"): "READER"}
        self.asked_about: list[tuple[str, str, str]] = []

    @property
    def acl_checks(self) -> list[str]:
        return [rid for _, _, rid in self.asked_about]

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        # Callers seed `records` and `acl` after construction (test_source_ledger), so each read sees the world as it is now.
        if name not in RECORD_ACCESS_METHODS:
            raise AttributeError(name)
        access = InMemoryRecordAccess(asked_about=self.asked_about)
        for rid, record in self.records.items():
            access.record(rid, record.org_id)
        for user_id, rid in self.acl:
            if user_id not in access.users:
                access.user(user_id, self.records[rid].org_id, key=f"key-{user_id}")
            access.grant(rid, user=user_id)
        return getattr(access, name)

    async def get_typed_records_batch(self, record_ids: list[str], *, raise_on_error: bool = False) -> dict[str, Any]:
        if self.fail:
            # As on the stores: a failed read answers with nothing unless it is asked to raise.
            if raise_on_error:
                raise ConnectionError("graph down")
            return {}
        return {rid: self.records[rid] for rid in record_ids if rid in self.records}

    async def get_user_by_user_id(
        self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None,
    ) -> dict[str, str] | None:
        # Every user here is org-1's; a lookup bound to another org finds none.
        return {"_key": f"key-{user_id}"} if org_id in (None, "org-1") else None

    async def get_edge(self, *, from_id: str, to_id: str, **_: object) -> dict[str, str] | None:
        role = self.edges.get((from_id, to_id))
        return {"role": role} if role else None

    async def get_nodes_by_field_in(self, _collection: str, _field: str, ids: list[str], **_: object) -> list[dict]:
        self.artifacts_read.append(list(ids))
        return [
            {"id": aid, "provenance": stored_provenance(None if made is None else sorted(made))}
            for aid, made in self.sources.items() if aid in ids
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("sources", [{}, {"art-1": None}], ids=["nothing-recorded", "recorded-as-unknown"])
async def test_unknown_provenance_is_unresolved_without_any_acl_check(sources: dict[str, None]) -> None:
    """AV-1."""
    graph = Graph(sources)
    assert await ArtifactViewerAccess(graph).decide(VIEWER, ["art-1"]) == {"art-1": "unresolved"}
    assert graph.acl_checks == []


@pytest.mark.asyncio
async def test_known_provenance_readable_denied_and_empty() -> None:
    """AV-2, AV-3, AV-4: one batch for every source."""
    graph = Graph({"art-1": ["kb-open"], "art-2": ["kb-open", "kb-closed"]})
    access = ArtifactViewerAccess(graph)

    assert await access.decide(VIEWER, ["art-1", "art-2"]) == {"art-1": "readable", "art-2": "denied"}
    assert sorted(graph.acl_checks) == ["kb-closed", "kb-open"]

    assert await ArtifactViewerAccess(Graph({"art-1": []})).decide(VIEWER, ["art-1"]) == {"art-1": "readable"}


@pytest.mark.asyncio
async def test_missing_other_org_and_non_artifact_ids_are_unresolved() -> None:
    """AV-5: a record that is not an artifact is not decided as one."""
    graph = Graph({"art-other-org": [], "kb-open": []})

    decided = await ArtifactViewerAccess(graph).decide(VIEWER, ["nope", "art-other-org", "kb-open", "", "nope"])

    assert decided == {"nope": "unresolved", "art-other-org": "unresolved", "kb-open": "unresolved"}
    assert graph.artifacts_read == []


@pytest.mark.asyncio
async def test_graph_failure_propagates() -> None:
    """AV-6."""
    with pytest.raises(ConnectionError):
        await ArtifactViewerAccess(Graph(fail=True)).decide(VIEWER, ["art-1"])


@pytest.mark.asyncio
async def test_the_log_line_counts_and_names_no_artifact(caplog: pytest.LogCaptureFixture) -> None:
    """AV-7."""
    caplog.set_level(logging.INFO, logger="app.services.artifact_registry.viewer_access")
    _ = await artifact_viewer_access(Graph()).decide(VIEWER, ["art-1", "art-2"])
    line = next(r.getMessage() for r in caplog.records if "artifacts.viewer_access_checked" in r.getMessage())
    assert "requested=2" in line and "unresolved=2" in line
    assert "art-1" not in line


def test_is_artifact_record_reads_typed_and_raw_records() -> None:
    assert is_artifact_record(SimpleNamespace(record_type=RecordType.ARTIFACT))
    assert is_artifact_record({"recordType": "ARTIFACT"})
    assert not is_artifact_record(SimpleNamespace(record_type=RecordType.FILE))
    assert not is_artifact_record({})


@pytest.mark.asyncio
async def test_decide_shows_the_owner_their_own_artifact_when_its_provenance_is_unknown() -> None:
    """The batch check a conversation read makes (`/records/access`) answers as the file's own routes: the artifact's
    owner (whoever asked the run that made it) sees one nothing is recorded of, even in a chat someone else owns, and
    one made from a record they can't open is closed to them as to anyone. A READER edge alone shows nothing."""
    graph = Graph()
    graph.edges[("key-u-owner", "art-2")] = "OWNER"
    unknown = artifact_viewer_access(graph)

    assert await unknown.decide(OWNER, ["art-1", "art-2", "art-other-org"]) == {
        "art-1": "readable",
        "art-2": "readable",
        "art-other-org": "unresolved",
    }
    assert await unknown.decide(VIEWER, ["art-1", "art-2"]) == {"art-1": "unresolved", "art-2": "unresolved"}

    closed = Graph({"art-1": ["kb-closed"]})
    assert await ArtifactViewerAccess(closed).decide(OWNER, ["art-1"]) == {"art-1": "denied"}
    closed.acl.add(("u-owner", "kb-closed"))
    assert await ArtifactViewerAccess(closed).decide(OWNER, ["art-1"]) == {"art-1": "readable"}
    assert await ArtifactViewerAccess(closed).decide(VIEWER, ["art-1"]) == {"art-1": "denied"}

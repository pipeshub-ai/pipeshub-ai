"""A publication discloses only what its creator may read now: never more than the creator could open, a narrowing
made after it applies, and a creator who is gone (or of another org) discloses nothing."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.harness.knowledge.directory import PublicationStoreError
from app.harness.knowledge.service import Container, KnowledgePublications
from app.services.graph_db.common.record_visibility import INDEXED_REVISION
from harness_core.knowledge.memory import InMemoryPublicationDirectory
from harness_core.knowledge.publications import Audience, Principal, PublicationDraft
from tests.support.record_access import InMemoryRecordAccess

ORG = "org-1"
NOW = 1_800_000_000_000
KB = "apps/kb-1"
RECORDS = ("r1", "r2", "r3")


async def _published(graph: InMemoryRecordAccess, creator: str) -> KnowledgePublications:
    """The real service over ``graph``; its container ``KB`` holds ``RECORDS``, published in full to ``reader``."""
    service = KnowledgePublications(graph, None, directory=InMemoryPublicationDirectory(), now_ms=lambda: NOW)  # type: ignore[arg-type]

    async def enabled() -> bool:
        return True

    async def principal(user_id: str | None, org_id: str) -> Principal | None:
        return Principal(org_id=org_id, user_id=user_id) if user_id else None

    async def container(org_id: str, qualified: str) -> Container | None:
        return Container(qualified, "apps", "kb-1", "kb-1") if qualified == KB else None

    async def container_records(org_id: str, found: Container, cap: int) -> dict[str, str]:
        return {f"v-{rid}": rid for rid in RECORDS}

    service.enabled = enabled  # type: ignore[method-assign]
    service.principal = principal  # type: ignore[method-assign]
    service.container = container  # type: ignore[method-assign]
    service.container_records = container_records  # type: ignore[method-assign]
    draft = PublicationDraft(ORG, KB, Audience(user_ids=frozenset({"reader"})), "full", creator)
    await service.directory.create(draft, publication_id="p1", now_ms=NOW - 10)
    return service


def _graph() -> InMemoryRecordAccess:
    graph = InMemoryRecordAccess().user("reader", ORG)
    for rid in RECORDS:
        graph.record(rid, ORG)
    return graph


async def _seen(service: KnowledgePublications) -> tuple[dict[str, str], set[str], set[tuple[str, str]]]:
    reader = Principal(org_id=ORG, user_id="reader")
    decisions = await service.read_decisions("reader", ORG, list(RECORDS), own=set())
    published = set(await service.published_map(reader))
    cited = await service.readable_through(reader, [(rid, "p1") for rid in RECORDS])
    return {rid: str(d) for rid, d in decisions.items()}, published, cited


async def test_a_publication_discloses_only_what_its_creator_may_read() -> None:
    service = await _published(_graph().readable("owner", ORG, "r1", "r2"), "owner")
    decisions, published, cited = await _seen(service)
    assert decisions == {"r1": "published_full", "r2": "published_full", "r3": "denied"}
    assert published == {"v-r1", "v-r2"}
    assert cited == {("r1", "p1"), ("r2", "p1")}


async def test_a_creator_who_may_read_nothing_discloses_nothing() -> None:
    service = await _published(_graph().user("owner", ORG), "owner")
    decisions, published, cited = await _seen(service)
    assert set(decisions.values()) == {"denied"} and published == set() and cited == set()


async def test_a_creator_of_another_org_discloses_nothing() -> None:
    graph = _graph().user("owner", "org-2")
    graph.readable("owner", "org-2", *RECORDS)
    service = await _published(graph, "owner")
    decisions, published, cited = await _seen(service)
    assert set(decisions.values()) == {"denied"} and published == set() and cited == set()


async def test_a_linked_collection_is_a_container_of_the_org_its_own_record_names() -> None:
    for own_org, there in ((ORG, True), (None, True), ("", True), ("org-2", False)):
        graph = AsyncMock()
        graph.get_document.return_value = {"_key": "kb-1", "orgId": own_org}
        graph.get_edge.return_value = {"_from": f"organizations/{ORG}", "_to": KB}
        service = KnowledgePublications(graph, None, directory=InMemoryPublicationDirectory())
        assert (await service.container(ORG, KB) is not None) is there, own_org


async def test_a_creator_who_could_not_be_read_is_not_one_who_is_gone() -> None:
    graph = _graph().readable("owner", ORG, "r1")
    service = await _published(graph, "owner")
    graph.get_user_by_user_id = AsyncMock(side_effect=ConnectionError("graph unavailable"))  # type: ignore[method-assign]
    with pytest.raises(PublicationStoreError):
        await service.read_decisions("reader", ORG, ["r1"], own=set())
    assert await service.read_decisions("reader", ORG, ["r1", "r2"], own={"r2"}) == {"r2": "own"}


async def test_a_pushed_item_is_searched_under_the_copy_its_checked_revision_names() -> None:
    """Its new copy lands between the listing of the container and the check of the stored revision."""
    row = {
        "id": "r1", "connectorName": "Custom Source", "externalRevisionId": "2", INDEXED_REVISION: "2", "virtualRecordId": "v-new",
    }

    async def rows(_collection: str, _field: str, ids: list[str], *, return_fields: list[str], **_kw: object) -> list[dict]:
        return [{name: row[name] for name in return_fields}] if "r1" in ids else []

    graph = AsyncMock()
    graph.get_document.return_value = {"_key": "app-1", "type": "Custom Source"}
    graph.get_nodes_by_field_in.side_effect = rows
    service = KnowledgePublications(graph, None, directory=InMemoryPublicationDirectory())
    assert await service._current(Container("apps/app-1", "apps", "app-1", "app-1"), {"v-old": "r1"}) == {"v-new": "r1"}

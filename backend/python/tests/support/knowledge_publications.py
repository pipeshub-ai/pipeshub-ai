"""The real ``KnowledgePublications`` over an in-memory directory, with its graph reads (principal, container,
container records) answered from a table and counted. For tests of what reads a publication decides."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.harness.knowledge.service import Container, KnowledgePublications
from harness_core.knowledge.memory import InMemoryPublicationDirectory
from harness_core.knowledge.publications import Audience, Principal, PublicationDraft

if TYPE_CHECKING:
    from harness_core.knowledge.publications import PublicationMode

ORG = "org-1"
NOW = 1_800_000_000_000


@dataclass
class Reads:
    principals: int = 0
    listings: dict[str, int] = field(default_factory=dict[str, int])


def publications_over(
    graph: object, containers: dict[str, set[str]], reads: Reads | None = None, *, now_ms: int = NOW
) -> KnowledgePublications:
    """``containers``: qualified container id → the record ids it holds (virtual id ``v-<id>``)."""
    counted = reads or Reads()
    service = KnowledgePublications(graph, None, directory=InMemoryPublicationDirectory(), now_ms=lambda: now_ms)  # type: ignore[arg-type]

    async def enabled(*, raise_on_error: bool = False) -> bool:
        return True

    async def principal(user_id: str | None, org_id: str) -> Principal | None:
        counted.principals += 1
        return Principal(org_id=org_id, user_id=user_id) if user_id else None

    async def container(org_id: str, qualified: str) -> Container | None:
        collection, key = qualified.split("/", 1)
        return Container(qualified, collection, key, key) if qualified in containers else None

    async def container_records(org_id: str, found: Container, cap: int) -> dict[str, str]:
        counted.listings[found.id] = counted.listings.get(found.id, 0) + 1
        return {f"v-{rid}": rid for rid in containers[found.id]}

    async def published_records(org_id: str, publication: object, found: Container, cap: int) -> dict[str, str]:
        # These tests are about what a publication decides; its creator reads the whole container here.
        return await service.container_records(org_id, found, cap)

    service.enabled = enabled  # type: ignore[method-assign]
    service.principal = principal  # type: ignore[method-assign]
    service.container = container  # type: ignore[method-assign]
    service.container_records = container_records  # type: ignore[method-assign]
    service.published_records = published_records  # type: ignore[method-assign]
    return service


async def publish(
    service: KnowledgePublications,
    container: str,
    users: set[str],
    mode: PublicationMode,
    *,
    pid: str,
    expires: int | None = None,
    now_ms: int = NOW,
) -> None:
    draft = PublicationDraft(ORG, container, Audience(user_ids=frozenset(users)), mode, "owner", expires)
    _ = await service.directory.create(draft, publication_id=pid, now_ms=now_ms - 10)


#: Every read ``disclosed`` makes, by the container it is made for ("group": a record group, "kb": a knowledge base).
DISCLOSED_READS: dict[str, tuple[str, ...]] = {
    "group": ("setting", "user:reader", "teams", "publications", "publication", "container", "group_records",
              "virtual_ids", "user:owner", "access"),
    "kb": ("org_app", "app_records"),
}


class FailingReads:
    """A graph and its settings with one record, "shared", published to the reader's team; ``failing`` names the one
    read that fails. As on the real stores, a failed read answers "nothing there" unless the caller asks it to raise."""

    def __init__(self, container: str = "group", failing: str | None = None, *, reader: str = "viewer") -> None:
        self.failing = failing
        self.reader = reader
        self.config_service = self
        qualified = {"group": "recordGroups/rg-1", "kb": "apps/kb-1"}[container]
        self.publication = {
            "id": "p1", "orgId": ORG, "containerId": qualified, "audienceUserIds": [], "audienceTeamIds": ["t1"],
            "audienceOrg": False, "mode": "answer_only", "createdBy": "owner", "createdAtTimestamp": NOW - 10,
        }

    def _read(self, name: str, found: Any, nothing: Any, *, raises: bool) -> Any:  # noqa: ANN401 - each read's answer
        if name != self.failing:
            return found
        if raises:
            raise ConnectionError(f"{name} unreachable")
        return nothing

    async def get_config(
        self, _key: str, default: object = None, *, raise_on_error: bool = False, **_: object,
    ) -> object:
        return self._read(
            "setting", {"featureFlags": {"ENABLE_KNOWLEDGE_PUBLICATIONS": True}}, default, raises=raise_on_error,
        )

    async def get_user_by_user_id(
        self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None,
    ) -> dict[str, str] | None:
        found = {"id": f"key-{user_id}", "orgId": ORG} if org_id == ORG and user_id in (self.reader, "owner") else None
        name = "user:reader" if user_id == self.reader else f"user:{user_id}"
        return self._read(name, found, None, raises=raise_on_error)

    async def get_user_teams(
        self, user_key: str, *, page: int = 1, limit: int = 100, raise_on_error: bool = False,
    ) -> tuple[list[dict[str, str]], int]:
        teams = [{"id": "t1"}] if user_key == f"key-{self.reader}" else []
        return self._read("teams", (teams, len(teams)), ([], 0), raises=raise_on_error)

    async def get_nodes_by_filters(
        self, _collection: str, _filters: dict[str, Any], *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        return self._read("publications", [self.publication], [], raises=raise_on_error)

    async def get_document(
        self, key: str, _collection: str, *, raise_on_error: bool = False,
    ) -> dict[str, Any] | None:
        if key == "p1":
            return self._read("publication", self.publication, None, raises=raise_on_error)
        found = {"id": key, "orgId": ORG, "connectorId": "conn-1"}
        return self._read("container", found, None, raises=raise_on_error)

    async def get_edge(self, *_: str, raise_on_error: bool = False) -> dict[str, str] | None:
        return self._read("org_app", {"_id": "e1"}, None, raises=raise_on_error)

    async def get_documents_paginated(self, *_: object, raise_on_error: bool = False, **__: object) -> list[dict[str, str]]:
        return self._read("app_records", [{"id": "shared", "virtualRecordId": "v1"}], [], raises=raise_on_error)

    async def get_records_by_record_group(
        self, *_: object, raise_on_error: bool = False, **__: object,
    ) -> list[SimpleNamespace]:
        return self._read("group_records", [SimpleNamespace(id="shared")], [], raises=raise_on_error)

    async def get_virtual_record_ids_for_record_ids(
        self, _record_ids: list[str], *, raise_on_error: bool = False,
    ) -> dict[str, str]:
        return self._read("virtual_ids", {"shared": "v1"}, {}, raises=raise_on_error)

    async def check_access(self, _key: str, _org: str, *, node_ids: list[str]) -> SimpleNamespace:
        # The one access check always raises when it can't answer.
        return self._read("access", SimpleNamespace(node_ids=set(node_ids)), None, raises=True)

    def publications(self) -> KnowledgePublications:
        """The real service over these reads, its directory included."""
        return KnowledgePublications(self, self, now_ms=lambda: NOW)  # type: ignore[arg-type]


__all__ = ["DISCLOSED_READS", "NOW", "ORG", "FailingReads", "Reads", "publications_over", "publish"]

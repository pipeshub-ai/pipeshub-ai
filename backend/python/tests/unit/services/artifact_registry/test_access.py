"""Tests for `app.services.artifact_registry.access.AccessPolicy` — the one
place every registry operation checks authorization."""

from __future__ import annotations

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.authz.chat_content_access import NoChatContentAccess
from app.services.artifact_registry.access import (
    AccessDeniedError,
    AccessPolicy,
    ArtifactNotFoundError,
    of_actors_org,
    reader_edge,
)
from app.services.artifact_registry.models import Actor
from tests.support.shared_chats import SharedChats

from .fakes import FakeGraphProvider, stored_provenance

ORG = "org-1"
USER = "user-1"


def _seed_record(graph: FakeGraphProvider, artifact_id: str, *, org_id: str = ORG) -> None:
    graph.nodes["records"][artifact_id] = {"_key": artifact_id, "orgId": org_id, "recordName": "report.pdf"}


def _seed_chat_grant(graph: FakeGraphProvider) -> None:
    """The edge a shared chat leaves its reader on the owner's artifact."""
    graph.add_user("owner-1", key="ukey-owner")
    graph.edges["permission"] += [
        {"from_id": "ukey-owner", "from_collection": "users", "to_id": "art-1", "role": "OWNER"},
        reader_edge("ukey-1", "art-1", direct=False, chat=True, now=1),
    ]


class TestResolveUserKey:
    async def test_resolves_key_from_user_doc(self) -> None:
        graph = FakeGraphProvider()
        graph.add_user(USER, key="ukey-1")
        policy = AccessPolicy(graph)
        assert await policy.resolve_user_key(Actor(org_id=ORG, user_id=USER)) == "ukey-1"

    async def test_raises_not_found_for_unknown_user(self) -> None:
        graph = FakeGraphProvider()
        policy = AccessPolicy(graph)
        with pytest.raises(ArtifactNotFoundError):
            await policy.resolve_user_key(Actor(org_id=ORG, user_id="ghost"))


class TestAuthorizeReadWrite:
    async def test_authorizes_owner_with_permission_edge(self) -> None:
        graph = FakeGraphProvider()
        graph.add_user(USER, key="ukey-1")
        _seed_record(graph, "art-1")
        graph.edges["permission"].append({"from_id": "ukey-1", "to_id": "art-1", "role": "OWNER"})
        policy = AccessPolicy(graph)
        actor = Actor(org_id=ORG, user_id=USER)

        record = await policy.authorize_read(actor, "art-1")
        assert record["_key"] == "art-1"
        record2 = await policy.authorize_write(actor, "art-1")
        assert record2 == record

    async def test_reader_edge_authorizes_read_but_not_write(self, monkeypatch) -> None:
        """A READER edge from a shared conversation must not let the viewer
        version or promote the owner's artifact."""
        graph = FakeGraphProvider()
        graph.add_user(USER, key="ukey-1")
        _seed_record(graph, "art-1")
        _seed_chat_grant(graph)
        graph.nodes["artifacts"]["art-1"] = {"provenance": stored_provenance([])}
        policy = AccessPolicy(graph, NoChatContentAccess())
        actor = Actor(org_id=ORG, user_id=USER)
        SharedChats(monkeypatch).opens = {(ORG, USER, "art-1")}

        assert (await policy.authorize_read(actor, "art-1"))["_key"] == "art-1"
        with pytest.raises(AccessDeniedError) as refused:
            await policy.authorize_write(actor, "art-1")
        assert not isinstance(refused.value, ArtifactNotFoundError)

        graph.nodes["artifacts"]["art-1"] = {"provenance": stored_provenance(None)}
        with pytest.raises(ArtifactNotFoundError):
            await policy.authorize_write(actor, "art-1")

    async def test_a_chats_grant_reads_nothing_once_the_chat_is_closed_to_them(self, monkeypatch) -> None:
        graph = FakeGraphProvider()
        graph.add_user(USER, key="ukey-1")
        _seed_record(graph, "art-1")
        _seed_chat_grant(graph)
        policy = AccessPolicy(graph, NoChatContentAccess())
        actor = Actor(org_id=ORG, user_id=USER)
        chats = SharedChats(monkeypatch)
        chats.opens = {("other-org", USER, "art-1")}  # another organization's chat opens nothing here

        for read in (policy.authorize_read, policy.authorize_version, policy.readable_versions):
            with pytest.raises(AccessDeniedError):
                await read(actor, "art-1")

        chats.undecided = {"art-1"}  # in more chats than are looked through: no "yes", and no "no" either
        for read in (policy.authorize_read, policy.authorize_version, policy.readable_versions):
            with pytest.raises(PermissionVerificationUnavailableError):
                await read(actor, "art-1")

        chats.failure = ConnectionError("refused")
        for read in (policy.authorize_read, policy.authorize_version, policy.readable_versions):
            with pytest.raises(PermissionVerificationUnavailableError):
                await read(actor, "art-1")

    async def test_a_direct_share_needs_no_chat(self, monkeypatch) -> None:
        graph = FakeGraphProvider()
        graph.add_user(USER, key="ukey-1")
        _seed_record(graph, "art-1")
        graph.edges["permission"].append(reader_edge("ukey-1", "art-1", direct=True, chat=True, now=1))
        graph.nodes["artifacts"]["art-1"] = {"provenance": stored_provenance([])}
        chats = SharedChats(monkeypatch)
        policy = AccessPolicy(graph, NoChatContentAccess())
        assert (await policy.authorize_read(Actor(org_id=ORG, user_id=USER), "art-1"))["_key"] == "art-1"
        assert chats.asked == []

    async def test_missing_record_raises_not_found(self) -> None:
        graph = FakeGraphProvider()
        graph.add_user(USER)
        policy = AccessPolicy(graph)
        with pytest.raises(ArtifactNotFoundError):
            await policy.authorize_read(Actor(org_id=ORG, user_id=USER), "does-not-exist")

    @pytest.mark.parametrize("org", ["other-org", "", None, "missing"])
    async def test_cross_org_record_raises_not_found_not_denied(self, org: str | None) -> None:
        """A cross-org probe must get the SAME error as a missing artifact
        — never a distinguishable "access denied", which would leak
        existence across tenants."""
        graph = FakeGraphProvider()
        graph.add_user(USER)
        _seed_record(graph, "art-1", org_id="other-org")
        record = graph.nodes["records"]["art-1"]
        record["orgId"] = org
        if org == "missing":
            del record["orgId"]
        policy = AccessPolicy(graph)
        with pytest.raises(ArtifactNotFoundError):
            await policy.authorize_read(Actor(org_id=ORG, user_id=USER), "art-1")

    async def test_an_actor_without_an_organization_is_of_none(self) -> None:
        assert not of_actors_org(Actor(org_id="", user_id=USER), {"orgId": ""})
        assert of_actors_org(Actor(org_id=ORG, user_id=USER), {"orgId": ORG})

    async def test_no_permission_edge_raises_access_denied(self) -> None:
        graph = FakeGraphProvider()
        graph.add_user(USER, key="ukey-1")
        _seed_record(graph, "art-1")
        policy = AccessPolicy(graph)
        with pytest.raises(AccessDeniedError):
            await policy.authorize_read(Actor(org_id=ORG, user_id=USER), "art-1")

    async def test_permission_edge_for_different_user_does_not_authorize(self) -> None:
        graph = FakeGraphProvider()
        graph.add_user(USER, key="ukey-1")
        graph.add_user("other-user", key="ukey-2")
        _seed_record(graph, "art-1")
        graph.edges["permission"].append({"from_id": "ukey-2", "to_id": "art-1", "role": "OWNER"})
        policy = AccessPolicy(graph)
        with pytest.raises(AccessDeniedError):
            await policy.authorize_read(Actor(org_id=ORG, user_id=USER), "art-1")


class TestTrashedArtifact:
    @staticmethod
    def _trashed(role: str = "OWNER") -> tuple[AccessPolicy, Actor]:
        graph = FakeGraphProvider()
        graph.add_user(USER, key="ukey-1")
        _seed_record(graph, "art-1")
        graph.nodes["records"]["art-1"].update(isDeleted=True, deletedAtTimestamp=1)
        graph.edges["permission"].append({"from_id": "ukey-1", "to_id": "art-1", "role": role})
        return AccessPolicy(graph), Actor(org_id=ORG, user_id=USER)

    async def test_authorize_read_refuses_a_trashed_artifact_as_not_found(self) -> None:
        policy, actor = self._trashed()
        with pytest.raises(ArtifactNotFoundError) as trashed:
            await policy.authorize_read(actor, "art-1")
        with pytest.raises(ArtifactNotFoundError) as missing:
            await policy.authorize_read(actor, "does-not-exist")
        assert str(trashed.value) == str(missing.value).replace("does-not-exist", "art-1")
        assert not isinstance(trashed.value, AccessDeniedError)

    async def test_authorize_write_refuses_a_trashed_artifact_by_default(self) -> None:
        policy, actor = self._trashed()
        with pytest.raises(ArtifactNotFoundError):
            await policy.authorize_write(actor, "art-1")

    async def test_authorize_write_include_deleted_allows_removing_it(self) -> None:
        policy, actor = self._trashed()
        record = await policy.authorize_write(actor, "art-1", include_deleted=True)
        assert record["_key"] == "art-1"

    async def test_include_deleted_still_needs_the_owner_edge(self) -> None:
        policy, actor = self._trashed(role="READER")
        with pytest.raises(AccessDeniedError):
            await policy.authorize_write(actor, "art-1", include_deleted=True)


class TestGrantOwnerPermission:
    async def test_builds_edge_without_persisting(self) -> None:
        graph = FakeGraphProvider()
        graph.add_user(USER, key="ukey-1")
        policy = AccessPolicy(graph)
        edge = await policy.grant_owner_permission(Actor(org_id=ORG, user_id=USER), "art-1", now=123)

        assert edge == {
            "from_id": "ukey-1", "from_collection": "users", "to_id": "art-1",
            "to_collection": "records", "type": "USER", "role": "OWNER",
            "createdAtTimestamp": 123, "updatedAtTimestamp": 123,
        }
        # Caller (VersionManager) is responsible for persisting — this
        # method must not have written anything itself.
        assert graph.edges["permission"] == []


def _shared_artifact(graph: FakeGraphProvider, artifact_id: str = "art-1", *, conv: str | None = "conv-1") -> None:
    """B's artifact (OWNER edge), with C having no edge at all."""
    graph.add_user("owner-b", key="ukey-b")
    graph.add_user(USER, key="ukey-c")
    graph.nodes["users"]["ukey-b"] = {"_key": "ukey-b", "userId": "owner-b"}
    graph.nodes["records"][artifact_id] = {
        "_key": artifact_id, "orgId": ORG, "recordName": "r.pdf",
        "connectorName": "CODING_SANDBOX", "recordType": "ARTIFACT",
    }
    graph.nodes["artifacts"][artifact_id] = {
        "_key": artifact_id, "orgId": ORG, "conversationId": conv, "runId": "run-1",
        "visibility": "VISIBLE", "isTemporary": False,
    }
    graph.edges["permission"].append({
        "from_id": "ukey-b", "from_collection": "users", "to_id": artifact_id,
        "type": "USER", "role": "OWNER",
    })


class TestAuthorizeWithoutAnEdge:
    """A user with no permission edge on another user's conversation artifact."""

    async def test_is_denied_by_default(self) -> None:
        graph = FakeGraphProvider()
        _shared_artifact(graph)
        with pytest.raises(AccessDeniedError):
            await AccessPolicy(graph).authorize_read(Actor(org_id=ORG, user_id=USER), "art-1")

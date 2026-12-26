"""One world of chat files and its expectations, run alike on Neo4j, ArangoDB and PostgreSQL."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.authz.shared_chat_files import closed_chat_files
from app.services.artifact_registry.access import reader_edge
from app.services.principal_lifecycle import user_purge
from app.services.principal_lifecycle.user_purge import PurgeDeps, purge_user

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from tests.support.shared_chats import SharedChats

USERS, RECORDS, ARTIFACTS = CollectionNames.USERS.value, CollectionNames.RECORDS.value, CollectionNames.ARTIFACTS.value
PEOPLE = ("bob", "carol", "eve")
# Bob owns the first four; carol was in a chat with `attached`, `made` and the last two, was given `given`, and owns
# `own`. The account that owned the last two is gone, and the records name it.
FILES = ("attached", "made", "given", "unshared", "own", "left", "left_made")
MADE = ("made", "left_made")


class ChatFiles:
    def __init__(self, graph: IGraphDBProvider, org: str) -> None:
        self.graph, self.org, self.run = graph, org, uuid.uuid4().hex[:10]

    def id(self, name: str) -> str:
        return f"{name}-{self.run}"

    async def seed(self) -> None:
        assert await self.graph.batch_upsert_nodes([
            {"_key": self.id(who), "userId": self.id(f"u-{who}"), "orgId": self.org,
             "email": f"{self.id(who)}@example.com", "isActive": True}
            for who in PEOPLE
        ], USERS)
        assert await self.graph.batch_upsert_nodes([self._record(name) for name in FILES], RECORDS)
        assert await self.graph.batch_upsert_nodes([{
            "_key": self.id(name), "orgId": self.org, "name": f"{name}.csv", "artifactType": "DATA_FILE",
            "conversationId": self.id("chat"),
        } for name in MADE], ARTIFACTS)
        chat, direct = {"direct": False, "chat": True, "now": 1}, {"direct": True, "chat": False, "now": 1}
        assert await self.graph.batch_create_edges([
            *(self._owner("bob", name) for name in FILES if name not in ("own", "left", "left_made")),
            self._owner("carol", "own"),
            reader_edge(self.id("carol"), self.id("attached"), **chat),
            reader_edge(self.id("carol"), self.id("made"), **chat),
            reader_edge(self.id("carol"), self.id("left"), **chat),
            reader_edge(self.id("carol"), self.id("left_made"), **chat),
            reader_edge(self.id("carol"), self.id("given"), **direct),
        ], CollectionNames.PERMISSION.value)

    async def remove(self) -> None:
        await self.graph.delete_nodes_and_edges([self.id(name) for name in MADE], ARTIFACTS)
        await self.graph.delete_nodes_and_edges([self.id(name) for name in FILES], RECORDS)
        await self.graph.delete_nodes_and_edges([self.id(who) for who in PEOPLE], USERS)

    def _record(self, name: str) -> dict[str, Any]:
        made = name in MADE or name.endswith("_made")
        return {
            "_key": self.id(name), "orgId": self.org, "recordName": f"{name}.csv", "externalRecordId": self.id(name),
            "recordType": "ARTIFACT" if made else "FILE", "version": 1, "origin": "UPLOAD", "mimeType": "text/csv",
            "connectorId": f"sandbox_{self.org}" if made else f"attachments_{self.org}",
            "connectorName": (Connectors.CODING_SANDBOX if made else Connectors.ATTACHMENTS).value,
            "virtualRecordId": self.id(f"v-{name}"), "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            **({"uploaderUserId": self.id("u-gone")} if name.startswith("left") else {}),
        }

    def _owner(self, who: str, name: str) -> dict[str, Any]:
        return {"from_id": self.id(who), "from_collection": USERS, "to_id": self.id(name), "to_collection": RECORDS,
                "type": "USER", "role": "OWNER"}

    async def opens(self, who: str, org: str | None = None) -> set[str]:
        """The files ``who`` may open, by record id, by content id, by the details read and by the graph filter: all agree."""
        org, ids = org or self.org, [self.id(name) for name in FILES]
        found = await self.graph.check_access(
            self.id(who), org, node_ids=ids, virtual_record_ids=[self.id(f"v-{name}") for name in FILES],
        )
        by_id = {name for name in FILES if self.id(name) in found.node_ids}
        assert {name for name in FILES if self.id(f"v-{name}") in found.records_by_vrid} == by_id
        user = self.id(f"u-{who}")
        assert await self.graph.filter_accessible_record_ids(ids, user, org) == {self.id(name) for name in by_id}
        for name in FILES:
            details = await self.graph.check_record_access_with_details(user, org, self.id(name))
            assert (details is not None) == (name in by_id), name
        return by_id


async def check(world: ChatFiles, chats: SharedChats) -> None:
    org, carol = world.org, world.id("u-carol")
    assert await world.opens("bob") == {"attached", "made", "given", "unshared"}
    assert chats.asked == []  # an owner's files need no question
    assert await world.opens("eve") == set()

    chats.opens = {(org, carol, world.id(name)) for name in ("attached", "made", "unshared", "left", "left_made")}
    # `unshared` was never hers to ask about: she holds no grant on it.
    assert await world.opens("carol") == {"attached", "made", "given", "own", "left", "left_made"}
    asked = {file["recordId"]: file for call in chats.asked for file in call["files"]}
    bob = world.id("u-bob")
    assert asked == {
        world.id("attached"): {"recordId": world.id("attached"), "ownerId": bob},
        world.id("made"): {"recordId": world.id("made"), "ownerId": bob, "conversationId": world.id("chat")},
        world.id("left"): {"recordId": world.id("left"), "ownerId": world.id("u-gone")},
        world.id("left_made"): {
            "recordId": world.id("left_made"), "ownerId": world.id("u-gone"), "conversationId": world.id("chat"),
        },
    }
    assert {(call["orgId"], call["readerId"]) for call in chats.asked} == {(org, carol)}

    # Out of the chat: the grant it left is still there, and opens nothing.
    chats.opens = {(org, carol, world.id("made"))}
    assert await world.opens("carol") == {"made", "given", "own"}
    chats.opens = {("another-org", carol, world.id("attached"))}
    assert await world.opens("carol") == {"given", "own"}
    ids = [world.id(name) for name in FILES]
    assert (await closed_chat_files(world.graph, world.id("carol"), org, ids)).closed == {
        world.id("attached"), world.id("made"), world.id("left"), world.id("left_made"),
    }

    assert await world.opens("carol", org=f"other-{world.run}") == set()

    # In too many chats to look through: a list goes on without it, opening it says access could not be checked.
    chats.opens, chats.undecided = {(org, carol, world.id("made"))}, {world.id("attached")}
    found = await world.graph.check_access(
        world.id("carol"), org, node_ids=[world.id("attached"), world.id("made"), world.id("own")],
    )
    assert (found.node_ids, found.undecided) == ({world.id("made"), world.id("own")}, {world.id("attached")})
    with pytest.raises(PermissionVerificationUnavailableError):
        await world.graph.check_record_access_with_details(carol, org, world.id("attached"))
    chats.undecided = set()

    chats.failure = ConnectionError("refused")
    with pytest.raises(PermissionVerificationUnavailableError):
        await world.graph.check_access(world.id("carol"), org, node_ids=[world.id("attached")])
    # What needs no chat still opens.
    assert (await world.graph.check_access(world.id("carol"), org, node_ids=[world.id("own")])).node_ids == {world.id("own")}


# Bob's chats when his account is erased: shared with carol by name, open to a project of hers (its owner takes it), open
# to one without an owner, and one nobody else could open.
KEPT_CHATS, OWN_CHAT = ("named", "project", "ownerless"), "alone"


async def check_purge(world: ChatFiles, chats: SharedChats, monkeypatch: pytest.MonkeyPatch) -> None:
    """The account of a chat's earlier owner is erased: the files of the chats that live on stay open to their people."""
    graph, org = world.graph, world.org
    files = [f"{chat}_{kind}" for chat in (*KEPT_CHATS, OWN_CHAT) for kind in ("sent", "made")]
    assert await graph.batch_upsert_nodes([
        {"_key": world.id(who), "userId": world.id(f"u-{who}"), "orgId": org, "email": f"{world.id(who)}@example.com",
         "isActive": who != "bob"}
        for who in PEOPLE
    ], USERS)
    assert await graph.batch_upsert_nodes([world._record(name) for name in files], RECORDS)
    assert await graph.batch_upsert_nodes([
        {"_key": world.id(f"{chat}_made"), "orgId": org, "name": "made.csv", "artifactType": "DATA_FILE",
         "conversationId": world.id(chat)}
        for chat in (*KEPT_CHATS, OWN_CHAT)
    ], ARTIFACTS)
    grants = [("carol", name) for name in files] + [("eve", name) for name in files if name.startswith(("named", "project"))]
    assert await graph.batch_create_edges([
        *(world._owner("bob", name) for name in files),
        *(reader_edge(world.id(who), world.id(name), direct=False, chat=True, now=1) for who, name in grants),
    ], CollectionNames.PERMISSION.value)

    monkeypatch.setattr(user_purge.local_repo_store, "remove_user_dir", lambda _org, _user: True)
    blobs = AsyncMock()
    blobs.purge_document.return_value = 1
    settings = AsyncMock()  # nothing stored, and every write goes through
    settings.get_config.return_value, settings.list_keys_in_directory.return_value = None, []
    settings.compare_and_set_config.return_value = True
    deps = PurgeDeps(
        graph=graph, config_service=settings, producer=AsyncMock(), blobs=blobs, erase_user_kv=AsyncMock(),
        logger=logging.getLogger(__name__),
    )
    try:
        result = await purge_user(
            deps, org, world.id("u-bob"), world.id("bob"), world.id("u-eve"), dry_run=False,
            passed_on_chats=[world.id(chat) for chat in KEPT_CHATS],
        )
        assert result["state"] == "done", result
        assert await graph.get_document(world.id("bob"), USERS) is None
        assert await graph.get_document(world.id(f"{OWN_CHAT}_made"), RECORDS) is None

        ids = [world.id(name) for name in files]
        kept = {who: {world.id(name) for w, name in grants if w == who and not name.startswith(OWN_CHAT)} for who in PEOPLE}
        chats.opens = {(org, world.id(f"u-{who}"), rid) for who in PEOPLE for rid in kept[who]}
        for who in ("carol", "eve"):
            found = await graph.check_access(world.id(who), org, node_ids=ids)
            assert found.node_ids == kept[who], who
            elsewhere = await graph.check_access(world.id(who), f"other-{world.run}", node_ids=ids)
            assert elsewhere.node_ids == set(), who
        assert {file["ownerId"] for call in chats.asked for file in call["files"]} == {world.id("u-bob")}
    finally:
        await graph.delete_nodes_and_edges([world.id(f"{chat}_made") for chat in (*KEPT_CHATS, OWN_CHAT)], ARTIFACTS)
        await graph.delete_nodes_and_edges([world.id(name) for name in files], RECORDS)

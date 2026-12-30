"""A service agent's run reads as the agent, and opens the files the person asking uploaded to the chat as that person.

In a later question the run names an earlier file by its record id: ``fetch_record`` reads it, and an action's
``attachment_record_ids`` sends it (the code sandbox gets its input files the same way). Both decide the id for the asker only when it is attached to this conversation, is a
live upload of this organization, and the asker owns it and can open it now. Every other id stays the agent's to open or
not, and a read that fails opens nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops.scope import askers_own_uploads
from app.agents.actions.util.attachments import resolve_attachments
from app.agents.agent_loop.sandbox_bridge import _resolve_input_artifacts
from app.harness.knowledge.knowledge_service import (
    FetchRequest,
    KnowledgeBackends,
    KnowledgeCall,
    KnowledgeModel,
    KnowledgePrincipal,
    KnowledgeService,
    PinnedKnowledge,
)
from app.harness.knowledge.read_gate import RecordReadGate
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.modules.authz.chat_content_access import NoChatContentAccess
from app.services.featureflag.config.config import CONFIG
from app.services.record_content.resolver import RecordContentResolver
from tests.support.config_service import FakeConfigurationService
from tests.support.knowledge_fetch import text_record
from tests.support.record_access import InMemoryRecordAccess

if TYPE_CHECKING:
    from collections.abc import Callable

ORG, OTHER_ORG = "org-1", "org-2"
ASKER, AGENT, MEMBER, CREATOR = "asker", "agent-account", "member", "creator"
MINE, KNOWLEDGE = "rec-mine", "rec-knowledge"

PLACES = pytest.mark.parametrize("place", ["fetch", "send"])


@dataclass
class Read:
    """What one call opened, what it said of the rest, and whether it called an id unknown."""

    opened: set[str]
    said: str
    unknown: bool


class World:
    """One chat of a service agent: the asker's file came with an earlier question; the agent reads one record."""

    def __init__(self, *, publications: bool = False) -> None:
        self.access = InMemoryRecordAccess()
        for user in (ASKER, AGENT, MEMBER, CREATOR):
            self.access.user(user, ORG)
        self.edge_failure: Exception | None = None
        self.graph: Any = self.access.serve(MagicMock())
        self.graph.config_service = FakeConfigurationService(flags={CONFIG.ENABLE_KNOWLEDGE_PUBLICATIONS: publications})
        self.graph.get_edge = AsyncMock(side_effect=self._edge)
        self.graph.get_document = AsyncMock(side_effect=self._document)
        self.graph.get_record_by_id = AsyncMock(side_effect=self._record)
        self.graph.get_nodes_by_filters = AsyncMock(return_value=[])
        self.graph.get_user_teams = AsyncMock(return_value=([], 0))
        self.upload(MINE, owner=ASKER)
        self.access.record(KNOWLEDGE, ORG, origin="CONNECTOR", connectorId="drive-1", virtualRecordId="vr-knowledge")
        self.access.grant(KNOWLEDGE, user=AGENT)
        self.state: dict[str, Any] = {
            "org_id": ORG, "user_id": ASKER, "knowledge_user_id": AGENT, "service_agent": True,
            "user_info": {"userId": ASKER, "orgId": ORG}, "conversation_id": "chat-1",
            "graph_provider": self.graph, "config_service": self.graph.config_service,
            "attachments": [], "previous_conversations": [], "virtual_record_id_to_result": {},
        }
        self.attach(MINE)

    def upload(self, record_id: str, *, owner: str, org: str = ORG, **document: Any) -> None:  # noqa: ANN401
        self.access.record(
            record_id, org, origin="UPLOAD", connectorId=f"attachments_{org}", connectorName="ATTACHMENTS",
            virtualRecordId=record_id.replace("rec-", "vr-"), **document,
        )
        self.access.grant(record_id, user=owner, role="OWNER")

    def attach(self, record_id: str) -> None:
        """An earlier question of this chat came with it."""
        self.state["previous_conversations"].append(
            {"role": "user_query", "content": "Read this", "attachments": [{"recordId": record_id, "recordName": record_id}]}
        )

    async def _edge(
        self, from_id: str, from_collection: str, to_id: str, to_collection: str, collection: str, **_: object,
    ) -> dict[str, Any] | None:
        assert (from_collection, to_collection, collection) == ("users", "records", "permission")
        if self.edge_failure is not None:
            raise self.edge_failure
        return next(
            ({"role": g.role, "type": g.via} for g in self.access.grants.get(to_id, []) if g.via == "USER" and g.principal == from_id),
            None,
        )

    async def _document(self, document_key: str, collection: str, **_: object) -> dict[str, Any] | None:
        found = self.access.records.get(document_key) if collection == "records" else None
        return {"id": document_key, **found} if found is not None else None

    async def _record(self, record_id: str, **_: object) -> SimpleNamespace | None:
        found = self.access.records.get(record_id)
        return None if found is None else SimpleNamespace(
            id=record_id, org_id=found["orgId"], is_deleted=found.get("isDeleted") is True, record_type="FILE",
            connector_name=found.get("connectorName"), origin=found.get("origin"), record_name=f"{record_id}.txt",
            mime_type="text/plain",
        )

    async def fetch(self, *ids: str) -> Read:
        # The run holds every file's text already, as its hooks and searches leave it: only access decides what is read.
        held = {rid.replace("rec-", "vr-"): text_record(rid.removeprefix("rec-"), 1, 40) for rid in self.access.records}
        self.state["virtual_record_id_to_result"] = held
        call = KnowledgeCall(
            KnowledgePrincipal(
                org_id=ORG, user_id=self.state["user_id"], user_info=self.state["user_info"],
                knowledge_user_id=self.state["knowledge_user_id"],
            ),
            PinnedKnowledge(filters={}), KnowledgeModel(context_length=128_000), self.state,
        )
        service = KnowledgeService(KnowledgeBackends(None, self.graph, self.graph.config_service))
        output = await service.fetch(call, FetchRequest(record_ids=list(ids), reason="asked"))
        said = str(output.data if output.success else output.error)
        return Read({rid for rid in ids if f"{rid.removeprefix('rec-')} para 0" in said}, said, output.error_code == "not_found")

    async def send(self, *ids: str) -> Read:
        with patch.object(RecordContentResolver, "_fetch", new=AsyncMock(return_value=(b"content", "blob"))):
            bundle = await resolve_attachments(self.state, list(ids))
        return Read(
            {item.record_id for item in bundle.resolved}, " ".join(f.error for f in bundle.failures),
            any(f.error_type in ("RecordNotFoundError", "RecordAccessDeniedError") for f in bundle.failures),
        )

    async def read(self, place: str, *ids: str) -> Read:
        return await (self.fetch if place == "fetch" else self.send)(*ids)


@pytest.fixture(autouse=True)
def _permissions_open_chat_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.record_content.authorizer.get_chat_content_access", NoChatContentAccess)


@PLACES
@pytest.mark.parametrize("publications", [False, True], ids=["publications-off", "publications-on"])
async def test_the_askers_upload_opens_in_a_later_question(place: str, publications: bool) -> None:
    read = await World(publications=publications).read(place, MINE)

    assert read.opened == {MINE}


@PLACES
async def test_a_file_of_this_very_question_opens_too(place: str) -> None:
    world = World()
    world.upload("rec-now", owner=ASKER)
    world.state["attachments"] = [{"recordId": "rec-now", "recordName": "now.txt"}]

    assert (await world.read(place, "rec-now")).opened == {"rec-now"}


@PLACES
async def test_beside_a_knowledge_record_each_is_decided_for_its_own_reader(place: str) -> None:
    world = World()
    read = await world.read(place, MINE, KNOWLEDGE)

    assert read.opened == {MINE, KNOWLEDGE}
    # Whether the asker may open the agent's record is never what opens it.
    asked = {(user, rid) for user, _org, rid in world.access.asked_about}
    assert {(ASKER, MINE), (AGENT, KNOWLEDGE)} <= asked
    assert (ASKER, KNOWLEDGE) not in asked


def _another_members_file(world: World) -> str:
    world.upload("rec-theirs", owner=MEMBER)
    world.attach("rec-theirs")
    return "rec-theirs"


def _another_members_file_shared_with_the_asker(world: World) -> str:
    _another_members_file(world)
    world.access.grant("rec-theirs", user=ASKER, role="READER")
    return "rec-theirs"


def _the_askers_file_of_another_chat(world: World) -> str:
    world.upload("rec-elsewhere", owner=ASKER)
    return "rec-elsewhere"


def _a_guessed_id(world: World) -> str:
    del world
    return "rec-guessed"


def _an_ordinary_record_sent_as_an_attachment(world: World) -> str:
    world.access.record("rec-document", ORG, origin="CONNECTOR", connectorId="drive-1").grant("rec-document", user=ASKER, role="OWNER")
    world.attach("rec-document")
    return "rec-document"


def _a_file_in_the_trash(world: World) -> str:
    world.access.records[MINE]["isDeleted"] = True
    return MINE


def _a_file_of_another_organization(world: World) -> str:
    # The asker is a member of both: they own the file there.
    world.upload("rec-other-org", owner=ASKER, org=OTHER_ORG)
    world.attach("rec-other-org")
    return "rec-other-org"


def _a_file_the_asker_lost(world: World) -> str:
    world.access.revoke(MINE)
    return MINE


def _the_askers_file_asked_for_by(user: str) -> Callable[[World], str]:
    def ask(world: World) -> str:
        world.state |= {"user_id": user, "user_info": {"userId": user, "orgId": ORG}}
        return MINE

    return ask


@PLACES
@pytest.mark.parametrize("closed", [
    pytest.param(_another_members_file, id="another-members"),
    pytest.param(_another_members_file_shared_with_the_asker, id="another-members-shared-with-the-asker"),
    pytest.param(_the_askers_file_of_another_chat, id="of-another-chat"),
    pytest.param(_a_guessed_id, id="guessed"),
    pytest.param(_an_ordinary_record_sent_as_an_attachment, id="an-ordinary-record"),
    pytest.param(_a_file_in_the_trash, id="in-the-trash"),
    pytest.param(_a_file_of_another_organization, id="of-another-organization"),
    pytest.param(_a_file_the_asker_lost, id="no-longer-the-askers"),
    pytest.param(_the_askers_file_asked_for_by(CREATOR), id="asked-for-by-the-creator"),
    pytest.param(_the_askers_file_asked_for_by(AGENT), id="asked-for-by-the-account"),
])
async def test_every_other_id_stays_the_agents_to_open(place: str, closed: Callable[[World], str]) -> None:
    world = World()
    read = await world.read(place, closed(world))

    assert read.opened == set()
    assert read.unknown


@PLACES
async def test_a_file_the_agent_itself_may_open_still_opens(place: str) -> None:
    """The rule only adds: a file another member attached that the agent was given is read as before."""
    world = World()
    world.access.grant(_another_members_file(world), user=AGENT)

    assert (await world.read(place, "rec-theirs")).opened == {"rec-theirs"}


def _no_attachment_rows(world: World) -> None:
    world.graph.get_nodes_by_field_in = AsyncMock(side_effect=ConnectionError("graph down"))


def _no_access_check(world: World) -> None:
    world.access.fail_with(ConnectionError("graph down"))


def _no_edges(world: World) -> None:
    world.edge_failure = ConnectionError("graph down")


@PLACES
@pytest.mark.parametrize("down", [_no_attachment_rows, _no_access_check, _no_edges])
async def test_a_failed_read_opens_nothing_and_is_not_said_to_be_unknown(place: str, down: Callable[[World], None]) -> None:
    world = World()
    down(world)
    read = await world.read(place, MINE)

    assert read.opened == set()
    assert not read.unknown
    assert "graph down" not in read.said


async def test_the_gate_asks_again_at_every_decision() -> None:
    """A wait for indexing decides access again: what the asker lost meanwhile is closed."""
    world = World()
    gate = RecordReadGate(
        world.graph, ORG, AGENT, asker_uploads=lambda ids: askers_own_uploads(world.state, world.graph, ORG, ids),
    )
    assert await gate.decide(MINE) == "own"
    world.access.revoke(MINE)
    assert await gate.decide(MINE) == "denied"


async def test_a_run_that_reads_as_the_person_looks_nothing_more_up() -> None:
    world = World()
    world.state |= {"service_agent": False, "knowledge_user_id": ASKER}

    assert await askers_own_uploads(world.state, world.graph, ORG, [MINE]) == set()
    assert (await world.fetch(MINE)).opened == {MINE}
    assert (await world.send(MINE)).opened == {MINE}
    world.graph.get_edge.assert_not_awaited()


@PLACES
async def test_the_answer_names_the_file_among_what_the_run_read(place: str) -> None:
    """Whoever else reads the answer is asked about the file with their own access: the answer must name it."""
    world = World()
    await world.read(place, MINE)
    if place == "fetch":
        world.state["virtual_record_id_to_result"] = {}

    assert sources_read_of_state(world.state) == {"recordIds": [MINE], "complete": True, "asAgent": True}


async def test_the_code_sandbox_gets_the_askers_upload_and_no_other_members() -> None:
    """Code that names an attached file as its input gets it by the same decision as a file that is sent."""
    world = World()
    _another_members_file(world)
    context: Any = SimpleNamespace(
        tool_state=world.state, previous_conversations=world.state["previous_conversations"], conversation_id="chat-1",
        artifact_actor=None,
    )
    with patch.object(RecordContentResolver, "_fetch", new=AsyncMock(return_value=(b"content", "blob"))):
        files, staged, missing = await _resolve_input_artifacts(context, None, [MINE, "rec-theirs"])

    assert ([entry["record_id"] for entry in staged], missing) == ([MINE], ["rec-theirs"])
    assert list(files.values()) == [b"content"]
    assert sources_read_of_state(world.state) == {"recordIds": [MINE], "complete": True, "asAgent": True}


async def test_a_file_that_could_not_be_opened_is_not_named_among_what_the_run_read() -> None:
    """It gave the answer nothing, so neither its access nor its deletion later may decide over the answer."""
    world = World()
    with patch.object(RecordContentResolver, "_fetch", new=AsyncMock(side_effect=ConnectionError("storage down"))):
        bundle = await resolve_attachments(world.state, [MINE])

    assert (bundle.resolved, len(bundle.failures)) == ([], 1)
    assert sources_read_of_state(world.state) is None

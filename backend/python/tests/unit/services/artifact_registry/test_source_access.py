"""A version of an artifact is given only to someone who can open what it was made from now, its owner included.

Each path that gives an artifact's bytes, name or existence is asked before and after the reader loses a source, with
the same world: the real registry, gallery, sharing, copier, viewer access and record routes over the in-memory graph.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import Response

from app.agents.actions.artifacts.artifacts import ArtifactManager
from app.agents.actions.image_generator.image_generator import ImageGenerator
from app.agents.agent_loop.artifact_provenance import note_listed_files, request_sources
from app.agents.agent_loop.artifact_store import RegistryBackedStore
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.hooks.artifact_context import artifact_context_reminder
from app.agents.agent_loop.sandbox_bridge import _resolve_input_artifacts
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.citations import CitationJournal
from app.harness.engines.inputs import (
    RegistryInputSource,
    input_listing,
    readable_input,
)
from app.models.entities import ArtifactType, LifecycleStatus, RecordType
from app.modules.agents.privacy.sources_read import (
    MAX_SOURCES_READ,
    sources_read_of_state,
)
from app.modules.authz.chat_content_access import (
    SERVED_VERSION,
    NoChatContentAccess,
    resolve_read_access,
)
from app.services.artifact_registry.access import (
    AccessDeniedError,
    AccessPolicy,
    ArtifactNotFoundError,
)
from app.services.artifact_registry.copies import ArtifactCopier, CopyRequest
from app.services.artifact_registry.gallery import (
    ArtifactGalleryService,
    ArtifactListQuery,
)
from app.services.artifact_registry.models import (
    Actor,
    ArtifactProvenance,
    ArtifactVersionPin,
)
from app.services.artifact_registry.registry import (
    ArtifactLookupError,
    ArtifactRegistryService,
)
from app.services.artifact_registry.sharing import ArtifactSharingService
from app.services.artifact_registry.source_access import withheld_versions
from app.services.artifact_registry.viewer_access import artifact_viewer_access
from app.services.record_content.authorizer import TieredRecordAuthorizer
from app.services.record_content.models import RecordAccessDeniedError
from harness_core.engines.errors import EngineInputUnavailable
from harness_core.interactions.ports import RunBinding
from harness_core.journal.types import InputArtifactRef
from harness_core.workspace.forks import session_scope
from harness_core.workspace.memory import InMemoryBinaryObjectStore
from tests.support.knowledge_publications import (
    DISCLOSED_READS,
    NOW,
    FailingReads,
    publications_over,
    publish,
)
from tests.support.shared_chats import SharedChats

from .fakes import FakeBlobStore, FakeGraphProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

    from app.harness.knowledge.service import KnowledgePublications

ORG = "org-1"
MAKER = Actor(org_id=ORG, user_id="maker")
READER = Actor(org_id=ORG, user_id="reader")
ADMIN = Actor(org_id=ORG, user_id="admin")
CHAT = "conv-1"
RECORDS = CollectionNames.RECORDS.value
ARTIFACTS = CollectionNames.ARTIFACTS.value
PERMISSION = CollectionNames.PERMISSION.value


class _Graph(FakeGraphProvider):
    """The fake with the gallery's two queries, answered from its own nodes and edges."""

    def _row(self, user_key: str, org_id: str, artifact_id: str) -> dict | None:
        record = self.nodes[RECORDS].get(artifact_id)
        edge = next((e for e in self.edges[PERMISSION] if (e["from_id"], e["to_id"]) == (user_key, artifact_id)), None)
        if not record or record.get("orgId") != org_id or record.get("isDeleted") or not edge:
            return None
        return {
            **record, "id": artifact_id, "artifactDoc": self.nodes[ARTIFACTS].get(artifact_id) or {},
            "permission": {"role": edge.get("role"), "type": "USER"},
        }

    async def get_artifact_detail(self, user_key: str, org_id: str, artifact_id: str) -> dict | None:
        return self._row(user_key, org_id, artifact_id)

    async def list_accessible_artifacts(
        self, user_id: str, org_id: str, *, search: str | None = None, **_: object,
    ) -> tuple[list[dict], dict[str, int]]:
        rows = [row for aid in list(self.nodes[ARTIFACTS]) if (row := self._row(user_id, org_id, aid))]
        rows = [row for row in rows if (search or "").lower() in str(row["artifactDoc"].get("name") or row["recordName"]).lower()]
        mine = sum(row["permission"]["role"] == "OWNER" for row in rows)
        return rows, {"mine": mine, "shared": len(rows) - mine}


class World:
    def __init__(self) -> None:
        self.graph = _Graph()
        self.blob = FakeBlobStore()
        for user in ("maker", "reader"):
            self.graph.add_user(user)
            self.graph.access.user(user, ORG)
        self.graph.add_record("src", org_id=ORG, readers=("maker", "reader"))
        self.graph.add_record("other", org_id=ORG, readers=("maker", "reader"))
        self.registry = ArtifactRegistryService(self.graph, self.blob)
        self.gallery = ArtifactGalleryService(self.graph, NoChatContentAccess())
        self.sharing = ArtifactSharingService(self.graph, None)
        self.copier = ArtifactCopier(self.registry, self.graph)
        self.viewer = artifact_viewer_access(self.graph)

    async def make(
        self, sources: list[str] | None, *, name: str = "report.md", content: bytes = b"v1", recorded: bool = True,
        **provenance: Any,  # noqa: ANN401
    ) -> str:
        """`name` registered as the maker's (a new version when it is there already), made from `sources`."""
        made, _ = await self.registry.register_output(
            actor=MAKER, name=name, artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown",
            content=content, conversation_id=CHAT,
        )
        self.graph.access.grant(made.artifact_id, user="maker", role="OWNER")
        if recorded:
            await self.record(made.artifact_id, made.version, sources, **provenance)
        return made.artifact_id

    async def record(self, artifact_id: str, version: int, sources: list[str] | None, **more: Any) -> None:  # noqa: ANN401
        await self.registry.record_derivation(
            output_artifact_id=artifact_id, output_version=version,
            provenance=ArtifactProvenance(version=0, run_id="run-1", task_id="t", source_record_ids=sources, **more),
        )

    async def give(self, artifact_id: str, user_id: str = "reader") -> None:
        """A READER edge on the artifact, as sharing its chat writes it. Its owner keeps the edge they have."""
        if await self.graph.get_edge(
            from_id=user_id, from_collection="users", to_id=artifact_id, to_collection=RECORDS, collection=PERMISSION,
        ):
            self.graph.access.grant(artifact_id, user=user_id)
            return
        await self.graph.batch_create_edges([{
            "from_id": user_id, "from_collection": "users", "to_id": artifact_id, "to_collection": RECORDS,
            "role": "READER", "type": "USER",
        }], PERMISSION)
        self.graph.access.grant(artifact_id, user=user_id)

    def lose(self, record_id: str = "src", user_id: str = "maker") -> None:
        self.graph.access.revoke(record_id, user=user_id)

    def restore(self, record_id: str = "src", user_id: str = "maker") -> None:
        self.graph.access.grant(record_id, user=user_id)

    async def content(self, artifact_id: str, actor: Actor = MAKER, version: int | None = None) -> bytes:
        return await self.registry.get_content(actor=actor, artifact_id=artifact_id, version=version)

    async def opens(self, artifact_id: str, actor: Actor = MAKER, version: int | None = None) -> bool:
        try:
            _ = await self.content(artifact_id, actor, version)
        except ArtifactNotFoundError:
            return False
        return True


class _EveryChat(set[tuple[str, str, str]]):
    """Every chat opens to whoever was given its files, so what decides is what a file was made from."""

    def __contains__(self, _file: object) -> bool:
        return True


@pytest.fixture(autouse=True)
def chats(monkeypatch: pytest.MonkeyPatch) -> SharedChats:
    shared = SharedChats(monkeypatch)
    shared.opens = _EveryChat()
    return shared


@pytest.fixture
def world() -> Iterator[World]:
    w = World()

    async def fetch(*, org_id: str, storage_document_id: str, version: int | None = None, **_: object) -> bytes:
        return await w.blob.get_buffer(org_id, storage_document_id, version)

    with patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new=fetch):
        yield w


async def test_a_chat_s_file_needs_the_chat_and_what_it_was_made_from(world: World, chats: SharedChats) -> None:
    made = await world.make(["src"])
    await world.give(made)

    async def listed() -> int:
        return (await world.gallery.list(READER, ArtifactListQuery())).total_count

    assert (await world.opens(made, READER), await listed()) == (True, 1)

    world.lose("src", "reader")
    assert (await world.opens(made, READER), await listed()) == (False, 0)

    world.restore("src", "reader")
    chats.opens = set()
    with pytest.raises(AccessDeniedError):
        _ = await world.content(made, READER)
    assert await listed() == 0


# ---- the record routes ----


async def _stream(world: World, artifact_id: str, user_id: str = "maker", version: int | None = None) -> tuple[bytes, int | None]:
    """The stream route's bytes, and the version it asked the content for."""
    from app.connectors.api import router

    doc = world.graph.nodes[RECORDS][artifact_id]
    record = SimpleNamespace(
        id=artifact_id, org_id=doc["orgId"], record_name=doc["recordName"], record_type=RecordType.ARTIFACT,
        mime_type="text/markdown", connector_name=Connectors.CODING_SANDBOX, connector_id="c",
        external_record_id=doc["externalRecordId"], version=doc.get("version"),
    )
    world.graph.get_record_by_id = AsyncMock(return_value=record)
    world.graph.nodes[CollectionNames.ORGS.value][ORG] = {"_key": ORG}
    request = MagicMock()
    user = {"userId": user_id, "orgId": ORG, "role": "admin" if user_id == ADMIN.user_id else "member"}
    request.state.user.get = lambda key, default=None: user.get(key, default)
    served = AsyncMock(return_value=Response(content=b"bytes"))
    with (
        patch.object(router, "_resolve_record_content_response", served),
        patch.object(router, "refuse_hidden_demo_record", AsyncMock()),
        patch.object(router, "refuse_outside_connection", AsyncMock()),
        patch.object(router, "_publication_raw_read", AsyncMock(side_effect=HTTPException(404, "Record not found"))),
    ):
        answer = await router.stream_record(
            request, artifact_id, convertTo=None, version=version, graph_provider=world.graph, config_service=AsyncMock(),
        )
    return answer.body, served.await_args.kwargs.get("version")


async def test_the_record_stream_answers_as_for_a_record_that_is_not_there(world: World) -> None:
    report = await world.make(["src"])
    assert (await _stream(world, report))[0] == b"bytes"
    world.lose()
    with pytest.raises(HTTPException) as refused:
        await _stream(world, report)
    assert (refused.value.status_code, refused.value.detail) == (404, "Record not found")
    world.restore()
    assert (await _stream(world, report))[0] == b"bytes"


async def test_the_stream_serves_the_newest_version_still_open_and_refuses_the_closed_one(world: World) -> None:
    report = await world.make(["other"])
    _ = await world.make(["src"], content=b"v2")
    world.lose()
    assert (await _stream(world, report))[1] == 1
    with pytest.raises(HTTPException):
        await _stream(world, report, version=2)


async def test_record_details_the_check_of_every_record_route(world: World) -> None:
    """`resolve_read_access` is what the details, the download link, the signed link and the internal content ask."""
    report = await world.make(["src"])

    async def access(**asked: Any) -> dict | None:  # noqa: ANN401
        return await resolve_read_access(
            world.graph, NoChatContentAccess(), user_id="maker", org_id=ORG, record=report, **asked,
        )

    assert await access()
    world.lose()
    assert await access() is None
    assert await access(newest_readable=True) is None
    _ = await world.make(["other"], content=b"v2")
    assert await access(version=1) is None
    details = await access(newest_readable=True)
    assert details is not None and details[SERVED_VERSION] == 2


async def _details(world: World, artifact_id: str, user_id: str = "maker", org_id: str = ORG) -> dict:
    """The record details route's answer."""
    from app.connectors.api import router

    request = MagicMock()
    user = {"userId": user_id, "orgId": org_id}
    request.state.user.get = lambda key, default=None: user.get(key, default)
    with (
        patch.object(router, "refuse_hidden_demo_record", AsyncMock()),
        patch.object(router, "refuse_outside_connection", AsyncMock()),
        patch.object(router, "hide_record_parents_from_reader", AsyncMock()),
        patch.object(router, "hide_record_parents_outside_connection", AsyncMock()),
        patch.object(router, "hide_source_paths"),
        patch.object(router, "stage_summaries", AsyncMock(return_value=[
            SimpleNamespace(model_dump=lambda **_: {"stage": "of the newest version"}),
        ])),
        patch.object(router, "_publication_raw_read", AsyncMock(side_effect=HTTPException(404, "Record not found"))),
    ):
        return await router.get_record_by_id(artifact_id, request, graph_provider=world.graph, x_record_content_open=None)


# What the stored record says of its newest version's content, a field no list names yet among them.
OF_THE_NEWEST = {
    "virtualRecordId": "vr-2", "contentRev": "0123456789abcdef", "md5Checksum": "md5-2", "summaryDocumentId": "sum-2",
    "externalRevisionId": "rev-2", "indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "reason": "of v2",
    "isLatestVersion": True, "lastIndexTimestamp": 2, "aFieldAddedLater": "of v2",
}


async def _two_versions(world: World) -> str:
    """Version 1 made from `other`, version 2 from `src`: who can't open `src` may open version 1 only."""
    report = await world.make(["other"])
    assert await world.make(["src"], content=b"longer v2") == report
    world.graph.nodes[RECORDS][report] |= OF_THE_NEWEST | {"mimeType": "text/x-of-v2"}
    await world.give(report)
    return report


@pytest.mark.parametrize("user_id", ["maker", "reader"])
async def test_record_details_tell_of_an_older_version_only_what_is_its_own(world: World, user_id: str) -> None:
    report = await _two_versions(world)
    world.lose(user_id=user_id)
    stored = world.graph.nodes[RECORDS][report]
    answer = await _details(world, report, user_id)
    record = answer["record"]
    assert (record["version"], record["sizeInBytes"], record["mimeType"]) == (1, len(b"v1"), "text/markdown")
    assert (record["recordName"], record["externalRecordId"]) == ("report.md", stored["externalRecordId"])
    assert (record["indexingStatus"], record["extractionStatus"]) == ("NOT_STARTED", "NOT_STARTED")
    assert not (OF_THE_NEWEST.keys() - {"indexingStatus", "extractionStatus"}) & record.keys()
    assert record["updatedAtTimestamp"] == record["sourceLastModifiedTimestamp"] == stored["createdAtTimestamp"]
    assert answer["stageStates"] == []


@pytest.mark.parametrize("user_id", ["maker", "reader"])
async def test_record_details_tell_who_may_open_the_newest_version_all_of_it(world: World, user_id: str) -> None:
    answer = await _details(world, await _two_versions(world), user_id)
    assert answer["record"].items() >= (OF_THE_NEWEST | {"version": 2, "mimeType": "text/x-of-v2"}).items()
    assert answer["stageStates"] == [{"stage": "of the newest version"}]


async def test_record_details_leave_a_type_that_was_not_recorded_empty(world: World) -> None:
    report = await _two_versions(world)
    world.lose()
    world.graph.nodes[ARTIFACTS][report]["versions"] = None
    record = (await _details(world, report))["record"]
    assert (record["version"], record["sizeInBytes"], record["mimeType"]) == (1, None, None)


async def test_record_details_are_not_found_for_a_person_of_another_org(world: World) -> None:
    report = await _two_versions(world)
    world.graph.add_user("outsider")
    world.graph.access.user("outsider", "org-2")
    with pytest.raises(HTTPException) as refused:
        await _details(world, report, "outsider", "org-2")
    assert refused.value.status_code == 404


async def test_no_version_of_a_file_made_in_a_chat_gets_a_virtual_record(world: World) -> None:
    """A virtual record names no version, so a file read by one could not be held to the version a person may open."""
    report = await world.make(["other"])
    assert await world.make(["src"], content=b"v2") == report
    assert not world.graph.nodes[RECORDS][report].get("virtualRecordId")


# ---- the registry, which the model's tools and staged inputs read through ----


async def test_content_links_and_metadata_are_refused_as_not_found(world: World) -> None:
    report = await world.make(["src"])
    assert await world.content(report) == b"v1"
    world.lose()
    with pytest.raises(ArtifactNotFoundError) as closed:
        await world.registry.resolve(actor=MAKER, ref=report)
    with pytest.raises(ArtifactNotFoundError) as absent:
        await world.registry.resolve(actor=MAKER, ref="nope")
    assert str(closed.value).replace(report, "nope") == str(absent.value)
    assert not await world.opens(report)
    with pytest.raises(ArtifactNotFoundError):
        await world.registry.get_download_url(actor=MAKER, artifact_id=report)
    assert await world.registry.resolve_by_logical_name(MAKER, "report.md", conversation_id=CHAT) is None


async def test_the_model_is_neither_told_of_the_file_nor_given_its_text(world: World) -> None:
    report = await world.make(["src"])
    kept = await world.make(["other"], name="kept.md")
    manager = ArtifactManager({"org_id": ORG, "user_id": "maker", "conversation_id": CHAT})  # type: ignore[arg-type]
    manager._registry = lambda: world.registry  # type: ignore[method-assign]
    ok, body = await manager.get_artifact_content("report.md")
    assert ok and json.loads(body)["content"] == "v1"

    world.lose()
    for ref in (report, "report.md"):
        ok, body = await manager.get_artifact_content(ref)
        assert not ok and "No artifact found" in json.loads(body)["error"]
    ok, body = await manager.promote_artifact(report)
    assert not ok and "report.md" not in body
    # What `list_artifacts` and the reminder at the start of a turn are built from.
    listed = await world.registry.list_for_conversation(actor=MAKER, conversation_id=CHAT)
    assert [m.artifact_id for m in listed] == [kept]


async def _read_by_listing(world: World, **state: Any) -> dict[str, Any] | None:  # noqa: ANN401
    """What an answer says it read when its run did nothing but list the chat's files."""
    state = {"org_id": ORG, "user_id": "maker", "conversation_id": CHAT, **state}
    manager = ArtifactManager(state)  # type: ignore[arg-type]
    manager._registry = lambda: world.registry  # type: ignore[method-assign]
    ok, _ = await manager.list_artifacts()
    assert ok
    return sources_read_of_state(state)


async def test_an_answer_told_of_a_file_read_what_the_file_was_made_from(world: World) -> None:
    """A name can say what the records said. An answer written again is given no answer that names them."""
    _ = await world.make(["other"], name="budget-2027.md")
    _ = await world.make(["src"], name="budget-2027.md", content=b"v2")
    # The first version gave the file its name; the newest is the one listed.
    assert await _read_by_listing(world) == {"recordIds": ["other", "src"], "complete": True}
    # What the turn was given of the answers before it counts already.
    given = {"recordIds": ["other"], "complete": True}
    assert await _read_by_listing(world, sources_given=given) == {"recordIds": ["src"], "complete": True}
    assert await _read_by_listing(world, sources_given={"recordIds": ["other", "src"], "complete": True}) is None


@pytest.mark.parametrize("way", ["list", "reminder", "message"])
async def test_a_service_agent_s_run_is_told_of_the_files_the_agent_can_open_alone(world: World, way: str) -> None:
    """The others are not named, and the answer is as whole as if they were not there."""
    opened, closed = await world.make(["other"], name="open.md"), await world.make(["src"], name="closed.md")
    renamed = await world.make(["src"], name="first.md")
    _ = await world.make(["other"], name="first.md", content=b"v2")
    unknown = await world.make(None, name="unknown.md")
    world.lose(user_id="reader")

    async def told(**fields: Any) -> tuple[set[str], dict[str, Any] | None]:  # noqa: ANN401
        context = AgentContext(
            org_id=ORG, user_id="maker", user_email="m@example.com", conversation_id=CHAT, previous_conversations=[{}],
            graph_provider=world.graph, blob_store=world.blob, **fields,
        )
        state = context.tool_state
        if way == "list":
            manager = ArtifactManager(state)  # type: ignore[arg-type]
            manager._registry = lambda: world.registry  # type: ignore[method-assign]
            _, text = await manager.list_artifacts()
        elif way == "reminder":
            goal = SimpleNamespace(constraints=[])
            turn = SimpleNamespace(turn_index=0, scope=SimpleNamespace(run=SimpleNamespace(goal=goal)))
            with patch.object(AgentContext, "artifact_registry", world.registry):
                await artifact_context_reminder(context)(turn, AsyncMock())  # type: ignore[arg-type]
            text = " ".join(goal.constraints)
        else:
            refs = [InputArtifactRef(a) for a in (opened, closed, renamed, unknown)]
            text = await input_listing(world.registry, MAKER, refs, CHAT, state=state)
        names = {n for n in ("open.md", "closed.md", "first.md", "unknown.md") if n in text}
        return names, sources_read_of_state(state)

    as_agent = {"service_agent": True, "knowledge_user_id": "reader"}
    assert await told(**as_agent) == ({"open.md"}, {"recordIds": ["other"], "complete": True, "asAgent": True})
    # A run that reads as its asker is told of all of them.
    assert (await told())[0] == {"open.md", "closed.md", "first.md", "unknown.md"}
    world.restore(user_id="reader")
    names, read = await told(**as_agent)
    assert names == {"open.md", "closed.md", "first.md"}
    assert read == {"recordIds": ["other", "src"], "complete": True, "asAgent": True}


@pytest.mark.parametrize("way", ["id", "name", "engine input", "sandbox input", "stored result", "image"])
async def test_a_service_agent_s_run_is_given_the_content_of_the_files_it_is_told_of_alone(world: World, way: str) -> None:
    opened, closed = await world.make(["other"], name="open.md"), await world.make(["src"], name="closed.md")
    unknown = await world.make(None, name="unknown.md")
    # Of its own work it can't name every source of: nothing there it was not given.
    own = await world.make(None, name="own.md")
    [entry] = await world.registry.lineage.provenance_of(own)
    entry = entry.model_copy(update={"run_id": "run-now"})
    world.graph.nodes[ARTIFACTS][own]["provenance"] = json.dumps([entry.model_dump(mode="json", by_alias=True)])
    renamed = await world.make(["src"], name="first.md")
    _ = await world.make(["other"], name="first.md", content=b"v2")
    files = {"open.md": opened, "closed.md": closed, "unknown.md": unknown, "own.md": own, "first.md": renamed}
    world.lose(user_id="reader")

    async def given(**fields: Any) -> set[str]:  # noqa: ANN401
        context = AgentContext(
            org_id=ORG, user_id="maker", user_email="m@example.com", conversation_id=CHAT, run_id="run-now",
            graph_provider=world.graph, blob_store=world.blob, **fields,
        )
        state = context.tool_state
        manager = ArtifactManager(state)  # type: ignore[arg-type]
        manager._registry = lambda: world.registry  # type: ignore[method-assign]

        async def reads(name: str, artifact_id: str) -> bool:
            if way in ("id", "name"):
                return (await manager.get_artifact_content(artifact_id if way == "id" else name))[0]
            if way == "engine input":
                source = RegistryInputSource(
                    world.registry, MAKER, InMemoryBinaryObjectStore(), object_scope=lambda b: session_scope(b.tenant, b.scope), state=state,
                )
                try:
                    return bool(await source.resolve(RunBinding(ORG, CHAT, "run-now"), [InputArtifactRef(artifact_id)]))
                except EngineInputUnavailable as refused:
                    assert name not in str(refused)
                    return False
            if way == "sandbox input":
                return bool((await _resolve_input_artifacts(context, world.registry, [artifact_id]))[0])
            if way == "stored result":
                return await RegistryBackedStore(world.registry, MAKER, CHAT, holder=context).get(artifact_id) is not None
            image, _, _ = await ImageGenerator(state)._fetch_edit_source_image(  # type: ignore[arg-type]
                record_id=artifact_id, graph_provider=world.graph, blob_store=world.blob, org_id=ORG, user_id="maker",
            )
            return image is not None

        return {name for name, artifact_id in files.items() if await reads(name, artifact_id)}

    assert await given(service_agent=True, knowledge_user_id="reader") == {"open.md", "own.md"}
    # A run that reads as its asker is given what they may open.
    assert await given() == set(files)


@pytest.mark.parametrize("sources", [["src"], None], ids=["known", "unknown"])
@pytest.mark.parametrize("answer", ["promoted", "promoted already", "updated", "too large", "binary", "linked"])
async def test_an_answer_of_a_file_tool_that_names_a_file_counts_what_it_was_made_from(
    world: World, answer: str, sources: list[str] | None,
) -> None:
    """Each says the file's name and gives nothing of its content."""
    report = await world.make(sources, content=b"\x89PNG\xff\x00" if answer == "binary" else b"v1")
    doc, record = world.graph.nodes[ARTIFACTS][report], world.graph.nodes[RECORDS][report]
    if answer == "promoted":
        doc["visibility"] = "STAGING"
    elif answer == "too large":
        for node in (doc, record):
            node["sizeBytes"] = node["sizeInBytes"] = 6_000_000
    state: dict[str, Any] = {"org_id": ORG, "user_id": "maker", "conversation_id": CHAT}
    manager = ArtifactManager(state)  # type: ignore[arg-type]
    manager._registry = lambda: world.registry  # type: ignore[method-assign]
    if answer == "linked":
        graph = world.graph
        graph.get_record_by_id = AsyncMock(return_value=SimpleNamespace(
            id=report, org_id=ORG, record_name=record["recordName"], record_type=RecordType.ARTIFACT,
            origin=OriginTypes.UPLOAD, external_record_id=record["externalRecordId"], mime_type="text/markdown",
        ))
        state |= {"graph_provider": graph, "blob_store": MagicMock(get_record_page_url=AsyncMock(return_value="https://p"))}
        with patch("app.agents.actions.knowledge_graph.ops.scope.ids_outside_scope", AsyncMock(return_value=set())):
            link = await manager.get_record_download_url(report)
        ok, body = link.success, link.data
    elif answer == "updated":
        ok, body = await manager.update_artifact(report, "v2")
    elif answer.startswith("promoted"):
        ok, body = await manager.promote_artifact(report)
    else:
        ok, body = await manager.get_artifact_content(report)
    assert ok is (answer not in ("too large", "binary")), body
    assert "report.md" in body
    assert sources_read_of_state(state) == {"recordIds": sources or [], "complete": sources is not None}


async def test_a_list_of_more_sources_than_an_answer_can_name_names_the_most_and_is_not_whole(world: World) -> None:
    ids = [f"{i:036d}" for i in range(2 * MAX_SOURCES_READ)]
    shown = (await world.registry.resolve(actor=MAKER, ref=await world.make([])))
    halves = [frozenset(ids[:MAX_SOURCES_READ]), frozenset(ids[MAX_SOURCES_READ:])]
    files = [shown.model_copy(update={"source_record_ids": half, "owner_record_ids": half}) for half in halves]
    state: dict[str, Any] = {}
    note_listed_files(state, files[:1])
    # As many as an answer can name are named, and it is whole.
    assert sources_read_of_state(state) == {"recordIds": ids[:MAX_SOURCES_READ], "complete": True}
    note_listed_files(state, files)
    named = CitationJournal(SimpleNamespace(tool_state=state)).delta()["knownRecordIds"]
    assert [rid for rid in named if rid] == ids[:MAX_SOURCES_READ]
    assert "" in named
    assert (sources_read_of_state(state) or {})["complete"] is False


async def test_an_answer_told_of_a_file_of_unknown_sources_cannot_say_all_it_read(world: World) -> None:
    _ = await world.make(None)
    unknown = {"recordIds": [], "complete": False}
    assert await _read_by_listing(world) == unknown
    assert await _read_by_listing(world, sources_given={"recordIds": [], "complete": True}) == unknown
    # The answers before it can't say it either, and that is kept with them.
    assert await _read_by_listing(world, sources_given={"recordIds": [], "complete": False}) is None


async def test_a_record_its_maker_need_not_open_is_not_named_as_theirs(world: World) -> None:
    _ = await world.make(["src"], read_as_agent=True)
    assert await _read_by_listing(world) == {"recordIds": [], "complete": False}
    as_agent = await _read_by_listing(world, service_agent=True, knowledge_user_id="reader")
    assert as_agent == {"recordIds": ["src"], "complete": True, "asAgent": True}


async def test_a_list_asks_one_access_check_for_every_file_and_version(world: World) -> None:
    for i in range(12):
        _ = await world.make(["src" if i % 2 else "other"], name=f"r{i}.md")
        _ = await world.make(["other"], name=f"r{i}.md", content=b"v2")
    checks: list[list[str]] = []
    real = world.graph.check_access

    async def counted(user_key: str, org_id: str, **asked: Any) -> Any:  # noqa: ANN401
        checks.append(sorted(asked["node_ids"]))
        return await real(user_key, org_id, **asked)

    world.graph.check_access = counted  # type: ignore[method-assign]
    world.graph.batch_reads.clear()
    assert len(await world.registry.list_for_conversation(actor=MAKER, conversation_id=CHAT)) == 12
    assert checks == [["other", "src"]]
    checks.clear()
    page = await world.gallery.list(MAKER, ArtifactListQuery())
    assert len(page.items) == 12 and checks == [["other", "src"]]
    assert [c for c, _ in world.graph.batch_reads] == [ARTIFACTS]


@contextmanager
def _could_not_be_read() -> Iterator[None]:
    """The failed read is said as one, never as an answer, and what failed stays with it."""
    with pytest.raises(ArtifactLookupError) as unread:
        yield
    assert isinstance(unread.value.__cause__, ConnectionError)



async def test_an_outage_is_not_an_answer(world: World) -> None:
    report = await world.make(["src"])
    world.graph.access.fail_with(ConnectionError("graph down"))
    with _could_not_be_read():
        await world.content(report)
    with pytest.raises(ConnectionError):
        await world.gallery.list(MAKER, ArtifactListQuery())


# ---- the gallery, shares, record content and the chat's files ----


async def test_the_gallery_shows_only_what_is_open(world: World) -> None:
    report = await world.make(["src"])
    mixed = await world.make(["src"], name="mixed.md")
    _ = await world.make(["other"], name="mixed.md", content=b"v2")
    world.lose()
    page = await world.gallery.list(MAKER, ArtifactListQuery())
    assert [i.artifact_id for i in page.items] == [mixed]
    with pytest.raises(ArtifactNotFoundError):
        await world.gallery.get(MAKER, report)
    assert (await world.gallery.get(MAKER, mixed)).version == 2


@pytest.mark.parametrize("who", [MAKER, READER], ids=["maker", "reader"])
async def test_a_closed_file_is_in_no_total_not_even_searched_by_its_name(world: World, who: Actor) -> None:
    for name, source in (("budget-2027.md", "src"), ("notes.md", "other")):
        await world.give(await world.make([source], name=name))
    tab = "mine" if who is MAKER else "shared"

    async def totals(**asked: Any) -> tuple[int, int, int, dict[str, int]]:  # noqa: ANN401
        page = await world.gallery.list(who, ArtifactListQuery(**asked))
        return len(page.items), page.total_count, page.total_pages, page.counts

    def counted(n: int) -> dict[str, int]:
        return {"mine": 0, "shared": 0, "all": n, tab: n}

    for asked in ({"search": "budget-2027.md"}, {"search": "budget-2027.md", "ownership": tab}):
        assert await totals(**asked) == (1, 1, 1, counted(1))
        world.lose(user_id=who.user_id)
        assert await totals(**asked) == (0, 0, 0, counted(0))
        assert await totals() == (1, 1, 1, counted(1))
        world.restore(user_id=who.user_id)
    assert await totals(limit=1, page=2) == (1, 2, 2, counted(2))


async def test_a_file_that_is_closed_to_its_owner_can_be_unshared_but_not_shared(world: World) -> None:
    report = await world.make(["src"])
    _ = await world.sharing.list_members(MAKER, report)
    world.lose()
    with pytest.raises(ArtifactNotFoundError):
        await world.sharing.share(MAKER, report, ["reader"])
    with pytest.raises(ArtifactNotFoundError):
        await world.sharing.list_members(MAKER, report)
    # Deleting it asks the same right as before.
    assert await AccessPolicy(world.graph).authorize_write(MAKER, report)


async def test_the_record_content_check_and_the_chat_s_files(world: World) -> None:
    report = await world.make(["src"])
    authorizer = TieredRecordAuthorizer(world.graph, NoChatContentAccess())
    record = {**world.graph.nodes[RECORDS][report], "id": report}
    assert await authorizer.authorize(MAKER, record) == 1
    assert await authorizer.readable(MAKER, [report]) == {report}
    assert await world.viewer.decide(MAKER, [report]) == {report: "readable"}
    world.lose()
    with pytest.raises(RecordAccessDeniedError):
        await authorizer.authorize(MAKER, record)
    assert await authorizer.readable(MAKER, [report]) == set()
    assert (await world.viewer.decide(MAKER, [report]))[report] != "readable"


# ---- one answer on every way to a file ----


async def _asked(route: Awaitable[Any]) -> bool:
    """Whether an HTTP route gave the file; a refusal is the answer for a record that is not there."""
    try:
        _ = await route
    except HTTPException as refused:
        assert refused.status_code == 404, refused.detail
        return False
    return True


def _route_request(who: Actor) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": who.user_id, "orgId": who.org_id, "role": "admin" if who is ADMIN else "member"}
    return request


async def _record_routes(world: World, artifact_id: str, who: Actor) -> dict[str, bool]:
    """The record page's details and text. The text is there to give: were the file indexed, only the check is left."""
    from app.connectors.api import router

    fetched = AsyncMock(return_value={"ok": True, "records": [{"content": "indexed text"}]})
    published = AsyncMock(return_value=None)      # a publication that would disclose anything it is asked about
    with (
        patch.object(router, "_fetch_multiple_records_impl", fetched),
        patch.object(router, "_publication_raw_read", published),
        patch.object(router, "record_to_text", MagicMock(return_value="indexed text")),
        patch.object(router, "optional_redis", AsyncMock(return_value=None)),
        patch.object(router, "ParseNow", MagicMock()),
        patch.object(router, "connection_limit", MagicMock(return_value=None)),
        patch.object(router, "refuse_hidden_demo_record", AsyncMock()),
        patch.object(router, "refuse_outside_connection", AsyncMock()),
        patch.object(router, "hide_record_parents_outside_connection", AsyncMock()),
        patch.object(router, "hide_source_paths", MagicMock()),
    ):
        details = await _asked(router.get_record_by_id(
            artifact_id, _route_request(who), graph_provider=world.graph, x_record_content_open=None,
        ))
        text = await _asked(router.get_record_content(artifact_id, _route_request(who), graph_provider=world.graph))
    assert fetched.await_count == int(text)
    published.assert_not_awaited()
    return {"record details": details, "record text": text}


async def _ways(world: World, artifact_id: str, who: Actor) -> dict[str, bool]:
    """Every way to the file, or to its name, and whether `who` is given it there."""
    name = world.graph.nodes[ARTIFACTS][artifact_id]["name"]

    async def found(ask: Awaitable[Any]) -> bool:
        try:
            return await ask is not None
        except (ArtifactNotFoundError, RecordAccessDeniedError):
            return False

    async def authorized() -> bool:
        return await TieredRecordAuthorizer(world.graph).authorize(
            who, {**world.graph.nodes[RECORDS][artifact_id], "id": artifact_id},
        ) or True

    listed = await world.gallery.list(who, ArtifactListQuery())
    searched = await world.gallery.list(who, ArtifactListQuery(search=name))
    assert searched.total_count == searched.counts["all"] == len(searched.items)
    in_chat = await world.registry.list_for_conversation(actor=who, conversation_id=CHAT)
    return {
        "preview and download": await _asked(_stream(world, artifact_id, who.user_id)),
        **await _record_routes(world, artifact_id, who),
        "all artifacts": artifact_id in {item.artifact_id for item in listed.items},
        "search by name": artifact_id in {item.artifact_id for item in searched.items},
        "artifact details": await found(world.gallery.get(who, artifact_id)),
        "artifact versions": await found(world.gallery.list_versions(who, artifact_id)),
        "content": await found(world.content(artifact_id, who)),
        "link": await found(world.registry.get_download_url(actor=who, artifact_id=artifact_id)),
        "metadata": await found(world.registry.resolve(actor=who, ref=artifact_id)),
        "by name": await found(world.registry.resolve(actor=who, ref=name, conversation_id=CHAT)),
        "the chat's files": artifact_id in {made.artifact_id for made in in_chat},
        "a tool's record read": await found(authorized()),
        "many records at once": artifact_id in await TieredRecordAuthorizer(world.graph).readable(who, [artifact_id]),
    }


async def _given(world: World, artifact_id: str, who: Actor) -> bool:
    """The one answer every way gives."""
    ways = await _ways(world, artifact_id, who)
    assert len(set(ways.values())) == 1, ways
    return ways["preview and download"]


@pytest.mark.parametrize("read_as_agent", [False, True], ids=["read-as-the-asker", "read-as-a-service-agent"])
async def test_every_way_to_a_file_gives_one_answer(world: World, *, read_as_agent: bool) -> None:
    """A reader by their own access to what it was made from, whoever read it; its maker too, unless an agent did."""
    world.graph.add_user("stranger")
    world.graph.access.user("stranger", ORG).grant("src", user="stranger")
    report = await world.make(["src"], read_as_agent=read_as_agent)
    await world.give(report)
    assert await _given(world, report, MAKER)
    assert await _given(world, report, READER)
    assert not await _given(world, report, Actor(org_id=ORG, user_id="stranger"))      # opens the source, never given the file

    world.lose(user_id="reader")
    assert not await _given(world, report, READER)
    world.restore(user_id="reader")
    assert await _given(world, report, READER)

    world.lose()
    assert await _given(world, report, MAKER) is read_as_agent
    assert await _given(world, report, READER)


async def test_the_check_of_a_shared_chat_s_files_answers_about_their_sources_alone(world: World) -> None:
    """It is no way to a file: who is in the chat is its callers' to know, and nothing is given on its answer alone."""
    report, unknown = await world.make(["src"]), await world.make(None, name="unknown.md")

    async def says(artifact_id: str, who: Actor = READER) -> str:
        return (await world.viewer.decide(who, [artifact_id]))[artifact_id]

    assert (await says(report), await _given(world, report, READER)) == ("readable", False)
    await world.give(report)
    assert (await says(report), await _given(world, report, READER)) == ("readable", True)
    world.lose(user_id="reader")
    assert (await says(report), await _given(world, report, READER)) == ("denied", False)
    assert (await says(report, MAKER), await says(unknown, MAKER)) == ("readable", "readable")
    # Another organization's file is answered as one that is not there.
    elsewhere = Actor(org_id="org-2", user_id="reader")
    assert await says(unknown) == await says("made-up") == await says(report, elsewhere) == "unresolved"


async def test_an_admin_is_given_a_file_as_any_other_reader(world: World) -> None:
    world.graph.add_user("admin")
    world.graph.access.user("admin", ORG).grant("src", user="admin")
    report = await world.make(["src"])
    assert not await _given(world, report, ADMIN)      # opens the source, never given the file
    await world.give(report, "admin")
    assert await _given(world, report, ADMIN)
    world.lose(user_id="admin")
    assert not await _given(world, report, ADMIN)


async def test_not_known_is_the_maker_s_alone_and_known_to_have_none_is_everyone_s_it_is_shared_with(world: World) -> None:
    before = await world.make(None, name="before.md", recorded=False)
    unknown = await world.make(None, name="unknown.md")
    named = await world.make(None, name="named.md", named_record_ids=["other"])
    none = await world.make([], name="none.md")
    for artifact_id in (before, unknown, named, none):
        await world.give(artifact_id)
        assert await _given(world, artifact_id, MAKER)
    assert [await _given(world, a, READER) for a in (before, unknown, named, none)] == [False, False, False, True]


async def test_an_older_version_still_open_is_shown_as_it_was(world: World) -> None:
    report = await world.make(["other"], content=b"first")
    _ = await world.make(None, content=b"a longer second version")
    await world.give(report)
    # The indexed text is the current version's, so it is not theirs; every other way gives the older one.
    ways = await _ways(world, report, READER)
    assert [way for way, given in ways.items() if not given] == ["record text"]
    assert (await _stream(world, report, "reader"))[1] == 1
    with pytest.raises(HTTPException) as closed:
        await _stream(world, report, "reader", version=2)
    assert closed.value.status_code == 404

    [listed] = (await world.gallery.list(READER, ArtifactListQuery())).items
    detail = await world.gallery.get(READER, report)
    for shown in (listed, detail):
        assert (shown.version, shown.size_in_bytes, shown.name) == (1, len(b"first"), "report.md")
    assert [v.version for v in detail.versions] == [1]
    assert await world.content(report, READER) == b"first"
    assert await world.content(report) == b"a longer second version"


async def test_a_version_written_while_a_list_is_read_is_closed_until_its_sources_are(world: World) -> None:
    """The list has the file's row and asks for its sources after: a version made between has none yet."""
    report = await world.make(["other"])
    await world.give(report)
    stale = {**world.graph.nodes[ARTIFACTS][report], "_key": report}
    _ = await world.make(None, content=b"v2", recorded=False)
    withheld = (await withheld_versions(world.graph, READER, [stale]))[report]
    assert (1 in withheld, 2 in withheld) == (False, True)


async def test_an_edited_image_was_made_from_what_the_first_one_was_made_from(world: World) -> None:
    """Edited by its id in a chat that read none of it: the new version holds the picture, so it opens as that did."""
    from app.agents.actions.image_generator import image_generator as images

    picture = await world.make(["src"], name="chart.png")
    await world.give(picture)
    state = {
        "org_id": ORG, "user_id": "maker", "conversation_id": "conv-2", "all_tool_results": [],
        "graph_provider": world.graph, "blob_store": world.blob, "config_service": MagicMock(),
    }
    model = SimpleNamespace(provider="p", model="m", edit=AsyncMock(return_value=[b"edited"]))
    uploads: list[Awaitable[Any]] = []
    with (
        patch.object(images, "get_image_generation_config", AsyncMock(return_value={"provider": "p"})),
        patch("app.utils.llm.build_image_generation_model", AsyncMock(return_value=model)),
        patch.object(images, "register_task", lambda _chat, task: uploads.append(task)),
    ):
        ok, _ = await images.ImageGenerator(state).generate_image("add a title", file_name="chart", record_id=picture)
        assert ok
        for upload in uploads:
            await upload

    assert await world.content(picture, READER, 2) == b"edited"
    world.lose(user_id="reader")
    assert not await world.opens(picture, READER, 2)
    assert await world.opens(picture, MAKER, 2)
    # The answer that made it says what it took in.
    read = sources_read_of_state(state)
    assert read is not None and read["recordIds"] == ["src"]


async def test_an_image_edited_from_one_whose_sources_are_not_known_stays_with_its_maker(world: World) -> None:
    from app.agents.actions.image_generator import image_generator as images

    picture = await world.make(None, name="chart.png")
    await world.give(picture)
    state = {
        "org_id": ORG, "user_id": "maker", "conversation_id": "conv-2", "all_tool_results": [],
        "graph_provider": world.graph, "blob_store": world.blob, "config_service": MagicMock(),
    }
    model = SimpleNamespace(provider="p", model="m", edit=AsyncMock(return_value=[b"edited"]))
    uploads: list[Awaitable[Any]] = []
    with (
        patch.object(images, "get_image_generation_config", AsyncMock(return_value={"provider": "p"})),
        patch("app.utils.llm.build_image_generation_model", AsyncMock(return_value=model)),
        patch.object(images, "register_task", lambda _chat, task: uploads.append(task)),
    ):
        ok, _ = await images.ImageGenerator(state).generate_image("add a title", file_name="chart", record_id=picture)
        assert ok
        for upload in uploads:
            await upload

    assert await world.content(picture, MAKER, 2) == b"edited"
    assert not await world.opens(picture, READER, 2)
    # What the run makes next can have been drawn from it too.
    assert request_sources(state) is None


async def _edited_twice_at_once(
    world: World, monkeypatch: pytest.MonkeyPatch, sources: list[str] | None, second_stored: Callable[[str], Awaitable[None]],
) -> str:
    """The second edit is stored while the first still waits to learn what the picture was made from."""
    from app.agents.actions.image_generator import image_generator as images
    from app.services.artifact_registry.lineage import LineageTracker

    picture = await world.make(sources, name="chart.png")
    await world.give(picture)
    state = {
        "org_id": ORG, "user_id": "maker", "conversation_id": "conv-2", "all_tool_results": [],
        "graph_provider": world.graph, "blob_store": world.blob, "config_service": MagicMock(),
    }
    asked, answer = asyncio.Event(), asyncio.Event()
    look = LineageTracker.opened_sources

    async def first_is_slow(self: LineageTracker, *args: Any) -> Any:  # noqa: ANN401
        if not asked.is_set():
            asked.set()
            await answer.wait()
        return await look(self, *args)

    monkeypatch.setattr(LineageTracker, "opened_sources", first_is_slow)
    model = SimpleNamespace(provider="p", model="m", edit=AsyncMock(side_effect=[[b"second edit"], [b"first edit"]]))
    uploads: list[Awaitable[Any]] = []
    with (
        patch.object(images, "get_image_generation_config", AsyncMock(return_value={"provider": "p"})),
        patch("app.utils.llm.build_image_generation_model", AsyncMock(return_value=model)),
        patch.object(images, "register_task", lambda _chat, task: uploads.append(task)),
    ):
        first = asyncio.create_task(images.ImageGenerator(state).generate_image("in blue", file_name="chart", record_id=picture))
        await asked.wait()
        ok, _ = await images.ImageGenerator(state).generate_image("in red", file_name="chart", record_id=picture)
        assert ok
        await uploads[0]
        await second_stored(picture)
        answer.set()
        assert (await first)[0]
        await uploads[1]
    return picture


async def test_an_image_edited_twice_at_once_has_the_sources_both_times(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def second_stored(picture: str) -> None:
        assert await world.content(picture, READER, 2) == b"second edit"
        world.lose(user_id="reader")
        assert not await world.opens(picture, READER, 2)

    picture = await _edited_twice_at_once(world, monkeypatch, ["src"], second_stored)
    assert not await world.opens(picture, READER, 3)


async def test_two_edits_at_once_of_an_image_with_unknown_sources_both_stay_with_its_maker(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def second_stored(picture: str) -> None:
        assert await world.content(picture, MAKER, 2) == b"second edit"
        assert not await world.opens(picture, READER, 2)

    picture = await _edited_twice_at_once(world, monkeypatch, None, second_stored)
    assert await world.opens(picture, MAKER, 3)
    assert not await world.opens(picture, READER, 3)


async def test_a_check_that_cannot_be_made_says_to_try_again_and_names_nothing(world: World) -> None:
    from app.connectors.api import router

    report = await world.make(["src"])
    await world.give(report)
    world.graph.nodes[CollectionNames.ORGS.value][ORG] = {"_key": ORG}
    world.graph.access.fail_with(ConnectionError("graph down"))
    for route in (
        _stream(world, report, "reader"),
        router.get_record_by_id(report, _route_request(READER), graph_provider=world.graph, x_record_content_open=None),
        router.get_record_content(report, _route_request(READER), graph_provider=world.graph),
    ):
        with pytest.raises(HTTPException) as down:
            _ = await route
        assert down.value.status_code == 503
        assert "report" not in str(down.value.detail)
    for ask in (world.gallery.list(READER, ArtifactListQuery()), world.viewer.decide(READER, [report])):
        with pytest.raises(ConnectionError):
            _ = await ask


async def test_a_member_of_another_org_is_given_nothing_whatever_it_was_made_from(world: World) -> None:
    outsider = Actor(org_id="org-2", user_id="outsider")
    world.graph.add_user("outsider")
    world.graph.access.user("outsider", "org-2")
    for sources, name in (([], "none.md"), (None, "unknown.md"), (["src"], "known.md")):
        report = await world.make(sources, name=name)
        await world.give(report, "outsider")
        assert not await world.opens(report, outsider)
        assert (await world.gallery.list(outsider, ArtifactListQuery())).total_count == 0
        assert (await world.viewer.decide(outsider, [report]))[report] == "unresolved"
        assert await _record_routes(world, report, outsider) == {"record details": False, "record text": False}


# ---- nothing lost, nothing changed ----


@pytest.mark.parametrize(
    "sources", [["other"], [], None], ids=["open-source", "no-source", "not-known"],
)
async def test_a_file_with_nothing_lost_stays_open(world: World, sources: list[str] | None) -> None:
    report = await world.make(sources)
    world.lose()
    assert await world.content(report) == b"v1"
    assert (await _stream(world, report))[0] == b"bytes"
    assert (await world.gallery.get(MAKER, report)).artifact_id == report
    assert await world.viewer.decide(MAKER, [report]) == {report: "readable"}


async def test_a_file_from_the_person_s_own_upload_stays_open(world: World) -> None:
    world.graph.add_record("upload", org_id=ORG, readers=("maker",))
    report = await world.make(["upload"])
    world.lose()
    assert await world.opens(report)


async def test_a_listing_that_named_a_folder_does_not_close_the_file(world: World) -> None:
    """A folder or an app is no record; the access check answers for its id all the same."""
    report = await world.make(None, named_record_ids=["folder-1"])
    real = world.graph.check_access

    async def with_folder(user_key: str, org_id: str, **asked: Any) -> Any:  # noqa: ANN401
        check = await real(user_key, org_id, **asked)
        return SimpleNamespace(node_ids=check.node_ids | ({"folder-1"} & set(asked["node_ids"])))

    world.graph.check_access = with_folder  # type: ignore[method-assign]
    assert await world.opens(report)


# ---- not known ----


async def test_a_version_with_no_entry_is_not_known_and_stays_its_owner_s_alone(world: World) -> None:
    """Files from before sources were recorded: nothing says what they were made from, so nothing is claimed."""
    report = await world.make(None, recorded=False)
    await world.give(report)
    assert await world.opens(report)
    assert not await world.opens(report, READER)
    assert await world.viewer.decide(READER, [report]) == {report: "unresolved"}
    assert world.graph.nodes[ARTIFACTS][report].get("provenance") is None


async def test_not_known_is_stored_as_not_known_and_keeps_what_was_named(world: World) -> None:
    """A tool whose content names no record hides the rest, not the source that is known."""
    report = await world.make(None, named_record_ids=["src"])
    [entry] = json.loads(world.graph.nodes[ARTIFACTS][report]["provenance"])
    assert entry["sourceRecordIds"] is None and entry["namedRecordIds"] == ["src"]
    assert await world.opens(report)
    world.lose()
    assert not await world.opens(report)


async def test_a_second_write_of_the_version_never_drops_a_named_source(world: World) -> None:
    report = await world.make(["src"])
    await world.record(report, 1, None)
    await world.record(report, 1, [])
    world.lose()
    assert not await world.opens(report)


# ---- a report made from a report ----


async def test_a_report_takes_over_the_sources_of_the_one_it_was_made_from_over_every_step(world: World) -> None:
    first = await world.make(["src"], name="first.md")
    second = await world.make(None, name="second.md", input_artifacts=[ArtifactVersionPin(artifact_id=first, version=1)])
    third = await world.make(["other"], name="third.md", input_artifacts=[ArtifactVersionPin(artifact_id=second, version=1)])
    assert await world.opens(third)
    world.lose()
    assert [await world.opens(a) for a in (first, second, third)] == [False, False, False]
    world.restore()
    assert [await world.opens(a) for a in (first, second, third)] == [True, True, True]


async def test_sources_of_a_file_taken_in_that_cannot_be_read_are_not_known(world: World) -> None:
    first = await world.make(["src"], name="first.md")
    report = await world.make(["other"], recorded=False)
    world.graph.failing.add("get_nodes_by_field_in")
    await world.record(report, 1, ["other"], input_artifacts=[ArtifactVersionPin(artifact_id=first, version=1)])
    world.graph.failing.clear()
    await world.give(report)
    [entry] = await world.registry.lineage.provenance_of(report)
    assert (entry.source_record_ids, entry.named_record_ids) == (None, ["other"])
    assert await world.opens(report, MAKER)
    assert not await world.opens(report, READER)


@pytest.mark.parametrize("parent", ["sources not known", "no entry for the version", "no such file", "another org's"])
async def test_a_file_made_from_one_whose_sources_are_not_known_has_unknown_sources(world: World, parent: str) -> None:
    known = await world.make(["src"], name="known.md")
    first = await world.make(None, name="first.md", recorded=parent != "no entry for the version")
    if parent == "another org's":
        await world.record(first, 1, [])
        world.graph.nodes[ARTIFACTS][first]["orgId"] = "org-2"
    pins = [
        ArtifactVersionPin(artifact_id=known, version=1),
        ArtifactVersionPin(artifact_id="gone" if parent == "no such file" else first, version=1),
    ]
    report = await world.make(["other"], input_artifacts=pins)
    await world.give(report)
    [entry] = await world.registry.lineage.provenance_of(report)
    assert (entry.source_record_ids, entry.named_record_ids) == (None, ["other", "src"])
    assert await world.opens(report, MAKER)
    assert not await world.opens(report, READER)


@pytest.mark.parametrize("ask", ["list", "name", "resolve"])
async def test_a_file_whose_access_cannot_be_read_is_not_left_out(
    world: World, monkeypatch: pytest.MonkeyPatch, ask: str,
) -> None:
    """One that is denied or gone is."""
    report = await world.make(["src"])
    registry = world.registry

    async def found() -> bool:
        if ask == "list":
            return bool(await registry.list_for_conversation(actor=MAKER, conversation_id=CHAT))
        if ask == "name":
            return await registry.resolve_by_logical_name(MAKER, "report.md", conversation_id=CHAT) is not None
        try:
            return bool(await registry.resolve(actor=MAKER, ref=report, conversation_id=CHAT))
        except ArtifactNotFoundError:
            return False

    assert await found()

    down = AsyncMock(side_effect=PermissionVerificationUnavailableError())
    with monkeypatch.context() as patched:
        patched.setattr(registry.access, "authorize_version", down)
        with pytest.raises(PermissionVerificationUnavailableError):
            _ = await found()
    world.lose()
    assert not await found()


@pytest.mark.parametrize("read", ["get_document", "get_nodes_by_field_in", "get_edges_to_node"])
async def test_one_read_that_fails_while_the_sources_are_stored_is_made_again(
    world: World, monkeypatch: pytest.MonkeyPatch, read: str,
) -> None:
    first = await world.make(["src"], name="first.md")
    report = await world.make(["other"], recorded=False)
    real, failed = getattr(world.graph, read), []

    async def once(*args: Any, **asked: Any) -> Any:  # noqa: ANN401
        if not failed:
            failed.append(read)
            raise ConnectionError("graph down")
        return await real(*args, **asked)

    monkeypatch.setattr(world.graph, read, once)
    await world.record(report, 1, ["other"], input_artifacts=[ArtifactVersionPin(artifact_id=first, version=1)])
    [entry] = await world.registry.lineage.provenance_of(report)
    assert failed == [read]
    assert (entry.source_record_ids, entry.named_record_ids) == (["other"], ["other", "src"])


async def test_the_sources_of_a_file_are_no_answer_while_the_store_is_down(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await world.make(["src"])
    assert await world.registry.lineage.sources_of(ORG, [report]) == {report: frozenset({"src"})}

    async def down(*_: Any, raise_on_error: bool = False, **__: Any) -> dict | None:  # noqa: ANN401
        if raise_on_error:
            raise ConnectionError("graph down")
        return None

    monkeypatch.setattr(world.graph, "get_document", down)
    with _could_not_be_read():
        _ = await world.registry.lineage.sources_of(ORG, [report])


@pytest.mark.parametrize("who", [MAKER, READER], ids=["maker", "reader"])
async def test_a_permission_that_cannot_be_read_is_not_a_missing_one(world: World, who: Actor) -> None:
    report = await world.make(["src"])
    await world.give(report)
    real = world.graph.get_edge

    async def down(**asked: Any) -> dict | None:  # noqa: ANN401
        if asked.get("raise_on_error"):
            raise ConnectionError("graph down")
        return None

    world.graph.get_edge = down  # type: ignore[method-assign]
    with _could_not_be_read():
        await world.content(report, who)
    world.graph.get_edge = real  # type: ignore[method-assign]
    assert await world.opens(report, who)


async def test_only_the_version_that_was_read_counts(world: World) -> None:
    first = await world.make(["src"], name="first.md")
    _ = await world.make(["other"], name="first.md", content=b"v2")
    second = await world.make([], name="second.md", input_artifacts=[ArtifactVersionPin(artifact_id=first, version=2)])
    world.lose()
    assert await world.opens(second)


async def test_an_earlier_answer_s_source_already_closed_does_not_close_a_new_file(world: World) -> None:
    """What the chat was handed counts as far as the owner could open it when the file was written."""
    world.lose()
    report = await world.make([], given_record_ids=["src", "other"])
    assert await world.opens(report)
    world.lose("other")
    assert not await world.opens(report)


async def test_one_lost_since_the_run_started_is_named_unless_the_record_is_gone(world: World) -> None:
    world.graph.add_record("deleted", org_id=ORG)
    world.graph.nodes[RECORDS]["deleted"]["isDeleted"] = True
    world.graph.add_record("foreign", org_id="org-2")
    world.lose()
    report = await world.make(None, opened_record_ids=["src", "other", "deleted", "foreign", "no-record"])
    [entry] = json.loads(world.graph.nodes[ARTIFACTS][report]["provenance"])
    assert entry["namedRecordIds"] == ["other", "src"]
    assert "openedRecordIds" not in entry
    assert not await world.opens(report)
    world.restore()
    assert await world.opens(report)


# ---- a shared report ----


async def test_a_reader_is_judged_by_their_own_access(world: World) -> None:
    report = await world.make(["src"])
    await world.give(report)
    assert await world.opens(report, READER)
    world.lose(user_id="reader")
    assert not await world.opens(report, READER)
    assert await world.opens(report, MAKER)
    with pytest.raises(HTTPException) as refused:
        await _stream(world, report, "reader")
    assert refused.value.status_code == 404


async def test_the_maker_does_not_get_it_back_through_the_share(world: World) -> None:
    report = await world.make(["src"])
    await world.give(report)
    world.lose()
    await world.give(report, "maker")
    assert await world.opens(report, READER)
    assert not await world.opens(report, MAKER)
    # Nor through a copy the reader makes and shares back.
    [copied] = await world.copier.copy(
        actor=READER, from_conversation_id=CHAT, to_conversation_id="conv-2", refs=[CopyRequest(report, 1)],
    )
    assert copied.copy_id is not None
    await world.give(copied.copy_id, "maker")
    assert await world.opens(copied.copy_id, READER)
    assert not await world.opens(copied.copy_id, MAKER)
    world.lose(user_id="reader")
    assert not await world.opens(copied.copy_id, READER)


async def test_a_copy_of_a_closed_file_is_refused_and_an_open_copy_closes_with_its_source(world: World) -> None:
    report = await world.make(["src"])
    [mine] = await world.copier.copy(
        actor=MAKER, from_conversation_id=CHAT, to_conversation_id="conv-2", refs=[CopyRequest(report, 1)],
    )
    forked = await world.registry.copy_to_conversation(
        actor=MAKER, artifact_id=report, up_to_version=1, conversation_id="conv-3",
    )
    world.lose()
    assert not await world.opens(str(mine.copy_id))
    assert not await world.opens(forked.artifact_id)
    [refused] = await world.copier.copy(
        actor=MAKER, from_conversation_id=CHAT, to_conversation_id="conv-4", refs=[CopyRequest(report, 1)],
    )
    assert refused.copy_id is None and refused.reason == "not_permitted"
    with pytest.raises(ArtifactNotFoundError):
        await world.registry.copy_to_conversation(
            actor=MAKER, artifact_id=report, up_to_version=1, conversation_id="conv-5",
        )


async def test_a_failed_owner_read_is_not_an_answer_and_no_copy_is_made_on_it(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read as "not the owner's", a copy made then would keep the rules of someone else's file for good."""
    report = await world.make(None, named_record_ids=["src"])
    read = world.graph.get_edge

    async def down(*, raise_on_error: bool = False, **_: Any) -> dict | None:  # noqa: ANN401
        if raise_on_error:
            raise ConnectionError("store unreachable")
        return None

    async def copy() -> Any:  # noqa: ANN401
        return await world.registry.copy_to_conversation(
            actor=MAKER, artifact_id=report, up_to_version=1, conversation_id="conv-2",
        )

    monkeypatch.setattr(world.graph, "get_edge", down)
    with _could_not_be_read():
        await world.content(report)
    with _could_not_be_read():
        await copy()
    monkeypatch.setattr(world.graph, "get_edge", read)
    assert await world.opens((await copy()).artifact_id)


# ---- a source published to the maker ----


@pytest.fixture
async def published(world: World) -> AsyncIterator[KnowledgePublications]:
    """`src` is closed to the maker and to the reader, and published to both of them for answers only."""
    service = publications_over(world.graph, {"apps/kb-1": {"src"}})
    await publish(service, "apps/kb-1", {"maker", "reader"}, "answer_only", pid="p1")
    world.lose()
    world.lose(user_id="reader")
    with patch("app.harness.knowledge.service.KnowledgePublications", return_value=service):
        yield service


async def test_a_file_made_from_a_published_record_is_its_maker_s_while_the_publication_holds(
    world: World, published: KnowledgePublications,
) -> None:
    report = await world.make(["src"])
    assert await world.opens(report)
    assert [i.artifact_id for i in (await world.gallery.list(MAKER, ArtifactListQuery())).items] == [report]
    # The record itself stays closed.
    assert await TieredRecordAuthorizer(world.graph).readable(MAKER, ["src"]) == set()
    await published.directory.revoke(ORG, "p1", by="owner", now_ms=NOW)
    assert not await world.opens(report)


async def test_another_reader_it_is_published_to_as_well_does_not_get_the_file(
    world: World, published: KnowledgePublications,
) -> None:
    report = await world.make(["src"])
    await world.give(report)
    assert not await world.opens(report, READER)
    assert (await world.viewer.decide(READER, [report]))[report] == "denied"


async def test_a_source_that_is_not_published_still_closes_it(world: World, published: KnowledgePublications) -> None:
    report = await world.make(["src", "other"])
    assert await world.opens(report)
    world.lose("other")
    assert not await world.opens(report)


async def test_a_copy_of_another_person_s_file_takes_the_right_to_open_its_sources(
    world: World, published: KnowledgePublications,
) -> None:
    world.restore()
    world.restore(user_id="reader")
    report = await world.make(["src"])
    await world.give(report)
    refs = [CopyRequest(report, 1)]
    [theirs] = await world.copier.copy(actor=READER, from_conversation_id=CHAT, to_conversation_id="conv-2", refs=refs)
    [own] = await world.copier.copy(actor=MAKER, from_conversation_id=CHAT, to_conversation_id="conv-3", refs=refs)
    for copy, user in ((theirs, "reader"), (own, "maker")):
        world.graph.access.grant(str(copy.copy_id), user=user, role="OWNER")
    assert await world.opens(str(theirs.copy_id), READER)
    world.lose()
    world.lose(user_id="reader")
    assert not await world.opens(str(theirs.copy_id), READER)
    assert await world.opens(str(own.copy_id), MAKER)


async def test_a_published_source_of_an_earlier_answer_is_named(world: World, published: KnowledgePublications) -> None:
    world.graph.nodes[CollectionNames.USERS.value]["maker"] = {"_key": "maker", "userId": "maker"}
    report = await world.make([], given_record_ids=["src"])
    [entry] = await world.registry.lineage.provenance_of(report)
    assert entry.named_record_ids == ["src"]
    await published.directory.revoke(ORG, "p1", by="owner", now_ms=NOW)
    assert not await world.opens(report)


@pytest.mark.parametrize(
    ("container", "read"),
    [(container, read) for container, reads in DISCLOSED_READS.items() for read in reads],
)
async def test_a_failed_read_while_the_file_is_written_leaves_no_source_out(
    world: World, container: str, read: str,
) -> None:
    """`shared` is closed to the maker and may be published to them: when that can't be read, the file needs it."""
    world.graph.nodes[CollectionNames.USERS.value]["maker"] = {"_key": "maker", "userId": "maker"}
    world.graph.add_record("shared", org_id=ORG)
    service = FailingReads(container, read, reader="maker").publications()
    with patch("app.harness.knowledge.service.KnowledgePublications", return_value=service):
        report = await world.make([], given_record_ids=["shared"])
    [entry] = await world.registry.lineage.provenance_of(report)
    assert entry.named_record_ids == ["shared"]
    assert not await world.opens(report)


async def test_publications_that_cannot_be_read_are_no_answer(world: World, published: KnowledgePublications) -> None:
    report = await world.make(["src"])
    published.principal = AsyncMock(side_effect=ConnectionError("down"))  # type: ignore[method-assign]
    with _could_not_be_read():
        await world.content(report)


async def test_what_is_made_from_the_file_next_names_the_published_source(
    world: World, published: KnowledgePublications,
) -> None:
    report = await world.make(["src"])
    assert await world.registry.lineage.opened_sources(MAKER, [(report, 1)]) == {"src"}
    await published.directory.revoke(ORG, "p1", by="owner", now_ms=NOW)
    assert await world.registry.lineage.opened_sources(MAKER, [(report, 1)]) == set()


# ---- deleted sources, and versions ----


async def test_a_deleted_source_closes_the_file_and_a_tombstone_still_says_so(world: World) -> None:
    report = await world.make(["src"])
    world.graph.nodes[RECORDS]["src"]["isDeleted"] = True
    assert not await world.opens(report)
    # Once the delete has taken the file's bytes, what is left is the notice.
    world.graph.nodes[ARTIFACTS][report]["lifecycleStatus"] = LifecycleStatus.SOURCE_REMOVED.value
    assert (await world.gallery.get(MAKER, report)).artifact_id == report


async def test_each_version_is_judged_by_its_own_sources(world: World) -> None:
    report = await world.make(["src"])
    _ = await world.make(["other"], content=b"v2")
    world.lose()
    assert await world.content(report) == b"v2"
    assert not await world.opens(report, version=1)
    # Written by hand, with nothing recorded: it opens, and version 1 stays closed.
    _ = await world.registry.add_version(actor=MAKER, artifact_id=report, content=b"by hand")
    assert await world.content(report) == b"by hand"
    assert not await world.opens(report, version=1)
    # Version 1 put back: the new version is as closed as the one it repeats.
    put_back = await world.make([], content=b"v1", input_artifacts=[])
    await world.record(put_back, 4, None, named_record_ids=["src"])
    assert not await world.opens(report, version=4)
    assert await world.content(report) == b"by hand"


async def test_a_new_version_can_be_written_over_a_closed_one(world: World) -> None:
    report = await world.make(["src"])
    world.lose()
    again = await world.make(["other"], content=b"v2")
    assert again == report
    assert await world.content(report) == b"v2"


async def test_the_description_goes_with_the_first_version(world: World) -> None:
    report = await world.make(["src"])
    world.graph.nodes[ARTIFACTS][report]["description"] = "what the first version says"
    _ = await world.make(["other"], content=b"v2")
    [before] = await world.registry.list_for_conversation(actor=MAKER, conversation_id=CHAT)
    assert before.description == "what the first version says"
    world.lose()
    [after] = await world.registry.list_for_conversation(actor=MAKER, conversation_id=CHAT)
    assert (after.version, after.description) == (2, "")
    assert (await world.gallery.get(MAKER, report)).description == ""


# ---- what was written with the first version goes with it ----

NAMED = "lisbon-office.md"
NEUTRAL = "Untitled file.md"


async def _renamed(world: World) -> str:
    """Version 1 made from `src`, version 2 from `other`: who can't open `src` may open version 2 only."""
    report = await world.make(["src"], name=NAMED)
    world.graph.nodes[ARTIFACTS][report]["description"] = "what the first version says"
    assert await world.make(["other"], name=NAMED, content=b"v2") == report
    await world.give(report)
    return report


async def _chat_check(world: World, artifact_id: str, who: Actor) -> dict[str, str]:
    """The names a chat's record check answers with."""
    from app.api.routes import chatbot

    request = MagicMock()
    request.json = AsyncMock(return_value={"recordIds": [artifact_id]})
    with (
        patch.object(chatbot, "readable_for_reader", AsyncMock(return_value={artifact_id: NAMED})),
        patch.object(chatbot, "deleted_among", AsyncMock(return_value=set())),
        patch.object(chatbot, "published_to_reader", AsyncMock(return_value=set())),
    ):
        answer = await chatbot.check_viewer_record_access(
            request, world.graph, {"orgId": who.org_id, "userId": who.user_id},
        )
    return answer["names"]


async def _names(world: World, report: str, who: Actor) -> dict[str, str]:
    """What the file is called on every way that names it."""
    [listed] = (await world.gallery.list(who, ArtifactListQuery())).items
    detail = await world.gallery.get(who, report)
    [in_chat] = await world.registry.list_for_conversation(actor=who, conversation_id=CHAT)
    by_id = await world.registry.resolve(actor=who, ref=report)
    return {
        "all artifacts": listed.name, "all artifacts, logical": listed.logical_name,
        "artifact details": detail.name, "artifact details, logical": detail.logical_name,
        "record details": (await _details(world, report, who.user_id))["record"]["recordName"],
        "the chat's files": in_chat.name, "the chat's files, logical": in_chat.logical_name,
        "metadata": by_id.name, "metadata, logical": by_id.logical_name,
        "the chat's record check": (await _chat_check(world, report, who))[report],
    }


@pytest.mark.parametrize("who", [MAKER, READER], ids=["maker", "reader"])
async def test_a_file_s_name_goes_with_the_first_version(world: World, who: Actor) -> None:
    report = await _renamed(world)
    assert set((await _names(world, report, who)).values()) == {NAMED}
    world.lose(user_id=who.user_id)
    world.graph.nodes[ARTIFACTS][report]["resultSchema"] = {"title": NAMED}
    assert (await world.registry.resolve(actor=who, ref=report)).result_schema is None
    names = await _names(world, report, who)
    assert names.pop("the chat's record check") == "Untitled file"
    assert set(names.values()) == {NEUTRAL}, names
    world.restore(user_id=who.user_id)
    assert set((await _names(world, report, who)).values()) == {NAMED}


@pytest.mark.parametrize("who", [MAKER, READER], ids=["maker", "reader"])
async def test_a_file_is_not_found_by_a_name_it_is_not_shown_under(world: World, who: Actor) -> None:
    report = await _renamed(world)

    async def found(search: str) -> tuple[int, int, int]:
        page = await world.gallery.list(who, ArtifactListQuery(search=search))
        return len(page.items), page.total_count, page.counts["all"]

    assert await found("lisbon") == (1, 1, 1)
    assert (await world.registry.resolve(actor=who, ref=NAMED, conversation_id=CHAT)).artifact_id == report
    world.lose(user_id=who.user_id)
    assert await found("lisbon") == (0, 0, 0)
    with pytest.raises(ArtifactNotFoundError):
        await world.registry.resolve(actor=who, ref=NAMED, conversation_id=CHAT)
    assert (await world.gallery.list(who, ArtifactListQuery())).total_count == 1


async def test_its_place_in_a_list_by_name_tells_nothing_of_the_name(world: World) -> None:
    report = await _renamed(world)
    others = [await world.make(["other"], name=name) for name in ("a.md", "z.md")]
    world.lose()
    listed = await world.gallery.list(MAKER, ArtifactListQuery(sort_by="name", sort_order="asc"))
    assert [item.artifact_id for item in listed.items] == [*others, report]


async def test_a_copy_describes_the_version_it_was_made_from(world: World) -> None:
    report = await _renamed(world)
    assert await world.make(["src"], name=NAMED, content=b"v3") == report
    # The type the newest version was saved with: not the one of the version copied.
    world.graph.nodes[RECORDS][report]["mimeType"] = "text/x-newest"
    world.lose()

    async def copied(version: int) -> dict:
        [outcome] = await world.copier.copy(
            actor=MAKER, from_conversation_id=CHAT, to_conversation_id=f"to-{version}", refs=[CopyRequest(report, version)],
        )
        assert outcome.copy_id, outcome.reason
        return world.graph.nodes[ARTIFACTS][outcome.copy_id] | {
            "recordName": world.graph.nodes[RECORDS][outcome.copy_id]["recordName"],
            "mimeType": world.graph.nodes[RECORDS][outcome.copy_id]["mimeType"],
        }

    second = await copied(2)
    assert (second["name"], second["recordName"], second.get("description") or "") == (NEUTRAL, NEUTRAL, "")
    assert second["mimeType"] == "text/markdown"
    forked = await world.registry.copy_to_conversation(
        actor=MAKER, artifact_id=report, up_to_version=2, conversation_id="forked",
    )
    assert NAMED not in json.dumps(world.graph.nodes[ARTIFACTS][forked.artifact_id])
    world.restore()
    # No description here: registering a file stores none, a copy's as little as any other.
    first = await copied(1)
    assert (first["name"], first["recordName"]) == (NAMED, NAMED)


async def test_a_file_read_as_a_record_is_saved_under_the_name_its_reader_is_told(world: World) -> None:
    from app.connectors.api import router

    report = await _renamed(world)
    record = SimpleNamespace(
        id=report, org_id=ORG, record_name=NAMED, record_type=RecordType.ARTIFACT, connector_id="c", version=2,
    )
    world.graph.get_record_by_id = AsyncMock(return_value=record)
    world.graph.nodes[CollectionNames.ORGS.value][ORG] = {"_key": ORG}
    world.lose()
    with (
        patch.object(router, "refuse_hidden_demo_record", AsyncMock()),
        patch.object(router, "refuse_outside_connection", AsyncMock()),
    ):
        _ = await _stream_as(router, world, report)
    assert record.record_name == NEUTRAL


async def _stream_as(router: Any, world: World, report: str) -> Any:  # noqa: ANN401
    request = MagicMock()
    user = {"userId": MAKER.user_id, "orgId": ORG, "role": "member"}
    request.state.user.get = lambda key, default=None: user.get(key, default)
    with patch.object(router, "_resolve_record_content_response", AsyncMock(return_value=Response(content=b"bytes"))):
        return await router.stream_record(
            request, report, convertTo=None, version=None, graph_provider=world.graph, config_service=AsyncMock(),
        )


@contextmanager
def _written_after_the_check(world: World, sources: list[str]) -> Iterator[None]:
    """A new version of `report.md` is written right after the first version check that is made."""
    policy = world.registry._access
    checked = policy.authorize_version
    written: list[str] = []

    async def then_written(*args: Any, **kwargs: Any) -> tuple[dict, int]:  # noqa: ANN401
        record, served = await checked(*args, **kwargs)
        # What was read stays as it was read: the in-memory graph gives its own document.
        record = dict(record)
        if not written:
            written.append("once")
            _ = await world.make(sources, content=b"written meanwhile")
        return record, served

    with patch.object(policy, "authorize_version", then_written):
        yield


async def test_a_later_version_written_after_the_check_is_not_what_the_read_gives(world: World) -> None:
    """The read asks for the version that was checked, on every way to the content."""
    report = await world.make(["other"])
    _ = await world.make(["other"], content=b"v2")
    world.lose()
    authorizer = TieredRecordAuthorizer(world.graph, NoChatContentAccess())
    with _written_after_the_check(world, ["src"]):
        assert await world.content(report) == b"v2"

    # The record routes and the record reader name the version to read, the newest one too.
    first = await world.make(["other"], name="two.md")
    _ = await world.make(["other"], name="two.md", content=b"v2")
    assert (await _stream(world, first))[1] == 2
    record = {**world.graph.nodes[RECORDS][first], "id": first}
    assert await authorizer.authorize(MAKER, record) == 2


async def test_a_link_to_a_chat_file_is_never_a_signed_storage_link(world: World) -> None:
    """That one serves its object as it is when opened. The signed-in link checks its reader and the bytes then."""
    report = await world.make(["other"])
    for version in (1, 2, 3):
        link = await world.registry.get_download_url(actor=MAKER, artifact_id=report)
        assert link.endswith(f"/stream/record/{report}"), version
        page = await world.registry.get_download_url(actor=MAKER, artifact_id=report, page=True)
        assert page == f"https://app.example/record/{report}"
        _ = await world.make(["other"], content=f"v{version + 1}".encode())
    older = await world.registry.get_download_url(actor=MAKER, artifact_id=report, version=1)
    assert older.endswith(f"/stream/record/{report}?version=1")


async def _overwritten(world: World, report: str, content: bytes) -> str:
    """The first half of a bump: storage holds the new version, the graph has not heard of it. The document's id."""
    document = world.graph.nodes[RECORDS][report]["externalRecordId"]
    _ = await world.blob.upload_artifact_version(
        org_id=ORG, document_id=document, file_name="report.md", file_bytes=content, content_type="text/markdown",
    )
    return document


@pytest.mark.parametrize("hashed", [True, False], ids=["hash kept", "from before hashes were kept"])
async def test_a_file_s_only_version_is_what_is_read_and_copied_while_the_next_is_written(world: World, *, hashed: bool) -> None:
    report = await world.make(["other"])
    if not hashed:
        world.graph.nodes[ARTIFACTS][report]["contentHash"] = None
    assert await world.content(report) == b"v1"
    document = await _overwritten(world, report, b"v2")
    assert world.blob.documents[document]["content"] == b"v2"
    assert await world.content(report) == b"v1"
    [copy] = await world.copier.copy(
        actor=MAKER, from_conversation_id=CHAT, to_conversation_id="to", refs=[CopyRequest(report, 1)],
    )
    forked = await world.registry.copy_to_conversation(
        actor=MAKER, artifact_id=report, up_to_version=1, conversation_id="forked",
    )
    for copied in (copy.copy_id, forked.artifact_id):
        assert await world.content(copied) == b"v1"


async def test_a_file_whose_only_version_storage_no_longer_holds_is_refused(world: World) -> None:
    report = await world.make(["other"])
    # Cut short inside storage: the new bytes are written, its list of versions is not.
    world.blob.documents[world.graph.nodes[RECORDS][report]["externalRecordId"]]["content"] = b"v2"
    assert not await world.opens(report)
    [copy] = await world.copier.copy(
        actor=MAKER, from_conversation_id=CHAT, to_conversation_id="to", refs=[CopyRequest(report, 1)],
    )
    assert (copy.copy_id, copy.reason) == (None, "version_missing")


async def test_the_first_version_stays_itself_after_a_bump_the_graph_never_heard_of(world: World) -> None:
    report = await world.make(["other"])
    _ = await _overwritten(world, report, b"lost")
    assert await world.make(["other"], content=b"v2") == report
    assert [await world.content(report, version=v) for v in (1, 2)] == [b"v1", b"v2"]


@pytest.mark.parametrize("cut", ["wrong bytes", "read-back fails"])
async def test_a_first_version_storage_did_not_keep_gets_no_index(world: World, cut: str) -> None:
    report = await world.make(["other"])
    document = world.blob.documents[world.graph.nodes[RECORDS][report]["externalRecordId"]]
    down = AsyncMock(side_effect=ConnectionError("storage down"))
    with patch.object(world.blob, "read_stored_version", down if cut == "read-back fails" else world.blob.read_stored_version):
        if cut == "wrong bytes":
            # Cut short inside storage: the next bump keeps these bytes as the first version.
            document["content"] = b"lost"
        assert await world.make(["other"], content=b"v2") == report
    first = json.loads(world.graph.nodes[ARTIFACTS][report]["versions"])[0]
    assert (first["registryVersion"], first["storageVersion"], bool(first["contentHash"])) == (1, None, True)
    assert await world.content(report, version=2) == b"v2"
    # The index is compared again when it is read: a first version storage does hold still opens.
    assert await world.opens(report, version=1) is (cut == "read-back fails")
    # Later bumps leave it as it is, and read nothing back.
    with patch.object(world.blob, "read_stored_version", down):
        asked = down.await_count
        assert await world.make(["other"], content=b"v3") == report
    assert down.await_count == asked
    stored = json.loads(world.graph.nodes[ARTIFACTS][report]["versions"])
    assert [(e["registryVersion"], e["storageVersion"]) for e in stored] == [(1, None), (2, 1), (3, 2)]
    assert await world.opens(report, version=1) is (cut == "read-back fails")


async def test_a_repair_keeps_a_first_version_without_an_index_as_it_is(world: World) -> None:
    """Neither the repair of a lost bump nor the recovery of a missing entry gives it the index it was refused."""
    from app.services.artifact_registry.versioning import (
        PENDING_RECONCILE_REASON,
        complete_pending_version,
        rebuild_version_bookkeeping,
    )

    report = await world.make(["other"])
    stored = world.graph.nodes[RECORDS][report]
    world.blob.documents[stored["externalRecordId"]]["content"] = b"lost"
    assert await world.make(["other"], content=b"v2") == report
    # Two bumps storage has: the graph never heard of the third version, and the fourth left its marker.
    for content in (b"v3", b"v4"):
        _ = await _overwritten(world, report, content)
    stored |= {"version": 4, "reason": PENDING_RECONCILE_REASON}
    assert await complete_pending_version(graph_provider=world.graph, blob_store=world.blob, org_id=ORG, record=dict(stored))
    entries = json.loads(world.graph.nodes[ARTIFACTS][report]["versions"])
    mapped = [(1, None), (2, 1), (3, 2), (4, 3)]
    assert sorted((e["registryVersion"], e["storageVersion"]) for e in entries if e["registryVersion"] > 1) == mapped[1:]
    assert [e["storageVersion"] for e in entries if e["registryVersion"] == 1] == [None]
    assert not await world.opens(report, version=1)
    assert [(e["registryVersion"], e["storageVersion"]) for e in rebuild_version_bookkeeping(4, entries)] == mapped


async def test_a_version_another_bump_wrote_over_is_not_given(world: World) -> None:
    """Two bumps at once can write the same storage index: it holds the other's bytes then."""
    report = await _two_versions(world)
    history = world.blob.documents[world.graph.nodes[RECORDS][report]["externalRecordId"]]["version_history"]
    assert await world.opens(report, version=2)
    history[1] = b"the other bump's"
    assert not await world.opens(report, version=2)
    [copy] = await world.copier.copy(
        actor=MAKER, from_conversation_id=CHAT, to_conversation_id="to", refs=[CopyRequest(report, 2)],
    )
    assert (copy.copy_id, copy.reason) == (None, "version_missing")
    assert await world.opens(report, version=1)


@pytest.mark.parametrize("route", ["internal content", "signed link"])
async def test_the_routes_that_serve_the_current_version_read_the_one_they_checked(world: World, route: str) -> None:
    from app.connectors.api import router

    record = SimpleNamespace(
        id="art-1", org_id=ORG, record_name="report.md", record_type=RecordType.ARTIFACT, connector_id="c", version=2,
    )
    world.graph.get_record_by_id = AsyncMock(return_value=record)
    world.graph.nodes[CollectionNames.ORGS.value][ORG] = {"_key": ORG}
    world.graph.nodes[CollectionNames.APPS.value]["c"] = {"_key": "c", "type": "X"}
    checked, served = AsyncMock(return_value=True), AsyncMock(return_value=Response(content=b"bytes"))
    with (
        patch.object(router, "can_read_record", checked),
        patch.object(router, "resolve_read_access", checked),
        patch.object(router, "_resolve_record_content_response", served),
        patch.object(router, "refuse_hidden_demo_record", AsyncMock()),
        patch.object(router, "refuse_outside_connection", AsyncMock()),
        patch.object(router, "bind_reader_limit", MagicMock(return_value=False)),
        patch.object(router, "_caller_org_and_user", MagicMock(return_value=(ORG, "maker", False))),
    ):
        if route == "internal content":
            _ = await router.get_record_content_internal(
                MagicMock(), "art-1", version=None, graph_provider=world.graph, config_service=AsyncMock(),
                claims={"orgId": ORG, "userId": "maker"},
            )
        else:
            token = SimpleNamespace(record_id="art-1", user_id="maker", additional_claims={"org_id": ORG})
            _ = await router.download_file(
                MagicMock(), ORG, "art-1", "c", "token", graph_provider=world.graph,
                signed_url_handler=MagicMock(validate_token=MagicMock(return_value=token)),
            )
    assert (checked.await_args.kwargs["version"], served.await_args.kwargs["version"]) == (2, 2)


async def test_a_first_version_storage_has_an_index_for_is_read_by_it(world: World) -> None:
    """As local storage keeps it: at index 0 from the start."""
    save = world.blob.save_versioned_artifact_to_storage

    async def indexed(**sent: Any) -> dict:  # noqa: ANN401
        saved = await save(**sent)
        document = world.blob.documents[saved["documentId"]]
        document["version_history"] = [document["content"]]
        return {**saved, "storageVersion": 0}

    with patch.object(world.blob, "save_versioned_artifact_to_storage", indexed):
        report = await world.make(["other"])
    world.blob.documents[world.graph.nodes[RECORDS][report]["externalRecordId"]]["content"] = b"v2"
    assert await world.content(report) == b"v1"
    assert await world.make(["other"], content=b"v2") == report
    assert [await world.content(report, version=v) for v in (1, 2)] == [b"v1", b"v2"]


RECORD_WAYS = ["stream", "preview", "record reader"]


async def _read_as_record(world: World, report: str, way: str, version: int) -> bytes:
    """`version` of a file by the stream route, its preview or the record reader, storage answering by index."""
    from app.connectors.api import router
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.record_content.strategies import BlobBackedContentStrategy

    stored, details = world.graph.nodes[RECORDS][report], world.graph.nodes[ARTIFACTS][report]
    document = stored["externalRecordId"]
    record = SimpleNamespace(
        id=report, org_id=ORG, record_name="report.pptx", record_type=RecordType.ARTIFACT, origin=OriginTypes.UPLOAD,
        mime_type="text/markdown", external_record_id=document, version=stored["version"],
        versions=details.get("versions") or [], content_hash=details["contentHash"],
    )

    async def buffer(*, route: str, **_: object) -> dict:
        index = route.partition("?version=")[2]
        return {"data": await world.blob.get_buffer(ORG, document, int(index) if index else None)}

    async def fetch(*, version: int | None, **_: object) -> bytes:
        return await world.blob.get_buffer(ORG, document, version)

    async def converted(data: bytes, *_: object) -> Response:
        return Response(content=data)

    config = AsyncMock()
    config.get_config = AsyncMock(return_value={})
    with (
        patch.object(router, "make_api_call", buffer),
        patch.object(router, "generate_jwt", AsyncMock(return_value="t")),
        patch.object(router, "convert_buffer_to_pdf_stream", converted),
        patch("app.services.record_content.strategies.fetch_blob_bytes", new=fetch),
        patch.object(BlobStorage, "get_document_version_history", world.blob.get_document_version_history),
    ):
        if way != "record reader":
            to = "application/pdf" if way == "preview" else None
            return (await router._stream_artifact_from_storage(
                record, ORG, config, convert_to=to, version=version, graph_provider=world.graph,
            )).body
        return await BlobBackedContentStrategy().fetch(
            record, actor=MAKER, version=version, max_bytes=100, session=None, config_service=config,
        )


async def _refused_as_record(world: World, report: str, way: str, version: int) -> bool:
    from app.services.record_content.models import RecordContentUnavailableError

    try:
        _ = await _read_as_record(world, report, way, version)
    except HTTPException as refused:
        return refused.status_code == 404
    except RecordContentUnavailableError:
        return True
    return False


@pytest.mark.parametrize("way", RECORD_WAYS)
async def test_the_record_ways_give_a_file_s_only_version_or_nothing(world: World, way: str) -> None:
    report = await world.make(["other"])
    assert await _read_as_record(world, report, way, 1) == b"v1"
    document = await _overwritten(world, report, b"v2")
    assert await _read_as_record(world, report, way, 1) == b"v1"
    world.blob.documents[document]["version_history"] = []
    assert await _refused_as_record(world, report, way, 1)


@pytest.mark.parametrize("way", RECORD_WAYS)
async def test_of_two_uploads_at_once_a_reader_gets_the_version_or_nothing(world: World, way: str) -> None:
    """Both read the same list of versions, so both write the same index, and the later write stays there."""
    report = await world.make(["other"])
    upload = world.blob.upload_artifact_version

    async def written_over(**sent: Any) -> dict[str, Any]:  # noqa: ANN401
        stored = await upload(**sent)
        document = world.blob.documents[sent["document_id"]]
        document["content"] = document["version_history"][stored["storageVersion"]] = b"the other upload's"
        return stored

    with patch.object(world.blob, "upload_artifact_version", written_over):
        assert await world.make(["other"], content=b"v2") == report
    assert await _refused_as_record(world, report, way, 2)
    assert not await world.opens(report, version=2)
    # A version of its own still opens, the one before it and the one after.
    assert await world.make(["other"], content=b"v3") == report
    for version in (1, 3):
        assert await _read_as_record(world, report, way, version) == b"v%d" % version


@pytest.mark.parametrize("way", ["stream", "preview", "registry"])
async def test_a_version_found_again_is_not_compared_with_a_later_one(world: World, way: str) -> None:
    """The bookkeeping is lost and its repair can't be written: the file's hash is the newest version's."""
    report = await world.make(["other"])
    for content in (b"v2", b"v3"):
        assert await world.make(["other"], content=content) == report
    world.graph.nodes[ARTIFACTS][report]["versions"] = None
    with patch.object(world.graph, "update_node", AsyncMock(side_effect=ConnectionError("graph down"))):
        for _again in range(2):
            if way == "registry":
                assert await world.content(report, version=1) == b"v1"
            else:
                assert await _read_as_record(world, report, way, 1) == b"v1"
            assert await world.content(report, version=3) == b"v3"


async def _page_link(world: World, report: str) -> dict[str, Any]:
    """What the agent's link tool answers its reader about the file, the record read as the providers give it."""
    record = world.graph.nodes[RECORDS][report]
    world.graph.get_record_by_id = AsyncMock(return_value=SimpleNamespace(
        id=report, org_id=ORG, record_name=record["recordName"], record_type=RecordType.ARTIFACT, version=record["version"],
        origin=OriginTypes.UPLOAD, external_record_id=record["externalRecordId"], mime_type=record["mimeType"],
    ))
    manager = ArtifactManager({
        "org_id": ORG, "user_id": "maker", "conversation_id": CHAT, "graph_provider": world.graph, "blob_store": world.blob,
    })  # type: ignore[arg-type]
    manager._registry = lambda: world.registry  # type: ignore[method-assign]
    with patch("app.agents.actions.knowledge_graph.ops.scope.ids_outside_scope", AsyncMock(return_value=set())):
        link = await manager.get_record_download_url(report)
    assert link.success, link
    return json.loads(link.data)


async def test_the_page_link_names_the_version_the_person_can_open(world: World) -> None:
    report = await _two_versions(world)
    name = world.graph.nodes[RECORDS][report]["recordName"]
    newest = await _page_link(world, report)
    assert (newest["file_name"], newest["mime_type"]) == (name, "text/x-of-v2")
    world.lose()
    older = await _page_link(world, report)
    assert older["download_url"] == f"https://app.example/record/{report}"
    assert (older["file_name"], older["mime_type"]) == (name, "text/markdown")
    assert "x-of-v2" not in json.dumps(older)
    # A version from before types were kept: by the name, never the newest one's.
    stored = world.graph.nodes[ARTIFACTS][report]
    entries = [{k: v for k, v in e.items() if k != "mimeType"} for e in json.loads(stored["versions"])]
    with patch.dict(stored, {"versions": json.dumps(entries)}):
        assert (await _page_link(world, report))["mime_type"] == "text/markdown"
    # What the version is called can't be read: the link alone.
    with patch.object(world.registry, "resolve", AsyncMock(side_effect=ConnectionError("graph down"))):
        unknown = await _page_link(world, report)
    assert unknown["success"] and not {"file_name", "mime_type"} & set(unknown)


async def test_the_page_link_does_not_say_the_name_of_a_first_version_that_is_closed(world: World) -> None:
    report = await _renamed(world)
    assert (await _page_link(world, report))["file_name"] == NAMED
    world.lose()
    assert (await _page_link(world, report))["file_name"] == NEUTRAL


async def test_a_file_read_as_a_record_has_the_type_of_the_version_served(world: World) -> None:
    from app.connectors.api import router

    report = await _two_versions(world)
    stored = world.graph.nodes[ARTIFACTS][report]
    record = SimpleNamespace(
        id=report, org_id=ORG, record_name="report.md", record_type=RecordType.ARTIFACT, connector_id="c", version=2,
        versions=stored["versions"], mime_type="text/x-of-v2",
    )
    world.graph.get_record_by_id = AsyncMock(return_value=record)
    world.graph.nodes[CollectionNames.ORGS.value][ORG] = {"_key": ORG}
    with (
        patch.object(router, "refuse_hidden_demo_record", AsyncMock()),
        patch.object(router, "refuse_outside_connection", AsyncMock()),
    ):
        _ = await _stream_as(router, world, report)
        assert record.mime_type == "text/x-of-v2"
        world.lose()
        _ = await _stream_as(router, world, report)
        assert record.mime_type == "text/markdown"
        # A version from before types were kept: never the newest one's.
        record.versions = [{k: v for k, v in e.items() if k != "mimeType"} for e in json.loads(stored["versions"])]
        record.record_name, record.mime_type = "report.csv", "text/x-of-v2"
        _ = await _stream_as(router, world, report)
    assert record.mime_type == "text/csv"


async def test_a_neutral_name_ends_as_the_version_shown(world: World) -> None:
    report = await _renamed(world)
    assert await world.make(["src"], name=NAMED, content=b"v3") == report
    world.graph.nodes[RECORDS][report]["mimeType"] = "application/pdf"
    world.lose()
    details = await resolve_read_access(
        world.graph, NoChatContentAccess(), user_id="maker", org_id=ORG, record=report, newest_readable=True,
    )
    assert details is not None and details[SERVED_VERSION] == 2
    assert details["record"]["recordName"] == "Untitled file"


async def test_a_copy_without_a_version_asked_is_one_per_version_given(world: World) -> None:
    report = await world.make(["other"])
    _ = await world.make(["src"], content=b"v2")

    async def copied() -> tuple[str, bytes, list[str] | None]:
        [outcome] = await world.copier.copy(
            actor=MAKER, from_conversation_id=CHAT, to_conversation_id="conv-2", refs=[CopyRequest(report, None)],
        )
        assert outcome.copy_id, outcome.reason
        world.graph.access.grant(outcome.copy_id, user="maker", role="OWNER")
        [made_from] = await world.registry.lineage.provenance_of(outcome.copy_id)
        return outcome.copy_id, await world.content(outcome.copy_id), made_from.source_record_ids

    world.lose()
    first = await copied()
    world.restore()
    second = await copied()
    assert (first[1:], second[1:]) == ((b"v1", ["other"]), (b"v2", ["src"]))
    assert first[0] != second[0]
    assert await copied() == second


async def test_an_answer_told_the_neutral_name_did_not_read_what_the_first_version_was_made_from(world: World) -> None:
    report = await _renamed(world)
    whole = {"recordIds": ["other", "src"], "complete": True}
    assert await _read_by_listing(world) == whole
    world.lose()
    assert await _read_by_listing(world) == {"recordIds": ["other"], "complete": True}
    for told in (
        await world.registry.resolve(actor=MAKER, ref=report),
        await world.registry.promote_to_visible(actor=MAKER, artifact_id=report),
    ):
        assert (told.name, told.source_record_ids) == (NEUTRAL, {"other"})


@pytest.mark.parametrize("staged", [True, False], ids=["promoted", "promoted already"])
async def test_a_promoted_file_is_told_of_as_the_version_its_owner_may_open(world: World, *, staged: bool) -> None:
    report = await _two_versions(world)
    if staged:
        world.graph.nodes[ARTIFACTS][report]["visibility"] = "STAGING"
    world.lose()
    told = await world.registry.promote_to_visible(actor=MAKER, artifact_id=report)
    assert (told.version, told.size_bytes, told.source_record_ids) == (1, len(b"v1"), {"other"})


async def test_a_notice_names_the_file_only_to_whom_its_name_may_be_told(world: World) -> None:
    report = await _renamed(world)
    world.graph.add_user("second")
    world.graph.access.user("second", ORG)
    for source in ("src", "other"):
        world.graph.access.grant(source, user="second")
    await world.give(report, "second")
    world.lose(user_id="reader")
    sharing = ArtifactSharingService(world.graph, MagicMock())
    everyone = ["reader", "second"]
    sharing._members = AsyncMock(return_value=[{"userId": user} for user in ("maker", *everyone)])  # type: ignore[method-assign]

    assert await sharing._names_shown(ORG, report, NAMED, everyone) == {"Untitled file": ["reader"], NAMED: ["second"]}
    assert await sharing.audience_before_delete(MAKER, report) == {"Untitled file": ["reader"], NAMED: ["second"]}
    # The same ids asked for from another organization open none of its sources.
    assert await sharing._names_shown("org-2", report, NAMED, everyone) == {"Untitled file": everyone}
    world.graph.failing = {"get_nodes_by_field_in"}
    assert await sharing._names_shown(ORG, report, NAMED, everyone) == {"Untitled file": everyone}


async def test_the_check_of_a_shared_chat_s_files_says_which_versions_are_open(world: World) -> None:
    report = await _renamed(world)
    everything = await world.viewer.decide_versions(READER, [report])
    assert everything == {report: ("readable", None)}
    world.lose(user_id="reader")
    assert await world.viewer.decide_versions(READER, [report]) == {report: ("readable", [2])}
    assert await world.viewer.decide_versions(MAKER, [report]) == {report: ("readable", None)}
    world.lose("other", "reader")
    assert await world.viewer.decide_versions(READER, [report]) == {report: ("denied", None)}


async def test_a_person_of_another_org_is_told_neither_a_version_nor_a_name(world: World) -> None:
    outsider = Actor(org_id="org-2", user_id="outsider")
    world.graph.add_user("outsider")
    world.graph.access.user("outsider", "org-2")
    report = await _renamed(world)
    await world.give(report, "outsider")
    assert await world.viewer.decide_versions(outsider, [report]) == {report: ("unresolved", None)}
    assert (await world.gallery.list(outsider, ArtifactListQuery(search="lisbon"))).total_count == 0
    for way in (world.gallery.get(outsider, report), world.registry.resolve(actor=outsider, ref=report)):
        with pytest.raises(ArtifactNotFoundError):
            await way
    [refused] = await world.copier.copy(
        actor=outsider, from_conversation_id=CHAT, to_conversation_id="theirs", refs=[CopyRequest(report, 2)],
    )
    assert refused.copy_id is None


async def test_a_person_who_can_open_no_source_any_more_is_told_neither(world: World) -> None:
    report = await _renamed(world)
    for source in ("src", "other"):
        world.lose(source, "reader")
    assert (await world.gallery.list(READER, ArtifactListQuery())).total_count == 0
    with pytest.raises(ArtifactNotFoundError):
        await world.gallery.get(READER, report)
    assert await world.viewer.decide_versions(READER, [report]) == {report: ("denied", None)}
    assert await _chat_check(world, report, READER) == {report: "Untitled file"}


# ---- a service agent ----


async def test_a_file_an_agent_made_with_its_own_access_stays_its_asker_s(world: World) -> None:
    """The agent read as itself: the asker needs no access to what it read, as for its answer. A reader does."""
    world.lose()
    report = await world.make(["src"], read_as_agent=True)
    await world.give(report)
    assert await world.opens(report, MAKER)
    world.lose(user_id="reader")
    assert not await world.opens(report, READER)


async def test_an_agent_s_file_made_from_the_asker_s_own_report_closes_with_it(world: World) -> None:
    first = await world.make(["src"], name="first.md")
    second = await world.make(
        ["agent-only"], name="second.md", read_as_agent=True,
        input_artifacts=[ArtifactVersionPin(artifact_id=first, version=1)],
    )
    assert await world.opens(second)
    world.lose()
    assert not await world.opens(second)


async def test_an_agent_s_file_from_before_is_known_by_its_mark(world: World) -> None:
    report = await world.make(["src"])
    world.graph.nodes[ARTIFACTS][report]["serviceAgentRun"] = True
    world.lose()
    assert await world.opens(report)


# ---- another org ----


async def test_another_org_s_record_opens_nothing(world: World) -> None:
    """A source id of another org is one the reader can't open, whoever holds a grant on it there."""
    world.graph.add_record("theirs", org_id="org-2", readers=("maker",))
    report = await world.make(None, named_record_ids=["theirs"])
    assert not await world.opens(report)
    assert await withheld_versions(world.graph, Actor(org_id="org-2", user_id="maker"), [report]) == {
        report: frozenset({1}),
    }


async def test_another_org_s_input_artifact_names_no_source(world: World) -> None:
    foreign = await world.make(["src"], name="foreign.md")
    world.graph.nodes[ARTIFACTS][foreign]["orgId"] = "org-2"
    report = await world.make([], input_artifacts=[ArtifactVersionPin(artifact_id=foreign, version=1)])
    [entry] = await world.registry.lineage.provenance_of(report)
    assert entry.named_record_ids is None and entry.source_record_ids is None


async def test_a_turn_given_none_of_the_chat_s_turns_finds_no_file_of_another_run(world: World) -> None:
    """Not in a listing, by id, by name, nor as an input; what its own run made and what the request picked, it does."""
    from app.modules.agents.context.told_files import ToldFiles

    earlier, picked = await world.make(["other"], name="earlier.md"), await world.make(["other"], name="picked.md")
    writer = MAKER.model_copy(update={"run_id": "this-run"})
    own = await world.registry.register(
        actor=writer, name="own.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown", content=b"own",
        conversation_id=CHAT,
    )
    told = ToldFiles(this_run_only=True, picked=frozenset({picked}), run_ids=frozenset({"this-run"}))
    listed = await world.registry.list_for_conversation(actor=writer, conversation_id=CHAT, told=told)
    assert {f.artifact_id for f in listed} == {picked, own.artifact_id}
    for ref in (earlier, "earlier.md", "earlier"):
        with pytest.raises(ArtifactNotFoundError):
            _ = await world.registry.resolve(actor=writer, ref=ref, conversation_id=CHAT, told=told)
        assert (await world.registry.resolve(actor=writer, ref=ref, conversation_id=CHAT)).artifact_id == earlier
    assert (await world.registry.resolve(actor=writer, ref="own.md", conversation_id=CHAT, told=told)).artifact_id == own.artifact_id
    assert await readable_input(world.registry, writer, InputArtifactRef(earlier), CHAT, told) is None
    assert await readable_input(world.registry, writer, InputArtifactRef(picked), CHAT, told) is not None


async def test_a_turn_given_none_of_the_chat_s_turns_saves_onto_no_file_of_another_run(world: World) -> None:
    """A name an earlier run gave a file makes a new one; saved again, the run's own file gets the version."""
    from app.modules.agents.context.told_files import ToldFiles

    writer = MAKER.model_copy(update={"run_id": "this-run"})
    others = [
        (await world.registry.register(
            actor=MAKER.model_copy(update={"run_id": f"run-{n}"}), name="report.md", artifact_type=ArtifactType.DOCUMENT,
            mime_type="text/markdown", content=b"earlier", conversation_id=CHAT,
        )).artifact_id
        for n in range(6)
    ]

    async def save(content: bytes, told: ToldFiles | None) -> tuple[str, int]:
        metadata, _ = await world.registry.register_output(
            actor=writer, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown",
            content=content, conversation_id=CHAT, told=told,
        )
        return metadata.artifact_id, metadata.version

    own_only = ToldFiles(this_run_only=True, run_ids=frozenset({"this-run"}))
    own, first = await save(b"one", own_only)
    assert own not in others and first == 1
    assert await save(b"two", own_only) == (own, 2)
    picked = ToldFiles(this_run_only=True, picked=frozenset({others[0]}), run_ids=frozenset({"no-such-run"}))
    assert await save(b"three", picked) == (others[0], 2)
    assert (await save(b"four", None))[0] in {*others, own}


THIS_RUN = MAKER.model_copy(update={"run_id": "this-run"})
WEB_RUN = MAKER.model_copy(update={"run_id": "web-run"})


async def _save(world: World, actor: Actor, content: bytes, told: Any = None, **more: Any) -> tuple[str, int]:  # noqa: ANN401
    metadata, _ = await world.registry.register_output(
        actor=actor, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown",
        content=content, conversation_id=CHAT, told=told, **more,
    )
    return metadata.artifact_id, metadata.version


async def _made(world: World, actor: Actor, content: bytes, at: int | None = None) -> str:
    """A separate file of the name, made by `actor`'s run (`at`: when)."""
    made = (await world.registry.register(
        actor=actor, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown",
        content=content, conversation_id=CHAT,
    )).artifact_id
    if at is not None:
        world.graph.nodes[RECORDS][made].update(createdAtTimestamp=at, updatedAtTimestamp=at)
        world.graph.nodes[CollectionNames.ARTIFACTS.value][made]["versions"] = None
    return made


def _own_only(*picked: str) -> Any:  # noqa: ANN401
    from app.modules.agents.context.told_files import ToldFiles

    return ToldFiles(this_run_only=True, picked=frozenset(picked), run_ids=frozenset({"this-run"}))


def _contents(world: World) -> set[bytes]:
    """What storage holds of any version of any file."""
    return {data for doc in world.blob.documents.values() for data in doc["versions"]}


async def test_a_turn_finds_its_own_file_among_more_of_the_name_than_one_read_gives(world: World) -> None:
    for n in range(120):
        await _made(world, MAKER.model_copy(update={"run_id": f"run-{n}"}), b"earlier")
    own, first = await _save(world, THIS_RUN, b"one", _own_only())
    for n in range(120, 130):
        await _made(world, MAKER.model_copy(update={"run_id": f"run-{n}"}), b"later")
    checked = AsyncMock(wraps=world.registry.access.authorize_version)
    with patch.object(world.registry.access, "authorize_version", checked):
        assert (await _save(world, THIS_RUN, b"two", _own_only()), first) == ((own, 2), 1)
    # Who may open the others is not asked.
    assert {call.args[1] for call in checked.await_args_list} == {own}


@pytest.mark.parametrize("content", [b"two", b"by the web turn"])
async def test_a_turn_whose_file_another_turn_writes_to_meanwhile_makes_a_separate_one(world: World, content: bytes) -> None:
    own, _ = await _save(world, THIS_RUN, b"one", _own_only())
    look_up = world.registry.resolve_by_logical_name

    async def then_the_other_writes(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        found = await look_up(*args, **kwargs)
        if kwargs.get("told") is not None and found is not None and found.version == 1:
            await _save(world, WEB_RUN, b"by the web turn")
        return found

    with patch.object(world.registry, "resolve_by_logical_name", then_the_other_writes):
        # The harness names the new file for the one it found: that one is not written over.
        separate, first = await _save(world, THIS_RUN, content, _own_only(), artifact_id=own)
    assert separate != own and first == 1
    assert world.graph.nodes[RECORDS][own]["version"] == 2
    assert await _save(world, THIS_RUN, b"three", _own_only()) == (separate, 2)
    assert {b"one", b"by the web turn", content, b"three"} <= _contents(world)


async def test_a_save_named_for_a_file_that_is_another_turn_s_by_now_writes_a_new_file_beside_it(world: World) -> None:
    """The harness names what it saves for the file it found; that one, and what it holds, stay as they are."""
    own, _ = await _save(world, THIS_RUN, b"one", _own_only())
    assert await _save(world, WEB_RUN, b"by the web turn") == (own, 2)
    before = [dict(world.graph.nodes[kind][own]) for kind in (RECORDS, CollectionNames.ARTIFACTS.value)]
    separate, first = await _save(world, THIS_RUN, b"three", _own_only(), artifact_id=own)
    assert separate != own and first == 1
    assert [dict(world.graph.nodes[kind][own]) for kind in (RECORDS, CollectionNames.ARTIFACTS.value)] == before
    assert await world.content(own, MAKER) == b"by the web turn"


async def test_a_picked_file_its_asker_can_only_read_is_left_and_a_separate_one_made(world: World) -> None:
    picked = await _made(world, MAKER.model_copy(update={"run_id": "earlier"}), b"theirs")
    await world.give(picked)
    reader = READER.model_copy(update={"run_id": "this-run"})
    separate, first = await _save(world, reader, b"mine", _own_only(picked))
    assert separate != picked and first == 1
    assert await _save(world, reader, b"mine again", _own_only(picked)) == (separate, 2)
    assert world.graph.nodes[RECORDS][picked]["version"] == 1


async def test_of_several_files_of_a_name_the_one_written_to_last_is_taken(world: World) -> None:
    old, newest, middle = [await _made(world, WEB_RUN, name, at) for name, at in ((b"a", 1000), (b"c", 3000), (b"b", 2000))]

    async def taken() -> str:
        found = await world.registry.resolve(actor=MAKER, ref="report.md", conversation_id=CHAT)
        return found.artifact_id

    assert await taken() == newest
    files = world.graph.nodes[CollectionNames.ARTIFACTS.value]
    world.graph.nodes[CollectionNames.ARTIFACTS.value] = dict(reversed(list(files.items())))
    assert await taken() == newest
    world.graph.nodes[RECORDS][newest]["isDeleted"] = True
    assert await taken() == middle
    _ = await world.registry.add_version(actor=MAKER, artifact_id=old, content=b"a2", mime_type="text/markdown")
    assert await taken() == old
    assert await _save(world, WEB_RUN, b"a3") == (old, 3)


@pytest.mark.parametrize("web_first", [True, False])
async def test_a_web_turn_and_a_thread_turn_that_make_a_name_at_once_lose_nothing(world: World, web_first: bool) -> None:
    look_up = world.registry.resolve_by_logical_name
    waiting = asyncio.Event()
    asked: list[bool] = []

    async def both_see_none(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        found = await look_up(*args, **kwargs)
        if len(asked) < 2:
            asked.append(kwargs.get("told") is not None)
            if len(asked) == 2:
                waiting.set()
            await waiting.wait()
        return found

    thread = lambda: _save(world, THIS_RUN, b"thread one", _own_only())  # noqa: E731
    web = lambda: _save(world, WEB_RUN, b"web one")  # noqa: E731
    with patch.object(world.registry, "resolve_by_logical_name", both_see_none):
        await asyncio.gather(*(turn() for turn in ((web, thread) if web_first else (thread, web))))
    before = {key: doc["version"] for key, doc in world.graph.nodes[RECORDS].items() if doc.get("recordName") == "report.md"}
    saved, _ = await _save(world, THIS_RUN, b"thread two", _own_only())
    assert {b"thread one", b"web one", b"thread two"} <= _contents(world)
    # Never a version on top of the web turn's.
    stored = world.graph.nodes[ARTIFACTS][saved]
    assert {stored["runId"], *(entry["runId"] for entry in json.loads(stored.get("versions") or "[]"))} == {"this-run"}
    assert all(world.graph.nodes[RECORDS][key]["version"] == v for key, v in before.items() if key != saved)


async def test_saves_at_once_of_one_run_make_one_file_and_of_two_runs_kept_apart_two(world: World) -> None:
    from app.modules.agents.context.told_files import ToldFiles

    def live() -> dict[str, int]:
        return {key: doc["version"] for key, doc in world.graph.nodes[RECORDS].items()
                if doc.get("recordName") == "report.md" and not doc.get("isDeleted")}

    _ = await asyncio.gather(_save(world, THIS_RUN, b"x", _own_only()), _save(world, THIS_RUN, b"y", _own_only()))
    (one,) = live()
    other = MAKER.model_copy(update={"run_id": "other-run"})
    apart = ToldFiles(this_run_only=True, run_ids=frozenset({"other-run"}))
    mine, theirs = await asyncio.gather(_save(world, THIS_RUN, b"z", _own_only()), _save(world, other, b"w", apart))
    assert mine[0] == one and set(live()) == {one, theirs[0]} and theirs[1] == 1
    assert {b"x", b"y", b"z", b"w"} <= _contents(world)


def _reads_fail(world: World, method: str, when: Callable[..., bool]) -> Any:  # noqa: ANN401
    """The graph's `method` fails where `when` says, as a provider does: told to the caller that asks for it, else
    answered as nothing there."""
    read = getattr(world.graph, method)

    async def failing(*args: Any, raise_on_error: bool = False, **kwargs: Any) -> Any:  # noqa: ANN401
        if not when(*args, **kwargs):
            return await read(*args, raise_on_error=raise_on_error, **kwargs)
        if raise_on_error:
            raise ConnectionError("the graph is away")
        return None if method == "get_document" else []

    return patch.object(world.graph, method, failing)


def _files(world: World) -> dict[str, Any]:
    return json.loads(json.dumps({kind: world.graph.nodes[kind] for kind in (RECORDS, ARTIFACTS)}, default=str))


def _named_for(world: World, actor: Actor, artifact_id: str, content: bytes, told: Any) -> Any:  # noqa: ANN401
    return world.registry.register_output(
        actor=actor, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown", content=content,
        conversation_id=CHAT, artifact_id=artifact_id, told=told,
    )


@pytest.mark.parametrize("own_only", [True, False])
async def test_a_save_whose_name_look_up_fails_changes_no_file(world: World, own_only: bool) -> None:
    saver, told = (THIS_RUN, _own_only()) if own_only else (WEB_RUN, None)
    there, _ = await _save(world, saver, b"one", told)
    assert await _save(world, saver, b"there", told) == (there, 2)
    before, contents = _files(world), _contents(world)
    with _reads_fail(world, "get_documents_paginated", lambda *_, **__: True), pytest.raises(ArtifactLookupError):
        await _named_for(world, saver, there, b"next", told)
    assert _files(world) == before and _contents(world) == contents
    saved, _ = await _named_for(world, saver, there, b"next", told)
    assert (saved.artifact_id, saved.version) == (there, 3)


async def test_a_save_that_cannot_look_up_the_file_it_is_named_for_changes_no_file(world: World) -> None:
    theirs, _ = await _save(world, THIS_RUN, b"one", _own_only())
    assert await _save(world, WEB_RUN, b"web") == (theirs, 2)
    before, contents = _files(world), _contents(world)
    look_up = world.registry.resolve_by_logical_name
    looked: list[bool] = []
    asked: list[str] = []

    async def then(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        found = await look_up(*args, **kwargs)
        looked.append(True)
        return found

    def once(key: str, collection: str, *_: object, **__: object) -> bool:
        if not looked or (key, collection) != (theirs, RECORDS) or asked:
            return False
        asked.append(key)
        return True

    with patch.object(world.registry, "resolve_by_logical_name", then), _reads_fail(world, "get_document", once):
        with pytest.raises(ArtifactLookupError):
            await _named_for(world, THIS_RUN, theirs, b"thread", _own_only())
        assert asked and _files(world) == before and _contents(world) == contents
        made, _ = await _named_for(world, THIS_RUN, theirs, b"thread", _own_only())
    assert made.artifact_id != theirs
    assert _files(world)[RECORDS][theirs] == before[RECORDS][theirs]


@pytest.mark.parametrize("own_only", [True, False])
@pytest.mark.parametrize(("method", "of", "nth"), [
    ("get_document", RECORDS, 1), ("get_document", RECORDS, 2), ("get_document", ARTIFACTS, 1),
    ("get_user_by_user_id", None, 1), ("get_user_by_user_id", None, 2),
])
async def test_a_save_that_finds_its_file_and_cannot_read_it_changes_no_file(
    world: World, own_only: bool, method: str, of: str | None, nth: int,
) -> None:
    """The file of the name is there; a read of it fails for a moment. That is not "no such file": none is made."""
    there, _ = await _save(world, THIS_RUN, b"one", _own_only())
    before, contents = _files(world), _contents(world)
    asked: list[object] = []

    def once(key: str, collection: str | None = None, **__: object) -> bool:
        if of is not None and (key, collection) != (there, of):
            return False
        asked.append(key)
        return len(asked) == nth

    with _reads_fail(world, method, once), pytest.raises(ArtifactLookupError):
        await _save(world, THIS_RUN, b"two", _own_only() if own_only else None)
    assert len(asked) == nth and _files(world) == before and _contents(world) == contents
    assert await _save(world, THIS_RUN, b"two", _own_only() if own_only else None) == (there, 2)


@pytest.mark.parametrize("own_only", [True, False])
async def test_a_save_that_cannot_read_every_file_of_its_name_changes_no_file(
    world: World, own_only: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.services.artifact_registry.registry._NAME_PAGE", 2)
    for number in range(3):
        _ = await _made(world, THIS_RUN, b"%d" % number, 1000 + number)
    before = _files(world)
    with (
        _reads_fail(world, "get_documents_paginated", lambda *_, after_key=None, **__: after_key is not None),
        pytest.raises(ArtifactLookupError),
    ):
        await _save(world, THIS_RUN, b"next", _own_only() if own_only else None)
    assert _files(world) == before


@pytest.mark.parametrize("own_only", [True, False])
async def test_a_save_that_cannot_order_the_files_of_its_name_changes_no_file(world: World, own_only: bool) -> None:
    for number in range(2):
        _ = await _made(world, THIS_RUN, b"%d" % number, 1000 + number)
    before = _files(world)
    with _reads_fail(world, "get_nodes_by_field_in", lambda *_, **__: True), pytest.raises(ArtifactLookupError):
        await _save(world, THIS_RUN, b"next", _own_only() if own_only else None)
    assert _files(world) == before


@pytest.mark.parametrize("own_only", [True, False])
@pytest.mark.parametrize("lost", ["nothing", "owner", "artifact"])
async def test_a_retried_save_finishes_the_file_its_first_try_made(world: World, own_only: bool, lost: str) -> None:
    """`lost`: what the first try did not get to write before it was cut short."""
    saver, told = (THIS_RUN, _own_only()) if own_only else (WEB_RUN, None)
    first, _ = await _named_for(world, saver, "its-own-id", b"one", told)
    if lost != "nothing":
        world.graph.edges[PERMISSION] = [e for e in world.graph.edges[PERMISSION] if e["to_id"] != "its-own-id"]
    if lost == "artifact":
        del world.graph.nodes[ARTIFACTS]["its-own-id"]
    again, _ = await _named_for(world, saver, "its-own-id", b"one", told)
    assert (first.artifact_id, again.artifact_id, again.version) == ("its-own-id", "its-own-id", 1)
    named = [key for key, doc in world.graph.nodes[RECORDS].items() if doc.get("recordName") == "report.md"]
    assert named == ["its-own-id"]
    assert (await world.registry.resolve(actor=saver, ref="its-own-id", writing=True)).version == 1


@pytest.mark.parametrize("own_only", [True, False])
@pytest.mark.parametrize("other", ["run", "content", "version", "kind", "deleted", "organization", "no organization", "empty organization"])
async def test_a_new_file_is_never_written_over_one_that_is_there(world: World, own_only: bool, other: str) -> None:
    """The id a save names is another file's, which the save does not find by its name."""
    saver, told = (THIS_RUN, _own_only()) if own_only else (WEB_RUN, None)
    there = await _made(world, MAKER if other == "run" else saver, b"there" if other == "content" else b"next")
    if other == "version":
        _ = await world.registry.add_version(actor=saver, artifact_id=there, content=b"two", mime_type="text/markdown")
    if other == "kind":
        world.graph.nodes[RECORDS][there]["recordType"] = "FILE"
        del world.graph.nodes[ARTIFACTS][there]
    if other.endswith("organization"):
        world.graph.nodes[RECORDS][there]["orgId"] = {"organization": "another-org", "no organization": None, "empty organization": ""}[other]
        if other == "no organization":
            del world.graph.nodes[RECORDS][there]["orgId"]
    if other == "deleted":
        world.graph.nodes[RECORDS][there]["isDeleted"] = True
    else:
        world.graph.edges[PERMISSION] = [e for e in world.graph.edges[PERMISSION] if e["to_id"] != there]
    before = _files(world)
    made, _ = await _named_for(world, saver, there, b"next", told)
    after = _files(world)
    assert made.artifact_id != there
    assert after[RECORDS][there] == before[RECORDS][there] and after[ARTIFACTS].get(there) == before[ARTIFACTS].get(there)


async def test_two_turns_that_make_a_name_at_once_agree_on_the_first_made(world: World) -> None:
    first = await _made(world, WEB_RUN, b"first", 1000)
    late = await world.registry._versions.create(
        actor=WEB_RUN, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown",
        content=b"late", conversation_id=CHAT,
    )
    settled = [
        (await world.registry._reconcile_create_race(
            actor=WEB_RUN, name="report.md", conversation_id=CHAT, created=created, content=content, mime_type="text/markdown",
        ))[0].artifact_id
        for created, content in ((late, b"late"), (await world.registry.resolve(actor=WEB_RUN, ref=first), b"first"))
    ]
    assert settled == [first, first]


def _states(earlier_kept_out: bool, world: World) -> dict[str, Any]:
    """The state of the maker's turn `this-run` of the chat, as its context leaves it for the tools."""
    from app.modules.agents.context.told_files import TOLD_FILES_KEY, ToldFiles

    told = ToldFiles(this_run_only=True, run_ids=frozenset({"this-run"})) if earlier_kept_out else ToldFiles()
    return {
        "org_id": ORG, "user_id": "maker", "conversation_id": CHAT, "graph_provider": world.graph, "blob_store": world.blob,
        "config_service": MagicMock(),
        TOLD_FILES_KEY: told,
    }


async def test_a_turn_given_none_of_the_chat_s_turns_attaches_no_file_of_another_run(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one way every tool that sends a file takes it by: the file's id, its name, its name without the ending."""
    from app.agents.actions.util.attachments import resolve_attachments
    from app.services.record_content.resolver import RecordContentResolver

    earlier = await world.make(["other"], name="earlier.md")
    own = await world.registry.register(
        actor=MAKER.model_copy(update={"run_id": "this-run"}), name="own.md", artifact_type=ArtifactType.DOCUMENT,
        mime_type="text/markdown", content=b"own", conversation_id=CHAT,
    )
    world.graph.access.grant(own.artifact_id, user="maker", role="OWNER")
    for artifact_id in (earlier, own.artifact_id):
        world.graph.nodes[RECORDS][artifact_id]["recordType"] = RecordType.ARTIFACT.value

    async def record(_self: object, record_id: str) -> dict | None:
        return world.graph.nodes[RECORDS].get(record_id)

    async def content(*_: object, **__: object) -> tuple[bytes, str]:
        return b"text", "blob"

    monkeypatch.setattr(RecordContentResolver, "_get_record", record)
    monkeypatch.setattr(RecordContentResolver, "_fetch", content)

    async def attached(kept_out: bool) -> dict[str, bool]:
        found: dict[str, bool] = {}
        for ref in (earlier, "earlier.md", "earlier", own.artifact_id, "own.md"):
            bundle = await resolve_attachments(_states(kept_out, world), [ref])  # type: ignore[arg-type]
            assert len(bundle.resolved) + len(bundle.failures) == 1
            assert not bundle.failures or bundle.failures[0].error_type == "RecordNotFoundError"
            found[{earlier: "earlier's id", own.artifact_id: "own id"}.get(ref, ref)] = bool(bundle.resolved)
        return found

    assert await attached(True) == {
        "earlier's id": False, "earlier.md": False, "earlier": False, "own id": True, "own.md": True,
    }
    assert set((await attached(False)).values()) == {True}


async def test_a_turn_given_none_of_the_chat_s_turns_links_changes_and_shows_no_file_of_another_run(world: World) -> None:
    earlier = await world.make(["other"], name="earlier.md")

    async def answers(kept_out: bool) -> dict[str, tuple[bool, dict[str, Any]]]:
        manager = ArtifactManager(_states(kept_out, world))  # type: ignore[arg-type]
        manager._registry = lambda: world.registry  # type: ignore[method-assign]
        said = {
            "link": await manager.get_artifact_download_url(artifact_id=earlier),
            "promote": await manager.promote_artifact(artifact_id=earlier),
            "update": await manager.update_artifact(artifact_id=earlier, content="changed"),
        }
        return {way: (ok, json.loads(body)) for way, (ok, body) in said.items()}

    kept = await answers(True)
    assert {way: (ok, "No artifact found" in str(body.get("error"))) for way, (ok, body) in kept.items()} == {
        "link": (False, True), "promote": (False, True), "update": (False, True),
    }
    assert await world.content(earlier) == b"v1"
    assert all(ok for ok, _ in (await answers(False)).values())


async def test_a_turn_given_none_of_the_chat_s_turns_gets_no_page_of_another_run_s_file(world: World) -> None:
    """By the tool for records, whose id a file of the chat has too."""
    earlier = await world.make(["other"], name="earlier.md")
    record = world.graph.nodes[RECORDS][earlier]
    world.graph.get_record_by_id = AsyncMock(return_value=SimpleNamespace(  # type: ignore[attr-defined]
        id=earlier, org_id=ORG, record_name=record["recordName"], record_type=RecordType.ARTIFACT,
        origin=OriginTypes.UPLOAD, external_record_id=record["externalRecordId"], mime_type="text/markdown",
    ))

    async def link(kept_out: bool) -> tuple[bool, str]:
        state = _states(kept_out, world) | {"blob_store": MagicMock(get_record_page_url=AsyncMock(return_value="https://p"))}
        manager = ArtifactManager(state)  # type: ignore[arg-type]
        manager._registry = lambda: world.registry  # type: ignore[method-assign]
        with patch("app.agents.actions.knowledge_graph.ops.scope.ids_outside_scope", AsyncMock(return_value=set())):
            answer = await manager.get_record_download_url(earlier)
        return answer.success, str(answer)

    kept = await link(True)
    assert not kept[0]
    assert "No record found" in kept[1]
    assert "earlier.md" not in kept[1]
    assert (await link(False))[0]

"""What the model is handed out of an earlier file, or keeps of a tool's result, keeps the records it came from, so a
file made from it later opens and closes with them. What can't be told is kept as not known, never as "no sources"."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.agent_loop_lib.hooks.middleware.context import ToolResultContext
from app.agent_loop_lib.tools.builtin.data.retrieve_artifact import (
    RetrieveArtifactContentTool,
)
from app.agents.actions.artifacts.artifacts import ArtifactManager
from app.agents.agent_loop.artifact_provenance import (
    adds_no_content,
    answer_names_all,
    bind_session_records,
    note_artifact_inputs,
    request_provenance,
    request_sources,
    run_code_provenance,
)
from app.agents.agent_loop.artifact_store import build_artifact_store
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.factory import PipesHubAgentFactory
from app.agents.agent_loop.sandbox_bridge import (
    _resolve_input_artifacts,
    coding_sandbox_artifact_staging,
)
from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
from app.config.constants.arangodb import CollectionNames
from app.harness.citations import CitationJournal
from app.models.entities import ArtifactType
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.services.artifact_registry.access import (
    ARTIFACT_SHARE_GRANT,
    ArtifactNotFoundError,
)
from app.services.artifact_registry.models import Actor, ArtifactProvenance
from app.services.artifact_registry.registry import ArtifactRegistryService
from harness_core.artifacts.types import MAX_PROVENANCE_SOURCES
from harness_core.kernel.hooks.events import HookEvent
from harness_core.tools.base import ToolOutput
from tests.unit.services.artifact_registry.fakes import FakeBlobStore, FakeGraphProvider

if TYPE_CHECKING:
    from app.services.artifact_registry.models import ArtifactMetadata

ORG = "org-1"
MAKER = Actor(org_id=ORG, user_id="maker")
CHAT = "conv-1"
SEARCH = {"tool_name": "knowledgegraph__search", "status": "success"}
CONNECTOR = {"tool_name": "jira__search_issues", "status": "success"}
RUN_CODE = {"tool_name": "run_code", "status": "success"}
RETRIEVE = {"tool_name": "retrieve_artifact_content", "status": "success"}


class _World:
    def __init__(self) -> None:
        self.graph, self.blob = FakeGraphProvider(), FakeBlobStore()
        self.graph.add_user("maker")
        for record in ("rec-A", "rec-R", "upload-1"):
            self.graph.add_record(record, org_id=ORG, readers=("maker",))
        self.registry = ArtifactRegistryService(self.graph, self.blob)

    def turn(self, *shown: str, calls: tuple[dict[str, Any], ...] = (), **state: Any) -> AgentContext:  # noqa: ANN401
        """One request of the chat: a fresh tool state, as every turn starts with."""
        context = AgentContext(
            org_id=ORG, user_id="maker", user_email="m@example.com", logger=MagicMock(), conversation_id=CHAT,
            graph_provider=self.graph, blob_store=self.blob,
        )
        context.tool_state.update({
            "graph_provider": self.graph, "blob_store": self.blob,
            "all_tool_results": list(calls),
            "virtual_record_id_to_result": {f"vr-{r}": {"metadata": {"recordId": r, "connector": "CONFLUENCE"}} for r in shown},
            **state,
        })
        return context

    async def report(self, sources: list[str] | None, *, recorded: bool = True) -> str:
        """A text report an earlier turn made."""
        made = await self.registry.register(
            actor=MAKER, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown",
            content=b"# findings", conversation_id=CHAT,
        )
        if recorded:
            await self.registry.record_derivation(
                output_artifact_id=made.artifact_id, output_version=1,
                provenance=ArtifactProvenance(version=0, run_id="r", task_id="t", source_record_ids=sources),
            )
        return made.artifact_id

    async def entry(self, artifact_id: str) -> ArtifactProvenance:
        (entry,) = await self.registry.lineage.provenance_of(artifact_id)
        return entry

    async def opens(self, artifact_id: str) -> bool:
        try:
            _ = await self.registry.get_content(actor=MAKER, artifact_id=artifact_id)
        except ArtifactNotFoundError:
            return False
        return True

    async def saved(self, context: AgentContext, name: str = "next.md") -> str:
        made = await self.registry.register(
            actor=MAKER, name=name, artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown",
            content=b"next", conversation_id=CHAT,
        )
        await self.registry.record_derivation(
            output_artifact_id=made.artifact_id, output_version=1, provenance=request_provenance(context, task_id="t"),
        )
        return made.artifact_id


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def fetch(*, org_id: str, storage_document_id: str, version: int | None = None, **_: object) -> bytes:
        return await w.blob.get_buffer(org_id, storage_document_id, version)

    monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", fetch)
    monkeypatch.setattr(AgentContext, "artifact_registry", property(lambda _self: w.registry))
    return w


# ---- a large tool result kept as a file ----


async def test_a_kept_tool_result_opens_and_closes_with_what_it_was_read_from(world: _World) -> None:
    kept = await build_artifact_store(world.turn("rec-R", calls=(SEARCH,))).store("the page", tool_name="storage__search")
    assert (await world.entry(kept)).source_record_ids == ["rec-R"]
    later = build_artifact_store(world.turn())
    assert await later.get(kept) == "the page"
    world.graph.access.revoke("rec-R", user="maker")
    assert await build_artifact_store(world.turn()).get(kept) is None
    world.graph.access.grant("rec-R", user="maker")
    assert await build_artifact_store(world.turn()).get(kept) == "the page"


async def test_a_kept_result_of_a_tool_that_names_no_record_is_not_known(world: _World) -> None:
    kept = await build_artifact_store(world.turn("rec-R", calls=(SEARCH, CONNECTOR))).store("issues", tool_name="jira__search_issues")
    entry = await world.entry(kept)
    assert (entry.source_record_ids, entry.named_record_ids) == (None, ["rec-R"])


async def test_the_call_a_kept_result_came_from_is_listed_before_it_is_stored(world: _World) -> None:
    """The hook order the two rely on: without it a connector's result would be kept as made from nothing."""
    context = world.turn()
    hooks = PipesHubAgentFactory._build_hooks(context, artifact_store=build_artifact_store(context))
    ctx = ToolResultContext(
        tool_path="/toolsets/jira/search_issues", tool_use_id=uuid4(),
        tool_response=ToolOutput(success=True, data="issue text " * 8_000),
    )
    await hooks.on(HookEvent.POST_TOOL_USE).dispatch(ctx)
    assert (await world.entry(ctx.metadata["artifact_meta"].artifact_id)).source_record_ids is None


# ---- a report of an earlier turn, staged into code by its id or read back ----


async def test_a_text_report_staged_by_its_id_passes_its_sources_on(world: _World) -> None:
    first = await world.report(["rec-A"])
    context = world.turn(calls=(RUN_CODE,))
    _, resolved, missing = await _resolve_input_artifacts(
        context, world.registry, [first], inmemory_store=build_artifact_store(context),
    )
    assert (missing, [r["version"] for r in resolved]) == ([], [0])
    entry = await run_code_provenance(context, world.registry, task_id="run_code")
    assert entry.source_record_ids == ["rec-A"]
    assert [(p.artifact_id, p.version) for p in entry.input_artifacts] == [(first, 1)]


async def test_a_file_made_from_a_report_read_back_closes_with_the_report_s_source(world: _World) -> None:
    first = await world.report(["rec-A"])
    context = world.turn(calls=(RETRIEVE,))
    read = await RetrieveArtifactContentTool(store=build_artifact_store(context)).execute(artifact_id=first)
    assert (read.success, read.data) == (True, "# findings")
    second = await world.saved(context)
    entry = await world.entry(second)
    # A read back can be of a file whose sources nobody noted, so what it brought is not all known; the rest is named.
    assert (entry.source_record_ids, entry.named_record_ids) == (None, ["rec-A"])
    assert await world.opens(second)
    world.graph.access.revoke("rec-A", user="maker")
    assert not await world.opens(second)


@pytest.mark.parametrize("recorded", [True, False], ids=["stored-as-not-known", "nothing-stored"])
async def test_a_file_made_from_one_of_unknown_sources_is_not_known(world: _World, recorded: bool) -> None:
    first = await world.report(None, recorded=recorded)
    context = world.turn(calls=(RUN_CODE,), **{SKILL_LABELS_STATE: []})
    _ = await build_artifact_store(context).get(first)
    assert request_sources(context) is None
    # And a run that goes on in another process still finds it in what the call journaled.
    assert (CitationJournal(context).delta() or {})["skillLabels"] == [
        {"skill": "artifact", "label": {"complete": False, "sources": []}},
    ]


async def test_a_report_with_a_source_its_reader_can_t_open_is_not_known_to_the_session_s_later_runs(world: _World) -> None:
    world.graph.add_record("rec-hidden", org_id=ORG, readers=())
    first = await world.report(["rec-A", "rec-hidden"])
    context = world.turn(calls=(RUN_CODE,), **{SKILL_LABELS_STATE: []})
    await note_artifact_inputs(context, world.registry, MAKER, [{"artifact_id": first, "version": 1}])
    # This process knows it; the journal must not name a record the reader can't open.
    assert request_sources(context) == {"rec-A", "rec-hidden"}
    journaled = CitationJournal(context).delta() or {}
    assert (journaled["knownRecordIds"], journaled["skillLabels"]) == (
        ["rec-A"], [{"skill": "artifact", "label": {"complete": False, "sources": []}}],
    )
    # Another process, which reads that back, can't say what it was, whatever it reads itself.
    resumed = world.turn(calls=(RUN_CODE,), **{SKILL_LABELS_STATE: list(journaled["skillLabels"])})
    await note_artifact_inputs(resumed, world.registry, MAKER, [{"artifact_id": first, "version": 1}])
    assert request_sources(resumed) is None


async def test_an_answer_that_read_a_report_names_the_report_s_sources(world: _World) -> None:
    """What the next turn, and a resumed run, know of this one."""
    context = world.turn(calls=(RETRIEVE,))
    _ = await build_artifact_store(context).get(await world.report(["rec-A"]))
    assert sources_read_of_state(context.tool_state) == {"recordIds": ["rec-A"], "complete": True}
    assert (CitationJournal(context).delta() or {})["knownRecordIds"] == ["rec-A"]


async def test_an_outage_while_the_report_s_sources_are_read_is_not_known(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    first = await world.report(["rec-A"])

    async def down(*_: object, **__: object) -> dict[str, frozenset[str] | None]:
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(world.registry.lineage, "sources_of", down)
    context = world.turn(calls=(RUN_CODE,))
    await note_artifact_inputs(context, world.registry, MAKER, [{"artifact_id": first, "version": 1}])
    assert request_sources(context) is None


async def test_an_upload_staged_into_code_is_a_source(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agent_loop_lib.hooks.middleware.context import ToolCallContext

    async def resolved(*_: object, **__: object) -> tuple[dict[str, bytes], list[dict[str, Any]], list[str]]:
        return {}, [{"ref": "a.csv", "record_id": "upload-1", "name": "a.csv", "path": "input/artifacts/a.csv"}], []

    monkeypatch.setattr("app.agents.agent_loop.sandbox_bridge._resolve_input_artifacts", resolved)
    context = world.turn()

    async def done() -> None:
        return None

    await coding_sandbox_artifact_staging(context)(
        ToolCallContext(tool_path="/toolsets/coding_sandbox/run_code", tool_input={"code": "", "input_artifacts": ["a.csv"]}), done,
    )
    assert request_sources(context) == {"upload-1"}


async def test_the_version_noted_is_the_version_read(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    first = await world.report(["rec-A"])
    resolve = world.registry.resolve

    async def then_written(**asked: Any) -> ArtifactMetadata:  # noqa: ANN401
        found = await resolve(**asked)
        _ = await world.registry.add_version(actor=MAKER, artifact_id=first, content=b"newer")
        return found

    monkeypatch.setattr(world.registry, "resolve", then_written)
    context = world.turn()
    manager = ArtifactManager(context.tool_state)  # type: ignore[arg-type]
    monkeypatch.setattr(manager, "_registry", lambda: world.registry)
    ok, body = await manager.get_artifact_content(artifact_id=first)
    assert ok
    assert "# findings" in body
    assert [(p.artifact_id, p.version) for p in request_provenance(context, task_id="t").input_artifacts] == [(first, 1)]


# ---- what the chat's earlier turns read ----


@pytest.mark.parametrize(
    ("label", "known"),
    [
        ({"complete": True, "sources": []}, True),
        ({"complete": False, "sources": []}, False),
        (None, False),
    ],
)
def test_a_turn_after_one_of_unknown_sources_makes_a_file_of_unknown_sources(
    world: _World, label: dict[str, Any] | None, known: bool,
) -> None:
    context = world.turn(previous_conversations=[{"role": "bot_response", "content": "a"}], history_label=label)
    assert request_sources(context) == (frozenset() if known else None)


@pytest.mark.parametrize(
    ("told", "known"),
    [
        ({"sources_given": {"recordIds": ["rec-A"], "complete": False}}, None),
        ({"sources_given": {"recordIds": ["rec-A"], "complete": True}}, {"rec-A"}),
        ({"history_label": {"complete": False, "sources": []}}, None),
        ({"history_label": {"complete": True, "sources": []}}, set()),
        ({}, set()),
    ],
)
def test_what_a_turn_was_given_counts_where_no_earlier_turn_was_sent(world: _World, told: dict[str, Any], known: set[str] | None) -> None:
    assert request_sources(world.turn(previous_conversations=[], **told)) == known


async def test_a_report_of_an_earlier_answer_opens_and_closes_with_what_that_answer_used(world: _World) -> None:
    """No tool is called for "make a report of that": the answer it repeats says where it came from."""
    context = world.turn(
        previous_conversations=[{"role": "bot_response", "content": "a"}], history_label={"complete": False, "sources": []},
        sources_given={"recordIds": ["rec-A"], "complete": True},
    )
    report = await world.saved(context)
    assert (await world.entry(report)).source_record_ids == ["rec-A"]
    assert await world.opens(report)
    world.graph.access.revoke("rec-A", user="maker")
    assert not await world.opens(report)
    world.graph.access.grant("rec-A", user="maker")
    assert await world.opens(report)


@pytest.mark.parametrize("given", [{"recordIds": ["rec-A"], "complete": False}, {"recordIds": "rec-A", "complete": True}, {}])
async def test_a_report_of_an_answer_that_used_a_connector_is_not_known_and_keeps_what_is_named(
    world: _World, given: dict[str, Any],
) -> None:
    context = world.turn(
        previous_conversations=[{"role": "bot_response", "content": "a"}], history_label={"complete": True, "sources": []},
        sources_given=given,
    )
    entry = await world.entry(await world.saved(context))
    assert entry.source_record_ids is None
    assert (entry.named_record_ids or []) == (["rec-A"] if isinstance(given.get("recordIds"), list) else [])


async def test_what_an_earlier_answer_read_as_an_agent_is_asked_of_readers_and_not_of_the_maker(world: _World) -> None:
    world.graph.access.revoke("rec-A", user="maker")
    context = world.turn(
        previous_conversations=[{"role": "bot_response", "content": "a"}],
        sources_given={"recordIds": ["rec-A"], "mayLack": ["rec-A"], "complete": True},
    )
    report = await world.saved(context)
    entry = await world.entry(report)
    assert (entry.source_record_ids, entry.named_record_ids) == (["rec-A"], [])
    assert await world.opens(report)


async def test_a_service_agent_s_file_closes_with_what_its_asker_brought_and_not_with_what_the_agent_read(world: _World) -> None:
    """rec-A was named with @ in an earlier turn and upload-1 is attached to this one; the agent itself read rec-R."""
    world.graph.access.revoke("rec-R", user="maker")
    context = world.turn(
        "rec-R", calls=(SEARCH,), knowledge_user_id="agent-account", service_agent=True, attachments=[{"recordId": "upload-1"}],
        previous_conversations=[{"role": "bot_response", "content": "a"}],
        sources_given={"recordIds": ["rec-A", "rec-R"], "mayLack": ["rec-R"], "complete": True},
    )
    report = await world.saved(context)
    entry = await world.entry(report)
    assert (entry.source_record_ids, entry.named_record_ids) == (["rec-A", "rec-R"], ["rec-A", "upload-1"])
    assert await world.opens(report)
    for brought in ("rec-A", "upload-1"):
        world.graph.access.revoke(brought, user="maker")
        assert not await world.opens(report)
        world.graph.access.grant(brought, user="maker")
        assert await world.opens(report)


async def test_a_service_agent_s_file_closes_with_what_its_asker_named_in_the_same_question(world: _World) -> None:
    """rec-A and folder-1 were named with @ in this very question; "elsewhere" is nothing of this organization."""
    world.graph.access.revoke("rec-R", user="maker")
    check, folders = world.graph.check_access, {"folder-1"}

    async def with_folder(user_key: str, org_id: str, **asked: Any) -> Any:  # noqa: ANN401
        found = await check(user_key, org_id, **asked)
        return SimpleNamespace(node_ids=found.node_ids | (folders & set(asked["node_ids"])))

    world.graph.check_access = with_folder  # type: ignore[method-assign]
    report = await world.saved(world.turn(
        "rec-A", "rec-R", calls=(SEARCH,), knowledge_user_id="agent-account", service_agent=True,
        asker_sources=["rec-A", "folder-1", "elsewhere", None],
    ))
    assert (await world.entry(report)).named_record_ids == ["folder-1", "rec-A"]
    assert await world.opens(report)
    world.graph.access.revoke("rec-A", user="maker")
    assert not await world.opens(report)
    world.graph.access.grant("rec-A", user="maker")
    folders.clear()
    assert not await world.opens(report)


async def test_a_note_of_another_tool_does_not_stand_for_a_read_nobody_noted(world: _World) -> None:
    first = await world.report(["rec-A"])
    read = {"tool_name": "artifacts__get_artifact_content", "status": "success"}
    context = world.turn(calls=(RUN_CODE, read))
    pin = [{"artifact_id": first, "version": 1}]
    await note_artifact_inputs(context, world.registry, MAKER, pin)
    assert request_sources(context) is None
    # Staged before and read back now: its sources are known already, and the read is noted.
    await note_artifact_inputs(context, world.registry, MAKER, pin, read_back=True)
    assert request_sources(context) == {"rec-A"}
    assert answer_names_all(context.tool_state, sources_read_of_state(context.tool_state) or {})


async def test_a_search_hit_deleted_since_does_not_close_the_chat_s_later_files(world: _World) -> None:
    """An earlier answer read rec-R without using it, and rec-R was deleted at its source: no access of the maker's was
    lost. rec-A, lost while the turn works, was."""
    world.graph.nodes[CollectionNames.RECORDS.value]["rec-R"]["isDeleted"] = True
    context = world.turn(
        previous_conversations=[{"role": "bot_response", "content": "a"}],
        sources_given={"recordIds": ["rec-A", "rec-R"], "complete": True},
    )
    for record in ("rec-A", "rec-R"):
        world.graph.access.revoke(record, user="maker")
    report = await world.saved(context)
    entry = await world.entry(report)
    # The rest stays named for everyone else.
    assert (entry.source_record_ids, entry.named_record_ids) == (["rec-A", "rec-R"], ["rec-A"])
    assert not await world.opens(report)
    world.graph.access.grant("rec-A", user="maker")
    assert await world.opens(report)


async def test_a_source_lost_while_the_turn_works_is_still_named(world: _World) -> None:
    """The maker could open it when the turn was given the answer that used it."""
    context = world.turn(
        previous_conversations=[{"role": "bot_response", "content": "a"}], sources_given={"recordIds": ["rec-A"], "complete": False},
    )
    world.graph.access.revoke("rec-A", user="maker")
    report = await world.saved(context)
    assert (await world.entry(report)).named_record_ids == ["rec-A"]
    assert not await world.opens(report)
    world.graph.access.grant("rec-A", user="maker")
    assert await world.opens(report)


# ---- a file made after an answer that used code ----


def _answered(context: AgentContext) -> dict[str, Any]:
    """What Node keeps of the answer, and sends with the next turn."""
    read = sources_read_of_state(context.tool_state) or {"recordIds": [], "complete": True}
    return {**read, "complete": read["complete"] and answer_names_all(context.tool_state, read)}


async def test_an_ordinary_report_after_a_code_answer_opens_to_whoever_can_open_its_sources(world: _World) -> None:
    reader, stranger = Actor(org_id=ORG, user_id="reader"), Actor(org_id=ORG, user_id="stranger")
    world.graph.access.grant("rec-A", user="maker")
    for person in ("reader", "stranger"):
        world.graph.add_user(person)
        world.graph.access.user(person, ORG)
    world.graph.access.grant("rec-A", user="reader")
    first = world.turn("rec-A", calls=(SEARCH, RUN_CODE))
    second = world.turn(
        calls=(RUN_CODE,), previous_conversations=[{"role": "bot_response", "content": "a"}],
        history_label={"complete": False, "sources": []}, sources_given=_answered(first),
    )
    files = [await world.saved(first, "one.md"), await world.saved(second, "two.md")]
    for artifact_id in files:
        assert (await world.entry(artifact_id)).source_record_ids == ["rec-A"]
        for person in ("reader", "stranger"):
            await world.graph.batch_create_edges([{
                "from_id": person, "from_collection": "users", "to_id": artifact_id, "to_collection": "records",
                "role": "READER", "type": "USER", "grantedVia": ARTIFACT_SHARE_GRANT,
            }], "permission")
            world.graph.access.grant(artifact_id, user=person)
        assert await world.registry.get_content(actor=reader, artifact_id=artifact_id)
        with pytest.raises(ArtifactNotFoundError):
            _ = await world.registry.get_content(actor=stranger, artifact_id=artifact_id)


@pytest.mark.parametrize(
    ("calls", "state", "known"),
    [
        ((SEARCH, RUN_CODE), {}, True),
        # No tool of that kind: the answer's own steps say it.
        ((SEARCH,), {}, False),
        ((SEARCH, RUN_CODE, CONNECTOR), {}, False),
        ((SEARCH, RUN_CODE), {"artifact_provenance_unlabelled": True}, False),
        ((SEARCH, RUN_CODE), {"previous_conversations": [{"role": "bot_response"}], "sources_given": {"recordIds": [], "complete": False}}, False),
        # Made from a file one of whose records the maker can't open: known here, not named by the answer.
        ((SEARCH, RUN_CODE), {"artifact_provenance_reads": [frozenset({"rec-hidden"})]}, False),
        ((SEARCH, RUN_CODE), {"artifact_provenance_reads": [None]}, False),
        # A durable run's session answers for itself.
        ((SEARCH, RUN_CODE), {"artifact_provenance_session_all": frozenset}, False),
    ],
)
def test_an_answer_says_that_it_names_all_only_when_it_does(
    world: _World, calls: tuple[dict[str, Any], ...], state: dict[str, Any], known: bool,
) -> None:
    context = world.turn("rec-A", calls=calls, **state)
    read = sources_read_of_state(context.tool_state)
    assert read == {"recordIds": ["rec-A"], "complete": True}
    assert answer_names_all(context.tool_state, read) is known


# ---- at the limit ----


async def test_past_the_limit_what_the_answers_used_is_kept_before_what_was_only_read(world: _World) -> None:
    """The ids the answers used are sent first. What the turn read itself is kept before either."""
    read = [f"rec-{i:05}" for i in range(MAX_PROVENANCE_SOURCES + 1)]
    for record in ("used-z", *read):
        world.graph.add_record(record, org_id=ORG, readers=("maker",))
    context = world.turn(
        "rec-A", calls=(SEARCH,), previous_conversations=[{"role": "bot_response", "content": "a"}],
        sources_given={"recordIds": ["used-z", *read], "complete": False},
    )
    report = await world.saved(context)
    entry = await world.entry(report)
    assert entry.named_record_ids is not None and len(entry.named_record_ids) == MAX_PROVENANCE_SOURCES
    assert {"used-z", "rec-A"} <= set(entry.named_record_ids)
    assert await world.opens(report)
    world.graph.access.revoke("used-z", user="maker")
    assert not await world.opens(report)


async def test_past_the_limit_a_file_keeps_the_first_names_and_closes_with_them(world: _World) -> None:
    many = [f"rec-{i:05}" for i in range(MAX_PROVENANCE_SOURCES + 1)]
    for record in many:
        world.graph.add_record(record, org_id=ORG, readers=("maker",))
    context = world.turn(
        previous_conversations=[{"role": "bot_response", "content": "a"}], sources_given={"recordIds": many, "complete": False},
    )
    report = await world.saved(context)
    entry = await world.entry(report)
    assert entry.source_record_ids is None                      # nobody but the maker
    assert entry.named_record_ids == many[:MAX_PROVENANCE_SOURCES]
    assert await world.opens(report)
    world.graph.access.revoke(many[0], user="maker")
    assert not await world.opens(report)


async def test_another_org_s_record_named_with_the_history_is_no_key_to_the_file(world: _World) -> None:
    world.graph.add_record("rec-X", org_id="org-2", readers=("stranger",))
    context = world.turn(
        previous_conversations=[{"role": "bot_response", "content": "a"}], sources_given={"recordIds": ["rec-X"], "complete": True},
    )
    report = await world.saved(context)
    with pytest.raises(ArtifactNotFoundError):
        _ = await world.registry.get_content(actor=Actor(org_id="org-2", user_id="stranger"), artifact_id=report)


@pytest.mark.parametrize("known", [True, False])
def test_a_durable_run_is_asked_for_its_session_and_not_for_a_label(world: _World, known: bool) -> None:
    context = world.turn(previous_conversations=[{"role": "bot_response", "content": "a"}])
    bind_session_records(context.tool_state, frozenset, lambda: frozenset({"rec-A"}) if known else None)
    assert request_sources(context) == ({"rec-A"} if known else None)


async def test_a_later_turn_s_file_opens_only_to_who_can_open_what_an_earlier_turn_read(world: _World) -> None:
    """An earlier turn of the durable session read rec-R; this one read rec-A and made the file."""
    context = world.turn("rec-A", calls=(SEARCH,))
    bind_session_records(context.tool_state, frozenset, lambda: frozenset({"rec-R"}))
    report = await world.saved(context)
    assert (await world.entry(report)).source_record_ids == ["rec-A", "rec-R"]
    for person, records in {"both": ("rec-A", "rec-R"), "only-this-turn-s": ("rec-A",)}.items():
        world.graph.add_user(person)
        world.graph.access.user(person, ORG)
        await world.graph.batch_create_edges([{
            "from_id": person, "from_collection": "users", "to_id": report, "to_collection": "records",
            "role": "READER", "type": "USER", "grantedVia": ARTIFACT_SHARE_GRANT,
        }], "permission")
        for record in (report, *records):
            world.graph.access.grant(record, user=person)
    assert await world.registry.get_content(actor=Actor(org_id=ORG, user_id="both"), artifact_id=report)
    with pytest.raises(ArtifactNotFoundError):
        _ = await world.registry.get_content(actor=Actor(org_id=ORG, user_id="only-this-turn-s"), artifact_id=report)
    world.graph.add_user("other-org")
    world.graph.access.user("other-org", "org-2")
    with pytest.raises(ArtifactNotFoundError):
        _ = await world.registry.get_content(actor=Actor(org_id="org-2", user_id="other-org"), artifact_id=report)


@pytest.mark.parametrize(
    ("tool_id", "expected"),
    [
        ("pipeshub@sandbox/run_code", True),
        ("pipeshub@artifacts/save_artifact", True),
        ("pipeshub@artifacts/artifacts__save_artifact", True),
        ("pipeshub@artifacts/get_artifact_content", False),
        ("mcp-1@server/run_code", False),
        ("pipeshub@jira/search_issues", False),
        ("pipeshub@tools/retrieve_artifact_content", False),
    ],
)
def test_only_the_platform_s_own_tools_add_nothing(tool_id: str, expected: bool) -> None:
    assert adds_no_content(tool_id) is expected

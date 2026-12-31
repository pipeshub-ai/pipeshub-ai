"""OI-B1 (PR1), the other producers: an artifact saved, updated, generated as an image or written by a
legacy code toolset records what the request showed the model, so SS0 shows it to the viewers who may
read those sources, hides it from the rest, and hides it from everyone when the sources are unknown."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from app.agents.actions.artifacts.artifacts import ArtifactManager
from app.agents.actions.coding_sandbox import coding_sandbox as coding_module
from app.agents.actions.coding_sandbox.coding_sandbox import CodingSandbox
from app.agents.actions.image_generator import image_generator as image_module
from app.agents.actions.image_generator.image_generator import ImageGenerator
from app.agents.agent_loop.artifact_provenance import request_provenance
from app.modules.agents.privacy.ledger import remember_tallied
from app.sandbox.artifact_upload import save_query_result_csv
from app.sandbox.models import ArtifactOutput, ExecutionResult
from app.services.artifact_registry import Actor
from app.services.artifact_registry.source_access import withheld_versions
from app.services.artifact_registry.viewer_access import ArtifactViewerAccess
from tests.unit.services.artifact_registry.fakes import FakeBlobStore, FakeGraphProvider

if TYPE_CHECKING:
    import asyncio

ORG = "org-1"
READER = Actor(org_id=ORG, user_id="reader")
OUTSIDER = Actor(org_id=ORG, user_id="outsider")
SEARCH = {"tool_name": "knowledgegraph__search", "status": "success"}
EARLIER_SAVE = {"tool_name": "artifacts__save_artifact", "status": "success"}
CONNECTOR = {"tool_name": "jira__search_issues", "status": "success"}


class _Blobs(FakeBlobStore):
    async def save_conversation_file_to_storage(
        self, *, org_id: str, conversation_id: str, file_name: str, file_bytes: bytes, content_type: str = "",
    ) -> dict[str, Any]:
        return await self.save_versioned_artifact_to_storage(
            org_id=org_id, conversation_id=conversation_id, file_name=file_name,
            file_bytes=file_bytes, content_type=content_type,
        )


def _world(grants: dict[str, set[str]]) -> tuple[FakeGraphProvider, _Blobs, ArtifactViewerAccess]:
    graph = FakeGraphProvider()
    for user in ("owner", "reader", "outsider"):
        graph.add_user(user)
    for record in ("rec-A", "rec-R"):
        may_open = ("owner", *(user for user, records in grants.items() if record in records))
        graph.add_record(record, org_id=ORG, readers=may_open)
    access = ArtifactViewerAccess(graph)
    return graph, _Blobs(), access


def _shown(*record_ids: str) -> dict[str, Any]:
    return {f"vr-{rid}": {"metadata": {"recordId": rid, "connector": "CONFLUENCE"}} for rid in record_ids}


def _state(graph: FakeGraphProvider, blobs: _Blobs, *, calls: list[dict[str, Any]] | None, shown: tuple[str, ...] = ()) -> dict[str, Any]:
    state: dict[str, Any] = {
        "org_id": ORG, "user_id": "owner", "conversation_id": "conv-1",
        "graph_provider": graph, "blob_store": blobs,
    }
    if calls is not None:
        state["all_tool_results"] = calls
    if shown:
        state["virtual_record_id_to_result"] = _shown(*shown)
    return state


async def _status(access: ArtifactViewerAccess, actor: Actor, artifact_id: str) -> str:
    return (await access.decide(actor, [artifact_id]))[artifact_id]


async def _save(state: dict[str, Any], name: str = "report.md") -> str:
    ok, body = await ArtifactManager(state).save_artifact(name=name, content="# findings")  # type: ignore[arg-type]
    assert ok, body
    return json.loads(body)["artifact_id"]


class _Captured:
    """The background upload a tool registers, so the test awaits it."""

    def __init__(self) -> None:
        self.tasks: list[asyncio.Task[Any]] = []

    def __call__(self, conversation_id: str, task: asyncio.Task[Any]) -> None:
        self.tasks.append(task)

    async def results(self) -> list[Any]:
        return [await task for task in self.tasks]


# ---- save_artifact / update_artifact ----


async def test_a_saved_artifact_is_shown_to_readers_of_what_the_request_read_only() -> None:
    graph, blobs, access = _world({"reader": {"rec-R"}})
    artifact = await _save(_state(graph, blobs, calls=[SEARCH, EARLIER_SAVE], shown=("rec-R",)))
    assert await _status(access, READER, artifact) == "readable"
    assert await _status(access, OUTSIDER, artifact) == "denied"


@pytest.mark.parametrize("calls", [None, [CONNECTOR]], ids=["no-tool-list", "connector-action"])
async def test_a_saved_artifact_with_unknown_sources_stays_hidden(calls: list[dict[str, Any]] | None) -> None:
    graph, blobs, access = _world({"reader": {"rec-R"}})
    artifact = await _save(_state(graph, blobs, calls=calls, shown=("rec-R",)))
    assert await _status(access, READER, artifact) == "unresolved"


async def _open_versions(graph: FakeGraphProvider, actor: Actor, artifact_id: str) -> list[int]:
    withheld = (await withheld_versions(graph, actor, [artifact_id])).get(artifact_id, ())
    return [version for version in (1, 2) if version not in withheld]


async def test_each_version_is_shown_by_what_its_own_request_read() -> None:
    graph, blobs, access = _world({"reader": {"rec-A", "rec-R"}, "outsider": {"rec-R"}})
    artifact = await _save(_state(graph, blobs, calls=[SEARCH], shown=("rec-A",)))
    second = _state(graph, blobs, calls=[SEARCH], shown=("rec-R",))
    ok, body = await ArtifactManager(second).update_artifact(artifact_id=artifact, content="v2")  # type: ignore[arg-type]
    assert ok, body
    assert await _status(access, READER, artifact) == await _status(access, OUTSIDER, artifact) == "readable"
    assert await _open_versions(graph, READER, artifact) == [1, 2]
    assert await _open_versions(graph, OUTSIDER, artifact) == [2]


async def test_an_update_with_unknown_sources_is_hidden_and_the_version_before_stays() -> None:
    graph, blobs, access = _world({"reader": {"rec-A"}})
    artifact = await _save(_state(graph, blobs, calls=[SEARCH], shown=("rec-A",)))
    ok, _ = await ArtifactManager(_state(graph, blobs, calls=None)).update_artifact(artifact_id=artifact, content="v2")  # type: ignore[arg-type]
    assert ok
    assert await _status(access, READER, artifact) == "readable"
    assert await _open_versions(graph, READER, artifact) == [1]


@pytest.mark.parametrize("told", ["in this turn", "in an earlier one", "in an earlier one, with its label"])
async def test_a_file_a_figure_went_into_is_shown_to_who_opens_all_it_rests_on_and_stays_its_maker_s(told: str) -> None:
    graph, blobs, access = _world({"reader": {"rec-A", "rec-R"}, "outsider": {"rec-A"}})
    query = {"tool_name": "knowledgegraph__find_records", "status": "success"}
    state = _state(graph, blobs, calls=[SEARCH, query], shown=("rec-A",))
    if told == "in this turn":
        remember_tallied(state, ["rec-R"])
    else:
        state["sources_given"] = {"recordIds": ["rec-R"], "tallied": ["rec-R"], "complete": True}
        if told.endswith("label"):
            state["history_label"] = {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-R"}]}
    artifact = await _save(state)
    owner = Actor(org_id=ORG, user_id="owner")
    assert await _status(access, READER, artifact) == await _status(access, owner, artifact) == "readable"
    assert await _status(access, OUTSIDER, artifact) == "denied"
    graph.access.revoke("rec-R", user="owner")
    assert await _status(access, owner, artifact) == "readable"
    # What the run read of a record is another matter: that closes the file to its maker too.
    graph.access.revoke("rec-A", user="owner")
    assert await _status(access, owner, artifact) == "denied"


READ_BACK = {"tool_name": "artifacts__get_artifact_content", "status": "success"}


async def _read_back(state: dict[str, Any], artifact: str) -> None:
    async def fetch(*, storage_document_id: str, **_: Any) -> bytes:  # noqa: ANN401
        return state["blob_store"].documents[storage_document_id]["content"]

    with patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new=fetch):
        ok, body = await ArtifactManager(state).get_artifact_content(artifact_id=artifact)  # type: ignore[arg-type]
    assert ok, body


async def test_a_change_made_after_reading_the_earlier_version_keeps_its_sources() -> None:
    graph, blobs, access = _world({"reader": {"rec-A"}})
    artifact = await _save(_state(graph, blobs, calls=[SEARCH], shown=("rec-A",)))
    second = _state(graph, blobs, calls=[READ_BACK])
    await _read_back(second, artifact)
    ok, body = await ArtifactManager(second).update_artifact(artifact_id=artifact, content="v2")  # type: ignore[arg-type]
    assert ok, body
    assert await _status(access, READER, artifact) == "readable"
    assert await _status(access, OUTSIDER, artifact) == "denied"


async def test_an_artifact_made_from_one_read_back_has_that_one_s_sources() -> None:
    graph, blobs, access = _world({"reader": {"rec-A"}})
    program = await _save(_state(graph, blobs, calls=[SEARCH], shown=("rec-A",)), "chart.py")
    second = _state(graph, blobs, calls=[READ_BACK])
    await _read_back(second, program)
    made = await _save(second, "chart-2.md")
    assert await _status(access, READER, made) == "readable"
    assert await _status(access, OUTSIDER, made) == "denied"


@pytest.mark.parametrize("noted", [True, False], ids=["unknown-sources", "a-read-nobody-noted"])
async def test_an_artifact_made_from_one_of_unknown_sources_stays_hidden(noted: bool) -> None:
    graph, blobs, access = _world({"reader": {"rec-A"}})
    unknown = await _save(_state(graph, blobs, calls=None))
    second = _state(graph, blobs, calls=[READ_BACK])
    if noted:
        await _read_back(second, unknown)
    assert await _status(access, READER, await _save(second, "made.md")) == "unresolved"


# ---- image generation ----


async def _generated(state: dict[str, Any], **kwargs: Any) -> str:  # noqa: ANN401
    captured = _Captured()
    generator = ImageGenerator(state)  # type: ignore[arg-type]
    with patch.object(image_module, "register_task", captured):
        generator._schedule_artifact_upload(
            images=[b"png bytes"], blob_store=state["blob_store"], graph_provider=state["graph_provider"],
            org_id=ORG, conversation_id="conv-1", user_id="owner", model_name="img-1",
            file_name_hint="diagram", **kwargs,
        )
        (result,) = await captured.results()
    (entry,) = result["artifacts"]
    return entry["recordId"]


async def test_a_generated_image_is_shown_to_readers_of_what_the_prompt_could_carry_only() -> None:
    graph, blobs, access = _world({"reader": {"rec-R"}})
    state = _state(graph, blobs, calls=[SEARCH], shown=("rec-R",))
    artifact = await _generated(state, provenance=request_provenance(state, task_id="image"))
    assert await _status(access, READER, artifact) == "readable"
    assert await _status(access, OUTSIDER, artifact) == "denied"


async def test_a_generated_image_without_provenance_stays_hidden() -> None:
    graph, blobs, access = _world({"reader": {"rec-R"}})
    artifact = await _generated(_state(graph, blobs, calls=[SEARCH], shown=("rec-R",)))
    assert await _status(access, READER, artifact) == "unresolved"


# ---- legacy code toolsets ----


async def _coding_output(state: dict[str, Any], tmp_path: Path) -> str:
    out = tmp_path / "chart.png"
    out.write_bytes(b"chart")
    result = ExecutionResult(
        success=True, exit_code=0,
        artifacts=[ArtifactOutput(file_name="chart.png", file_path=str(out), mime_type="image/png", size_bytes=5)],
    )
    captured = _Captured()
    # The sandbox-root check reads only under the executors' own roots (app/sandbox/roots.py), which this test does not use.
    with (
        patch.object(coding_module, "register_task", captured),
        patch("app.sandbox.artifact_upload._read_file_bytes", lambda path, *a, **k: Path(path).read_bytes()),
    ):
        CodingSandbox(state)._schedule_artifact_upload(result)  # type: ignore[arg-type]
        (uploaded,) = await captured.results()
    (entry,) = uploaded["artifacts"]
    return entry["recordId"]


async def test_a_coding_sandbox_file_is_shown_to_readers_of_what_the_request_read_only(tmp_path: Path) -> None:
    graph, blobs, access = _world({"reader": {"rec-R"}})
    artifact = await _coding_output(_state(graph, blobs, calls=[SEARCH], shown=("rec-R",)), tmp_path)
    assert await _status(access, READER, artifact) == "readable"
    assert await _status(access, OUTSIDER, artifact) == "denied"


async def test_a_coding_sandbox_file_after_a_connector_action_stays_hidden(tmp_path: Path) -> None:
    graph, blobs, access = _world({"reader": {"rec-R"}})
    artifact = await _coding_output(_state(graph, blobs, calls=[SEARCH, CONNECTOR], shown=("rec-R",)), tmp_path)
    assert await _status(access, READER, artifact) == "unresolved"


@pytest.mark.parametrize(("with_provenance", "expected"), [(True, "readable"), (False, "unresolved")])
async def test_a_sqlite_export_follows_its_provenance(with_provenance: bool, expected: str) -> None:
    graph, blobs, access = _world({"reader": {"rec-R"}})
    state = _state(graph, blobs, calls=[SEARCH], shown=("rec-R",))
    result = await save_query_result_csv(
        blob_store=blobs, graph_provider=graph, org_id=ORG, user_id="owner", conversation_id="conv-1",
        columns=["a"], rows=[(1,)], file_name="sqlite_result.csv", source_tool="database_sandbox.sqlite",
        provenance=request_provenance(state, task_id="sqlite") if with_provenance else None,
    )
    assert result is not None
    (entry,) = result["artifacts"]
    assert await _status(access, READER, entry["recordId"]) == expected

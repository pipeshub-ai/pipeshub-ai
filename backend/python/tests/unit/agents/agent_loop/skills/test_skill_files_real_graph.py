"""Skill files in blob storage on a real Neo4j and a real ArangoDB: the graph side of the move and of the shapes.

The unit tests run the store on an in-memory fake whose upsert replaces and whose field writes merge. Here the
production providers (``Neo4jProvider``, ``ArangoHTTPProvider``, in containers of this module's own, label
``pxh.skillfiles``) check what the fake can only imitate: the file columns the schemas accept (empty arrays, sizes as
numbers, the owner columns of a version), the field-level move that removes the legacy ``resources`` map and binds to
a token, a field bound absent, the ``return_fields`` projection the erasure lists versions with, and an upsert of a
version id that already holds a moved document (both merge). File contents stay in the in-memory
blob store (`tests/conftest.py::skill_blobs`).
"""

from __future__ import annotations

import contextlib
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.agent_loop.skills.graph_store import (
    GraphSkillStore,
    SkillVisibility,
    erase_skill_author,
)
from tests.support.skill_stores import delete_keeping_history

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from tests.support.skill_blobs import InMemorySkillResourceBlobs

pytestmark = [pytest.mark.docker, pytest.mark.timeout(600, method="thread")]

REQUIRE_DOCKER_ENV = "PXH_REQUIRE_DOCKER"
SUFFIX = uuid.uuid4().hex[:8]
LABELS = {"pipeshub.harness.owner": "x-lead", "pipeshub.agent": "skillfiles", "pxh.skillfiles": SUFFIX}
_SKILLS = "agentSkills"
_VERSIONS = "agentSkillVersions"
_NAME = "deploy-service"
_SKILL_MD = """---
name: deploy-service
description: Use when deploying a service to the cluster
---

Step 1. Build the image.
Step 2. Push it.
"""
_EDITED = _SKILL_MD.replace("Push it.", "Push it hard.")
_BINARY = b"PK\x03\x04" + bytes(range(256))
_BLOB_COLUMNS = ("resourceDocIds", "resourceSizes", "resourceSha256", "resourceContentTypes")


def _image_or_skip(image: str) -> None:
    """Skips without a daemon or the image; with PXH_REQUIRE_DOCKER set, pulls the image or fails."""
    try:
        import docker

        client = docker.from_env()
        client.ping()
    except Exception as exc:
        if os.environ.get(REQUIRE_DOCKER_ENV, "").strip().lower() in {"1", "true", "yes"}:
            pytest.fail(f"{REQUIRE_DOCKER_ENV} is set, but no Docker daemon answers: {type(exc).__name__}")
        pytest.skip(f"docker daemon unreachable: {type(exc).__name__}")
    try:
        client.images.get(image)
    except Exception:
        if os.environ.get(REQUIRE_DOCKER_ENV, "").strip().lower() not in {"1", "true", "yes"}:
            pytest.skip(f"image {image!r} not present")
        client.images.pull(image)
    finally:
        client.close()


@pytest.fixture(scope="module", params=["neo4j", "arango"])
def graph_server(request: pytest.FixtureRequest) -> Iterator[tuple[str, Any]]:
    if request.param == "neo4j":
        from tests.unit.harness.engines.matrix import graph as neo4j

        _image_or_skip(neo4j.NEO4J_IMAGE)
        server = neo4j.start_neo4j(SUFFIX, name="pxh-skillfiles-neo4j", labels=LABELS)
        try:
            yield "neo4j", server
        finally:
            neo4j.stop_neo4j(server)
    else:
        from tests.unit.harness.engines.matrix import arango

        _image_or_skip(arango.ARANGO_IMAGE)
        server = arango.start_arango(SUFFIX, name="pxh-skillfiles-arango", labels=LABELS)
        try:
            yield "arango", server
        finally:
            arango.stop_arango(server)


@pytest.fixture
async def graph(graph_server: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    kind, server = graph_server
    logger = logging.getLogger("skillfiles.graph")
    if kind == "neo4j":
        from tests.unit.harness.engines.matrix import graph as neo4j

        provider = await neo4j.connect(server, logger, None)
        try:
            yield provider
        finally:
            with contextlib.suppress(Exception):
                await provider.client.disconnect()
    else:
        from tests.unit.harness.engines.matrix import arango

        provider = await arango.connect(server, logger)
        try:
            yield provider
        finally:
            await arango.disconnect(provider)


async def _org(graph: Any) -> str:  # noqa: ANN401
    """Each test its own org: the containers are shared by the module's tests. Its document exists, as every org's does: a grant
    on a skill is refused without one."""
    org = uuid.uuid4().hex[:24]
    await graph.batch_upsert_nodes([{"id": org, "name": f"Org {org}", "accountType": "enterprise", "isActive": True}], "organizations")
    return org


async def _relegacy(graph: Any, collection: str, key: str, files: dict[str, str], *, nested_map: bool) -> dict:  # noqa: ANN401
    """Rewrites a document as a writer from before blob storage left it: files inline, no blob columns, and the
    nested ``resources`` map of the first documents too when ``nested_map``."""
    doc = await graph.get_document(key, collection)
    assert doc is not None
    legacy = {k: v for k, v in doc.items() if k not in {"_key", "_id", "_rev", *_BLOB_COLUMNS}}
    legacy["id"] = key
    legacy["resourcePaths"] = sorted(files)
    legacy["resourceContents"] = [files[p] for p in sorted(files)]
    if nested_map:
        legacy["resources"] = dict(files)
    await graph.delete_nodes([key], collection)
    await graph.batch_upsert_nodes([legacy], collection)
    return legacy


async def _only_version(graph: Any, org: str) -> dict:  # noqa: ANN401
    (version,) = await graph.get_nodes_by_filters(_VERSIONS, {"orgId": org, "name": _NAME})
    return version


class TestTheMove:
    async def test_a_skill_and_its_version_move_field_by_field_and_lose_the_legacy_map(
        self, graph: Any, skill_blobs: InMemorySkillResourceBlobs,  # noqa: ANN401
    ) -> None:
        org = await _org(graph)
        store = GraphSkillStore(graph, org, "user-1")
        await store.create_skill(_NAME, _SKILL_MD)
        await store.update_skill(_NAME, _EDITED)
        key = f"{org}_{_NAME}"
        version_key = (await _only_version(graph, org)).get("id") or (await _only_version(graph, org))["_key"]
        await _relegacy(graph, _SKILLS, key, {"scripts/run.py": "run"}, nested_map=True)
        await _relegacy(graph, _VERSIONS, version_key, {"scripts/run.py": "run"}, nested_map=True)
        # A field another writer set, which the move must leave alone.
        assert await graph.update_node(key, _SKILLS, {"authorFormer": True, "changeNote": "kept"})
        before = await graph.get_document(key, _SKILLS)
        assert before is not None and before["resources"] == {"scripts/run.py": "run"}  # decoded on read

        mover = GraphSkillStore(graph, org, "migration", visibility=SkillVisibility.everyone())
        assert await mover.move_inline_files(_NAME) == (2, 0, 0)
        assert skill_blobs.puts == 1

        doc = await graph.get_document(key, _SKILLS)
        assert doc is not None
        assert "resources" not in doc  # removed, not left null
        assert doc["resourceContents"] == [] and doc["resourcePaths"] == ["scripts/run.py"]
        assert isinstance(doc["resourceSizes"][0], int) and len(doc["resourceDocIds"]) == 1
        assert (doc["authorFormer"], doc["changeNote"], doc["createdBy"]) == (True, "kept", "user-1")
        assert int(doc["updatedAtTimestamp"]) > int(before["updatedAtTimestamp"])
        version = await _only_version(graph, org)
        assert "resources" not in version and version["resourceContents"] == []
        assert version["resourceDocIds"] == doc["resourceDocIds"]  # one file, stored once
        assert await store.get_resources(_NAME) == {"scripts/run.py": "run"}
        files = await store.content_files(_NAME, "1.0.0")
        assert files is not None and files["scripts/run.py"] == "run"
        assert await mover.move_inline_files(_NAME) == (0, 0, 0)

    async def test_a_stale_binding_writes_nothing_and_a_field_bound_absent_matches_only_while_absent(
        self, graph: Any, skill_blobs: InMemorySkillResourceBlobs,  # noqa: ANN401
    ) -> None:
        org = await _org(graph)
        await GraphSkillStore(graph, org, "user-1").create_skill(_NAME, _SKILL_MD)
        key = f"{org}_{_NAME}"
        doc = await graph.get_document(key, _SKILLS)
        assert doc is not None
        token = doc["updatedAtTimestamp"]

        assert not await graph.update_node_fields_if_match(
            key, _SKILLS, {"resourceContents": ["x"]}, {"updatedAtTimestamp": token - 1},
        )
        assert (await graph.get_document(key, _SKILLS))["resourceContents"] == []
        # `displayName` is unset on this skill: bound as absent (None), the write lands, and then no longer matches.
        assert await graph.update_node_fields_if_match(
            key, _SKILLS, {"changeNote": "first"}, {"displayName": None, "updatedAtTimestamp": token},
        )
        assert await graph.update_node(key, _SKILLS, {"displayName": "Deploy"})
        assert not await graph.update_node_fields_if_match(
            key, _SKILLS, {"changeNote": "second"}, {"displayName": None, "updatedAtTimestamp": token},
        )
        assert (await graph.get_document(key, _SKILLS))["changeNote"] == "first"


class TestTheColumns:
    async def test_every_backend_keeps_the_file_columns_as_written(
        self, graph: Any, skill_blobs: InMemorySkillResourceBlobs,  # noqa: ANN401
    ) -> None:
        org = await _org(graph)
        store = GraphSkillStore(graph, org, "user-1")
        await store.create_skill("empty", _SKILL_MD.replace(_NAME, "empty"))
        await store.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "n", "assets/deck.pptx": _BINARY})
        assert await graph.update_node(f"{org}_{_NAME}", _SKILLS, {"sourceSessionIds": ["conv-1"]})

        empty = await graph.get_document(f"{org}_empty", _SKILLS)
        assert empty is not None
        # Present and empty, not missing: a skill without files reads as one written since blob storage.
        assert all(empty[c] == [] for c in ("resourcePaths", *_BLOB_COLUMNS, "resourceContents"))
        assert await store.get_resources("empty") == {}

        await store.update_skill(_NAME, _EDITED, resources={"notes.md": "m", "assets/deck.pptx": _BINARY})
        await delete_keeping_history(store, _NAME)  # the versions as a delete leaves them before its cleanup
        assert skill_blobs.puts == 3  # the deck once
        versions = sorted(
            await graph.get_nodes_by_filters(_VERSIONS, {"orgId": org, "name": _NAME}), key=lambda v: v["version"],
        )
        assert [v["version"] for v in versions] == ["1.0.0", "1.0.1"]
        for version in versions:
            assert version["resourcePaths"] == ["assets/deck.pptx", "notes.md"]
            assert [type(s) for s in version["resourceSizes"]] == [int, int]
            assert version["resourceContents"] == []
            assert (version["createdBy"], version["sourceSessionIds"]) == ("user-1", ["conv-1"])
        files = await store.content_files(_NAME, "1.0.1")
        assert files is not None and files["assets/deck.pptx"] == _BINARY and files["notes.md"] == "m"

    async def test_the_projection_names_the_key_and_leaves_absent_fields_none(
        self, graph: Any, skill_blobs: InMemorySkillResourceBlobs,  # noqa: ANN401
    ) -> None:
        from app.agents.agent_loop.skills.graph_store import _VERSION_OWNER_FIELDS

        org = await _org(graph)
        store = GraphSkillStore(graph, org, "user-1")
        await store.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "n"})
        await store.update_skill(_NAME, _EDITED)
        full = await _only_version(graph, org)

        (row,) = await graph.get_nodes_by_filters(_VERSIONS, {"orgId": org}, return_fields=_VERSION_OWNER_FIELDS)
        assert set(row) == set(_VERSION_OWNER_FIELDS)
        assert row["_key"] == (full.get("id") or full["_key"])
        assert (row["name"], row["createdBy"], row["scope"], row["sourceSessionIds"]) == (_NAME, "user-1", "personal", None)
        assert row["generation"] == full["generation"]
        names = await graph.get_nodes_by_filters(_SKILLS, {"orgId": org}, return_fields=["name"])
        assert names == [{"name": _NAME}]


class TestUpsertOverAMovedVersion:
    async def test_an_old_writers_snapshot_under_a_moved_versions_id_reads_inline_and_is_moved_again(
        self, graph: Any, skill_blobs: InMemorySkillResourceBlobs,  # noqa: ANN401
    ) -> None:
        org = await _org(graph)
        store = GraphSkillStore(graph, org, "user-1")
        await store.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "moved"})
        await store.update_skill(_NAME, _EDITED)
        moved = await _only_version(graph, org)
        stale = {
            k: v for k, v in moved.items() if k not in {"_key", "_id", "_rev", *_BLOB_COLUMNS, "resourceContents"}
        }
        stale.update({"id": moved.get("id") or moved["_key"], "resourcePaths": ["notes.md"], "resourceContents": ["inline"]})

        await graph.batch_upsert_nodes([stale], _VERSIONS)
        version = await _only_version(graph, org)
        # Every backend merges an upsert into the stored document (Arango's `overwriteMode=update`), so the version
        # holds both shapes.
        assert version["resourceDocIds"] == moved["resourceDocIds"]
        files = await store.content_files(_NAME, "1.0.0")
        assert files is not None and files["notes.md"] == "inline"  # the inline files were written last

        mover = GraphSkillStore(graph, org, "migration", visibility=SkillVisibility.everyone())
        assert await mover.move_inline_files(_NAME) == (1, 0, 0)
        version = await _only_version(graph, org)
        assert version["resourceContents"] == [] and len(version["resourceDocIds"]) == 1
        files = await store.content_files(_NAME, "1.0.0")
        assert files is not None and files["notes.md"] == "inline"


class TestErasure:
    async def test_a_name_deleted_and_created_again_is_erased_by_creation(
        self, graph: Any, skill_blobs: InMemorySkillResourceBlobs,  # noqa: ANN401
    ) -> None:
        import asyncio

        org = await _org(graph)
        first = GraphSkillStore(graph, org, "user-1")
        await first.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "user 1"})
        await first.update_skill(_NAME, _EDITED)
        await delete_keeping_history(first, _NAME)
        await asyncio.sleep(0.005)
        second = GraphSkillStore(graph, org, "user-2")
        await second.create_skill(_NAME, _SKILL_MD, resources={"notes.md": "user 2"})

        assert await erase_skill_author(graph, org, ["user-1"]) == (0, 0)  # a deleted skill's history is not counted
        assert await graph.get_nodes_by_filters(_VERSIONS, {"orgId": org}) == []
        assert await second.get_resources(_NAME) == {"notes.md": "user 2"}
        assert len(skill_blobs.documents) == 1

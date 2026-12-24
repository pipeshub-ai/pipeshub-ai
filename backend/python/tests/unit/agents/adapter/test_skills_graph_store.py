"""`GraphSkillStore`/`GraphUsageTracker` (Phase 2 adapter layer) — revision
round-trip via `SkillHistoryReader`, org isolation (the tenant boundary
every read/write claims to enforce), and `SkillCandidateStore` delegation
through a real `SkillManager` (mirrors how `manager.py` picks up the extra
surface via `isinstance` — see `manager.py`'s `_history`/`_candidate_store`
docstrings).

Uses a minimal in-memory `FakeGraphProvider` implementing only the
`IGraphDBProvider` surface `GraphSkillStore`/`GraphUsageTracker` actually
call (`get_document`, `get_nodes_by_filters`, `batch_upsert_nodes`,
`create_node_if_absent`, `update_node`, `update_node_if_match`, `update_node_fields_if_match`,
`delete_node_if_match`, `delete_nodes`, `delete_nodes_and_edges`,
`batch_create_edges`, `delete_edges_from`) — not the full interface.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import SkillCandidate, SkillStatus
from app.agent_loop_lib.modules.providers.skills.evaluator import RubricSkillEvaluator
from app.agent_loop_lib.modules.providers.skills.governor import AutoApproveGovernor
from app.agent_loop_lib.modules.providers.skills.manager import (
    SkillManager,
    SkillManagerConfig,
)
from app.agent_loop_lib.modules.providers.skills.validator import (
    SkillFormatError,
    SkillValidator,
)
from app.agents.agent_loop.skills.audit_governor import AuditGovernor
from app.agents.agent_loop.skills.graph_store import GraphSkillStore, SkillVisibility
from app.agents.agent_loop.skills.graph_tracker import GraphUsageTracker

_NEO4J_PRIMITIVES = (str, int, float, bool)


def _assert_neo4j_safe(doc: dict[str, Any], context: str) -> None:
    """Neo4j node properties may only be primitives or arrays of primitives
    — a nested dict (or a dict/None inside a list) throws
    `Neo.ClientError.Statement.TypeError` at runtime. Enforced here on every
    write the fakes see, so no store field can regress to a map shape."""
    for key, value in doc.items():
        if value is None or isinstance(value, _NEO4J_PRIMITIVES):
            continue
        assert isinstance(value, list), f"{context}: property {key!r} is {type(value).__name__}, not primitive/array"
        for item in value:
            assert isinstance(item, _NEO4J_PRIMITIVES), (
                f"{context}: array property {key!r} contains {type(item).__name__} "
                f"— Neo4j arrays must hold primitives only (no maps, no nulls)"
            )


def _holds(doc: dict[str, Any], expected: dict[str, Any]) -> bool:
    """The providers' expectation rule: every field equals its value; `None` means absent."""
    return all(doc.get(field) is None if value is None else doc.get(field) == value for field, value in expected.items())


def _edge_ends(edge: dict[str, Any]) -> set[str]:
    """The bare node keys an edge touches, in either shape the stores write."""
    ends = {str(edge.get("from_id") or ""), str(edge.get("to_id") or "")}
    ends |= {str(edge.get(f) or "").split("/", 1)[-1] for f in ("_from", "_to")}
    ends.discard("")
    return ends


class FakeGraphProvider:
    """In-memory stand-in for `IGraphDBProvider` — only the methods this
    adapter layer's stores actually use."""

    def __init__(self) -> None:
        self._collections: dict[str, dict[str, dict[str, Any]]] = {}
        self._edges: dict[str, list[dict[str, Any]]] = {}
        # (user key, org) -> [{"teamId", "role"}], as `get_user_team_roles` answers.
        self.team_roles: dict[tuple[str, str], list[dict[str, str]]] = {}

    def _col(self, name: str) -> dict[str, dict[str, Any]]:
        return self._collections.setdefault(name, {})

    async def get_user_team_roles(self, user_key: str, org_id: str) -> list[dict[str, str]]:
        return list(self.team_roles.get((user_key, org_id), []))

    async def get_document(
        self, document_key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False
    ) -> dict | None:
        doc = self._col(collection).get(document_key)
        return dict(doc) if doc is not None else None

    async def get_nodes_by_filters(
        self, collection: str, filters: dict[str, Any],
        return_fields: list[str] | None = None, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        docs = [
            dict(doc) for doc in self._col(collection).values()
            if all(doc.get(k) == v for k, v in filters.items())
        ]
        if not return_fields:
            return docs
        # As the providers project: the named fields only, `_key` the node's id, an absent field None.
        return [{f: doc.get("id" if f == "_key" else f) for f in return_fields} for doc in docs]

    async def get_nodes_by_field_in(
        self, collection: str, field_name: str, field_values: list[Any],
        return_fields: list[str] | None = None, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        by = "id" if field_name == "_key" else field_name
        docs = [dict(doc) for doc in self._col(collection).values() if doc.get(by) in field_values]
        return [{f: doc.get("id" if f == "_key" else f) for f in return_fields} for doc in docs] if return_fields else docs

    async def batch_upsert_nodes(self, nodes: list[dict[str, Any]], collection: str, transaction: str | None = None) -> bool:
        col = self._col(collection)
        for node in nodes:
            _assert_neo4j_safe(node, f"batch_upsert_nodes({collection})")
            key = str(node.get("id") or node.get("_key"))
            col[key] = dict(node)
        return True

    async def create_node_if_absent(
        self, key: str, collection: str, node: dict[str, Any], transaction: str | None = None,
    ) -> bool:
        _assert_neo4j_safe(node, f"create_node_if_absent({collection})")
        col = self._col(collection)
        if key in col:
            return False
        col[key] = {**node, "id": key}
        return True

    async def update_node(self, key: str, collection: str, node_updates: dict[str, Any], transaction: str | None = None) -> bool:
        _assert_neo4j_safe(node_updates, f"update_node({collection})")
        col = self._col(collection)
        if key not in col:
            return False
        col[key].update(node_updates)
        return True

    async def update_node_if_match(
        self,
        key: str,
        collection: str,
        node: dict[str, Any],
        match_field: str,
        match_value: object,
        transaction: str | None = None,
        *,
        expected: dict[str, Any] | None = None,
    ) -> bool:
        _assert_neo4j_safe(node, f"update_node_if_match({collection})")
        col = self._col(collection)
        existing = col.get(key)
        if existing is None or existing.get(match_field) != match_value or not _holds(existing, expected or {}):
            return False
        col[key] = dict(node)
        return True

    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict[str, Any], expected: dict[str, Any],
        transaction: str | None = None, *, clock_at_most: float | None = None, unset: tuple[str, ...] = (),
    ) -> bool:
        assert expected, "update_node_fields_if_match needs an expectation"
        _assert_neo4j_safe(updates, f"update_node_fields_if_match({collection})")
        existing = self._col(collection).get(key)
        if existing is None or not _holds(existing, expected):
            return False
        existing.update(updates)
        for field in unset:
            existing.pop(field, None)
        return True

    async def delete_node_if_match(
        self, key: str, collection: str, expected: dict[str, Any],
        graph_name: str = "knowledgeGraph", transaction: str | None = None,
    ) -> bool:
        assert expected, "delete_node_if_match needs an expectation"
        col = self._col(collection)
        existing = col.get(key)
        if existing is None or not _holds(existing, expected):
            return False
        del col[key]
        for name, edges in self._edges.items():
            self._edges[name] = [e for e in edges if key not in _edge_ends(e)]
        return True

    async def delete_nodes(self, keys: list[str], collection: str, transaction: str | None = None) -> bool:
        col = self._col(collection)
        for key in keys:
            col.pop(str(key), None)
        return True

    async def delete_nodes_and_edges(
        self, keys: list[str], collection: str, graph_name: str = "knowledgeGraph", transaction: str | None = None,
    ) -> None:
        await self.delete_nodes(keys, collection)

    async def batch_create_edges(self, edges: list[dict[str, Any]], collection: str, transaction: str | None = None) -> bool:
        self._edges.setdefault(collection, []).extend(dict(e) for e in edges)
        return True

    async def delete_edges_from(self, from_id: str, from_collection: str, collection: str, transaction: str | None = None) -> int:
        edges = self._edges.setdefault(collection, [])
        before = len(edges)
        self._edges[collection] = [e for e in edges if e.get("from_id") != from_id]
        return before - len(self._edges[collection])

    async def get_edges_to_node(
        self, node_id: str, edge_collection: str, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        target_key = str(node_id).split("/", 1)[-1]
        matches: list[dict[str, Any]] = []
        for edge in self._edges.get(edge_collection, []):
            to_id = str(edge.get("to_id") or "")
            to_arango = str(edge.get("_to") or "")
            candidates = {to_id, to_arango, to_id.split("/", 1)[-1], to_arango.split("/", 1)[-1]}
            candidates.discard("")
            if node_id in candidates or target_key in candidates:
                matches.append(dict(edge))
        return matches

    async def get_edges_from_node(
        self, node_id: str, edge_collection: str, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        source_key = str(node_id).split("/", 1)[-1]
        return [
            dict(edge) for edge in self._edges.get(edge_collection, [])
            if str(edge.get("from_id") or edge.get("_from") or "").split("/", 1)[-1] == source_key
        ]

    async def get_edge(
        self, from_id: str, from_collection: str, to_id: str, to_collection: str, collection: str,
        transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> dict[str, Any] | None:
        for edge in self._edges.get(collection, []):
            source = str(edge.get("from_id") or edge.get("_from") or "").split("/", 1)[-1]
            target = str(edge.get("to_id") or edge.get("_to") or "").split("/", 1)[-1]
            if (source, target) == (from_id, to_id):
                return dict(edge)
        return None

    def add_agent(self, agent_id: str, name: str, *, owner: str | None = None, org: str | None = None) -> None:
        """An agent, with the grants the agent routes write: OWNER to `owner`, and to the org when shared with it."""
        self._col("agentInstances")[agent_id] = {"id": agent_id, "name": name, "isDeleted": False}
        if owner is not None:
            self._edges.setdefault("permission", []).append({
                "from_id": owner, "from_collection": "users", "to_id": agent_id,
                "to_collection": "agentInstances", "type": "USER", "role": "OWNER",
            })
        if org is not None:
            self._edges.setdefault("permission", []).append({
                "from_id": org, "from_collection": "organizations", "to_id": agent_id,
                "to_collection": "agentInstances", "type": "ORG", "role": "READER",
            })

    async def check_agent_permission(self, agent_id: str, user_id: str, org_id: str) -> dict | None:
        """A USER grant to the user, else an ORG grant to the org; None for a deleted agent."""
        agent = self._col("agentInstances").get(agent_id)
        if agent is None or agent.get("isDeleted"):
            return None
        for kind, who, coll in (("USER", user_id, "users"), ("ORG", org_id, "organizations")):
            for edge in self._edges.get("permission", []):
                frm = edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id')}"
                to = edge.get("_to") or f"{edge.get('to_collection')}/{edge.get('to_id')}"
                if edge.get("type") == kind and frm == f"{coll}/{who}" and to == f"agentInstances/{agent_id}":
                    return {"access_type": "INDIVIDUAL" if kind == "USER" else "ORG", "user_role": edge.get("role"), "can_view": True}
        return None

    async def batch_delete_edges(
        self, edges: list[dict[str, Any]], collection: str, transaction: str | None = None,
    ) -> int:
        existing = self._edges.setdefault(collection, [])
        to_remove = {
            (str(e.get("from_id") or ""), str(e.get("to_id") or ""))
            for e in edges
        }
        kept: list[dict[str, Any]] = []
        deleted = 0
        for edge in existing:
            key = (str(edge.get("from_id") or ""), str(edge.get("to_id") or ""))
            if key in to_remove:
                deleted += 1
                continue
            kept.append(edge)
        self._edges[collection] = kept
        return deleted


_SKILL_MD = """---
name: deploy-service
description: Use when deploying a service to the cluster
---

Step 1. Build the image.
Step 2. Push it.
"""


def _store(graph: FakeGraphProvider, org_id: str = "org-1", user_id: str = "user-1") -> GraphSkillStore:
    return GraphSkillStore(graph, org_id, user_id)


class TestRevisionRoundTrip:
    async def test_create_update_list_versions_get_version_rollback(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)

        created = await store.create_skill("deploy-service", _SKILL_MD)
        assert created.version == "1.0.0"
        saved = await store.get_skill("deploy-service")
        assert saved is not None

        updated_md = _SKILL_MD.replace("Step 2. Push it.", "Step 2. Push it.\nStep 3. Verify health.")
        updated = await store.update_skill("deploy-service", updated_md)
        assert updated.version == "1.0.1"

        versions = await store.list_versions("deploy-service")
        assert len(versions) == 1
        assert versions[0].version == "1.0.0"
        # Dated by its own save, not by the save that replaced it.
        assert versions[0].created_at == saved.metadata.updated_at
        assert versions[0].created_at != updated.updated_at

        archived_skill = await store.get_version("deploy-service", "1.0.0")
        assert archived_skill is not None
        assert "Verify health" not in archived_skill.body

        current = await store.get_skill("deploy-service")
        assert "Verify health" in current.body

        rolled_back = await store.rollback("deploy-service", "1.0.0")
        # Rollback creates a NEW revision rather than reusing the archived
        # version number — history stays monotonic.
        assert rolled_back.version == "1.0.2"
        restored = await store.get_skill("deploy-service")
        assert "Verify health" not in restored.body

        versions_after_rollback = await store.list_versions("deploy-service")
        assert {v.version for v in versions_after_rollback} == {"1.0.0", "1.0.1"}

    async def test_delete_takes_the_versions_and_a_new_skill_of_the_name_starts_clean(self) -> None:
        """The org's archive of the skill goes with it; another org's skill of the name keeps its own."""
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it twice."))
        other = _store(graph, org_id="org-2")
        await other.create_skill("deploy-service", _SKILL_MD)
        await other.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it twice."))

        assert await store.delete_skill("deploy-service")

        assert not [v for v in graph._col("agentSkillVersions").values() if v.get("orgId") == "org-1"]
        assert len(await other.list_versions("deploy-service")) == 1
        await store.create_skill("deploy-service", _SKILL_MD)
        assert await store.list_versions("deploy-service") == []

    async def test_snapshot_ids_dont_collide_within_the_same_millisecond(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression test for a real bug: `_snapshot_revision` used to key
        the archived-version doc's `id` on `(skill_key, now)` where `now` is
        an epoch-millisecond timestamp. Two snapshots landing in the same
        millisecond (trivial under a fast test, and not impossible under
        rapid successive edits in production) collided and the second
        `batch_upsert_nodes` call silently overwrote the first snapshot,
        losing a whole revision from history. Freezing `get_epoch_timestamp_in_ms`
        to a constant reproduces the collision deterministically; the fix
        keys the doc `id` on `(skill_key, version)` instead, which is safe
        because versions are monotonically bumped and never reused."""
        import app.agents.agent_loop.skills.graph_store as graph_store_module

        monkeypatch.setattr(graph_store_module, "get_epoch_timestamp_in_ms", lambda: 1_000_000)

        graph = FakeGraphProvider()
        store = _store(graph)

        await store.create_skill("deploy-service", _SKILL_MD)
        updated_md = _SKILL_MD.replace("Step 2. Push it.", "Step 2. Push it.\nStep 3. Verify health.")
        await store.update_skill("deploy-service", updated_md)
        await store.rollback("deploy-service", "1.0.0")

        versions = await store.list_versions("deploy-service")
        assert {v.version for v in versions} == {"1.0.0", "1.0.1"}

    async def test_rollback_unknown_version_raises(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)

        try:
            await store.rollback("deploy-service", "9.9.9")
        except RegistryError:
            pass
        else:
            raise AssertionError("expected RegistryError for unknown version")

    async def test_update_preserves_usage_counters(self) -> None:
        """Regression test: `update_skill`'s full-document overwrite must
        carry forward `GraphUsageTracker`'s counters (see `_extract_usage`
        in graph_store.py) — a naive overwrite would silently reset them."""
        graph = FakeGraphProvider()
        store = _store(graph)
        tracker = GraphUsageTracker(graph, "org-1", "user-1", visible=lambda _doc: True)

        await store.create_skill("deploy-service", _SKILL_MD)
        await tracker.record_activation("deploy-service", "session-1")
        await tracker.record_activation("deploy-service", "session-1")
        await tracker.record_outcome("deploy-service", "session-1", success=True)

        await store.update_skill("deploy-service", _SKILL_MD.replace("Build the image.", "Build the image (v2)."))

        experience = await tracker.get_experience("deploy-service")
        assert experience.total_activations == 2
        assert experience.successful_outcomes == 1


class TestNeo4jSafeEncoding:
    """The regression behind these: `resources` as a nested {path: content}
    map and `auditLog` as an array of objects both work on Arango but throw
    `Neo.ClientError.Statement.TypeError` on Neo4j (properties must be
    primitives or arrays thereof). `FakeGraphProvider` now asserts
    primitive-shape on every write, so simply exercising the paths below
    proves the encoding — these tests additionally prove the round-trip
    reads back correctly."""

    async def test_resource_write_read_remove_round_trip(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)

        assert await store.write_resource("deploy-service", "scripts/run.py", "print('hi')") is True
        assert await store.write_resource("deploy-service", "references/notes.md", "# notes") is True

        assert await store.get_resource("deploy-service", "scripts/run.py") == "print('hi')"
        skill = await store.get_skill("deploy-service")
        assert skill.resources == {"references": ["references/notes.md"], "scripts": ["scripts/run.py"]}

        assert await store.remove_resource("deploy-service", "scripts/run.py") is True
        assert await store.get_resource("deploy-service", "scripts/run.py") is None
        assert await store.get_resource("deploy-service", "references/notes.md") == "# notes"

    async def test_resources_survive_update_and_rollback(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        await store.write_resource("deploy-service", "scripts/run.py", "print('hi')")

        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it hard."))
        assert await store.get_resource("deploy-service", "scripts/run.py") == "print('hi')"

        await store.rollback("deploy-service", "1.0.1")
        # Writing the file saved version 1.0.1 (a file change is a version), so rolling back to it restores the
        # file along with the content; 1.0.0 had no file.
        assert await store.get_resource("deploy-service", "scripts/run.py") == "print('hi')"

    async def test_legacy_nested_resources_map_still_readable(self) -> None:
        """Docs written before the parallel-array encoding carry a real
        nested `resources` map (valid on Arango) — reads must fall back to
        it, and the next write migrates to the primitive shape."""
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        # Simulate a legacy doc: inject the old map shape directly.
        doc = graph._col("agentSkills")["org-1_deploy-service"]
        for field in ("resourcePaths", "resourceDocIds", "resourceSizes", "resourceSha256", "resourceContentTypes",
                      "resourceContents"):
            doc.pop(field)
        doc["resources"] = {"scripts/old.py": "legacy content"}

        assert await store.get_resource("deploy-service", "scripts/old.py") == "legacy content"

        # A write re-encodes everything (legacy entry included) as arrays.
        await store.write_resource("deploy-service", "scripts/new.py", "new content")
        migrated = graph._col("agentSkills")["org-1_deploy-service"]
        assert migrated["resourcePaths"] == ["scripts/new.py", "scripts/old.py"]
        assert await store.get_resource("deploy-service", "scripts/old.py") == "legacy content"

    async def test_removed_resources_do_not_come_back_from_a_stale_legacy_map(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        doc = graph._col("agentSkills")["org-1_deploy-service"]
        doc["resourcePaths"], doc["resourceContents"] = [], []
        doc["resources"] = {"scripts/old.py": "legacy content"}

        assert await store.get_resource("deploy-service", "scripts/old.py") is None

    async def test_write_resource_with_a_traversal_path_raises_and_writes_nothing(self) -> None:
        """`SkillValidator.validate_resource_path` is called before the doc
        is touched — a traversal path must never reach `_upload_staged_files`
        at sandbox-upload time (see `bundle-path-validator` in the plan)."""
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)

        with pytest.raises(SkillFormatError):
            await store.write_resource("deploy-service", "../../etc/passwd", "malicious")

        skill = await store.get_skill("deploy-service")
        assert skill.resources == {}

    async def test_create_skill_with_resources_persists_parallel_arrays(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)

        await store.create_skill(
            "deploy-service", _SKILL_MD,
            resources={"scripts/run.py": "print('hi')", "references/notes.md": "# notes"},
        )

        assert await store.get_resource("deploy-service", "scripts/run.py") == "print('hi')"
        doc = graph._col("agentSkills")["org-1_deploy-service"]
        assert sorted(doc["resourcePaths"]) == ["references/notes.md", "scripts/run.py"]

    async def test_create_skill_rejects_a_resource_that_exceeds_the_budget(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)

        with (
            patch("app.agent_loop_lib.modules.providers.skills.validator.MAX_RESOURCE_FILE_BYTES", 1024 * 1024),
            pytest.raises(SkillFormatError),
        ):
            await store.create_skill(
                "deploy-service", _SKILL_MD,
                resources={"assets/big.bin": "x" * (3 * 1024 * 1024)},
            )

        assert await store.get_skill("deploy-service") is None

    async def test_get_resources_bulk_reads_the_full_map_in_one_document_call(self) -> None:
        """`GraphSkillStore.get_resources` overrides `SkillReader`'s N+1
        default loop — it must resolve from a single `get_document` call,
        not one per resource path (see `SkillBundleResolver`, the caller
        this exists for)."""
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill(
            "deploy-service", _SKILL_MD,
            resources={"scripts/a.py": "a", "scripts/b.py": "b", "references/c.md": "c"},
        )
        call_count = 0
        original_get_document = graph.get_document

        async def _counting_get_document(*args: Any, **kwargs: Any) -> dict | None:
            nonlocal call_count
            call_count += 1
            return await original_get_document(*args, **kwargs)

        graph.get_document = _counting_get_document  # type: ignore[method-assign]

        resources = await store.get_resources("deploy-service")

        assert resources == {"scripts/a.py": "a", "scripts/b.py": "b", "references/c.md": "c"}
        assert call_count == 1

    async def test_audit_governor_appends_parallel_arrays(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        created = await store.create_skill("deploy-service", _SKILL_MD)

        governor = AuditGovernor(AutoApproveGovernor(), graph, "org-1", "user-1")
        await governor.on_skill_created(created)
        await governor.on_skill_deprecated("deploy-service", reason="superseded")

        doc = graph._col("agentSkills")["org-1_deploy-service"]
        assert doc["auditActions"] == ["created", "deprecated"]
        assert doc["auditActorIds"] == ["user-1", "user-1"]
        # "" (not None) encodes "no reason" — Neo4j rejects nulls in arrays.
        assert doc["auditReasons"] == ["", "superseded"]
        assert len(doc["auditTimestamps"]) == 2


class TestOrgIsolation:
    async def test_second_org_cannot_see_or_load_first_orgs_skill(self) -> None:
        graph = FakeGraphProvider()
        org1_store = _store(graph, org_id="org-1")
        org2_store = _store(graph, org_id="org-2")

        await org1_store.create_skill("deploy-service", _SKILL_MD)

        assert await org1_store.exists("deploy-service") is True
        assert await org2_store.exists("deploy-service") is False
        assert await org2_store.get_skill("deploy-service") is None

        org1_names = {m.name for m in await org1_store.list_skills()}
        org2_names = {m.name for m in await org2_store.list_skills()}
        assert org1_names == {"deploy-service"}
        assert org2_names == set()

    async def test_second_org_can_create_a_same_named_skill_independently(self) -> None:
        graph = FakeGraphProvider()
        org1_store = _store(graph, org_id="org-1")
        org2_store = _store(graph, org_id="org-2")

        await org1_store.create_skill("deploy-service", _SKILL_MD)
        # Different org, same name, same underlying `agentSkills` collection
        # — the composite `{org_id}_{name}` key must keep these from
        # colliding.
        await org2_store.create_skill("deploy-service", _SKILL_MD)

        await org1_store.deprecate_skill("deploy-service", reason="superseded")
        org1_skill = await org1_store.get_skill("deploy-service")
        org2_skill = await org2_store.get_skill("deploy-service")
        assert org1_skill.metadata.status.value == "deprecated"
        assert org2_skill.metadata.status.value == "active"

    async def test_usage_tracking_is_org_scoped(self) -> None:
        graph = FakeGraphProvider()
        org1_store = _store(graph, org_id="org-1")
        org2_store = _store(graph, org_id="org-2")
        await org1_store.create_skill("deploy-service", _SKILL_MD)
        await org2_store.create_skill("deploy-service", _SKILL_MD)

        org1_tracker = GraphUsageTracker(graph, "org-1", "user-1", visible=lambda _doc: True)
        org2_tracker = GraphUsageTracker(graph, "org-2", "user-1", visible=lambda _doc: True)
        await org1_tracker.record_activation("deploy-service", "s1")

        assert (await org1_tracker.get_experience("deploy-service")).total_activations == 1
        assert (await org2_tracker.get_experience("deploy-service")).total_activations == 0


class TestCreatorScoping:
    """`SkillVisibility` must hide another user's skills from
    `list_skills`/`get_skill`/history reads while leaving builtin-sourced
    skills visible to everyone; only an explicit org-wide reader
    (`SkillVisibility.everyone()`, the builtin seeder) sees every creator."""

    async def test_an_org_wide_reader_sees_every_creator(self) -> None:
        graph = FakeGraphProvider()
        creator_store = GraphSkillStore(graph, "org-1", "user-1")
        await creator_store.create_skill("deploy-service", _SKILL_MD)

        unscoped = GraphSkillStore(graph, "org-1", "user-2", visibility=SkillVisibility.everyone())
        assert await unscoped.get_skill("deploy-service") is not None
        assert {m.name for m in await unscoped.list_skills()} == {"deploy-service"}

    async def test_unscoped_reader_cannot_write_another_creators_skill(self) -> None:
        graph = FakeGraphProvider()
        await GraphSkillStore(graph, "org-1", "author").create_skill("deploy-service", _SKILL_MD)

        colleague = GraphSkillStore(graph, "org-1", "colleague", visibility=SkillVisibility.everyone())
        assert await colleague.get_skill("deploy-service") is not None
        with pytest.raises(RegistryError):
            await colleague.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it now."))
        with pytest.raises(RegistryError):
            await colleague.delete_skill("deploy-service")

    async def test_scoped_store_hides_another_users_skill(self) -> None:
        graph = FakeGraphProvider()
        creator_store = GraphSkillStore(graph, "org-1", "user-1")
        await creator_store.create_skill("deploy-service", _SKILL_MD)

        other_users_view = GraphSkillStore(graph, "org-1", "user-2", visibility=SkillVisibility.of(["user-2"]))
        assert await other_users_view.get_skill("deploy-service") is None
        assert await other_users_view.exists("deploy-service") is False
        assert await other_users_view.list_skills() == []

        owners_view = GraphSkillStore(graph, "org-1", "user-1", visibility=SkillVisibility.of(["user-1"]))
        assert await owners_view.get_skill("deploy-service") is not None
        assert {m.name for m in await owners_view.list_skills()} == {"deploy-service"}

    async def test_builtin_skill_stays_visible_regardless_of_scope(self) -> None:
        graph = FakeGraphProvider()
        creator_store = GraphSkillStore(graph, "org-1", "system:builtin-seeder")
        await creator_store.create_skill("deploy-service", _SKILL_MD)
        doc = graph._col("agentSkills")["org-1_deploy-service"]
        doc["source"] = "builtin"
        doc["createdBy"] = "system:builtin-seeder"

        someone_elses_view = GraphSkillStore(graph, "org-1", "user-2", visibility=SkillVisibility.of(["user-2"]))
        assert await someone_elses_view.get_skill("deploy-service") is not None
        assert {m.name for m in await someone_elses_view.list_skills()} == {"deploy-service"}

    async def test_an_agents_assigned_skill_is_read_by_everyone_who_uses_the_agent(self) -> None:
        graph = FakeGraphProvider()
        creator_store = GraphSkillStore(graph, "org-1", "user-1")
        await creator_store.create_skill("deploy-service", _SKILL_MD)
        await creator_store.create_skill("release-notes", _SKILL_MD.replace("deploy-service", "release-notes"))

        users_view = GraphSkillStore(
            graph, "org-1", "user-2", visibility=SkillVisibility.of(["user-2"]), also_visible={"deploy-service"},
        )
        assert await users_view.get_skill("deploy-service") is not None
        assert await users_view.get_skill("release-notes") is None
        assert {m.name for m in await users_view.list_skills()} == {"deploy-service"}

    async def test_scoped_history_reads_hidden_for_non_owner(self) -> None:
        graph = FakeGraphProvider()
        creator_store = GraphSkillStore(graph, "org-1", "user-1")
        await creator_store.create_skill("deploy-service", _SKILL_MD)
        await creator_store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it now."))

        other_users_view = GraphSkillStore(graph, "org-1", "user-2", visibility=SkillVisibility.of(["user-2"]))
        assert await other_users_view.list_versions("deploy-service") == []
        assert await other_users_view.get_version("deploy-service", "1.0.0") is None

        owners_view = GraphSkillStore(graph, "org-1", "user-1", visibility=SkillVisibility.of(["user-1"]))
        assert len(await owners_view.list_versions("deploy-service")) == 1


class TestSkillManagerCandidateDelegation:
    """`SkillManager` delegates its candidate queue to the store when the
    store implements `SkillCandidateStore` (an `isinstance` check, not a
    config flag — see manager.py). `GraphSkillStore` does; this proves the
    delegation actually reaches the graph rather than manager.py's
    filesystem-JSON fallback."""

    def _manager(self, graph: FakeGraphProvider, org_id: str = "org-1") -> SkillManager:
        store = _store(graph, org_id=org_id)
        tracker = GraphUsageTracker(graph, org_id, "user-1", visible=lambda _doc: True)
        return SkillManager(
            store=store, index=_NullIndex(), tracker=tracker, validator=SkillValidator(),
            evaluator=RubricSkillEvaluator(),
            config=SkillManagerConfig(write_approval=True),
        )

    async def test_queue_get_and_remove_candidate_round_trip(self) -> None:
        graph = FakeGraphProvider()
        manager = self._manager(graph)
        assert manager.supports_history is True

        candidate = SkillCandidate(
            candidate_id="cand-1", name="new-skill", description="when to use it",
            body="do the thing", status="pending", created_at="2026-01-01T00:00:00+00:00",
        )
        await manager.queue_candidate(candidate)

        # Proves this landed in the graph's agentSkillCandidates collection,
        # not manager.py's `_meta/candidates/` filesystem fallback.
        assert "cand-1" in graph._col("agentSkillCandidates")

        pending = await manager.get_pending_candidates()
        assert [c.candidate_id for c in pending] == ["cand-1"]

        await manager.reject_candidate("cand-1")
        assert await manager.get_pending_candidates() == []

    async def test_candidates_are_org_scoped(self) -> None:
        graph = FakeGraphProvider()
        org1_manager = self._manager(graph, org_id="org-1")
        org2_manager = self._manager(graph, org_id="org-2")

        await org1_manager.queue_candidate(SkillCandidate(
            candidate_id="cand-1", name="new-skill", description="d", body="b", status="pending",
            created_at="2026-01-01T00:00:00+00:00",
        ))

        assert len(await org1_manager.get_pending_candidates()) == 1
        assert len(await org2_manager.get_pending_candidates()) == 0

    async def test_another_orgs_candidate_cannot_be_rejected_or_removed(self) -> None:
        """The id comes from the request path, so an id of another org answers as a missing id."""
        from app.agent_loop_lib.core.exceptions import RegistryError

        graph = FakeGraphProvider()
        org1_manager = self._manager(graph, org_id="org-1")
        org2_manager = self._manager(graph, org_id="org-2")
        await org1_manager.queue_candidate(SkillCandidate(
            candidate_id="cand-1", name="new-skill", description="d", body="b", status="pending",
            created_at="2026-01-01T00:00:00+00:00",
        ))

        with pytest.raises(RegistryError, match="not found") as foreign:
            await org2_manager.reject_candidate("cand-1")
        with pytest.raises(RegistryError, match="not found") as missing:
            await org2_manager.reject_candidate("cand-nobody")
        assert str(foreign.value).replace("cand-1", "ID") == str(missing.value).replace("cand-nobody", "ID")
        with pytest.raises(RegistryError, match="not found"):
            await org2_manager.approve_candidate("cand-1")
        # Even a caller that skips the manager's lookup removes nothing outside its own org.
        await org2_manager._candidate_store.remove_candidate("cand-1")

        assert [c.candidate_id for c in await org1_manager.get_pending_candidates()] == ["cand-1"]
        await org1_manager.reject_candidate("cand-1")
        assert await org1_manager.get_pending_candidates() == []


class TestOptimisticConcurrency:
    @pytest.fixture(autouse=True)
    def _ticking_clock(self) -> None:
        clock = {"t": 1_700_000_000_000}

        def now() -> int:
            clock["t"] += 1
            return clock["t"]

        with patch("app.agents.agent_loop.skills.graph_store.get_epoch_timestamp_in_ms", side_effect=now):
            yield

    async def test_stale_expected_updated_at_raises_conflict(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        stale = graph._col("agentSkills")["org-1_deploy-service"]["updatedAtTimestamp"]
        await store.update_skill(
            "deploy-service",
            _SKILL_MD.replace("Push it.", "Push it now."),
        )
        with pytest.raises(SkillConflictError) as exc:
            await store.update_skill(
                "deploy-service",
                _SKILL_MD.replace("Push it.", "Push it later."),
                expected_updated_at=stale,
            )
        assert exc.value.name == "deploy-service"
        assert exc.value.current_updated_at != stale

    async def test_none_expected_updated_at_is_last_write_wins(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        updated = await store.update_skill(
            "deploy-service",
            _SKILL_MD.replace("Push it.", "Push it now."),
            expected_updated_at=None,
        )
        assert updated.version == "1.0.1"

    async def test_resource_write_bumps_token_so_stale_update_conflicts(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        stale = graph._col("agentSkills")["org-1_deploy-service"]["updatedAtTimestamp"]
        ok = await store.write_resource("deploy-service", "scripts/run.sh", "echo hi")
        assert ok is True
        with pytest.raises(SkillConflictError):
            await store.update_skill(
                "deploy-service",
                _SKILL_MD.replace("Push it.", "Push it now."),
                expected_updated_at=stale,
            )

    async def test_matching_token_succeeds(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        current = graph._col("agentSkills")["org-1_deploy-service"]["updatedAtTimestamp"]
        updated = await store.update_skill(
            "deploy-service",
            _SKILL_MD.replace("Push it.", "Push it now."),
            expected_updated_at=current,
        )
        assert updated.version == "1.0.1"

    async def test_write_time_cas_rejects_a_concurrent_timestamp_change(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        current = graph._col("agentSkills")["org-1_deploy-service"]["updatedAtTimestamp"]
        inner = graph.update_node_if_match

        async def concurrent_writer(
            key: str,
            collection: str,
            node: dict[str, Any],
            match_field: str,
            match_value: object,
            transaction: str | None = None,
            **kwargs: object,
        ) -> bool:
            graph._col(collection)[key][match_field] = int(match_value) + 1
            return await inner(key, collection, node, match_field, match_value, transaction, **kwargs)

        graph.update_node_if_match = concurrent_writer  # type: ignore[method-assign]

        with pytest.raises(SkillConflictError) as exc:
            await store.update_skill(
                "deploy-service",
                _SKILL_MD.replace("Push it.", "Push it later."),
                expected_updated_at=current,
            )
        assert exc.value.current_updated_at == current + 1
        stored = graph._col("agentSkills")["org-1_deploy-service"]
        assert "Push it later" not in stored["content"]

    async def test_get_skill_exposes_graph_updated_at_token(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        token = graph._col("agentSkills")["org-1_deploy-service"]["updatedAtTimestamp"]
        skill = await store.get_skill("deploy-service")
        assert skill is not None
        assert skill.metadata.updated_at == str(token)


class TestMonotonicUpdatedAt:
    async def test_same_millisecond_updates_advance_if_match_token(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import app.agents.agent_loop.skills.graph_store as graph_store_module

        monkeypatch.setattr(graph_store_module, "get_epoch_timestamp_in_ms", lambda: 1_000_000)

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        created = graph._col("agentSkills")["org-1_deploy-service"]["updatedAtTimestamp"]

        await store.update_skill(
            "deploy-service",
            _SKILL_MD.replace("Push it.", "Push it now."),
        )
        first = graph._col("agentSkills")["org-1_deploy-service"]["updatedAtTimestamp"]
        assert first > created

        await store.update_skill(
            "deploy-service",
            _SKILL_MD.replace("Push it.", "Push it later."),
            expected_updated_at=first,
        )
        second = graph._col("agentSkills")["org-1_deploy-service"]["updatedAtTimestamp"]
        assert second > first


class TestSetSkillStatus:
    """Enable/disable primitive — writes only the `status` column, unlike
    `deprecate_skill`'s `update_skill` round-trip: no version bump, no
    content re-render, `updatedAtTimestamp` still moves so `If-Match`
    stays meaningful."""

    async def test_writes_status_without_bumping_version_or_content(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)

        ok = await store.set_skill_status("deploy-service", SkillStatus.DISABLED)
        assert ok is True

        skill = await store.get_skill("deploy-service")
        assert skill.metadata.status == SkillStatus.DISABLED
        assert skill.metadata.version == "1.0.0"  # unlike deprecate_skill, no bump
        doc = graph._col("agentSkills")["org-1_deploy-service"]
        assert doc["status"] == "disabled"
        assert "Build the image" in doc["content"]  # content untouched

    async def test_unknown_skill_returns_false(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        assert await store.set_skill_status("nope", SkillStatus.DISABLED) is False

    async def test_round_trips_back_to_active(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        await store.set_skill_status("deploy-service", SkillStatus.DISABLED)

        ok = await store.set_skill_status("deploy-service", SkillStatus.ACTIVE)
        assert ok is True
        skill = await store.get_skill("deploy-service")
        assert skill.metadata.status == SkillStatus.ACTIVE


    async def test_from_status_mismatch_does_not_overwrite(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        await store.set_skill_status("deploy-service", SkillStatus.DISABLED)

        ok = await store.set_skill_status(
            "deploy-service", SkillStatus.ACTIVE, from_status=SkillStatus.ACTIVE,
        )
        assert ok is False
        skill = await store.get_skill("deploy-service")
        assert skill.metadata.status == SkillStatus.DISABLED

    async def test_from_status_cas_loses_to_concurrent_lifecycle_change(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        inner = graph.update_node_fields_if_match

        async def concurrent_writer(
            key: str,
            collection: str,
            updates: dict[str, Any],
            expected: dict[str, Any],
            transaction: str | None = None,
        ) -> bool:
            graph._col(collection)[key]["updatedAtTimestamp"] += 1
            graph._col(collection)[key]["status"] = "deprecated"
            return await inner(key, collection, updates, expected, transaction)

        graph.update_node_fields_if_match = concurrent_writer  # type: ignore[method-assign]

        ok = await store.set_skill_status(
            "deploy-service", SkillStatus.DISABLED, from_status=SkillStatus.ACTIVE,
        )
        assert ok is False
        assert graph._col("agentSkills")["org-1_deploy-service"]["status"] == "deprecated"


class TestReferentialUsage:
    async def test_reports_assigned_agents_and_the_delete_removes_their_edges(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        graph.add_agent("agent-1", "Support Bot", owner="user-1")
        graph._edges.setdefault("agentHasSkill", []).append({
            "from_id": "agent-1",
            "from_collection": "agentInstances",
            "to_id": "org-1_deploy-service",
            "to_collection": "agentSkills",
        })

        usage = await store.get_referential_usage("deploy-service")
        assert usage.used_by_agents == [{"id": "agent-1", "name": "Support Bot"}]
        assert usage.required_by_skills == []

        # Detach only checks the caller; the edges go with the skill, in the one
        # write bound to the doc that was read.
        await store.detach_from_agents("deploy-service")
        assert len(graph._edges["agentHasSkill"]) == 1
        assert await store.delete_skill("deploy-service")
        after = await store.get_referential_usage("deploy-service")
        assert after.used_by_agents == []
        assert graph._edges["agentHasSkill"] == []

    async def test_a_deleted_agent_does_not_hold_the_skill(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        graph._col("agentInstances")["agent-1"] = {"id": "agent-1", "name": "Old Bot", "isDeleted": True}
        graph._edges.setdefault("agentHasSkill", []).append({
            "from_id": "agent-1",
            "from_collection": "agentInstances",
            "to_id": "org-1_deploy-service",
            "to_collection": "agentSkills",
        })

        assert (await store.get_referential_usage("deploy-service")).used_by_agents == []

    async def test_reports_skills_that_require_this_one(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        wrapper = """---
name: wrapper
description: Use when wrapping deploy
metadata:
  agent-loop:
    requires:
      - deploy-service
---

Call deploy-service first.
"""
        await store.create_skill("wrapper", wrapper)
        usage = await store.get_referential_usage("deploy-service")
        assert usage.required_by_skills == ["wrapper"]

    async def test_an_unchanged_save_links_a_required_skill_created_since(self) -> None:
        """Neo4j writes an edge only between existing nodes, so a skill saved before the skill it requires existed
        has no `requires` edge. Saving it again unchanged must write the edge (without a new revision), or the
        delete guard lets the required skill go while a skill still depends on it."""

        class _ExistingEndpointsOnly(FakeGraphProvider):
            async def batch_create_edges(self, edges, collection, transaction=None) -> bool:
                present = [
                    e for e in edges
                    if e["from_id"] in self._col(e["from_collection"]) and e["to_id"] in self._col(e["to_collection"])
                ]
                return await super().batch_create_edges(present, collection, transaction)

        graph = _ExistingEndpointsOnly()
        store = _store(graph)
        wrapper = """---
name: wrapper
description: Use when wrapping deploy
metadata:
  agent-loop:
    requires:
      - deploy-service
---

Call deploy-service first.
"""
        await store.create_skill("wrapper", wrapper)
        await store.create_skill("deploy-service", _SKILL_MD)
        assert (await store.get_referential_usage("deploy-service")).required_by_skills == []
        before = dict(graph._col("agentSkills")["org-1_wrapper"])

        await store.update_skill("wrapper", wrapper)

        after = graph._col("agentSkills")["org-1_wrapper"]
        assert after.get("version") == before.get("version"), "an unchanged save writes no new revision"
        assert (await store.get_referential_usage("deploy-service")).required_by_skills == ["wrapper"]


class _NullIndex:
    """Minimal `SkillIndex` stub — these tests exercise the store/tracker/
    candidate-queue paths only, never search."""

    async def rebuild(self, skills: list) -> None:
        return None

    async def search(self, query: str, filter=None, limit: int = 10) -> list:
        return []

    async def get_categories(self) -> dict:
        return {}

    async def get_tags(self) -> list:
        return []

    async def add_entry(self, metadata) -> None:
        return None

    async def remove_entry(self, name: str) -> None:
        return None

    async def update_entry(self, metadata) -> None:
        return None

class TestSkillWriteAuthorization:
    @pytest.mark.asyncio
    async def test_hidden_name_cannot_overwrite_another_users_skill(self) -> None:
        graph = FakeGraphProvider()
        owner = GraphSkillStore(graph, "org-1", "owner")
        await owner.create_skill("deploy-service", _SKILL_MD)
        other = GraphSkillStore(graph, "org-1", "other", visibility=SkillVisibility.of(["other"]))
        assert not await other.exists("deploy-service")
        with pytest.raises(RegistryError, match="unavailable"):
            await other.create_skill("deploy-service", _SKILL_MD.replace("Build", "Destroy"))
        assert (await owner.get_provenance("deploy-service"))["created_by"] == "owner"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["update", "delete", "write_resource", "remove_resource", "rollback"])
    async def test_unscoped_read_does_not_grant_write(self, operation) -> None:
        graph = FakeGraphProvider()
        owner = GraphSkillStore(graph, "org-1", "owner")
        await owner.create_skill("deploy-service", _SKILL_MD)
        other = GraphSkillStore(graph, "org-1", "other", visibility=SkillVisibility.everyone())
        calls = {
            "update": lambda: other.update_skill("deploy-service", _SKILL_MD),
            "delete": lambda: other.delete_skill("deploy-service"),
            "write_resource": lambda: other.write_resource("deploy-service", "scripts/a.py", "pass"),
            "remove_resource": lambda: other.remove_resource("deploy-service", "scripts/a.py"),
            "rollback": lambda: other.rollback("deploy-service", "1.0.0"),
        }
        with pytest.raises(RegistryError, match="not writable"):
            await calls[operation]()

    @pytest.mark.asyncio
    async def test_builtin_write_requires_explicit_seeder_capability(self) -> None:
        graph = FakeGraphProvider()
        content = _SKILL_MD.replace("description:", "metadata:\n  agent-loop:\n    source: builtin\ndescription:")
        ordinary = GraphSkillStore(graph, "org-1", "user")
        with pytest.raises(RegistryError, match="seeder"):
            await ordinary.create_skill("deploy-service", content)
        seeder = GraphSkillStore(graph, "org-1", "system:builtin-seeder", allow_builtin_writes=True)
        await seeder.create_skill("deploy-service", content)
        assert await ordinary.get_skill("deploy-service") is not None
        assert graph._edges.get("permission", []) == []  # no edge from a user node that does not exist
        with pytest.raises(RegistryError, match="read-only"):
            await ordinary.write_resource("deploy-service", "scripts/a.py", "pass")


class TestContentAddressedVersions:
    """SV-1..SV-6 (H1, EV3 FW-7): a write whose content and resources are the stored ones is no new version."""

    @staticmethod
    def _doc(graph: FakeGraphProvider) -> dict[str, Any]:
        return graph._col("agentSkills")["org-1_deploy-service"]

    async def test_sv1_identical_content_is_no_new_version(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        before = dict(self._doc(graph))
        kept = await store.update_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        assert kept.version == "1.0.0"
        assert await store.list_versions("deploy-service") == []
        assert self._doc(graph)["updatedAtTimestamp"] == before["updatedAtTimestamp"]
        # Omitted resources mean "keep the stored ones": still the same content.
        assert (await store.update_skill("deploy-service", _SKILL_MD)).version == "1.0.0"

    async def test_sv1_the_version_written_in_the_text_does_not_make_it_new(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it now."))
        stored = self._doc(graph)["content"]
        assert (await store.update_skill("deploy-service", stored)).version == "1.0.1"
        assert (await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it now."))).version == "1.0.1"
        assert {v.version for v in await store.list_versions("deploy-service")} == {"1.0.0"}

    async def test_sv2_a_changed_body_is_a_new_version(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        changed = await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it now."))
        assert changed.version == "1.0.1"

    async def test_sv3_changed_resources_are_a_new_version(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD, resources={"notes.md": "n"})
        changed = await store.update_skill("deploy-service", _SKILL_MD, resources={"notes.md": "m"})
        assert changed.version == "1.0.1"

    async def test_sv4_another_status_on_the_same_content_writes_only_the_status(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        token = self._doc(graph)["updatedAtTimestamp"]
        kept = await store.update_skill(
            "deploy-service", _SKILL_MD, status=SkillStatus.DISABLED, expected_updated_at=token,
        )
        assert kept.version == "1.0.0" and kept.status == SkillStatus.DISABLED
        assert self._doc(graph)["status"] == "disabled"
        assert self._doc(graph)["updatedAtTimestamp"] > token
        assert await store.list_versions("deploy-service") == []

    async def test_sv5_a_stale_token_still_conflicts_on_identical_content(self) -> None:
        from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError

        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        stale = self._doc(graph)["updatedAtTimestamp"]
        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it now."))
        with pytest.raises(SkillConflictError):
            await store.update_skill(
                "deploy-service", _SKILL_MD.replace("Push it.", "Push it now."), expected_updated_at=stale,
            )

    async def test_sv6_a_rollback_to_the_current_content_is_no_new_version(self) -> None:
        graph = FakeGraphProvider()
        store = _store(graph)
        await store.create_skill("deploy-service", _SKILL_MD)
        await store.update_skill("deploy-service", _SKILL_MD.replace("Push it.", "Push it now."))
        await store.rollback("deploy-service", "1.0.0")
        assert (await store.get_skill("deploy-service")).metadata.version == "1.0.2"
        again = await store.rollback("deploy-service", "1.0.0")
        assert again.version == "1.0.2"
        assert {v.version for v in await store.list_versions("deploy-service")} == {"1.0.0", "1.0.1"}

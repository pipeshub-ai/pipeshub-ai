"""PipesHub's ``SkillBundleBuilder``: bundles live in the session's workspace, sealed and erased with it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from harness_core.skills import StoredSkillBundleBuilder
from harness_core.workspace.forks import fork_root, session_workspace_id

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from harness_core.logs import HarnessLog
    from harness_core.skills import (
        SkillBundleBuilder,
        SkillContentSource,
        SkillPin,
        SkillRef,
    )
    from harness_core.workspace import ObjectScope
    from harness_core.workspace.ports import BinaryObjectStore, WorkspaceStore

    SkillBundlesFor = Callable[[ObjectScope, BinaryObjectStore, WorkspaceStore, str, str], SkillBundleBuilder]


def skill_bundle_workspace_prefix(session_id: str, workspace_id: str | None = None) -> str:
    """Under the workspace of the run's principal (``workspace_id``: the run's own, or a fork under it), which is the
    session's for its owner: Node opens no other principal's to a run."""
    return f"{fork_root(workspace_id) if workspace_id is not None else session_workspace_id(session_id)}:skills"


def engine_skill_md(content: bytes) -> bytes:
    """A pinned SKILL.md as an engine's sandbox gets it: that the text has sources, never which
    (``render_shared_skill_md``). The run's own record of them is ``mounted_skills``'s."""
    from app.agent_loop_lib.modules.providers.skills.base import SkillSource
    from app.agent_loop_lib.modules.providers.skills.loader import (
        parse_skill_md,
        render_shared_skill_md,
    )

    if b"label" not in content and b"agent_created" not in content:
        return content
    try:
        skill = parse_skill_md(content.decode("utf-8"))
    except Exception:
        # Not a text the store wrote: only what follows its frontmatter, if that ends at all.
        return content.partition(b"\n---")[2]
    by_a_run = skill.metadata.label is not None or skill.metadata.source == SkillSource.AGENT_CREATED
    return render_shared_skill_md(skill).encode("utf-8") if by_a_run else content


class SkillBundleService(StoredSkillBundleBuilder):
    """The org's skills (``GraphSkillSource``, injected) as bundles of one session."""

    def __init__(
        self,
        *,
        source: SkillContentSource,
        objects: BinaryObjectStore,
        workspaces: WorkspaceStore,
        session_id: str,
        workspace_id: str | None = None,
        log: HarnessLog | None = None,
    ) -> None:
        super().__init__(
            source=source,
            objects=objects,
            workspaces=workspaces,
            workspace_prefix=skill_bundle_workspace_prefix(session_id, workspace_id),
            log=log,
        )

    async def pinned_files(self, tenant_id: str, pin: SkillPin) -> Mapping[str, bytes]:
        """From the source's own pin lookup where it has one (``GraphSkillSource.pinned_files``: the version is found
        from metadata, and only its files are downloaded); else every version is read (``pinned_content``)."""
        pinned = getattr(self._source, "pinned_files", None)
        if pinned is None:
            return await super().pinned_files(tenant_id, pin)
        return await pinned(tenant_id, pin)


class GraphProviderSkillSource:
    """``GraphSkillSource`` over the deployment's graph store, built on first use: an idle worker imports nothing
    of the skill stack (D7), and the graph connection is the one the worker's other runs share."""

    def __init__(self, graph_provider: Callable[[], Awaitable[object]]) -> None:
        self._graph_provider = graph_provider
        self._source: SkillContentSource | None = None

    async def _resolved(self) -> SkillContentSource:
        if self._source is None:
            from app.agents.agent_loop.skills.bundle_source import GraphSkillSource

            self._source = GraphSkillSource(await self._graph_provider())  # type: ignore[arg-type]
        return self._source

    async def files(self, tenant_id: str, skill: SkillRef) -> Mapping[str, bytes] | None:
        return await (await self._resolved()).files(tenant_id, skill)

    async def versions(self, tenant_id: str, name: str) -> Sequence[str]:
        return await (await self._resolved()).versions(tenant_id, name)

    async def pinned_files(self, tenant_id: str, pin: SkillPin) -> Mapping[str, bytes]:
        source = await self._resolved()
        return await source.pinned_files(tenant_id, pin)  # type: ignore[attr-defined]  # a GraphSkillSource


def session_skill_bundles(source: SkillContentSource) -> SkillBundlesFor:
    """The engine controller's bundles for one attempt: the run's pins (its agent's assignment, which is how a
    skill is shared) resolved from ``source``, stored in the run's session under its principal's workspace."""

    def bundles_for(
        _scope: ObjectScope,
        objects: BinaryObjectStore,
        workspaces: WorkspaceStore,
        session_id: str,
        workspace_id: str,
    ) -> SkillBundleBuilder:
        return SkillBundleService(
            source=source, objects=objects, workspaces=workspaces, session_id=session_id, workspace_id=workspace_id
        )

    return bundles_for


__all__ = [
    "GraphProviderSkillSource",
    "SkillBundleService",
    "engine_skill_md",
    "session_skill_bundles",
    "skill_bundle_workspace_prefix",
]

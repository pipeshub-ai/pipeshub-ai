"""An engine's root run works in its own person's workspace, as Node names it and lets it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from harness_core.contracts import dump_contract, validate_contract
from harness_core.contracts.generated.run_spec import RunSpec
from harness_core.testing.engines.durable import (
    ORG,
    SESSION,
    TOOLS,
    EngineWorld,
    engine_run_spec,
)
from harness_core.workspace import ChangeSet
from harness_core.workspace.forks import (
    principal_workspace_id,
    session_scope,
    workspace_of_principal,
)
from harness_core.workspace.types import (
    ObjectScope,
    WorkspaceAccessDenied,
    WorkspaceFile,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harness_core.testing.contracts.tool_catalog import OfferedTool

SESSIONS = f"ws:{SESSION}"
OWN = principal_workspace_id(SESSION, "next", collaborator=True)


def person_spec(
    principal: str, *, role: str | None = None, pinned: bool = False, tools: Sequence[OfferedTool] = TOOLS
) -> RunSpec:
    """An engine root run's spec: it mounts nothing, and says whose run it is in a chat others take part in."""
    spec: dict[str, Any] = dump_contract(engine_run_spec(tools=tools))
    extension: dict[str, Any] = {"mounts": []}
    if role is not None:
        extension["audience"] = {"sessionRole": role, "ownerRef": principal, "ownRuns": []}
    if pinned:
        extension["history"] = {"earlierTurns": "pinned"}
    spec["principalRef"] = principal
    spec["extensions"] = {"x.pipeshub": extension}
    return validate_contract(RunSpec, spec)


def _as_node(world: EngineWorld, *, own_only: bool) -> set[str]:
    """The world's workspace store and writer leases refuse what Node refuses the run; the workspaces asked for."""
    asked: set[str] = set()

    def guard(target: object, name: str) -> None:
        call = getattr(target, name)

        async def checked(scope: ObjectScope, workspace_id: str, *args: object, **kwargs: object) -> object:
            asked.add(workspace_id)
            if not workspace_of_principal(workspace_id, SESSION, "next", collaborator=own_only):
                raise WorkspaceAccessDenied("the workspace is another person's")
            return await call(scope, workspace_id, *args, **kwargs)

        setattr(target, name, checked)

    for name in ("head", "revision", "commit"):
        guard(world.store, name)
    for name in ("acquire", "release"):
        guard(world.writers, name)
    return asked


@pytest.mark.parametrize(
    ("role", "pinned", "expected"),
    [
        # A participant's, and the owner's of a chat that was somebody else's first.
        ("collaborator", False, OWN),
        ("owner", True, OWN),
        ("owner", False, SESSIONS),
        (None, False, SESSIONS),
    ],
)
async def test_an_engine_run_reads_and_writes_only_its_persons_workspace(
    role: str | None, pinned: bool, expected: str
) -> None:
    world = EngineWorld()
    partition = session_scope(ORG, SESSION)
    earlier = WorkspaceFile("earlier.md", await world.objects.put(partition, b"earlier work"), "text/markdown")
    _ = await world.store.commit(
        ObjectScope(ORG), SESSIONS, base_revision=0, changes=ChangeSet.of(earlier), reason="seed"
    )
    asked = _as_node(world, own_only=expected == OWN)

    world.admit("run-1", "write notes.md mine\nsay done", principal="p_next", spec=person_spec("p_next", role=role, pinned=pinned))
    assert (await world.attempt("run-1")).status == "completed"

    assert asked == {expected}
    files = {name: set((await world.store.head(ObjectScope(ORG), name)).files) for name in asked}
    assert "notes.md" in files[expected]
    assert ("earlier.md" in files[expected]) is (expected == SESSIONS)

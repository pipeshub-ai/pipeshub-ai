# ruff: noqa: ANN401
"""A rolling upgrade: the pass that follows it runs beside a writer that tracks no structure, and its stamps are read only from a pass that
started after an admin switched the connector to `scopes`.

The world is stamped by the first pass, then a writer of the previous release commits structural changes without moving the generation or
registering a root (`Env.change(untracked=True)`), so the connector still reads as current with stale stamps. The control shows they are stale in
both directions (a stamp that admits a viewer the graph now denies, and one that misses a viewer it now admits). Then, for every viewer, with the
serving plan's own choice of connectors (`StampCurrency.read`):

1. a connector that holds `scopes` from before the upgrade (no marker) is not read from its stamps;
2. switched through the mode route, it is not read from them until a pass that started after the switch;
3. after that pass every answer equals the graph's.
"""

from __future__ import annotations

import random
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.api import router as r
from app.core import org_context as oc
from app.services.permissions.currency import MODE_KEY, SWITCHED_SCOPES
from app.services.permissions.mode import ENV_ACL_FILTER_MODE, AclFilterMode
from app.services.vector_db.scope_sweep import ScopeSweep

from . import mutations
from .index_parity import ParityLog, index_audit
from .rewrite_kit import random_change, registration
from .stamp_world import ORG
from .test_record_index_parity import make

pytestmark = pytest.mark.timeout(300)
#: the worlds where untracked changes leave stamps wrong both ways (in the others they only add undecided documents or go one way)
WORLDS = ["golden/confluence_hr", "golden/confluence_mixed", "golden/sharepoint_tree", "golden/linear_teams", "golden/slack_workspace"]


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)
    monkeypatch.setenv(ENV_ACL_FILTER_MODE, "shadow")      # serving on for the connectors an admin switched
    monkeypatch.setenv("VECTOR_DB_TYPE", "pgvector")


def _admin() -> MagicMock:
    req = MagicMock()
    req.state.user = {"userId": "admin", "orgId": ORG, "role": "admin"}
    req.app.state.connector_registry.get_connector_instance = AsyncMock(return_value={"id": "c"})
    return req


async def _switch(graph: Any, app: str, mode: str) -> dict:
    with oc.for_org(ORG, job="test"):
        return await r.set_permission_filter(app, r.PermissionFilterRequest(mode=mode), _admin(), graph)


async def untracked_both_ways(env: Any) -> ParityLog:
    """Structural changes (fixed seed) committed untracked until the stamps read as current are wrong both ways: one admits a viewer the graph now
    denies (a narrowing), another misses one it now admits (a widening). The last audit, as the currency rule alone would read the stamps."""
    rng, control = random.Random(7), ParityLog()
    for _ in range(400):
        change = random_change(env.world, rng)
        if change is None or not registration(env.world, mutations.apply_all(env.world, (change,)), (change,))[0]:
            continue
        await env.change((change,), untracked=True)
        control = ParityLog()
        await index_audit(env, control, served=True, state="control: stamps read as the currency rule alone allows")
        if control.leaks and control.missing:
            break
    return control


@pytest.mark.parametrize("name", WORLDS)
async def test_stamps_a_pass_left_beside_an_untracked_writer_are_read_only_after_a_switch_and_a_pass(name: str) -> None:
    env = await make(name)
    for app in env.apps:      # switched before the upgrade, or by an older release's route: the mode alone
        env.graph.app_docs[app][MODE_KEY] = "scopes"
    control = await untracked_both_ways(env)
    assert control.leaks and control.missing, control.summary()      # the untracked changes left stamps wrong both ways

    seen = ParityLog()
    assert await index_audit(env, seen, plan=AclFilterMode.SHADOW, state="scopes stored without the switch") == frozenset()
    for app in env.apps:
        state = await _switch(env.graph, app, "scopes")
        assert state["effective"] == "legacy" and state["blockers"] == []
    assert await index_audit(env, seen, plan=AclFilterMode.SHADOW, state="switched, no pass since") == frozenset()

    async def org_apps(org: str, **kw: Any) -> list[dict]:
        return [env.graph.app_docs[a] for a in env.apps]

    env.graph.get_org_apps = org_apps
    sweep = ScopeSweep(env.graph, env.vdb, env.loaded.locator)
    for _ in range(4):
        rows = await sweep.run_once(ORG)
        if all(row.action in ("idle", "documents") for row in rows):
            break
    served = await index_audit(env, seen, plan=AclFilterMode.SHADOW, state="after the pass that followed the switch")
    assert served == frozenset(env.apps), (served, rows)
    assert seen.clean(), seen.summary()
    assert not await env.problems()
    assert all(env.graph.app_docs[a].get(MODE_KEY) == SWITCHED_SCOPES for a in env.apps)
    env.close()


async def test_the_sweep_and_its_full_pass_never_turn_a_plain_scopes_into_a_switched_one() -> None:
    env = await make("golden/confluence_hr")
    for app in env.apps:
        env.graph.app_docs[app][MODE_KEY] = "scopes"
        env.graph.app_docs[app]["scopeProjectionGeneration"] = 9      # a change nobody listed: the sweep runs a whole pass

    async def org_apps(org: str, **kw: Any) -> list[dict]:
        return [env.graph.app_docs[a] for a in env.apps]

    env.graph.get_org_apps = org_apps
    rows = await ScopeSweep(env.graph, env.vdb, env.loaded.locator).run_once(ORG)
    assert {row.action for row in rows} == {"full_pass"}, rows
    assert all(env.graph.app_docs[a].get(MODE_KEY) == "scopes" for a in env.apps)
    seen = ParityLog()
    assert await index_audit(env, seen, plan=AclFilterMode.SHADOW, state="current, `scopes` without the switch") == frozenset()
    assert seen.clean(), seen.summary()
    env.close()

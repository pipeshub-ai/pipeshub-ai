"""With and without the extension hooks, on worlds generated from a fresh seed each run: the same scopes, the
same admitted rows, the same turn filters and the same refusals, in the same order.

"Without" is the retrieval code as it was before the hooks existed (a reference copy written here from public
functions, and an identity filter hook). The seed is in every failure message; set HOOKS_PARITY_SEED to replay.
"""

import logging
import os
import random
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.selection_scope as mod
from app import edition_services
from app.api.routes.agent import _resolve_turn_filters
from app.modules.retrieval.selection_scope import (
    SelectionNotReadyError,
    SelectionScope,
    SelectionTooLargeError,
    allowed_filters,
    resolve_request_scopes,
    resolve_selection_scope,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck

if TYPE_CHECKING:
    from collections.abc import Iterator

SEED = int(os.environ.get("HOOKS_PARITY_SEED") or int.from_bytes(os.urandom(4), "big"))
WORLDS = 40
APPS = ["app-1", "app-2", "app-3"]
BOUND_KEYS = [
    "allowedApps", "allowedRecordGroups", "allowedRecords",
    "projectApps", "projectRecordGroups", "projectRecords",
    "connectionApps", "connectionRecordGroups", "connectionRecords",
]


class World:
    def __init__(self, rng: random.Random) -> None:
        n = rng.randint(3, 25)
        self.rows = {
            f"r{i}": {"id": f"r{i}", "connectorId": rng.choice(APPS), "groupIds": [], "vrid": f"v{i}"}
            for i in range(n)
        }
        ids = list(self.rows)
        self.children = {i: [c for c in ids if c != i and rng.random() < 0.25] for i in ids}
        self.readable = {i for i in ids if rng.random() < 0.7}
        self.limit = rng.choice([5, 10_000])

    def provider(self) -> AsyncMock:
        provider = AsyncMock()

        def under(ids: list[str]) -> list[str]:
            seen: list[str] = []
            for root in ids:
                for node in [root, *self.children.get(root, [])]:
                    if node in self.rows and node not in seen:
                        seen.append(node)
            return seen

        async def selection_nodes(org_id, *, record_ids=(), exact_record_ids=(), limit=10_000, **_) -> dict:
            nodes = under(list(record_ids)) + [i for i in exact_record_ids if i in self.rows]
            return {"groups": [], "records": [
                {"id": i, "vrid": self.rows[i]["vrid"], "connectorId": self.rows[i]["connectorId"]}
                for i in dict.fromkeys(nodes)
            ], "truncated": len(nodes) > self.limit}

        async def check_access(user_key, org_id, *, node_ids=(), scopes=(), **_) -> AccessCheck:
            ids = frozenset(i for i in node_ids if i in self.rows)
            readable = ids & self.readable
            return AccessCheck(node_ids=readable, node_ids_in_scope=frozenset(
                i for i in readable if all(s.admits(self.rows[i]) for s in scopes)))

        provider.get_selection_nodes = AsyncMock(side_effect=selection_nodes)
        provider.check_access = AsyncMock(side_effect=check_access)
        provider.get_nodes_by_field_in = AsyncMock(return_value=[
            {"id": a, "vectorMembershipBackfilled": True} for a in APPS
        ])
        provider.get_user_by_user_id = AsyncMock(return_value={"_key": "ukey"})
        return provider


def random_filters(rng: random.Random, world: World) -> dict:
    ids = list(world.rows)
    filters: dict = {}
    if rng.random() < 0.6:
        filters[rng.choice(["records", "recordsExact"])] = rng.sample(ids, rng.randint(0, min(3, len(ids))))
    if rng.random() < 0.4:
        filters["apps"] = rng.sample(APPS, rng.randint(0, 2))
    for key in rng.sample(BOUND_KEYS, rng.randint(0, 4)):
        pool = APPS if key.endswith("Apps") else ids
        filters[key] = rng.sample(pool, rng.randint(0, min(2, len(pool))))
    return filters


async def reference_request_scopes(provider, user_key, org_id, filters) -> tuple:
    """``resolve_request_scopes`` as it was before the hook."""
    selection = await resolve_selection_scope(provider, user_key, org_id, filters)
    bounds = [
        await resolve_selection_scope(provider, user_key, org_id, bound, readable_only=False)
        or SelectionScope(app_ids=frozenset(bound["apps"]))
        for bound in allowed_filters(filters)
    ]
    return selection, [*([selection] if selection is not None else []), *bounds]


async def outcome(call) -> tuple:
    try:
        return ("ok", await call())
    except (SelectionTooLargeError, SelectionNotReadyError) as exc:
        return ("refused", type(exc).__name__, str(exc))


def admitted(world: World, scopes) -> list[list[str]]:
    return [[i for i, row in world.rows.items() if s.admits(row)] for s in scopes]


@pytest.fixture(autouse=True)
def _no_edition_scopes() -> "Iterator[None]":
    """The reference is the code before the hooks existed: no scope from the edition, whichever build runs this."""
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[])):
        yield


@pytest.mark.parametrize("world_no", range(WORLDS))
async def test_scopes_and_admitted_rows_match_the_code_without_the_hook(world_no: int) -> None:
    rng = random.Random(f"{SEED}-{world_no}")
    world = World(rng)
    filters = random_filters(rng, world)
    where = f"seed={SEED} world={world_no} filters={filters}"
    mod._memo.clear()
    got = await outcome(lambda: resolve_request_scopes(world.provider(), "u", "o", filters))
    mod._memo.clear()
    want = await outcome(lambda: reference_request_scopes(world.provider(), "u", "o", filters))
    assert got[0] == want[0], where
    if got[0] == "refused":
        assert got == want, where
        return
    (g_sel, g_scopes), (w_sel, w_scopes) = got[1], want[1]
    assert g_sel == w_sel, where
    assert g_scopes == w_scopes, where
    assert admitted(world, g_scopes) == admitted(world, w_scopes), where


@pytest.mark.parametrize("world_no", range(WORLDS))
async def test_turn_filters_match_the_code_without_the_hooks(world_no: int) -> None:
    from app.modules.agents.chat_extension import ChatExtension

    rng = random.Random(f"{SEED}-turn-{world_no}")
    world = World(rng)
    requested = {k: v for k, v in random_filters(rng, world).items() if k in ("apps", "records", "recordsExact")}
    agent_id = rng.choice(["agentIdPlaceholder", "custom-agent"])
    knowledge = [{"connectorId": a, "filters": {"recordGroups": []}} for a in APPS[: rng.randint(1, 3)]]
    where = f"seed={SEED} world={world_no} agent={agent_id} requested={requested}"

    async def run(extension) -> tuple:
        mod._memo.clear()
        with patch("app.api.routes.agent.get_chat_extension", return_value=extension):
            return await outcome(lambda: _resolve_turn_filters(
                agent_id=agent_id, agent_knowledge=knowledge, requested_filters=dict(requested),
                graph_provider=world.provider(), caller_user_id="u", org_id="o", logger=logging.getLogger("t"),
            ))

    identity = MagicMock()
    identity.prepare_filters = AsyncMock(side_effect=lambda filters, **_: filters)
    identity.prepare_requested_filters = AsyncMock(side_effect=lambda requested, **_: requested)
    got, want = await run(ChatExtension()), await run(identity)
    assert got == want, where
    if got[0] == "ok":
        assert list(got[1].items()) == list(want[1].items()), where

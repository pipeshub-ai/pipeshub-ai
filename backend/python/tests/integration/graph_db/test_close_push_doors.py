"""``close_push_doors`` on each graph store: what returning accounts could open in custom sources is closed on every node
that names one of them, in their organisation only.

Environment: NEO4J_IT_URI, ARANGO_IT_URL (see ``tests/integration/real_graph.py``), PG_CORE_URL (a migrated database).
"""
from __future__ import annotations

import copy
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.core.org_context import for_org
from app.schema.arango.documents import user_schema
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("close-push-doors")
USERS = C.USERS.value


async def _connect(store: str, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    if store == "postgres":
        if not os.environ.get("PG_CORE_URL"):
            pytest.fail("PG_CORE_URL is not set") if os.environ.get("PCC_GATE") == "1" else pytest.skip("PG_CORE_URL is not set")
        from app.core.db import DbConfig, KernelDB
        from app.services.graph_db.postgres.provider import PostgresGraphProvider

        monkeypatch.setenv("PG_KG_GUARD", "strict")     # a provider method that writes the graph and is not classified fails
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        provider = PostgresGraphProvider(logger, db)
        assert await provider.connect()
        return provider
    try:
        return await (connect_neo4j(logger, monkeypatch) if store == "neo4j" else connect_arango(logger, "close_push_doors"))
    except Exception as exc:
        backend_unavailable(store, exc)


class World:
    """The same accounts and nodes in two organisations."""

    def __init__(self, provider: Any) -> None:  # noqa: ANN401
        self.provider = provider
        self.org, self.other = uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]
        self.tag = uuid.uuid4().hex[:8]
        self.back, self.stays = f"back-{self.tag}", f"stays-{self.tag}"

    def nodes(self, org: str) -> dict[str, dict]:
        """name -> the fields that matter; each names ``back`` in another place, ``bystander`` in none."""
        return {
            "own": {"userId": self.back, "pushOpenFor": self.back},
            "own_opening": {"userId": self.back, "pushCheck": f"{self.back}:n1"},
            "open_for": {"userId": self.stays, "pushOpenFor": self.back},
            "opening_for": {"userId": self.stays, "pushOpenFor": self.stays, "pushCheck": f"{self.back}:n2"},
            "bystander": {"userId": self.stays, "pushOpenFor": self.stays, "pushCheck": f"{self.stays}:{self.back}"},
        }

    def key(self, org: str, name: str) -> str:
        return f"{name}-{org}"

    async def seed(self) -> None:
        for org in (self.org, self.other):
            with for_org(org, job="test"):
                await self.provider.batch_upsert_nodes(
                    [{"_key": self.key(org, n), "id": self.key(org, n), "orgId": org, "email": f"{n}-{org}@x.io", "isActive": True,
                      "pushOwnerAccount": self.back, "pushOwnerLife": "life", "pushAddresses": ["a@x.io"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **f}
                     for n, f in self.nodes(org).items()], USERS)

    async def doors(self, org: str) -> dict[str, tuple]:
        """The door fields of each node. One write takes all five or none, as an older users schema demands."""
        with for_org(org, job="test"):
            out = {}
            for n in self.nodes(org):
                d = await self.provider.get_document(self.key(org, n), USERS)
                out[n] = (d.get("pushOpenFor"), d.get("pushCheck"))
                left = {f for f in ("pushOpenFor", "pushCheck", "pushOwnerAccount", "pushOwnerLife", "pushAddresses") if f in d}
                if left:
                    assert (d["pushOwnerAccount"], d["pushOwnerLife"], d["pushAddresses"]) == (self.back, "life", ["a@x.io"])
            return out

    def seeded(self, org: str) -> dict[str, tuple]:
        return {n: (f.get("pushOpenFor"), f.get("pushCheck")) for n, f in self.nodes(org).items()}

    async def clean(self) -> None:
        for org in (self.org, self.other):
            with for_org(org, job="test"):
                await self.provider.delete_nodes_and_edges([self.key(org, n) for n in self.nodes(org)], USERS)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    provider = await _connect(request.param, monkeypatch)
    w = World(provider)
    try:
        await w.seed()
        yield w
    finally:
        await w.clean()
        await provider.disconnect()
        if db := getattr(provider, "_db", None):
            await db.close()


async def test_closes_every_node_that_names_the_account(world: World) -> None:
    with for_org(world.org, job="test"):
        assert await world.provider.close_push_doors(world.org, [world.back]) == 4
    bystander = world.seeded(world.org)["bystander"]
    closed = dict.fromkeys(("own", "own_opening", "open_for", "opening_for"), (None, None))
    assert await world.doors(world.org) == {**closed, "bystander": bystander}
    # Again: the nodes that still name it, nothing else to change.
    with for_org(world.org, job="test"):
        assert await world.provider.close_push_doors(world.org, [world.back]) == 2
    assert await world.doors(world.org) == {**closed, "bystander": bystander}


async def test_leaves_the_same_account_ids_of_another_organisation_alone(world: World) -> None:
    with for_org(world.org, job="test"):
        await world.provider.close_push_doors(world.org, [world.back, world.stays])
    assert await world.doors(world.other) == world.seeded(world.other)


async def test_an_unknown_account_or_no_organisation_closes_nothing(world: World) -> None:
    with for_org(world.org, job="test"):
        assert await world.provider.close_push_doors(world.org, ["nobody", "%", "' OR true"]) == 0
        try:
            assert await world.provider.close_push_doors("", [world.back]) == 0
        except Exception:
            logger.info("refused")
    assert await world.doors(world.org) == world.seeded(world.org)
    assert await world.doors(world.other) == world.seeded(world.other)


async def test_another_organisation_than_the_bound_one_is_refused(world: World) -> None:
    with for_org(world.org, job="test"), pytest.raises(Exception, match="(?i)org"):
        await world.provider.close_push_doors(world.other, [world.back])
    assert await world.doors(world.other) == world.seeded(world.other)


@pytest.mark.parametrize("world", ["arango"], indirect=True)    # the store that checks a schema of its own
async def test_closes_under_the_users_schema_of_an_older_release(world: World) -> None:
    client = world.provider.http_client
    await client.update_collection_schema(USERS, user_schema)
    older = copy.deepcopy(user_schema)
    for field in ("pushOpenFor", "pushCheck", "pushOwnerAccount", "pushOwnerLife", "pushAddresses"):
        older["rule"]["properties"].pop(field)
    own = world.key(world.org, "own")
    try:
        assert await client.update_collection_schema(USERS, older)
        with for_org(world.org, job="test"):
            # A write that leaves one of the fields is refused.
            with pytest.raises(Exception, match="(?i)schema|1620|400"):
                await world.provider.batch_update_nodes([{"_key": own, "id": own, "pushOpenFor": None}], USERS)
            assert await world.provider.close_push_doors(world.org, [world.back]) == 4
            await world.provider.batch_update_nodes([{"_key": own, "id": own, "fullName": "Ann"}], USERS)
        assert (await world.doors(world.org))["own"] == (None, None)
    finally:
        await client.update_collection_schema(USERS, user_schema)

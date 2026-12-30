"""A person with an account in the organization and none at the source, whom a re-index is granting files: the two
organizations they are stored in and what is asked of them afterwards. Used by the Drive and Dropbox re-index
contracts."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import uuid
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

USERS, APPS = CollectionNames.USERS.value, CollectionNames.APPS.value


async def _as_organization(org_id: str, work: Callable[[], Awaitable[None]]) -> None:
    """``work`` bound to ``org_id``, apart from whatever organization the caller is bound to."""
    async def bound() -> None:
        with for_org(org_id, job="reindex-outsider-it"):
            await work()

    await asyncio.create_task(bound(), context=contextvars.Context())


class Organizations:
    """The connector's organization and a second one, which holds a person with the same email and its own connector."""

    def __init__(self, graph: Any, run: str, connector_id: str, app: dict) -> None:  # noqa: ANN401 - IGraphDBProvider
        self.graph, self.connector_id, self.app = graph, connector_id, app
        self.org_id, self.other_org_id = uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]
        self.outsider = f"dana-{run}@partner.test"
        self.dana, self.other_dana = f"dana-{run}", f"dana2-{run}"
        self.other_connector_id = f"{connector_id}-other"
        self.people: list[str] = [self.dana]

    async def make(self, members: dict[str, str]) -> None:
        """``members``: the further people of the connector's organization, by key, with their emails."""
        stamps = {"createdAtTimestamp": get_epoch_timestamp_in_ms(), "updatedAtTimestamp": get_epoch_timestamp_in_ms()}
        self.people += list(members)
        for org_id, connector_id, users in (
            (self.org_id, self.connector_id, {**members, self.dana: self.outsider}),
            (self.other_org_id, self.other_connector_id, {self.other_dana: self.outsider}),
        ):
            async def store(org_id: str = org_id, connector_id: str = connector_id, users: dict = users) -> None:
                assert await self.graph.batch_upsert_nodes(
                    [{"id": org_id, "name": "Acme", "accountType": "enterprise", "isActive": True, **stamps}],
                    collection=CollectionNames.ORGS.value)
                assert await self.graph.batch_upsert_nodes(
                    [{**self.app, "id": connector_id, "orgId": org_id, **stamps}], collection=APPS)
                assert await self.graph.batch_upsert_nodes(
                    [{"id": k, "userId": k, "orgId": org_id, "email": e, "isActive": True, **stamps}
                     for k, e in users.items()], collection=USERS)
                assert await self.graph.batch_create_edges(
                    [{"from_id": k, "from_collection": USERS, "to_id": org_id,
                      "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION", **stamps}
                     for k in users], collection=CollectionNames.BELONGS_TO.value)

            await _as_organization(org_id, store)

    async def remove(self) -> None:
        for org_id, connector_id, users in (
            (self.org_id, self.connector_id, self.people),
            (self.other_org_id, self.other_connector_id, [self.other_dana]),
        ):
            async def delete(org_id: str = org_id, connector_id: str = connector_id, users: list = users) -> None:
                with contextlib.suppress(Exception):
                    await self.graph.delete_connector_instance(connector_id, org_id)
                for collection, ids in ((USERS, users), (CollectionNames.ORGS.value, [org_id])):
                    with contextlib.suppress(Exception):
                        await self.graph.delete_nodes(ids, collection)

            await _as_organization(org_id, delete)

    async def is_member(self) -> bool:
        return bool(await self.graph.get_edges_from_node(
            f"{USERS}/{self.dana}", CollectionNames.USER_APP_RELATION.value, raise_on_error=True))

    async def drop_membership(self) -> bool:
        """What a later pass of the membership reaper does once no grant keeps it (its first pass only marks it).
        Returns whether the membership is gone."""
        with for_org(self.org_id, job="reindex-outsider-it"):
            await self.graph.delete_edge(
                self.dana, USERS, self.connector_id, APPS, CollectionNames.USER_APP_RELATION.value)
            return not await self.is_member()

    async def check(self, processor: Any, records: dict[str, str], granted: list[str]) -> None:  # noqa: ANN401
        """``records``: id by name. The person has a grant on exactly the ``granted`` of them, is a member of the
        connector exactly when there is one, and can open exactly those; the second organization has none of it."""
        have = sorted([
            name for name, record_id in records.items()
            if self.outsider in (await processor.get_roles_on_record(record_id))[0]
        ])
        assert have == sorted(granted), f"granted {have}, expected {sorted(granted)}"
        member = await self.is_member()
        assert member == bool(granted), f"granted {have}, member of the connector: {member}"
        opens = (await self.graph.check_access(self.dana, self.org_id, node_ids=list(records.values()))).node_ids
        assert sorted(n for n, i in records.items() if i in opens) == sorted(granted), "what the person can open"

        async def untouched() -> None:
            assert not await self.graph.get_edges_from_node(
                f"{USERS}/{self.other_dana}", CollectionNames.USER_APP_RELATION.value, raise_on_error=True)
            assert not await self.graph.get_edges_to_node(
                f"{APPS}/{self.other_connector_id}", CollectionNames.USER_APP_RELATION.value, raise_on_error=True)
            assert not (await self.graph.check_access(
                self.other_dana, self.other_org_id, node_ids=list(records.values()))).node_ids

        await _as_organization(self.other_org_id, untouched)

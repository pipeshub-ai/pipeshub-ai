"""Whole per-person Notion syncs on real graph stores: who can open which page after a refused sign-in, an account of
another workspace, a listing cut short, a run that dies halfway and a view gone stale.

Runs on what ``NEO4J_IT_URI`` and ``ARANGO_IT_URL`` name; without them each case skips.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.core.base.user_access import (
    STALE_AFTER_MS,
    UserConnection,
    get_connection,
    save_connection,
)
from app.connectors.sources.notion.connector import NotionConnector
from app.connectors.sources.notion.per_user import active_connection
from app.models.entities import RecordType, WebpageRecord
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.authenticator_link_support import MemoryConfig
from tests.integration.graph_db.test_authenticator_link_real_backends import (  # noqa: F401  (world is a fixture)
    logger,
    world,
)
from tests.support.log_capture import logged_line

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.integration.graph_db.authenticator_link_support import LinkWorld

pytestmark = pytest.mark.integration
MOD = "app.connectors.sources.notion.connector"


class Config(MemoryConfig):
    """The memory store with the read-modify-write that a stored connection needs."""

    async def update_config(self, key: str, mutate: Callable[[Any], Any], **_: object) -> bool:
        return await self.set_config(key, mutate(await self.get_config(key)))

    async def delete_config(self, key: str, **_: object) -> bool:
        self.values.pop(key, None)
        return True


class Notion:
    """Each person's own view, by the name their token carries."""

    def __init__(self, run: str) -> None:
        self.run = run
        self.pages: dict[str, set[str]] = {}
        self.workspace: dict[str, str] = {}
        self.refused: set[str] = set()
        self.cut: set[str] = set()
        self.dies: set[str] = set()

    @staticmethod
    def _answer(status: int, body: dict[str, Any]) -> MagicMock:
        return MagicMock(success=status == 200, status_code=status, error=None if status == 200 else "error",
                         data=MagicMock(json=lambda: body, status=status))

    async def client(self) -> MagicMock:
        connection = active_connection()
        name = connection.token if connection else "connector"
        source = MagicMock()

        async def me() -> MagicMock:
            if name in self.dies:
                raise asyncio.CancelledError
            if name in self.refused:
                return self._answer(401, {})
            return self._answer(200, {"type": "bot", "bot": {
                "workspace_id": self.workspace.get(name, f"ws-{self.run}"),
                "owner": {"type": "user", "user": {"id": f"n-{name}"}}}})

        async def search(request_body: dict[str, Any]) -> MagicMock:
            if name in self.cut:
                return self._answer(500, {})
            kind = request_body["filter"]["value"]
            return self._answer(200, {"has_more": False, "results": [
                {"object": "page", "id": f"ext-{p}-{self.run}"} for p in sorted(self.pages.get(name, ()))
            ] if kind == "page" else []})

        async def page(page_id: str, *_: object, **__: object) -> MagicMock:
            shown = {f"ext-{p}-{self.run}" for p in self.pages.get(name, ())}
            return self._answer(200, {"object": "page", "id": page_id}) if page_id in shown else self._answer(
                404, {"object": "error", "code": "object_not_found"})

        source.retrieve_bot_user, source.search, source.retrieve_page = me, search, page
        return source


async def each_person_keeps_only_what_their_own_account_shows(w: LinkWorld, caplog: pytest.LogCaptureFixture) -> None:
    ann, bob = "creator", "peer"
    w.config = Config()
    await w.config.set_config(f"/services/connectors/{w.connector_id}/config", {"sync": {"accessMode": "per_user"}})
    for connector_id, kind in ((w.connector_id, "Notion"), (w.other_connector_id, "Slack")):
        assert await w.graph.update_node(connector_id, CollectionNames.APPS.value, {"name": kind})
    assert await w.graph.update_node(
        w.connector_id, CollectionNames.APPS.value, {"type": Connectors.NOTION.value, "appGroup": "Notion"})
    assert await w.graph.batch_create_edges([
        {"from_id": w.user(n)[1], "from_collection": CollectionNames.USERS.value, "to_id": w.org_id,
         "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION"} for n in (ann, bob)],
        CollectionNames.BELONGS_TO.value)
    assert await w.graph.batch_create_edges([
        {"from_id": w.org_id, "from_collection": CollectionNames.ORGS.value, "to_id": c,
         "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": get_epoch_timestamp_in_ms()} for c in (w.connector_id, w.other_connector_id)],
        CollectionNames.ORG_APP_RELATION.value)
    processor, notion = w.processor(), Notion(w.run)
    now = get_epoch_timestamp_in_ms()
    ids = {name: f"{name}-{w.run}" for name in ("a", "b", "both", "elsewhere")}

    def record(name: str, connector_id: str, connector_name: Connectors) -> WebpageRecord:
        return WebpageRecord(
            id=ids[name], org_id=w.org_id, record_name=name, record_type=RecordType.WEBPAGE,
            external_record_id=f"ext-{name}-{w.run}", version=1, origin=OriginTypes.CONNECTOR, connector_name=connector_name,
            connector_id=connector_id, inherit_permissions=False, created_at=now, updated_at=now,
            source_created_at=now, source_updated_at=now)

    connector = NotionConnector(
        logger=logger, data_entities_processor=processor, data_store_provider=processor.data_store_provider,
        config_service=w.config, connector_id=w.connector_id, scope="team", created_by=w.creator[0])
    connector.workspace_id = f"ws-{w.run}"
    connector._get_fresh_datasource = notion.client
    for name in ("_assert_required_capabilities", "_ensure_workspace_from_bot", "_load_bot_user_ids", "_save_member_list",
                 "_sync_objects_by_type", "_recheck_page_comments", "_refresh_touched_data_sources",
                 "_sweep_placeholder_records", "_connect_through_connector_sign_in", "_load_filters", "_ask_to_connect",
                 "_refresh_user_token"):
        setattr(connector, name, AsyncMock(return_value=False))
    connector._is_read_again = MagicMock(return_value=False)
    connector._stored_pages_to_save_again = MagicMock(return_value=[])
    connector._indexing_wanted = MagicMock(return_value=True)
    connector._delete_records_nobody_sees = AsyncMock()
    connector._load_access_mode = AsyncMock(return_value=True)

    await connector._prepare_per_user_workspace()
    await processor.on_new_records([(record(n, w.connector_id, Connectors.NOTION), []) for n in ("a", "b", "both")])
    # Ann's grant on another connector's record is not this connector's to take.
    await processor.on_new_records([(record("elsewhere", w.other_connector_id, Connectors.SLACK_WORKSPACE), [
        Permission(email=w.user(ann)[2], type=PermissionType.READ, entity_type=EntityType.USER)])])

    async def grants(name: str) -> set[str]:
        edges = await w.graph.get_edges_from_node(f"users/{w.user(name)[1]}", CollectionNames.PERMISSION.value)
        held = {e["_to"].split("/", 1)[1] for e in edges or []}
        return {n for n, i in ids.items() if i in held}

    async def opens(name: str) -> set[str]:
        found = await w.graph.check_access(w.user(name)[1], w.org_id, node_ids=[ids[n] for n in ("a", "b", "both")])
        return {n for n, i in ids.items() if i in set(found.node_ids)}

    async def connect(name: str, *, listed_at: int = now) -> None:
        uid, _, email = w.user(name)
        previous = await get_connection(w.config, w.connector_id, uid)
        assert await save_connection(w.config, w.connector_id, UserConnection(
            user_id=uid, email=email, token=name, source_user_id=f"n-{name}", source_email=email,
            workspace_id=connector.workspace_id, connected_at=(previous.connected_at + 1 if previous else now),
            last_complete_listing_at=listed_at)) is not False

    async def sync() -> None:
        with patch(f"{MOD}.load_connector_filters", new=AsyncMock(return_value=(MagicMock(), MagicMock()))):
            await connector._run_sync_once()

    notion.pages = {ann: {"a", "both"}, bob: {"b", "both"}, "connector": set()}
    await connect(ann)
    await connect(bob)
    await sync()
    assert (await opens(ann), await opens(bob)) == ({"a", "both"}, {"b", "both"})

    # Cut short: nothing is given and nothing they still hold is taken.
    notion.cut, notion.pages[ann] = {ann}, {"a", "both", "b"}
    await sync()
    assert (await opens(ann), await opens(bob)) == ({"a", "both"}, {"b", "both"})
    assert not connector.full_sync_coverage().complete
    notion.cut, notion.pages[ann] = set(), {"a", "both"}

    # The token turns out to be of another workspace.
    notion.workspace = {ann: "ws-other"}
    await sync()
    assert (await opens(ann), await opens(bob)) == (set(), {"b", "both"})
    assert await grants(ann) == {"elsewhere"}
    notion.workspace = {}
    await sync()
    assert await opens(ann) == set(), "a refused account stays out until its owner connects again"

    await connect(ann)
    await sync()
    assert await opens(ann) == {"a", "both"}

    # Notion refuses the token.
    notion.refused = {ann}
    await sync()
    assert (await opens(ann), await opens(bob)) == (set(), {"b", "both"})
    assert await grants(ann) == {"elsewhere"}
    notion.refused = set()
    await connect(ann)

    # Each lost a page, and the run dies in one person's pass. Nobody gains, and the next run settles both.
    notion.pages, notion.dies = {ann: {"both"}, bob: {"both"}}, {bob}
    with pytest.raises(asyncio.CancelledError):
        await sync()
    assert await opens(ann) <= {"both"} and await opens(bob) <= {"b", "both"}
    notion.dies = set()
    await sync()
    assert (await opens(ann), await opens(bob)) == ({"both"}, {"both"})

    # No whole listing for longer than the limit.
    await connect(ann, listed_at=now - STALE_AFTER_MS - 60_000)
    notion.cut = {ann}
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=logger.name):
        await sync()
    # Still connected: what took the pages is the age of her last whole listing.
    logged_line(caplog.records, logging.WARNING, "no recent complete listing", w.user(ann)[0])
    assert (await get_connection(w.config, w.connector_id, w.user(ann)[0])).active
    assert (await opens(ann), await opens(bob)) == (set(), {"both"})
    assert await grants(ann) == {"elsewhere"}


async def test_each_person_keeps_only_what_their_own_account_shows(world: LinkWorld, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    await each_person_keeps_only_what_their_own_account_shows(world, caplog)

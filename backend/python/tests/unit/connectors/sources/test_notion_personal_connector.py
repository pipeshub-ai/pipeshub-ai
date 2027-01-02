"""Unit tests for the Notion Personal connector.

The behaviour that matters here is the permission model: a personal instance must
grant access only through the creator-owned ConnectorGroup, and must never
enumerate or grant to the Notion workspace's members the way the team connector
does.
"""

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.notion_personal.connector import NotionPersonalConnector
from tests.support.log_capture import assert_not_logged, logged_line

_FILTERS = "app.connectors.sources.notion_personal.connector.load_connector_filters"


def _make_connector() -> NotionPersonalConnector:
    logger = MagicMock()
    data_entities_processor = MagicMock()
    data_entities_processor.org_id = "org-1"
    data_entities_processor.on_new_app_users = AsyncMock()
    data_entities_processor.on_new_records = AsyncMock()
    data_entities_processor.on_record_content_update = AsyncMock()
    data_entities_processor.on_new_record_groups = AsyncMock()
    data_entities_processor.get_records_by_record_type = AsyncMock(return_value=[])

    data_store_provider = MagicMock()
    mock_tx = MagicMock()
    mock_tx.get_record_by_external_id = AsyncMock(return_value=None)
    mock_tx.get_record_group_by_external_id = AsyncMock(return_value=None)
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=None)
    data_store_provider.transaction.return_value = mock_tx

    connector = NotionPersonalConnector(
        logger=logger,
        data_entities_processor=data_entities_processor,
        data_store_provider=data_store_provider,
        config_service=AsyncMock(),
        connector_id="notion-personal-1",
        scope="personal",
        created_by="user-1",
    )
    connector._mock_tx = mock_tx
    return connector


def _bot_response(workspace_id: str | None = "ws-1") -> MagicMock:
    bot = {"workspace_name": "My Workspace"}
    if workspace_id is not None:
        bot["workspace_id"] = workspace_id
    response = MagicMock()
    response.success = True
    response.data = MagicMock()
    response.data.json = MagicMock(return_value={"object": "user", "type": "bot", "bot": bot})
    return response


class TestNotionPersonalIdentity:
    def test_uses_its_own_connector_name(self):
        """Records must not be stamped as belonging to the team Notion connector."""
        connector = _make_connector()
        assert connector.connector_name == Connectors.NOTION_PERSONAL
        assert connector.app.get_app_name() == Connectors.NOTION_PERSONAL

    def test_registered_in_factory(self):
        # The factory imports every connector module, so it needs the full
        # optional-dependency set (crawl4ai, talon, ...) that a lean local venv
        # may not have. Runs in CI, skips where those are absent.
        factory = pytest.importorskip(
            "app.connectors.core.factory.connector_factory",
            reason="factory pulls in every connector's optional dependencies",
        )

        from app.connectors.sources.notion.connector import NotionConnector

        get = factory.ConnectorFactory.get_connector_class
        assert get("notionpersonal") is NotionPersonalConnector
        # The team connector must still resolve to the team class.
        assert get("notion") is NotionConnector

    def test_resolves_its_own_shared_oauth_app_key(self):
        """Shared OAuth apps are stored per connector type. Looking under the team
        connector's key finds no match for a personal instance's oauthConfigId and
        fails with 'Client ID, client secret, and redirect URI required'."""
        from app.connectors.sources.notion.connector import NotionConnector

        assert _make_connector()._oauth_config_type() == "notionpersonal"

        team = NotionConnector(
            logger=MagicMock(),
            data_entities_processor=MagicMock(),
            data_store_provider=MagicMock(),
            config_service=AsyncMock(),
            connector_id="notion-team-1",
            scope="team",
            created_by="user-1",
        )
        assert team._oauth_config_type() == "notion"

    @pytest.mark.asyncio
    async def test_init_passes_its_own_oauth_key_to_the_client(self):
        connector = _make_connector()
        build = AsyncMock(return_value=MagicMock())
        with patch(
            "app.connectors.sources.notion.connector.NotionClient.build_from_services", build
        ), patch("app.connectors.sources.notion.connector.NotionDataSource"        ), patch.object(
            NotionPersonalConnector, "_load_creator_email", new=AsyncMock()
        ):
            assert await connector.init() is True
        assert build.await_args.kwargs["connector_type"] == "notionpersonal"

    def test_declares_its_own_rate_limit(self):
        """_connector_metadata is per-class, so the team connector's resilience
        config is NOT inherited — without its own, this connector would hit
        Notion's ~3 req/s limit with no limiter and no retry."""
        from app.connectors.sources.notion.connector import NotionConnector

        personal = NotionPersonalConnector._connector_metadata["resilienceConfig"]
        assert personal.get("rate_limit") == 3
        assert personal == NotionConnector._connector_metadata["resilienceConfig"]

    def test_declares_personal_scope_and_its_own_info(self):
        metadata = NotionPersonalConnector._connector_metadata
        assert metadata["connectorScopes"] == ["personal"]
        assert "Only you" in metadata["connectorInfo"]
        assert "accessMode" not in [f["name"] for f in metadata["config"]["sync"]["customFields"]]


class TestNotionTeamWarning:
    """The team connector's callout and access field are where a user is told who can search what it
    syncs. The callout sits above connectors of both access modes, so it has to be true for each."""

    def test_team_connector_info_is_true_for_both_access_modes(self) -> None:
        from app.connectors.sources.notion.connector import NotionConnector

        info = NotionConnector._connector_metadata["connectorInfo"]
        assert info.startswith(
            "Who can search what this connector syncs: only people who connect their own Notion account (the "
            "default for a new connector), or Notion workspace members in your organization (matched by email)."
        )
        assert "Everyone in your organization" not in info
        assert "only the pages they share from that account" in info
        assert "Notion Personal" in info
        assert "cannot be restricted" not in info
        assert "everyone in your Notion workspace" not in info
        # The shared per-user-ACL copy is false for Notion: the API exposes no
        # per-page sharing, so it must not come back.
        assert "identifies users by email" not in info

    def test_access_choice_is_required_in_its_own_section(self) -> None:
        from app.connectors.sources.notion.connector import NotionConnector

        sync = NotionConnector._connector_metadata["config"]["sync"]
        field = next(f for f in sync["customFields"] if f["name"] == "accessMode")
        # Not required (no save may start failing), and not labelled "(optional)" either.
        assert field["required"] is False
        assert field["hideOptional"] is True
        assert field["optionLabels"]["workspace"] == "Notion workspace members in your organization"
        assert "matched by email" in field["description"]
        assert "Everyone in your organization" not in field["description"]
        assert field["group"] == "access"
        assert [g["name"] for g in sync["customFieldGroups"]] == ["access"]
        # The default for new connectors only; one saved without a value still runs in workspace mode.
        assert field["defaultValue"] == "per_user"
        assert field["options"] == ["per_user", "workspace"]
        assert "integration" not in field["description"]

    def test_a_save_with_no_or_a_blank_access_choice_is_accepted_and_means_the_workspace(self) -> None:
        from app.connectors.core.base.user_access import access_mode
        from app.connectors.core.registry.sync_field_validation import (
            sync_custom_field_problems,
        )
        from app.connectors.sources.notion.connector import NotionConnector

        fields = NotionConnector._connector_metadata["config"]["sync"]["customFields"]
        assert sync_custom_field_problems(fields, {}, {}) == []
        assert sync_custom_field_problems(fields, {"accessMode": "per_user"}, {}) == []
        assert sync_custom_field_problems(fields, {"accessMode": ""}, {}) == []
        assert sync_custom_field_problems(fields, {}, {"accessMode": ""}) == []
        assert access_mode({"sync": {"accessMode": ""}}) == "workspace"
        assert sync_custom_field_problems(fields, {"accessMode": ["per_user"]}, {}) == [
            "Who can see synced pages: Choose one of the listed options."
        ]

    def test_access_strings_match_en_us(self) -> None:
        """The frontend shows these keys instead of the schema text, so the English must not drift."""
        from app.connectors.sources.notion.connector import NotionConnector

        locale = Path(__file__).resolve().parents[6] / "frontend/lib/i18n/locales/en-US.json"
        strings = json.loads(locale.read_text(encoding="utf-8"))["workspace"]["connectors"]
        sync = NotionConnector._connector_metadata["config"]["sync"]
        field = next(f for f in sync["customFields"] if f["name"] == "accessMode")
        assert strings["fields"]["notion"]["accessMode"] == {
            "label": field["displayName"],
            "help": field["description"],
            # Shown by the form and the settings tab when the workspace option is chosen.
            "warning": strings["fields"]["notion"]["accessMode"]["warning"],
            "options": field["optionLabels"],
        }
        assert "including pages they can't open in Notion" in strings["fields"]["notion"]["accessMode"]["warning"]
        assert field["optionLabels"]["per_user"] in strings["fields"]["notion"]["accessMode"]["warning"]
        assert strings["fieldGroups"]["notion"]["access"]["title"] == sync["customFieldGroups"][0]["displayName"]

    def test_team_connector_links_to_the_personal_one(self):
        """The frontend resolves the link by `type`, so a rename must break here."""
        from app.connectors.sources.notion.connector import NotionConnector

        config = NotionConnector._connector_metadata["config"]
        assert config["personalConnectorType"] == NotionPersonalConnector._connector_metadata["name"]

    def test_team_connector_does_not_gate_setup_on_admin_access(self):
        """personalConnectorType supplies the link; it must not trigger the admin dialog."""
        from app.connectors.sources.notion.connector import NotionConnector

        assert NotionConnector._connector_metadata["config"]["isAdminAccessRequired"] is False


class TestNotionPersonalBots:
    @pytest.mark.asyncio
    async def test_a_reindex_before_any_sync_learns_its_own_bot_without_listing_members(self) -> None:
        connector = _make_connector()
        response = _bot_response("ws-1")
        response.data.json.return_value = {**response.data.json.return_value, "id": "bot-own"}
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=response)
        datasource.list_users = AsyncMock()
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)

        await connector._load_bot_user_ids()

        assert connector._bot_user_ids == {"bot-own"} and connector._bot_ids_complete is True
        datasource.list_users.assert_not_called()


class TestNotionPersonalWorkspaceResolution:
    @pytest.mark.asyncio
    async def test_sync_users_resolves_workspace_without_listing_members(self):
        connector = _make_connector()
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=_bot_response("ws-1"))
        datasource.list_users = AsyncMock()
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)

        await connector._sync_users()

        assert connector.workspace_id == "ws-1"
        assert connector.workspace_name == "My Workspace"
        datasource.list_users.assert_not_called()
        connector.data_entities_processor.on_new_app_users.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_users_logs_the_workspace_id_and_not_its_name(self, caplog: pytest.LogCaptureFixture) -> None:
        """A workspace is often named after its owner; the group keeps the name, the logs do not."""
        connector = _make_connector()
        connector.logger = logging.getLogger("test.notion_personal.workspace_name")
        caplog.set_level(logging.DEBUG, logger=connector.logger.name)
        response = _bot_response("ws-1")
        response.data.json.return_value["bot"]["workspace_name"] = "Dana Reyes's Notion"
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=response)
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)

        await connector._sync_users()

        assert_not_logged(caplog.records, "Dana", "Reyes")
        logged_line(caplog.records, logging.INFO, "ws-1")
        group = connector.data_entities_processor.on_new_record_groups.await_args.args[0][0][0]
        assert group.name == "Dana Reyes's Notion"

    @pytest.mark.asyncio
    async def test_sync_users_raises_when_workspace_id_missing(self):
        connector = _make_connector()
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=_bot_response(workspace_id=None))
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)

        with pytest.raises(Exception, match="workspace_id"):
            await connector._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_raises_on_api_failure(self):
        connector = _make_connector()
        failed = MagicMock()
        failed.success = False
        failed.error = "unauthorized"
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=failed)
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)

        with pytest.raises(Exception, match="unauthorized"):
            await connector._sync_users()


class TestNotionPersonalPermissions:
    @pytest.mark.asyncio
    async def test_workspace_group_carries_only_the_connector_group_permission(self):
        connector = _make_connector()
        connector.workspace_id = "ws-1"
        connector.workspace_name = "My Workspace"

        await connector._apply_creator_workspace_permission()

        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()
        record_group, perms = (
            connector.data_entities_processor.on_new_record_groups.call_args[0][0][0]
        )
        assert perms == []
        assert record_group.inherit_permissions is True
        assert record_group.connector_name == Connectors.NOTION_PERSONAL

    @pytest.mark.asyncio
    async def test_no_creator_group_grants_nothing_rather_than_everyone(self):
        connector = _make_connector()
        connector.workspace_id = "ws-1"
        connector.workspace_name = "My Workspace"
        connector._connector_group_permission = None

        await connector._apply_creator_workspace_permission()

        _rg, perms = (
            connector.data_entities_processor.on_new_record_groups.call_args[0][0][0]
        )
        assert perms == []

    @pytest.mark.asyncio
    async def test_run_sync_materializes_group_before_syncing_objects(self):
        """Order matters: on_new_record_groups drops a GROUP permission that isn't upserted yet."""
        connector = _make_connector()
        calls = []

        connector.creator_email = "creator@example.com"
        connector.ensure_creator_user_app_relation = AsyncMock(
            side_effect=lambda: calls.append("ensure_group")
        )
        connector._sync_users = AsyncMock(side_effect=lambda: calls.append("sync_users"))
        connector._get_fresh_datasource = AsyncMock()
        connector._assert_required_capabilities = AsyncMock()
        connector._sync_objects_by_type = AsyncMock(
            side_effect=lambda kind: calls.append(f"sync_{kind}")
        )
        # This run_sync does not call super(), so the sweep is wired in separately here;
        # without it the personal connector keeps accumulating UUID-named parent stubs.
        connector._sweep_placeholder_records = AsyncMock(
            side_effect=lambda: calls.append("sweep")
        )
        connector._retire_leftover_database_records = AsyncMock(
            side_effect=lambda: calls.append("retire")
        )

        with patch(_FILTERS, new=AsyncMock(return_value=(MagicMock(), MagicMock()))):
            await connector.run_sync()

        assert calls == [
            "ensure_group", "sync_users", "sync_data_source", "sync_page", "sweep", "retire",
        ]

    @pytest.mark.asyncio
    async def test_run_sync_continues_without_creator_email(self):
        connector = _make_connector()
        connector.creator_email = None
        connector._load_creator_email = AsyncMock()
        connector._get_fresh_datasource = AsyncMock()
        connector._assert_required_capabilities = AsyncMock()
        connector.ensure_creator_user_app_relation = AsyncMock()
        connector._sync_users = AsyncMock()
        connector._sync_objects_by_type = AsyncMock()

        with patch(_FILTERS, new=AsyncMock(return_value=(MagicMock(), MagicMock()))):
            await connector.run_sync()

        connector.ensure_creator_user_app_relation.assert_not_awaited()
        connector.logger.warning.assert_called()

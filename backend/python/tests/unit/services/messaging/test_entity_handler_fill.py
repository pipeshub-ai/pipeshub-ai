"""Tests filling the remaining coverage gaps in EntityEventService.

Targets lines 523-524, 534-535, 655-656, and 730-731 in
``app/services/messaging/kafka/handlers/entity.py``.

The existing ``test_entity_handler_coverage.py`` patches the connector class
with a bare MagicMock, which silently auto-creates ``_connector_metadata`` on
attribute access — so the ``if not hasattr(...)`` guard at line 654 is never
actually taken. Here we patch with real classes so attribute lookup behaves
realistically.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.messaging.kafka.handlers.entity import EntityEventService
from app.utils.logger import log_record_fields


def _make_service(*, strict_container: bool = False) -> EntityEventService:
    """Build an EntityEventService. If ``strict_container`` is True, the app
    container is a plain object so ``hasattr(container, 'connectors_map')``
    actually returns False until we assign it."""
    logger = MagicMock(spec=logging.Logger)
    graph_provider = AsyncMock()
    if strict_container:
        class _Container:
            pass
        app_container = _Container()
        app_container.config_service = MagicMock(return_value=AsyncMock())
        app_container.data_store = AsyncMock()
        app_container.messaging_producer = AsyncMock()
        app_container.connector_notification_service = MagicMock(return_value=MagicMock())
    else:
        app_container = MagicMock()
        app_container.messaging_producer = AsyncMock()
        app_container.config_service.return_value = AsyncMock()
        app_container.data_store = AsyncMock()
    return EntityEventService(logger, graph_provider, app_container)


class TestCreateAllTeamForOrgException:
    """Lines 523-524: exception during ``batch_upsert_nodes`` is logged and swallowed."""

    @pytest.mark.asyncio
    async def test_exception_logged_and_swallowed(self, caplog):
        svc = _make_service()
        svc.logger = logging.getLogger("test_entity_handler_fill")
        svc.graph_provider.batch_upsert_nodes = AsyncMock(
            side_effect=RuntimeError("arango down"),
        )
        # Must not raise
        with caplog.at_level(logging.DEBUG, logger=svc.logger.name):
            result = await svc._create_all_team_for_org("org-1", "u1")
        assert result is None
        [record] = [r for r in caplog.records if r.name == svc.logger.name]
        fields = log_record_fields(record)
        assert record.getMessage() == "entity_event.step_failed"
        assert fields["step"] == "create_all_team"
        assert "arango down" in fields["error_message"]

    @pytest.mark.asyncio
    async def test_defaults_created_by_to_system(self):
        svc = _make_service()
        svc.graph_provider.batch_upsert_nodes = AsyncMock()
        await svc._create_all_team_for_org("org-1")
        args, _ = svc.graph_provider.batch_upsert_nodes.call_args
        nodes = args[0]
        assert nodes[0]["createdBy"] == "system"


class TestGetOrCreateAllTeamAndAddUserException:
    """Lines 534-535: exception during ``add_user_to_all_team`` is logged and swallowed."""

    @pytest.mark.asyncio
    async def test_exception_logged_and_swallowed(self):
        svc = _make_service()
        svc.graph_provider.add_user_to_all_team = AsyncMock(
            side_effect=RuntimeError("edge failed"),
        )
        result = await svc._get_or_create_all_team_and_add_user(
            "org-1", "user-key-1",
        )
        assert result is None
        svc.logger.error.assert_called_once()
        # Verify the exc_info=True kwarg was used (matches source)
        _, kwargs = svc.logger.error.call_args
        assert kwargs.get("exc_info") is True

    @pytest.mark.asyncio
    async def test_success_logs_info(self):
        svc = _make_service()
        svc.graph_provider.add_user_to_all_team = AsyncMock()
        await svc._get_or_create_all_team_and_add_user(
            "org-1", "user-key-1",
        )
        svc.graph_provider.add_user_to_all_team.assert_awaited_once_with(
            "org-1", "user-key-1",
        )


@pytest.mark.skip(reason="Method __create_kb_connector_app_instance removed - KB creation now per-user, not per-org")
class TestCreateKbConnectorNoMetadataReal:
    """Lines 655-656: guard that the class lacks ``_connector_metadata``.

    Using a real class (no auto-attr magic) so ``hasattr`` actually returns False.
    """

    @pytest.mark.asyncio
    async def test_returns_none_when_real_class_has_no_metadata(self):
        class FakeConnector:
            pass

        svc = _make_service()
        svc.graph_provider.get_org_apps = AsyncMock(return_value=[])

        with patch(
            "app.connectors.sources.localKB.connector.KnowledgeBaseConnector",
            FakeConnector,
        ), patch(
            "app.connectors.sources.localKB.connector.KB_CONNECTOR_NAME",
            "kb",
            create=True,
        ):
            result = await svc._create_kb_connector_app_instance("org-1")

        assert result is None
        svc.logger.warning.assert_called_once()
        assert "metadata not found" in svc.logger.warning.call_args[0][0]


@pytest.mark.skip(reason="Method __create_kb_connector_app_instance removed - KB creation now per-user, not per-org")
class TestCreateKbConnectorMissingConnectorsMap:
    """Lines 730-731: ``connectors_map`` attribute missing on app_container.

    Default ``MagicMock`` auto-creates attributes, so the ``hasattr`` guard is
    only meaningfully exercised with a real container object.
    """

    @pytest.mark.asyncio
    async def test_connectors_map_created_when_missing(self):
        svc = _make_service(strict_container=True)
        svc.graph_provider.get_org_apps = AsyncMock(return_value=[])
        svc.graph_provider.batch_upsert_nodes = AsyncMock()
        svc.graph_provider.batch_create_edges = AsyncMock()

        class FakeKB:
            _connector_metadata = {"name": "KB", "appGroup": "Local Storage"}

        with patch(
            "app.connectors.sources.localKB.connector.KnowledgeBaseConnector",
            FakeKB,
        ), patch(
            "app.connectors.sources.localKB.connector.KB_CONNECTOR_NAME",
            "kb",
            create=True,
        ), patch(
            "app.connectors.core.factory.connector_factory.ConnectorFactory"
        ) as mock_factory:
            fake_connector = MagicMock()
            mock_factory.create_and_start_sync = AsyncMock(return_value=fake_connector)

            result = await svc._create_kb_connector_app_instance(
                "org-1", "u1",
            )

        assert result is not None
        assert hasattr(svc.app_container, "connectors_map")
        # The new instance should have been added to the map.
        assert "knowledgeBase_org-1" in svc.app_container.connectors_map
        assert svc.app_container.connectors_map["knowledgeBase_org-1"] is fake_connector
        # The "Creating connectors_map" info log must have fired.
        info_msgs = [c.args[0] for c in svc.logger.info.call_args_list if c.args]
        assert any("Creating connectors_map" in msg for msg in info_msgs)


class TestDefaultKbTransactionRollsBackOnCancellation:
    """A cancellation mid-write must still roll back; an `except Exception`
    here once skipped the rollback and leaked the transaction's Neo4j session
    (a pooled connection, never returned)."""

    @pytest.mark.asyncio
    async def test_cancellation_mid_transaction_rolls_back(self) -> None:
        import asyncio

        svc = _make_service()
        gp = svc.graph_provider
        gp.get_nodes_by_filters = AsyncMock(return_value=[])  # no existing KB -> create path
        gp.begin_transaction = AsyncMock(return_value="txn-kb")
        gp.batch_upsert_nodes = AsyncMock()
        async def _hang(*_a, **_k) -> None:
            await asyncio.sleep(10)  # cancelled here, mid-transaction

        gp.create_edges_if_absent = AsyncMock(side_effect=_hang)

        task = asyncio.create_task(
            svc._get_or_create_knowledge_base("user-key", "user-1", "org-1")
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        gp.rollback_transaction.assert_awaited_once_with("txn-kb")
        gp.commit_transaction.assert_not_awaited()

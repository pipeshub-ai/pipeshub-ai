"""
Unit tests for GraphDBFactory and GraphDBProviderFactory dispatching.

Tests cover:
- GraphDBFactory.create_service: arango dispatch, unsupported type returns None
- GraphDBFactory.create_arango_service: delegates to ArangoService.create
- GraphDBProviderFactory.create_provider: arangodb/neo4j dispatch, unsupported type raises
- GraphDBProviderFactory._create_arango_http_provider: connect success/failure
- GraphDBProviderFactory._create_neo4j_provider: connect success/failure
- create_graph_db_provider convenience function
- a failure reaches the caller without a factory line, and no factory line has an emoji
"""

import logging
import os
import unicodedata
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.graph_db.graph_db_factory import GraphDBFactory
from app.services.graph_db.graph_db_provider_factory import (
    GraphDBProviderFactory,
    check_profile_graph_store,
    create_graph_db_provider,
)
from app.utils.error_class import mark_error
from tests.support.log_capture import assert_not_logged


@pytest.fixture(autouse=True)
def _no_postgresql(monkeypatch: pytest.MonkeyPatch) -> None:
    # with PG_CORE_URL set (a developer shell, a combined job) the profile check would dial PostgreSQL from every factory test
    monkeypatch.delenv("PG_CORE_URL", raising=False)

# ---------------------------------------------------------------------------
# GraphDBFactory
# ---------------------------------------------------------------------------


class TestGraphDBFactoryCreateService:
    """Tests for GraphDBFactory.create_service dispatching."""

    @pytest.mark.asyncio
    @patch(
        "app.services.graph_db.graph_db_factory.ArangoService.create",
        new_callable=AsyncMock,
    )
    async def test_arango_type_dispatches(self, mock_create):
        mock_service = MagicMock()
        mock_create.return_value = mock_service
        mock_logger = MagicMock()
        config = MagicMock()

        result = await GraphDBFactory.create_service("arango", mock_logger, config)
        assert result is mock_service
        mock_create.assert_awaited_once_with(mock_logger, config)

    @pytest.mark.asyncio
    @patch(
        "app.services.graph_db.graph_db_factory.ArangoService.create",
        new_callable=AsyncMock,
    )
    async def test_arango_type_case_insensitive(self, mock_create):
        mock_service = MagicMock()
        mock_create.return_value = mock_service
        mock_logger = MagicMock()
        config = MagicMock()

        result = await GraphDBFactory.create_service("Arango", mock_logger, config)
        assert result is mock_service

    @pytest.mark.asyncio
    @patch(
        "app.services.graph_db.graph_db_factory.ArangoService.create",
        new_callable=AsyncMock,
    )
    async def test_arango_type_uppercase(self, mock_create):
        mock_service = MagicMock()
        mock_create.return_value = mock_service
        mock_logger = MagicMock()
        config = MagicMock()

        result = await GraphDBFactory.create_service("ARANGO", mock_logger, config)
        assert result is mock_service

    @pytest.mark.asyncio
    async def test_unsupported_type_returns_none(self):
        mock_logger = MagicMock()
        config = MagicMock()

        result = await GraphDBFactory.create_service("neo4j", mock_logger, config)
        assert result is None
        mock_logger.error.assert_called_once()

    @pytest.mark.asyncio
    async def test_unsupported_type_empty_string_returns_none(self):
        mock_logger = MagicMock()
        config = MagicMock()

        result = await GraphDBFactory.create_service("", mock_logger, config)
        assert result is None


class TestGraphDBFactoryCreateArangoService:
    """Tests for GraphDBFactory.create_arango_service."""

    @pytest.mark.asyncio
    @patch(
        "app.services.graph_db.graph_db_factory.ArangoService.create",
        new_callable=AsyncMock,
    )
    async def test_delegates_to_arango_service_create(self, mock_create):
        mock_service = MagicMock()
        mock_create.return_value = mock_service
        mock_logger = MagicMock()
        config = MagicMock()

        result = await GraphDBFactory.create_arango_service(mock_logger, config)
        assert result is mock_service
        mock_create.assert_awaited_once_with(mock_logger, config)


# ---------------------------------------------------------------------------
# GraphDBProviderFactory
# ---------------------------------------------------------------------------


class TestGraphDBProviderFactoryCreateProvider:
    """Tests for GraphDBProviderFactory.create_provider dispatching via DATA_STORE env."""

    @pytest.mark.asyncio
    @patch(
        "app.services.graph_db.graph_db_provider_factory.GraphDBProviderFactory._create_arango_http_provider",
        new_callable=AsyncMock,
    )
    async def test_arangodb_provider_default(self, mock_create_arango):
        """When DATA_STORE is not set, defaults to arangodb."""
        mock_provider = MagicMock()
        mock_create_arango.return_value = mock_provider
        mock_logger = MagicMock()
        config = MagicMock()

        with patch.dict(os.environ, {}, clear=False):
            # Remove DATA_STORE if present
            os.environ.pop("DATA_STORE", None)
            result = await GraphDBProviderFactory.create_provider(mock_logger, config)

        assert result is mock_provider
        mock_create_arango.assert_awaited_once_with(
            logger=mock_logger,
            config_service=config,
        )

    @pytest.mark.asyncio
    @patch(
        "app.services.graph_db.graph_db_provider_factory.GraphDBProviderFactory._create_arango_http_provider",
        new_callable=AsyncMock,
    )
    async def test_arangodb_provider_explicit(self, mock_create_arango):
        mock_provider = MagicMock()
        mock_create_arango.return_value = mock_provider
        mock_logger = MagicMock()
        config = MagicMock()

        with patch.dict(os.environ, {"DATA_STORE": "arangodb"}):
            result = await GraphDBProviderFactory.create_provider(mock_logger, config)

        assert result is mock_provider

    @pytest.mark.asyncio
    @patch(
        "app.services.graph_db.graph_db_provider_factory.GraphDBProviderFactory._create_arango_http_provider",
        new_callable=AsyncMock,
    )
    async def test_arangodb_provider_case_insensitive(self, mock_create_arango):
        mock_provider = MagicMock()
        mock_create_arango.return_value = mock_provider
        mock_logger = MagicMock()
        config = MagicMock()

        with patch.dict(os.environ, {"DATA_STORE": "ArangoDB"}):
            result = await GraphDBProviderFactory.create_provider(mock_logger, config)

        assert result is mock_provider

    @pytest.mark.asyncio
    @patch(
        "app.services.graph_db.graph_db_provider_factory.GraphDBProviderFactory._create_neo4j_provider",
        new_callable=AsyncMock,
    )
    async def test_neo4j_provider(self, mock_create_neo4j):
        mock_provider = MagicMock()
        mock_create_neo4j.return_value = mock_provider
        mock_logger = MagicMock()
        config = MagicMock()

        with patch.dict(os.environ, {"DATA_STORE": "neo4j"}):
            result = await GraphDBProviderFactory.create_provider(mock_logger, config)

        assert result is mock_provider
        mock_create_neo4j.assert_awaited_once_with(
            logger=mock_logger,
            config_service=config,
            accessible_records_cache=None,
        )

    @pytest.mark.asyncio
    async def test_unsupported_provider_raises_value_error(self):
        mock_logger = MagicMock()
        config = MagicMock()

        with patch.dict(os.environ, {"DATA_STORE": "cassandra"}):
            with pytest.raises(ValueError, match="Unsupported graph database provider"):
                await GraphDBProviderFactory.create_provider(mock_logger, config)

    @pytest.mark.asyncio
    async def test_unsupported_provider_is_raised_unlogged(self):
        mock_logger = MagicMock()
        config = MagicMock()

        with patch.dict(os.environ, {"DATA_STORE": "cassandra"}):
            with pytest.raises(ValueError):
                await GraphDBProviderFactory.create_provider(mock_logger, config)

        mock_logger.error.assert_not_called()  # the caller that handles it logs it once

    def test_the_default_arango_provider_class_is_this_builds(self) -> None:
        import app.edition_services as edition
        from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

        assert issubclass(edition.ArangoHTTPProvider, ArangoHTTPProvider)

    def test_the_default_postgres_provider_class_is_this_builds(self) -> None:
        import app.edition_services as edition
        from app.services.graph_db.postgres.provider import PostgresGraphProvider

        assert issubclass(edition.PostgresGraphProvider, PostgresGraphProvider)

    @pytest.mark.asyncio
    async def test_postgres_provider_class_comes_from_the_edition_services(self) -> None:
        """postgres resolves its provider class through app.edition_services, as neo4j does."""
        mock_logger, config, db, provider = MagicMock(), MagicMock(), MagicMock(), MagicMock()

        with patch.dict(os.environ, {"DATA_STORE": "postgres"}), \
             patch("app.edition.check_runtime_settings"), \
             patch("app.edition_services.PostgresGraphProvider", return_value=provider) as cls, \
             patch("app.core.db.shared.acquire_db", new_callable=AsyncMock, return_value=db), \
             patch("app.core.db.DbConfig.from_env", return_value=MagicMock()):
            result = await GraphDBProviderFactory.create_provider(mock_logger, config)

        assert result is provider
        cls.assert_called_once_with(mock_logger, db, config_service=config)

    @pytest.mark.asyncio
    async def test_postgres_settings_are_checked_before_a_pool_opens(self) -> None:
        """A refusal from check_runtime_settings stops the factory before acquire_db opens a pool."""
        acquire = AsyncMock()

        with patch.dict(os.environ, {"DATA_STORE": "postgres"}), \
             patch("app.edition.check_runtime_settings", side_effect=RuntimeError("refused")) as check, \
             patch("app.core.db.shared.acquire_db", acquire), \
             patch("app.core.db.DbConfig.from_env", return_value=MagicMock()), \
             pytest.raises(RuntimeError, match="refused"):
            await GraphDBProviderFactory.create_provider(MagicMock(), MagicMock())

        check.assert_called_once_with()
        acquire.assert_not_awaited()


class TestGraphDBProviderFactoryCreateArangoHttpProvider:
    """Tests for GraphDBProviderFactory._create_arango_http_provider."""

    @pytest.mark.asyncio
    @patch("app.edition_services.ArangoHTTPProvider")
    async def test_success(self, MockProvider):
        mock_instance = MagicMock()
        mock_instance.connect = AsyncMock(return_value=True)
        MockProvider.return_value = mock_instance
        mock_logger = MagicMock()
        config = MagicMock()

        result = await GraphDBProviderFactory._create_arango_http_provider(
            logger=mock_logger,
            config_service=config,
        )
        assert result is mock_instance
        MockProvider.assert_called_once_with(logger=mock_logger, config_service=config)
        mock_instance.connect.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("app.edition_services.ArangoHTTPProvider")
    async def test_connect_returns_false_raises_connection_error(self, MockProvider):
        mock_instance = MagicMock()
        mock_instance.connect = AsyncMock(return_value=False)
        MockProvider.return_value = mock_instance
        mock_logger = MagicMock()
        config = MagicMock()

        with pytest.raises(ConnectionError, match="Failed to connect ArangoDB HTTP provider"):
            await GraphDBProviderFactory._create_arango_http_provider(
                logger=mock_logger,
                config_service=config,
            )

    @pytest.mark.asyncio
    @patch("app.edition_services.ArangoHTTPProvider")
    async def test_connect_raises_exception(self, MockProvider):
        mock_instance = MagicMock()
        mock_instance.connect = AsyncMock(side_effect=Exception("connection refused"))
        MockProvider.return_value = mock_instance
        mock_logger = MagicMock()
        config = MagicMock()

        with pytest.raises(Exception, match="connection refused"):
            await GraphDBProviderFactory._create_arango_http_provider(
                logger=mock_logger,
                config_service=config,
            )
        mock_logger.error.assert_not_called()


class TestGraphDBProviderFactoryCreateNeo4jProvider:
    """Tests for GraphDBProviderFactory._create_neo4j_provider."""

    @pytest.mark.asyncio
    @patch("app.edition_services.Neo4jProvider")
    async def test_success(self, MockProvider):
        mock_instance = MagicMock()
        mock_instance.connect = AsyncMock(return_value=True)
        MockProvider.return_value = mock_instance
        mock_logger = MagicMock()
        config = MagicMock()

        result = await GraphDBProviderFactory._create_neo4j_provider(
            logger=mock_logger,
            config_service=config,
        )
        assert result is mock_instance
        MockProvider.assert_called_once_with(
            logger=mock_logger, config_service=config, accessible_records_cache=None
        )
        mock_instance.connect.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("app.edition_services.Neo4jProvider")
    async def test_connect_returns_false_raises_connection_error(self, MockProvider):
        mock_instance = MagicMock()
        mock_instance.connect = AsyncMock(return_value=False)
        MockProvider.return_value = mock_instance
        mock_logger = MagicMock()
        config = MagicMock()

        with pytest.raises(ConnectionError, match="Failed to connect Neo4j provider"):
            await GraphDBProviderFactory._create_neo4j_provider(
                logger=mock_logger,
                config_service=config,
            )

    @pytest.mark.asyncio
    @patch("app.edition_services.Neo4jProvider")
    async def test_connect_raises_exception(self, MockProvider):
        mock_instance = MagicMock()
        mock_instance.connect = AsyncMock(side_effect=Exception("driver error"))
        MockProvider.return_value = mock_instance
        mock_logger = MagicMock()
        config = MagicMock()

        with pytest.raises(Exception, match="driver error"):
            await GraphDBProviderFactory._create_neo4j_provider(
                logger=mock_logger,
                config_service=config,
            )
        mock_logger.error.assert_not_called()


class TestCreateGraphDbProviderConvenience:
    """Tests for the create_graph_db_provider convenience function."""

    @pytest.mark.asyncio
    @patch(
        "app.services.graph_db.graph_db_provider_factory.GraphDBProviderFactory.create_provider",
        new_callable=AsyncMock,
    )
    async def test_delegates_to_factory(self, mock_create_provider):
        mock_provider = MagicMock()
        mock_create_provider.return_value = mock_provider
        mock_logger = MagicMock()
        config = MagicMock()

        result = await create_graph_db_provider(mock_logger, config)
        assert result is mock_provider
        mock_create_provider.assert_awaited_once_with(
            logger=mock_logger,
            config_service=config,
        )


# ---------------------------------------------------------------------------
# A failure reaches the caller unlogged: the caller that handles it logs it once
# (a connect that failed already wrote its own text-free record), and no line has an emoji.
# ---------------------------------------------------------------------------

FACTORY_LOGGER = "test.graph_db_factory"
DB_USER = "factory_svc_role_7c1e"  # what 28P01's text names
SECRET = "factory-pw-Zq81x"


@pytest.fixture
def factory_logger(caplog: pytest.LogCaptureFixture) -> logging.Logger:
    caplog.set_level(logging.DEBUG, logger=FACTORY_LOGGER)
    return logging.getLogger(FACTORY_LOGGER)


def _factory_failures(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == FACTORY_LOGGER and r.levelno >= logging.WARNING]


async def test_a_postgres_pool_that_cannot_open_is_raised_unlogged(caplog, factory_logger) -> None:
    refused = ConnectionError(f'password authentication failed for user "{DB_USER}" (dsn postgres://{DB_USER}:{SECRET}@pg:5432)')
    mark_error(refused, hide_text=True)  # as app/core/db/pool.connect_failure leaves it
    with patch.dict(os.environ, {"DATA_STORE": "postgres"}), \
         patch("app.edition.check_runtime_settings"), \
         patch("app.core.db.DbConfig.from_env", return_value=MagicMock()), \
         patch("app.core.db.shared.acquire_db", new_callable=AsyncMock, side_effect=refused), \
         pytest.raises(ConnectionError) as raised:
        await GraphDBProviderFactory.create_provider(factory_logger, MagicMock())

    assert raised.value is refused
    assert _factory_failures(caplog) == []
    assert_not_logged(caplog.records, DB_USER, SECRET)


@pytest.mark.parametrize("store", ["arangodb", "neo4j"])
async def test_a_provider_that_does_not_connect_is_raised_unlogged(caplog, factory_logger, store) -> None:
    provider = MagicMock()
    provider.connect = AsyncMock(return_value=False)  # connect() logs its own text-free failure and answers False
    with patch.dict(os.environ, {"DATA_STORE": store}), \
         patch("app.edition_services.ArangoHTTPProvider", return_value=provider), \
         patch("app.edition_services.Neo4jProvider", return_value=provider), \
         pytest.raises(ConnectionError):
        await GraphDBProviderFactory.create_provider(factory_logger, MagicMock())

    assert _factory_failures(caplog) == []  # before: the inner builder and create_provider each wrote an ERROR


@pytest.mark.parametrize("store", ["arangodb", "neo4j"])
async def test_the_factory_logs_no_emoji(caplog, factory_logger, store) -> None:
    provider = MagicMock()
    provider.connect = AsyncMock(return_value=True)
    with patch.dict(os.environ, {"DATA_STORE": store}), \
         patch("app.edition_services.ArangoHTTPProvider", return_value=provider), \
         patch("app.edition_services.Neo4jProvider", return_value=provider), \
         patch("app.services.graph_db.graph_db_provider_factory.announce_store_calls", side_effect=lambda p, _: p):
        assert await GraphDBProviderFactory.create_provider(factory_logger, MagicMock()) is provider

    lines = [r.getMessage() for r in caplog.records if r.name == FACTORY_LOGGER]
    assert lines, "the factory wrote no line; check the logger"
    assert [line for line in lines if any(unicodedata.category(c) == "So" for c in line)] == []


async def test_without_postgresql_configured_the_profile_check_reads_nothing(monkeypatch) -> None:
    """No PG_CORE_URL: no store move is possible, so the start-up check opens no connection and every store starts."""
    acquire = AsyncMock()
    with patch("app.core.db.shared.acquire_db", acquire):
        await check_profile_graph_store("neo4j")
    acquire.assert_not_awaited()


async def test_the_profile_check_runs_before_any_provider_is_built(monkeypatch) -> None:
    built = MagicMock()
    with patch.dict(os.environ, {"DATA_STORE": "neo4j"}), \
         patch("app.services.graph_db.graph_db_provider_factory.check_profile_graph_store", AsyncMock(side_effect=RuntimeError("other store"))), \
         patch("app.edition_services.Neo4jProvider", built), \
         pytest.raises(RuntimeError, match="other store"):
        await GraphDBProviderFactory.create_provider(MagicMock(), MagicMock())
    built.assert_not_called()

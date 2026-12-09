"""
Unit tests for ConnectorAppContainer (app/containers/connector.py).

Covers:
- ConnectorAppContainer instantiation and provider registration
- Static factories: _create_graphDB_provider, _create_data_store
- Wiring configuration
- initialize_container: health check, deployment config,
  data store, schema, run_all_team_migration, non-arangodb early return
"""

import asyncio
import os
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.containers.connector import (
    ConnectorAppContainer,
    initialize_container,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_container():
    """Create a mock container matching initialize_container's expectations."""
    container = MagicMock()
    logger = MagicMock()
    container.logger.return_value = logger

    config_service = AsyncMock()
    config_service.get_config = AsyncMock(return_value={})
    config_service.set_config = AsyncMock()
    container.config_service.return_value = config_service

    mock_gp = AsyncMock()
    mock_gp.ensure_schema = AsyncMock()
    mock_data_store = MagicMock()
    mock_data_store.graph_provider = mock_gp
    container.data_store = AsyncMock(return_value=mock_data_store)

    container.graph_provider = AsyncMock(return_value=MagicMock())

    return container, logger, config_service


# ===========================================================================
# ConnectorAppContainer — instantiation & providers
# ===========================================================================


class TestConnectorAppContainerInstantiation:
    def test_container_can_be_instantiated(self):
        container = ConnectorAppContainer()
        assert container is not None

    def test_logger_is_singleton(self):
        container = ConnectorAppContainer()
        assert container.logger() is container.logger()

    def test_container_utils_on_class(self):
        assert ConnectorAppContainer.container_utils is not None


class TestConnectorAppContainerProviders:
    """Every DI provider declared on the container must be resolvable."""

    @pytest.mark.parametrize(
        "attr",
        [
            "key_value_store",
            "config_service",
            "kafka_service",
            "arango_client",
            "graph_provider",
            "data_store",
            "celery_app",
            "signed_url_config",
            "signed_url_handler",
            "feature_flag_service",
        ],
    )
    def test_provider_exists(self, attr):
        container = ConnectorAppContainer()
        assert getattr(container, attr) is not None


class TestWiringConfiguration:
    def test_wiring_config_has_all_expected_modules(self):
        container = ConnectorAppContainer()
        expected = [
            "app.core.celery_app",
            "app.connectors.api.router",
            "app.connectors.sources.localKB.api.kb_router",
            "app.connectors.sources.localKB.api.knowledge_hub_router",
            "app.connectors.api.middleware",
            "app.core.signed_url",
        ]
        for mod in expected:
            assert mod in container.wiring_config.modules


# ===========================================================================
# Static factories
# ===========================================================================


class TestCreateGraphDBProvider:
    @pytest.mark.asyncio
    @patch("app.containers.connector.GraphDBProviderFactory.create_provider", new_callable=AsyncMock)
    async def test_creates_provider(self, mock_create):
        mock_provider = MagicMock()
        mock_create.return_value = mock_provider

        result = await ConnectorAppContainer._create_graphDB_provider(MagicMock(), MagicMock())
        assert result is mock_provider
        mock_create.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("app.containers.connector.GraphDBProviderFactory.create_provider", new_callable=AsyncMock)
    async def test_passes_logger_and_config(self, mock_create):
        mock_create.return_value = MagicMock()
        logger = MagicMock()
        config = MagicMock()

        await ConnectorAppContainer._create_graphDB_provider(logger, config)
        mock_create.assert_awaited_once_with(logger=logger, config_service=config)


class TestCreateDataStore:
    @pytest.mark.asyncio
    @patch("app.containers.connector.GraphDataStore")
    async def test_creates_data_store(self, mock_cls):
        mock_ds = MagicMock()
        mock_cls.return_value = mock_ds

        result = await ConnectorAppContainer._create_data_store(MagicMock(), MagicMock())
        assert result is mock_ds

    @pytest.mark.asyncio
    @patch("app.containers.connector.GraphDataStore")
    async def test_passes_logger_and_provider(self, mock_cls):
        mock_cls.return_value = MagicMock()
        logger = MagicMock()
        provider = MagicMock()

        result = await ConnectorAppContainer._create_data_store(logger, provider)
        mock_cls.assert_called_once_with(logger, provider)


# ===========================================================================
# initialize_container — node relation migration ordering
# ===========================================================================


class TestNodeRelationMigrationIsFatal:
    """The one migration that must NOT follow the house log-and-continue pattern.

    It renames the hierarchy edge collection and runs *before* ensure_schema().
    If it fails and initialization carries on, ensure_schema() creates an empty
    nodeRelations while the real edges still sit under the old name — the
    service then serves a graph with no hierarchy at all, and the next boot's
    both-exist branch has to clean up after it. The All-team and KB-apps
    migrations below it deliberately swallow their errors, so nothing but this
    test stops someone "fixing" the inconsistency.
    """

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_node_relation_migration", new_callable=AsyncMock)
    async def test_a_failed_migration_is_fatal_and_skips_schema_init(
        self, mock_migration, mock_health
    ) -> None:
        container, _logger, _config_service = _make_mock_container()
        mock_migration.return_value = {"success": False, "error": "rename refused"}
        ensure_schema = container.data_store.return_value.graph_provider.ensure_schema

        with pytest.raises(Exception, match="rename refused"):
            await initialize_container(container)

        ensure_schema.assert_not_awaited()

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    @patch("app.containers.connector.run_node_relation_migration", new_callable=AsyncMock)
    async def test_a_successful_migration_lets_schema_init_run(
        self, mock_migration, mock_all_team, mock_health
    ) -> None:
        """Guards the guard: without this, the assertion above would hold even
        if ensure_schema were never awaited on any path."""
        container, _logger, _config_service = _make_mock_container()
        mock_migration.return_value = {"success": True, "skipped": True}
        mock_all_team.return_value = {"success": True, "skipped": True}
        ensure_schema = container.data_store.return_value.graph_provider.ensure_schema

        assert await initialize_container(container) is True
        ensure_schema.assert_awaited_once()


# ===========================================================================
# initialize_container — happy path
# ===========================================================================


class TestInitializeContainerSuccess:
    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_full_success(self, mock_all_team, mock_health):
        container, logger, config_service = _make_mock_container()
        mock_all_team.return_value = {"success": True, "skipped": True}

        result = await initialize_container(container)

        assert result is True
        mock_health.assert_awaited_once()
        mock_all_team.assert_awaited_once()
        config_service.set_config.assert_awaited()

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_ensure_schema_called(self, mock_all_team, mock_health):
        container, logger, config_service = _make_mock_container()
        mock_all_team.return_value = {"success": True, "skipped": True}

        await initialize_container(container)

        data_store = await container.data_store()
        data_store.graph_provider.ensure_schema.assert_awaited_once()


# ===========================================================================
# initialize_container — failure paths
# ===========================================================================


class TestInitializeContainerFailures:
    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    async def test_health_check_failure_raises(self, mock_health):
        container, _, _ = _make_mock_container()
        mock_health.side_effect = Exception("Health check failed")

        with pytest.raises(Exception, match="Health check failed"):
            await initialize_container(container)

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    async def test_data_store_none_raises(self, mock_health):
        container, _, _ = _make_mock_container()
        container.data_store = AsyncMock(return_value=None)

        with pytest.raises(Exception, match="Failed to initialize data store"):
            await initialize_container(container)

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    @patch("app.containers.connector.run_node_relation_migration", new_callable=AsyncMock)
    @patch("app.containers.connector.record_service_activity")
    @patch("app.containers.connector.asyncio.sleep", new_callable=AsyncMock)
    async def test_a_schema_that_could_not_be_ensured_is_retried_then_reported_and_the_start_goes_on(
        self, _sleep, counted, mock_migration, mock_all_team, mock_health,
    ) -> None:
        """OAuth, configuration and the dashboard's endpoints do not need the schema; the syncs it stops say so on their connectors."""
        container, logger, _ = _make_mock_container()
        mock_migration.return_value = {"success": True, "skipped": True}
        mock_all_team.return_value = {"success": True, "skipped": True}
        ensure_schema = container.data_store.return_value.graph_provider.ensure_schema = AsyncMock(return_value=False)

        assert await initialize_container(container) is True
        assert ensure_schema.await_count == 3
        mock_all_team.assert_awaited_once()
        errors = [c for c in logger.error.call_args_list if "graph schema could not be ensured" in c.args[0]]
        assert len(errors) == 1 and "update collection properties" in errors[0].args[0]
        counted.assert_called_once_with("connector_service", "graph_schema_not_ensured", status="failed")

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    @patch("app.containers.connector.run_node_relation_migration", new_callable=AsyncMock)
    @patch("app.containers.connector.record_service_activity")
    @patch("app.containers.connector.asyncio.sleep", new_callable=AsyncMock)
    async def test_a_schema_ensured_on_a_retry_is_not_reported(
        self, _sleep, counted, mock_migration, mock_all_team, mock_health,
    ) -> None:
        container, logger, _ = _make_mock_container()
        mock_migration.return_value = {"success": True, "skipped": True}
        mock_all_team.return_value = {"success": True, "skipped": True}
        ensure_schema = container.data_store.return_value.graph_provider.ensure_schema = AsyncMock(side_effect=[False, True])

        assert await initialize_container(container) is True
        assert ensure_schema.await_count == 2
        counted.assert_not_called()


# ===========================================================================
# initialize_container — deployment config edge cases
# ===========================================================================


class TestDeploymentConfig:
    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_get_config_failure_warns_but_continues(self, mock_all_team, mock_health):
        container, logger, config_service = _make_mock_container()
        config_service.get_config = AsyncMock(side_effect=Exception("etcd down"))
        mock_all_team.return_value = {"success": True, "skipped": True}

        result = await initialize_container(container)
        assert result is True

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_set_config_failure_warns_but_continues(self, mock_all_team, mock_health):
        container, logger, config_service = _make_mock_container()
        config_service.set_config = AsyncMock(side_effect=Exception("etcd unreachable"))
        mock_all_team.return_value = {"success": True, "skipped": True}

        result = await initialize_container(container)
        assert result is True

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_get_config_returns_none_uses_empty_dict(self, mock_all_team, mock_health):
        container, _, config_service = _make_mock_container()
        config_service.get_config = AsyncMock(return_value=None)
        mock_all_team.return_value = {"success": True, "skipped": True}

        result = await initialize_container(container)
        assert result is True


# ===========================================================================
# initialize_container — non-arangodb DATA_STORE
# ===========================================================================


class TestNonArangoDBDataStore:
    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "neo4j"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_neo4j_still_returns_true(self, mock_all_team, mock_health):
        container, logger, _ = _make_mock_container()
        mock_all_team.return_value = {"success": True, "skipped": True}

        result = await initialize_container(container)

        assert result is True


# ===========================================================================
# initialize_container — run_all_team_migration outcomes
# ===========================================================================


class TestAllTeamMigration:
    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_already_completed(self, mock_all_team, mock_health):
        container, logger, _ = _make_mock_container()
        mock_all_team.return_value = {"success": True, "skipped": True}

        result = await initialize_container(container)

        assert result is True
        logger.info.assert_any_call("✅ All team migration already completed")

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_completed_with_work(self, mock_all_team, mock_health):
        container, logger, _ = _make_mock_container()
        mock_all_team.return_value = {
            "success": True,
            "skipped": False,
            "orgs_processed": 3,
            "teams_created": 5,
        }

        result = await initialize_container(container)
        assert result is True

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_failure_logged_but_continues(self, mock_all_team, mock_health):
        container, logger, _ = _make_mock_container()
        mock_all_team.return_value = {"success": False, "error": "DB error"}

        result = await initialize_container(container)

        assert result is True
        logger.error.assert_any_call("❌ All team migration failed: DB error")

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_failure_with_unknown_error(self, mock_all_team, mock_health):
        container, logger, _ = _make_mock_container()
        mock_all_team.return_value = {"success": False}

        result = await initialize_container(container)

        assert result is True
        logger.error.assert_any_call("❌ All team migration failed: Unknown error")

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "arangodb"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_exception_logged_but_continues(self, mock_all_team, mock_health):
        container, logger, _ = _make_mock_container()
        mock_all_team.side_effect = Exception("unexpected crash")

        result = await initialize_container(container)
        assert result is True


# ===========================================================================
# Graph migrations that run after the service has started
# ===========================================================================

_BACKGROUND = {
    "links": "run_record_link_migration",
    "folders": "run_folder_mime_type_migration",
    "artifacts": "run_artifact_deleted_at_backfill",
    "teams": "run_dangling_team_edges_migration",
    "agents": "run_agent_org_id_backfill",
    "hierarchy": "run_hierarchy_backfill_migration",
    "redundant": "run_redundant_group_edges_migration",
    "repos": "run_local_repo_browse_migration",
    "listing": "run_kh_listing_state_migration",
    "order": "run_kh_children_order_migration",
}
_DONE = {"success": True, "skipped": True}


class TestBackgroundGraphMigrations:
    @pytest.fixture
    def migrations(self) -> "Iterator[dict[str, object]]":
        """The background migrations, recording the order they were tried in."""
        tried: list[str] = []
        mocks = {}
        patches = []
        for key, name in _BACKGROUND.items():
            mock = AsyncMock(return_value=_DONE)
            mock.side_effect = lambda *_a, _key=key, _mock=mock, **_k: tried.append(_key) or _mock.return_value
            mocks[key] = mock
            patches.append(patch(f"app.containers.connector.{name}", mock))
        sleep = patch("app.containers.connector.asyncio.sleep", new_callable=AsyncMock)
        for p in patches:
            p.start()
        mocks["sleep"] = sleep.start()
        mocks["tried"] = tried
        yield mocks
        patch.stopall()

    @pytest.mark.asyncio
    async def test_runs_each_once_in_dependency_order(self, migrations) -> None:
        from app.containers.connector import _kh_graph_migrations

        assert await _kh_graph_migrations(MagicMock(), MagicMock(), MagicMock(), kb_apps_done=True) is True

        assert migrations["tried"] == ["links", "folders", "artifacts", "teams", "agents", "hierarchy", "redundant", "repos", "listing", "order"]
        migrations["sleep"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_step_is_retried_and_holds_back_the_steps_that_read_it(self, migrations) -> None:
        from app.containers.connector import (
            KH_MIGRATION_RETRY_SECONDS,
            _kh_graph_migrations,
        )

        outcomes = iter([{"success": False, "error": "deadlock"}, _DONE])
        migrations["links"].side_effect = lambda **_k: migrations["tried"].append("links") or next(outcomes)

        assert await _kh_graph_migrations(MagicMock(), MagicMock(), MagicMock(), kb_apps_done=True) is True

        assert migrations["tried"] == ["links", "folders", "artifacts", "teams", "agents", "links", "hierarchy", "redundant", "repos", "listing", "order"]
        migrations["sleep"].assert_awaited_once_with(KH_MIGRATION_RETRY_SECONDS)

    @pytest.mark.asyncio
    async def test_a_listing_stamp_that_raised_is_retried(self, migrations) -> None:
        from app.containers.connector import _kh_graph_migrations

        calls = {"n": 0}

        def stamp(**_k) -> dict[str, bool]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("DeadlockDetected")
            return _DONE

        migrations["listing"].side_effect = stamp

        assert await _kh_graph_migrations(MagicMock(), MagicMock(), MagicMock(), kb_apps_done=True) is True

        assert calls["n"] == 2
        assert migrations["hierarchy"].await_count == 1

    @pytest.mark.asyncio
    async def test_hierarchy_steps_wait_for_the_kb_apps_migration(self, migrations) -> None:
        from app.containers.connector import _kh_graph_migrations

        assert await _kh_graph_migrations(MagicMock(), MagicMock(), MagicMock(), kb_apps_done=False) is False

        assert migrations["tried"] == ["links", "folders", "artifacts", "teams", "agents"]

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "neo4j"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_kb_apps_migration", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_the_service_starts_without_waiting_for_them(self, mock_all_team, mock_kb_apps, mock_health) -> None:
        import asyncio

        from app.containers import connector as module

        container, _logger, _config = _make_mock_container()
        mock_all_team.return_value = _DONE
        mock_kb_apps.return_value = _DONE
        never = asyncio.Event()

        async def slow(**_k) -> None:
            await never.wait()

        before = set(module._kh_scope_tasks)
        with patch.object(module, "run_record_link_migration", slow):
            assert await asyncio.wait_for(initialize_container(container), timeout=5) is True
            await asyncio.sleep(0)
        started = module._kh_scope_tasks - before
        try:
            assert [task for task in started if not task.done()], "the migrations are still running"
        finally:
            for task in started:
                task.cancel()
            module._kh_scope_tasks.difference_update(started)

    @pytest.mark.asyncio
    async def test_the_departments_step_is_retried_on_its_own_until_it_succeeds(self, migrations) -> None:
        from app.containers.connector import (
            KH_MIGRATION_RETRY_SECONDS,
            _departments_background,
        )

        outcomes = iter([{"success": False, "error": "1 org(s) failed"}, {"success": False, "error": "1 org(s) failed"}, _DONE])
        with patch("app.containers.connector.run_departments_migration", AsyncMock(side_effect=lambda **_k: next(outcomes))) as step:
            await _departments_background(MagicMock(), MagicMock(), MagicMock())

        assert step.await_count == 3
        assert [c.args for c in migrations["sleep"].await_args_list] == [(KH_MIGRATION_RETRY_SECONDS,), (2 * KH_MIGRATION_RETRY_SECONDS,)]
        assert migrations["tried"] == [], "no knowledge hub step runs or waits on it"

    @pytest.mark.asyncio
    async def test_a_departments_step_that_keeps_failing_holds_back_no_knowledge_hub_step(self, migrations) -> None:
        from app.containers.connector import _kh_graph_migrations

        with patch("app.containers.connector.run_departments_migration", AsyncMock(return_value={"success": False, "error": "x"})) as step:
            assert await _kh_graph_migrations(MagicMock(), MagicMock(), MagicMock(), kb_apps_done=True) is True

        step.assert_not_awaited()
        assert migrations["tried"] == ["links", "folders", "artifacts", "teams", "agents", "hierarchy", "redundant", "repos", "listing", "order"]

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "neo4j"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_kb_apps_migration", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_the_startup_runs_the_departments_step_as_a_task_of_its_own(self, mock_all_team, mock_kb_apps, mock_health) -> None:
        import asyncio

        from app.containers import connector as module

        container, _logger, _config = _make_mock_container()
        mock_all_team.return_value = _DONE
        mock_kb_apps.return_value = _DONE
        before = set(module._kh_scope_tasks)
        with patch.object(module, "_departments_background", AsyncMock()) as departments, \
                patch.object(module, "_kh_listing_background", AsyncMock()), patch.object(module, "_kh_plan_keeper", AsyncMock()):
            assert await asyncio.wait_for(initialize_container(container), timeout=5) is True
            await asyncio.sleep(0)
        started = module._kh_scope_tasks - before
        try:
            departments.assert_awaited_once()      # started with the others, awaited by no one of them
        finally:
            for task in started:
                task.cancel()
            module._kh_scope_tasks.difference_update(started)

    @pytest.mark.asyncio
    async def test_the_listing_steps_wait_for_the_local_repository_step(self, migrations) -> None:
        """The listing state is stamped from the edges the repository step writes: it must not run before that step has."""
        from app.containers.connector import _kh_graph_migrations

        outcomes = iter([{"success": False, "error": "no producer yet"}, _DONE])
        migrations["repos"].side_effect = lambda **_k: migrations["tried"].append("repos") or next(outcomes)

        assert await _kh_graph_migrations(MagicMock(), MagicMock(), MagicMock(), kb_apps_done=True) is True

        assert migrations["tried"] == ["links", "folders", "artifacts", "teams", "agents", "hierarchy", "redundant", "repos", "repos", "listing", "order"]

    @pytest.mark.asyncio
    async def test_the_local_repository_step_is_given_the_publisher(self, migrations) -> None:
        from app.containers.connector import _kh_graph_migrations

        async def publisher(events: list) -> None:
            return None

        await _kh_graph_migrations(MagicMock(), MagicMock(), MagicMock(), kb_apps_done=True, publish_membership=publisher)

        assert migrations["repos"].await_args.kwargs["publish_membership"] is publisher

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"DATA_STORE": "neo4j"})
    @patch("app.containers.connector.Health.system_health_check", new_callable=AsyncMock)
    @patch("app.containers.connector.run_kb_apps_migration", new_callable=AsyncMock)
    @patch("app.containers.connector.run_all_team_migration", new_callable=AsyncMock)
    async def test_the_startup_wires_the_record_events_publisher_into_the_background_steps(self, mock_all_team, mock_kb_apps, mock_health) -> None:
        """Wired to the container's own messaging service and the record-events topic, not left out (a step with no publisher can never finish)."""
        import asyncio

        from app.containers import connector as module
        from app.services.messaging.config import Topic

        container, _logger, _config = _make_mock_container()
        mock_all_team.return_value = _DONE
        mock_kb_apps.return_value = _DONE
        container.kafka_service.return_value.publish_events = AsyncMock(return_value=[True])
        seen: dict = {}

        async def background(*_a: object, **kwargs: object) -> None:
            seen.update(kwargs)

        before = set(module._kh_scope_tasks)
        with patch.object(module, "_kh_listing_background", background):
            assert await initialize_container(container) is True
            await asyncio.sleep(0)
        for task in module._kh_scope_tasks - before:
            task.cancel()
        module._kh_scope_tasks.difference_update(module._kh_scope_tasks - before)
        assert callable(seen["publish_membership"])
        await seen["publish_membership"]([{"eventType": "x"}])
        container.kafka_service.return_value.publish_events.assert_awaited_once_with(Topic.RECORD_EVENTS.value, [{"eventType": "x"}])


class TestKhPlanKeeper:
    """The keeper builds, for each org, what the listings keep per connector between requests (``kh_warm_classes``), on a backend that keeps it, at start and on
    each pass; a backend that offers neither that nor plan samples starts no keeper."""

    @staticmethod
    def _store(*, classes: bool) -> object:
        from app.core.org_context import current_org_id
        from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

        orgs: list[str] = []

        async def warm(self: object) -> int:
            orgs.append(current_org_id())
            return 1

        attrs = {"get_knowledge_hub_warm_samples": IGraphDBProvider.get_knowledge_hub_warm_samples, "kh_refresh_plans": AsyncMock(return_value=0),
                 "get_all_orgs": AsyncMock(return_value=[{"_key": "a" * 24}, {"_key": "b" * 24}]),
                 "kh_warm_classes": warm if classes else IGraphDBProvider.kh_warm_classes}
        store = type("Store", (), attrs)()
        store.orgs = orgs
        return store

    @pytest.mark.asyncio
    async def test_each_pass_warms_every_org_s_listing_classes(self, monkeypatch) -> None:
        import app.containers.connector as module

        store = self._store(classes=True)
        passes = []

        async def sleep(_s: float) -> None:
            passes.append(list(store.orgs))
            if len(passes) == 2:
                raise asyncio.CancelledError

        monkeypatch.setattr(module.asyncio, "sleep", sleep)
        with pytest.raises(asyncio.CancelledError):
            await module._kh_plan_keeper(store, MagicMock(), MagicMock())
        assert passes == [["a" * 24, "b" * 24], ["a" * 24, "b" * 24] * 2]

    @pytest.mark.asyncio
    async def test_a_backend_that_keeps_nothing_starts_no_keeper(self) -> None:
        import app.containers.connector as module

        store = self._store(classes=False)
        await asyncio.wait_for(module._kh_plan_keeper(store, MagicMock(), MagicMock()), timeout=5)
        store.get_all_orgs.assert_not_called()


class TestKhWarmBeforeServing:
    """Before a process takes requests it builds every org's connector class indexes, within a budget; a warm-up that fails or runs out logs one text-free
    line and lets the process serve."""

    @pytest.mark.asyncio
    async def test_it_warms_every_org_s_classes_before_it_returns(self) -> None:
        import app.containers.connector as module

        store = TestKhPlanKeeper._store(classes=True)
        await module.kh_warm_before_serving(store, MagicMock())
        assert store.orgs == ["a" * 24, "b" * 24]

    @pytest.mark.asyncio
    async def test_a_backend_that_keeps_nothing_reads_nothing(self) -> None:
        import app.containers.connector as module

        store = TestKhPlanKeeper._store(classes=False)
        await module.kh_warm_before_serving(store, MagicMock())
        await module.kh_warm_before_serving(MagicMock(), MagicMock())
        store.get_all_orgs.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("how", ["org_list_fails", "over_budget"])
    async def test_a_failed_or_slow_warm_up_returns_and_logs_one_text_free_line(self, monkeypatch, caplog, how) -> None:
        import logging

        import app.containers.connector as module
        from tests.support.log_capture import failure_line

        store = TestKhPlanKeeper._store(classes=True)
        if how == "org_list_fails":
            store.get_all_orgs.side_effect = RuntimeError("SECRET-driver-text")
        else:
            monkeypatch.setattr(module, "KH_WARM_BUDGET_SECONDS", 0.05)

            async def slow(**_kw: object) -> list:
                await asyncio.sleep(30)
                return []
            store.get_all_orgs.side_effect = slow
        with caplog.at_level(logging.WARNING):
            await asyncio.wait_for(module.kh_warm_before_serving(store, logging.getLogger("test.kh_warm")), 5)
        line = failure_line(caplog.records, "graph.provider.step_failed", "internal" if how == "org_list_fails" else "timeout", logging.WARNING, "SECRET-driver-text")
        assert (line["op"], line["step"]) == ("kh_warm_before_serving", "classes")

    @pytest.mark.asyncio
    async def test_an_org_whose_warm_up_fails_logs_one_text_free_line_and_the_next_org_still_warms(self, caplog) -> None:
        import logging

        import app.containers.connector as module
        from app.core.org_context import current_org_id
        from tests.support.log_capture import failure_line

        store = TestKhPlanKeeper._store(classes=True)
        warmed: list[str] = []

        async def warm() -> int:
            if current_org_id() == "a" * 24:
                raise RuntimeError("SECRET-driver-text")
            warmed.append(current_org_id())
            return 1
        store.kh_warm_classes = warm
        with caplog.at_level(logging.WARNING):
            await module.kh_warm_before_serving(store, logging.getLogger("test.kh_warm"))
        assert warmed == ["b" * 24]
        line = failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.WARNING, "SECRET-driver-text")
        assert (line["op"], line["step"]) == ("kh_warm_before_serving", "classes")
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == ["graph.provider.step_failed"]

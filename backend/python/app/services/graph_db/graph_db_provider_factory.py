"""
Graph Database Provider Factory

This factory creates the appropriate graph database provider based on configuration.
Uses HTTP-based ArangoDB provider for fully async operations.
Neo4j support to be added in the future.

Design Pattern: Factory Method Pattern
- Encapsulates provider creation logic
- Returns IGraphDBProvider interface
- Hides implementation details from clients
"""

import os
from logging import Logger
from typing import TYPE_CHECKING

from app.config.configuration_service import ConfigurationService
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.store_timing import announce_store_calls

if TYPE_CHECKING:
    from app.services.cache.interface import IAccessibleRecordsCache


async def check_profile_graph_store(provider_type: str) -> None:
    """Refuse to start on a graph store other than the one the deployment profile names.

    A store move records the graph store in the profile (``platform.profile_store``); from then on a process configured for another
    store would read and write where the data no longer is, so it raises instead. While the profile names none, any store starts.
    Without PostgreSQL configured (no ``PG_CORE_URL``) no move is possible and nothing is read. Configured but unreachable, the
    connection error is raised: an unanswered check is not a pass.

    The store is read in the same statement as the profile epoch, and that epoch is pinned for the process and database
    (``app.core.db.uow.pin_profile_epoch``): when the profile switched since the process first read the epoch there, the check
    refuses, and a pool the process opens there after a switch is refused too. A switch therefore needs every Python service restarted;
    until then their PostgreSQL write units fail (``ProfileEpochMismatch``).
    """
    if not os.getenv("PG_CORE_URL"):
        return
    from app.core.db import DbConfig, DbConfigError
    from app.core.db.shared import acquire_db, release_db
    from app.core.db.uow import database_key, pin_profile_epoch
    from app.edition import check_runtime_settings
    from app.services.pg_runtime import runtime_service

    check_runtime_settings()             # before any pool opens, as for the PostgreSQL provider below
    cfg = DbConfig.from_env(runtime_service())
    db = await acquire_db(cfg)
    try:
        async with db.runtime_uow() as tx:
            # one statement: both readers are STABLE, so the epoch and the store come from one snapshot
            row = await tx.fetchrow(
                "/* pipeshub:platform.profile_store */ SELECT kernel.profile_epoch() AS epoch, platform.profile_store('graph') AS named"
            )
            key = await database_key(tx)
    finally:
        await release_db(cfg)
    if row["epoch"] is None:
        raise DbConfigError("the deployment profile has no row")
    pin_profile_epoch(key, row["epoch"])
    named = row["named"]
    if named is not None and named != provider_type:
        raise RuntimeError(f"the deployment profile names the graph store {named}, but DATA_STORE is {provider_type}: set DATA_STORE={named}")


class GraphDBProviderFactory:
    """
    Factory for creating graph database provider instances.

    This factory abstracts the creation of database providers, allowing
    the application to work with any graph database through the common
    IGraphDBProvider interface.

    Current Support:
    - ArangoDB (HTTP-based, fully async)

    Future Support:
    - Neo4j
    - Other graph databases
    """

    @staticmethod
    async def create_provider(
        logger: Logger,
        config_service: ConfigurationService,
        accessible_records_cache: "IAccessibleRecordsCache | None" = None,
    ) -> IGraphDBProvider:
        """
        Create and initialize a graph database provider.

        The provider type is determined by the DATA_STORE environment variable:
        - "arangodb": Creates ArangoHTTPProvider (HTTP-based, fully async) (default)
        - "neo4j": Creates Neo4jProvider
        - "postgres": Creates PostgresGraphProvider (opt-in)

        Args:
            logger: Logger instance for logging operations
            config_service: Configuration service for database credentials
        Returns:
            IGraphDBProvider: Connected database provider instance

        Raises:
            ValueError: If DATA_STORE contains an unsupported provider type
            RuntimeError: If the deployment profile names another graph store (check_profile_graph_store)
            ConnectionError: If unable to connect to the database

        Environment Variables:
            DATA_STORE: Database provider type ("arangodb", "neo4j" or "postgres")

        Example:
            ```python
            # Set in .env: DATA_STORE=arangodb
            provider = await GraphDBProviderFactory.create_provider(
                logger=logger,
                config_service=config_service,
            )
            # Use provider
            doc = await provider.get_document("key", "collection")
            ```
        """
        logger.info("GraphDBProviderFactory: Creating database provider...")

        # Read provider type from DATA_STORE environment variable
        provider_type = os.getenv("DATA_STORE", "arangodb").lower()
        logger.info(f"Creating {provider_type} provider (from DATA_STORE env)...")
        await check_profile_graph_store(provider_type)

        # Create HTTP-based ArangoDB provider
        if provider_type == "arangodb":
            provider = await GraphDBProviderFactory._create_arango_http_provider(
                logger=logger,
                config_service=config_service,
            )
            return announce_store_calls(provider, "graph")

        # Neo4j support
        elif provider_type == "neo4j":
            provider = await GraphDBProviderFactory._create_neo4j_provider(
                logger=logger,
                config_service=config_service,
                accessible_records_cache=accessible_records_cache,
            )
            return announce_store_calls(provider, "graph")

        # PostgreSQL alone: the graph in schema `graph`, through the kernel's database runtime (opt-in: the default stays arangodb)
        elif provider_type == "postgres":
            from app.core.db import DbConfig
            from app.core.db.shared import acquire_db
            from app.edition import check_runtime_settings
            from app.edition_services import PostgresGraphProvider
            from app.services.pg_runtime import runtime_service

            # A script or job builds the provider without a service main's start-up check: settings are checked before a pool opens
            check_runtime_settings()
            # Each process connects as its own service role (PG_RUNTIME_SERVICE, next to its PG_CORE_URL)
            db = await acquire_db(DbConfig.from_env(runtime_service()))
            return announce_store_calls(PostgresGraphProvider(logger, db, config_service=config_service), "graph")

        else:
            raise ValueError(f"Unsupported graph database provider: {provider_type}. Set DATA_STORE env to 'arangodb', 'neo4j' or 'postgres'")

    @staticmethod
    async def _create_arango_http_provider(
        logger: Logger,
        config_service: ConfigurationService,
    ) -> IGraphDBProvider:
        """
        Create and connect an ArangoDB HTTP provider (fully async).

        This provider uses REST API for all operations, avoiding the synchronous
        python-arango SDK. All operations are non-blocking.

        Args:
            logger: Logger instance
            config_service: Configuration service
        Returns:
            ArangoHTTPProvider: Connected ArangoDB HTTP provider

        Raises:
            ConnectionError: If unable to connect to ArangoDB
        """
        logger.debug("Creating ArangoDB HTTP provider...")
        # The edition's class, as for Neo4j and PostgreSQL: a process built from this factory gets its overrides too.
        from app.edition_services import ArangoHTTPProvider

        provider = ArangoHTTPProvider(
            logger=logger,
            config_service=config_service,
        )
        logger.debug("Connecting ArangoDB HTTP provider...")
        connected = await provider.connect()
        if not connected:
            raise ConnectionError("Failed to connect ArangoDB HTTP provider to database")

        logger.info("ArangoDB HTTP provider created and connected successfully")
        return provider

    @staticmethod
    async def _create_neo4j_provider(
        logger: Logger,
        config_service: ConfigurationService,
        accessible_records_cache: "IAccessibleRecordsCache | None" = None,
    ) -> IGraphDBProvider:
        """
        Create and connect a Neo4j provider.

        Args:
            logger: Logger instance
            config_service: Configuration service
            accessible_records_cache: Optional accessible-record map cache
        Returns:
            IGraphDBProvider: Connected Neo4j provider

        Raises:
            ConnectionError: If unable to connect to Neo4j
        """
        logger.debug("Creating Neo4j provider...")

        from app.edition_services import Neo4jProvider

        provider = Neo4jProvider(
            logger=logger,
            config_service=config_service,
            accessible_records_cache=accessible_records_cache,
        )

        logger.debug("Connecting Neo4j provider...")

        # Connect to database
        connected = await provider.connect()

        if not connected:
            raise ConnectionError("Failed to connect Neo4j provider to database")

        logger.info("Neo4j provider created and connected successfully")
        return provider



# Convenience function
async def create_graph_db_provider(
    logger: Logger,
    config_service: ConfigurationService,
) -> IGraphDBProvider:
    """
    Convenience function to create a graph database provider.

    This is a simple wrapper around GraphDBProviderFactory.create_provider()
    for easier imports and usage. Always creates HTTP-based provider.

    Args:
        logger: Logger instance
        config_service: Configuration service
    Returns:
        IGraphDBProvider: Connected database provider (HTTP-based, fully async)

    Example:
        ```python
        from app.services.graph_db.graph_db_provider_factory import create_graph_db_provider

        # HTTP provider (fully async)
        provider = await create_graph_db_provider(logger, config_service)
        ```
    """
    return await GraphDBProviderFactory.create_provider(
        logger=logger,
        config_service=config_service,
    )


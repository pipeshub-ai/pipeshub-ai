import asyncio
import gc
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

import app.utils.runtime_threads
from app.agent_loop_lib import composition as agent_loop_composition
from app.api.middlewares.admin_gate import require_admin_caller
from app.api.middlewares.request_log import (
    install_request_logging,
    mark_request_failure,
)
from app.api.middlewares.turn_gate import TurnGate
from app.api.middlewares.websocket_auth import AuthenticateWebSockets
from app.api.routes.chatbot import warm_up_entity_vector_store
from app.api.routes.citation_verification import router as citation_verification_router
from app.api.routes.code_graph import router as code_graph_router
from app.api.routes.control_plane_drivers import router as control_plane_drivers_router
from app.api.routes.dashboard_tiles import close_dashboard_limits
from app.api.routes.dashboard_tiles import router as dashboard_tiles_router
from app.api.routes.data_explorer import router as data_explorer_router
from app.api.routes.entity_tools import router as entity_tools_router
from app.api.routes.graph_view import router as graph_view_router
from app.api.routes.harness import router as harness_router
from app.api.routes.health import router as health_router
from app.api.routes.knowledge_publications import (
    router as knowledge_publications_router,
)
from app.api.routes.knowledge_search import router as knowledge_search_router
from app.api.routes.openai_models import router as openai_models_router
from app.api.routes.record_access import router as record_access_router
from app.api.routes.record_rows import router as record_rows_router
from app.api.routes.records import router as records_router
from app.api.routes.skills import router as skills_router
from app.api.routes.speech import router as speech_router
from app.api.routes.toolsets import router as toolsets_router
from app.config.boot_keys import boot_guard
from app.config.secret_unavailable_handler import (
    install as install_secret_unavailable_handlers,
)
from app.core.envelope import configure_from_config as configure_envelope
from app.core.org_context import spawn_detached, system
from app.edition import check_runtime_settings
from app.edition_config import (
    agent_router,
    agent_sharing_router,
    ai_models_registry_router,
    authMiddleware,
    chatbot_router,
    ensure_org_context,
    query_extension_router,
    search_router,
)
from app.edition_containers import QueryAppContainer
from app.edition_services import (
    configure_app,
    register_extra_toolsets,
)
from app.health.health import Health
from app.modules.dashboards.availability import DASHBOARDS_AVAILABLE
from app.modules.data_explorer.settings import enabled as data_explorer_enabled
from app.plugins import load_plugins
from app.services.messaging.config import get_message_broker_type
from app.services.messaging.kafka.utils.utils import KafkaUtils
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.utils import MessagingUtils
from app.services.model_identity.principal import service_principal
from app.services.model_identity.runtime import call_scope
from app.services.model_identity.workload import Workload
from app.utils import error_class
from app.utils.before_consumers import run_before_consumers
from app.utils.env_flags import (
    AGENT_HARNESS_WORKER_ENABLED,
    env_flag,
    validate_env_flags,
)
from app.utils.error_class import error_text
from app.utils.gc_startup import freeze_startup_heap
from app.utils.llm_api_mode_store import get_llm_api_mode_store
from app.utils.log_redaction import log_safe_validation_errors
from app.utils.logger import install_log_redaction
from app.utils.loop_lag_monitor import loop_lag_monitor_from_env
from app.utils.process_hardening import mark_process_non_dumpable
from app.utils.route_template import route_template
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_lookup import (
    connectors_user_node_ensurer,
    register_caller_node_ensurer,
)
from app.utils.uvicorn_launcher import run_uvicorn, worker_count
from app.utils.validation_messages import friendly_validation_errors
from app.utils.worker_scaling import set_process_worker_count
from harness_core.logs import HarnessLog
from harness_core.models.transports.prompt_cache import check_prompt_cache_settings

# The legacy chat path binds its kernel seams here, not as a side effect of
# whichever module happens to import app.agent_loop_lib first. Durable runs
# never read these: RunDriver scopes each attempt to its own bindings.
agent_loop_composition.install()
# Stop at load on a store setting this edition does not run.
check_runtime_settings()
check_prompt_cache_settings()

container = QueryAppContainer.init("query_service")


async def initialize_container(container: QueryAppContainer) -> bool:
    """Initialize container resources"""
    logger = container.logger()
    logger.info("Initializing application resources")

    try:
        from app.modules.agents.chat_extension import get_chat_extension

        get_chat_extension().install(container)

        # Ensure connector service is healthy before starting query service
        logger.info("Checking Connector service health before startup")
        await Health.health_check_connector_service(container)

        # Ensure Graph Database Provider is initialized (connection is handled in the resource factory)
        logger.info("Ensuring Graph Database Provider is initialized")
        graph_provider = await container.graph_provider()
        if not graph_provider:
            raise Exception("Failed to initialize Graph Database Provider")

        # Store the resolved graph_provider in the container to avoid coroutine reuse
        container._graph_provider = graph_provider
        logger.info("Graph Database Provider initialized and connected")

        # Load previously-learned LLM API-mode facts (Responses vs. Chat
        # Completions) before any request can build a model — see
        # `app/utils/llm_api_mode_store.py`. Best-effort: a failed load
        # just means the heuristic-only path is used until the next
        # `llmConfigured` event refreshes it.
        await get_llm_api_mode_store(container.config_service()).load()

        return True

    except Exception as e:
        logger.error(f"Failed to initialize resources: {error_text(e)}")
        raise


async def get_initialized_container() -> QueryAppContainer:
    """Dependency provider for initialized container"""
    if not hasattr(get_initialized_container, "initialized"):
        await initialize_container(container)
        container.wire(
            modules=[
                "app.api.routes.search",
                "app.api.routes.chatbot",
                "app.modules.retrieval.retrieval_service"
            ]
        )
        get_initialized_container.initialized = True
    return container

async def start_kafka_consumers(app_container: QueryAppContainer) -> list:
    """Start all message consumers at application level"""
    logger = app_container.logger()
    consumers = []
    broker_type = get_message_broker_type()

    try:
        # Create RetryManager for persistent failure retry tracking
        redis_config = await MessagingUtils._get_redis_config(app_container)
        retry_manager = MessagingFactory.create_retry_manager(logger, redis_config)
        await retry_manager.initialize()
        logger.info("RetryManager initialized for %s consumer", broker_type.value)

        logger.info(f"Starting AI Config Consumer (broker: {broker_type})...")
        aiconfig_config = await MessagingUtils.create_aiconfig_consumer_config(app_container)
        aiconfig_consumer = MessagingFactory.create_consumer(
            broker_type=broker_type,
            logger=logger,
            config=aiconfig_config,
            retry_manager=retry_manager
        )
        aiconfig_message_handler = await KafkaUtils.create_aiconfig_message_handler(app_container)
        await aiconfig_consumer.start(aiconfig_message_handler)
        consumers.append(("aiconfig", aiconfig_consumer))
        logger.info("AI Config consumer started")

        logger.info(f"All {len(consumers)} message consumers started successfully")
        return consumers

    except Exception as e:
        logger.error(f"Error starting message consumers: {error_text(e)}")
        # Cleanup any started consumers
        for name, consumer in consumers:
            try:
                await consumer.stop()
                logger.info(f"Stopped {name} consumer during cleanup")
            except Exception as cleanup_error:
                logger.error(f"Error stopping {name} consumer during cleanup: {error_text(cleanup_error)}")
        raise

async def stop_kafka_consumers(container: QueryAppContainer) -> bool|None:
    """Stop all Kafka consumers"""
    logger = container.logger()
    consumers = getattr(container, 'kafka_consumers', [])
    for name, consumer in consumers:
        try:
            await consumer.stop()
            logger.info(f"{name.title()} message consumer stopped")
            return True
        except Exception as e:
            logger.error(f"Error stopping {name} consumer: {error_text(e)}")
            return False
        finally:
            # Clear the consumers list
            if hasattr(container, 'kafka_consumers'):
                container.kafka_consumers = []
    return None

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Lifespan context manager for FastAPI"""
    mark_process_non_dumpable()
    install_log_redaction()
    # What the imports built lives as long as the process: no generation-2 collection walks it again (an agent's knowledge hub reads decode
    # thousands of rows, and each such collection held the loop 170-390 ms). Frozen before anything starts, so no work in flight is kept for good.
    _ = freeze_startup_heap(HarnessLog(logging.getLogger(__name__)))

    # A malformed harness flag stops the service here, not on the first request that reads it.
    validate_env_flags()
    # Before anything builds a pool or semaphore off a per-process budget.
    set_process_worker_count(configured_worker_count())

    # Initialize container
    app_container = await get_initialized_container()
    # Store container in app state for access in dependencies
    app.container = app_container

    logger = app.container.logger()
    logger.debug("Starting retrieval application")
    # Skill files live in blob storage (graph_store.py); every service that reads or writes skills needs this.
    from app.agents.agent_loop.skills.resource_blobs import (
        StorageSkillResourceBlobs,
        configure_skill_resource_blobs,
    )

    configure_skill_resource_blobs(StorageSkillResourceBlobs(app_container.config_service(), logger))

    await configure_envelope(app_container.config_service())
    from app.modules.indexing.replay_set import check_main_redis_eviction_policy

    await check_main_redis_eviction_policy(app_container.config_service(), logger, "query")

    await plugin_host.start(config_service=app_container.config_service(), logger=logger)

    # Get the already-resolved graph_provider from container (set during initialization)
    # This avoids coroutine reuse error
    graph_provider = getattr(app_container, '_graph_provider', None)
    if not graph_provider:
        # Fallback: if not set during initialization, resolve it now
        graph_provider = await app_container.graph_provider()
    app.state.graph_provider = graph_provider

    from app.agents.actions.storage_search.storage_search import (
        sweep_orphan_views_at_startup,
    )

    # Reads every org's storage settings, so not while requests wait.
    app.state.orphan_view_sweep_task = spawn_detached(
        sweep_orphan_views_at_startup(app_container.config_service(), graph_provider), name="orphan-view-sweep"
    )

    # Chat attachments parse PDFs in parse workers sized from this governor, so
    # one slow or huge file costs only its own upload: a worker can be killed on
    # a deadline and is what runs out of memory, where a thread is neither. No
    # admission gates are taken here, so its sampling loop is not started.
    from app.modules.parsers import parse_pool
    from app.modules.parsers.pdf.pdf_rasterizer import (
        set_resource_governor as set_pdf_rasterizer_governor,
    )
    from app.services.messaging.config import messaging_env
    from app.services.resource_governor import ResourceGovernor
    from app.utils.llm import is_local_cpu_embedding_configured

    governor = ResourceGovernor(
        logger=logger,
        env_parse=messaging_env.env_max_concurrent_parsing,
        worker_count=configured_worker_count(),
        reserve_embedding_cpus=await is_local_cpu_embedding_configured(
            app_container.config_service(), logger
        ),
    )
    set_pdf_rasterizer_governor(governor)
    parse_pool.set_resource_governor(governor)

    # KB uploads made through chat index in this process, so it invalidates too.
    try:
        from app.services.cache.invalidation_hooks import (
            init_accessible_records_invalidator,
        )
        init_accessible_records_invalidator(
            logger, await app_container.accessible_records_cache(), graph_provider
        )
    except Exception as e:
        logger.warning(f"Failed to register accessible-records invalidator: {error_text(e)}")

    from app.services.permissions.wiring import register_viewer_scope_version

    await register_viewer_scope_version(app_container.config_service(), logger)
    from app.services.permissions.wiring import register_permission_epochs

    await register_permission_epochs(app_container.config_service(), logger)
    from app.services.permissions.wiring import register_scope_generation

    await register_scope_generation(app_container.config_service(), logger)
    # A brand-new caller's graph user is written by the connectors service (it also registers their private
    # knowledge base's connector); this service asks it when a route finds the caller missing.
    register_caller_node_ensurer(connectors_user_node_ensurer(app_container.config_service()))

    # Query embeddings are debited to the install's shared rate bucket. Reads the install secret (never creates it) and binds the
    # store in the background: a missing secret or an unreachable store never delays start-up or fails a query.
    from app.services.llm_gateway import rate_bucket
    from app.services.llm_gateway.query_rate import QueryRateBinding

    rate_bucket.set_home_loop(asyncio.get_running_loop())
    query_rate = QueryRateBinding(app_container.config_service(), logger)
    app.state.query_rate = query_rate
    await query_rate.start()
    # Indexing steps back on a model that people are using.
    from app.services.llm_gateway.chat_presence import watch_chat

    watch_chat()

    # Whatever must be ready before the first message is taken (registered at import time).
    await run_before_consumers("query", app_container)

    # Start all message consumers centrally
    try:
        consumers = await start_kafka_consumers(app_container)
        app_container.kafka_consumers = consumers
        logger.info("All message consumers started successfully")
    except Exception as e:
        logger.error(f"Failed to start message consumers: {error_text(e)}")
        raise

    # Only the list is cross-org: tasks started below must not inherit this scope.
    with system("query_startup"):
        orgs = await graph_provider.get_all_orgs()
    if not orgs:
        logger.info("No organizations found in the system")
    else:
        logger.info("Found organizations in the system")
        retrieval_service = await container.retrieval_service()

        # Warm up the embedding model in the background. The default
        # HuggingFace model (BAAI/bge-large-en-v1.5) can take minutes to
        # download and load on a cold cache, which would otherwise block the
        # FastAPI lifespan and prevent the service from accepting traffic
        # (including health checks) until it finishes. Kick it off as a
        # background task; callers of `get_embedding_model_instance()` will
        # await/coordinate via the internal lock and lazy-load on first use
        # if the warmup hasn't completed yet.
        async def _warmup_embedding_model() -> None:
            try:
                logger.info("Warming up embedding model in background")
                async with call_scope(
                    service_principal("warmup"),
                    Workload.SYSTEM,
                    config_service=container.config_service(),
                    container=container,
                ):
                    await retrieval_service.get_embedding_model_instance()
                logger.info("Embedding model warmup complete")
            except Exception as warmup_error:
                logger.error(
                    f"Embedding model warmup failed (will retry on first use): {error_text(warmup_error)}"
                )

        app.state.embedding_warmup_task = spawn_detached(_warmup_embedding_model())

        # Builtin skill packs are seeded here, once per org per pack version,
        # instead of being checked on every agent request.
        try:
            from app.agents.agent_loop.skills_wiring import skills_enabled

            if skills_enabled():
                from app.agents.agent_loop.skills.manager_factory import (
                    reconcile_builtin_skills_for_orgs,
                )

                app.state.skills_seed_task = asyncio.create_task(
                    reconcile_builtin_skills_for_orgs(graph_provider, container.config_service())
                )
        except Exception as e:
            logger.warning(f"Builtin skill seeding not scheduled at startup (requests will retry): {error_text(e)}")

        # For OpenSearch: pre-load the k-NN HNSW graphs into the OS page cache
        # so that the first search after a restart or force-merge is not blocked
        # by mmap I/O. This is a best-effort operation — a non-OpenSearch provider
        # or a missing collection (first run, no data yet) simply skips silently.
        async def _warmup_knn_index() -> None:
            try:
                vector_db_svc = await container.vector_db_service()
                if not hasattr(vector_db_svc, "warmup"):
                    return
                managed = await retrieval_service.collection_registry.list_managed_collections()
                if not managed:
                    logger.info("k-NN warmup skipped — nothing indexed yet")
                    return
                for entry in managed:
                    if not await vector_db_svc.collection_exists(entry.name):
                        continue
                    logger.info(
                        f"Warming up k-NN index for collection '{entry.name}'"
                    )
                    await vector_db_svc.warmup(entry.name)
                logger.info("k-NN index warmup complete")
            except Exception as warmup_error:
                logger.warning(
                    f"k-NN index warmup failed (non-fatal, search will still work): {error_text(warmup_error)}"
                )

        app.state.knn_warmup_task = spawn_detached(_warmup_knn_index())

        app.state.entity_store_warmup_task = spawn_detached(
            warm_up_entity_vector_store(app_container, logger)
        )

        # Collections created before keyword scoring was fixed (Qdrant IDF,
        # OpenSearch stemming) are updated in place. A deployment that only
        # serves search never reaches the indexing write path that would
        # otherwise do it, so it has to happen here too.
        async def _reconcile_lexical_scoring() -> None:
            # Same reason: the payload indexes of a collection from an older release are added here, not by a first write.
            await retrieval_service.collection_registry.reconcile_payload_indexes()
            try:
                changed = await retrieval_service.collection_registry.reconcile_lexical_scoring()
                if changed:
                    logger.info(f"Updated keyword scoring on collection(s) {changed}")
            except Exception as reconcile_error:
                logger.warning(f"Keyword-scoring reconcile failed (non-fatal): {error_text(reconcile_error)}")

        app.state.lexical_reconcile_task = spawn_detached(_reconcile_lexical_scoring())

        # An entry that lost its model is named again only when its vectors prove the configured model built them. A task
        # of its own: its scan (bounded per collection) and the embedding of the sample must not hold up the reconciles.
        async def _heal_unnamed_collections() -> None:
            from app.services.vector_db.manifest_repair import heal_at_startup

            # After the k-NN warm-up and the reconciles, whose listings can adopt a collection into an entry that names
            # no model. asyncio.wait, not await: cancelling this task must not cancel them.
            earlier = [t for t in (app.state.knn_warmup_task, app.state.lexical_reconcile_task) if t is not None]
            if earlier:
                await asyncio.wait(earlier)
            try:
                async with call_scope(
                    service_principal("manifest_heal"), Workload.SYSTEM, config_service=container.config_service(), container=container,
                ):
                    await heal_at_startup(
                        retrieval_service.collection_registry, container.config_service(), retrieval_service.graph_provider, logger,
                    )
            except Exception as heal_error:
                logger.warning(f"Collection model heal failed (non-fatal): {error_text(heal_error)}")

        app.state.manifest_heal_task = spawn_detached(_heal_unnamed_collections())

    # Prepare the coding sandbox backend before a user needs it. On Docker
    # that means pulling the sandbox image and creating the egress network —
    # otherwise the first `run_code` of a deployment pays for both inside a
    # user's request. Background and best-effort, like the warmups above: a
    # backend that is misconfigured or unreachable must not stop the service
    # from serving everything else, and the reason is recorded on app.state
    # so it can be read back without re-probing the daemon on every health
    # check.
    async def _warmup_coding_sandbox() -> None:
        from app.agent_loop_lib.sandbox.coding.base import SandboxContext
        from app.agent_loop_lib.sandbox.coding.registry import build_default_registry
        from app.agent_loop_lib.sandbox.coding.settings import (
            EnvSandboxSettingsLoader,
            SandboxUnavailableError,
            SharedSandboxConfig,
        )

        try:
            settings = await EnvSandboxSettingsLoader().load(SandboxContext())
            # Size the code sandbox ceiling from the machine in the background;
            # runs use the minimum until it is known.
            from app.agent_loop_lib.sandbox.capacity import get_sandbox_capacity

            get_sandbox_capacity().start_sizing()
            # The live limit samples the machine in every worker; the governor
            # builds it for the modes that have a reading.
            from app.agent_loop_lib.sandbox.governor import get_default_governor
            from app.agent_loop_lib.sandbox.live_limit import get_live_limit

            get_default_governor()
            live_limit = get_live_limit()
            if live_limit is not None:
                live_limit.start()
            registry = build_default_registry(
                shared_config=SharedSandboxConfig(max_lifetime_s=settings.max_lifetime_s),
                backend_options=settings.backend_options,
            )
            factory = registry.get(settings.backend)
            health = await factory.health_check()
            app.state.sandbox_health = {
                "backend": settings.backend,
                "available": health.available,
                "reason": health.reason,
            }
            if not health.available:
                logger.warning(
                    "Coding sandbox backend %r unavailable: %s",
                    settings.backend, health.reason,
                )
                return
            logger.info("Warming up coding sandbox backend %r", settings.backend)
            await factory.warmup()
            logger.info("Coding sandbox warmup complete (%s)", settings.backend)
        except Exception as warmup_error:
            app.state.sandbox_health = {
                "backend": (os.getenv("SANDBOX_MODE") or "").strip().lower() or "unset",
                "available": False,
                "reason": f"{type(warmup_error).__name__}: {warmup_error}",
            }
            if isinstance(warmup_error, SandboxUnavailableError):
                # Read from this process's environment, so a later use fails the same way: no retry to promise.
                logger.warning(
                    "Code execution is off until the sandbox settings are changed and this service is restarted: %s",
                    error_text(warmup_error),
                )
                return
            logger.warning(
                "Coding sandbox warmup failed (will retry on first use): %s",
                error_text(warmup_error),
            )

    app.state.sandbox_warmup_task = spawn_detached(_warmup_coding_sandbox())

    # The code-execution tools leave each run's files in a temp folder for the artifact upload; this removes them
    # once they are older than ARTIFACT_TEMP_TTL_HOURS (CLEANUP-2), and repairs an artifact whose version bump was
    # stored but not recorded (PENDING_RECONCILE).
    from app.modules.transformers.blob_storage import BlobStorage
    from app.sandbox.artifact_cleanup import start_cleanup_task, stop_cleanup_task

    start_cleanup_task(graph_provider, BlobStorage(logger, app_container.config_service(), graph_provider))

    # Sandboxes and conversions a killed worker left behind; a live sibling worker's are kept by their owner marker.
    try:
        from app.services.janitor.temp_dirs import startup_temp_sweep

        await startup_temp_sweep(app_container, logger)
    except Exception as e:
        logger.error(f"Temp sweep at startup failed: {error_text(e)}", exc_info=True)

    # Admin alerts when code runs keep waiting for a sandbox; one worker of
    # the container evaluates, the others wait to take over.
    from app.services.sandbox_alerts.loop import graph_org_ids, run_sandbox_alert_loop

    app.state.sandbox_alert_task = spawn_detached(
        run_sandbox_alert_loop(app_container.config_service(), logger, org_ids=graph_org_ids(graph_provider)),
    )

    # Initialize toolset registry for agent tool execution.
    # auto_discover_toolsets() imports ~20 heavy SDK modules (Google, Microsoft,
    # Slack, …) synchronously. Offload to a worker thread so the event loop
    # stays responsive and the lifespan completes faster.
    logger.info("Initializing in-memory toolset registry for agents...")
    from app.agents.registry.toolset_registry import get_toolset_registry

    toolset_registry = get_toolset_registry()
    await asyncio.to_thread(toolset_registry.auto_discover_toolsets)
    register_extra_toolsets(toolset_registry)
    app.state.toolset_registry = toolset_registry
    logger.info(f"Loaded {len(toolset_registry.list_toolsets())} toolsets in memory")

    # Initialize MCP catalog registry (mirrors the toolset registry above) — needed
    # by `get_assistant_agent`'s `mcpServers` resolution and by the agent-loop
    # runtime's `MCPToolProvider`/`MCPAccessResolver`. Lightweight (no heavy SDK
    # imports, unlike the toolset registry), so no `to_thread` offload needed.
    logger.info("Initializing in-memory MCP server registry for agents...")
    from app.agents.mcp.registry import get_mcp_registry

    mcp_registry = get_mcp_registry()
    mcp_registry.auto_discover_templates()
    app.state.mcp_registry = mcp_registry
    logger.info(f"Loaded {len(mcp_registry.list_templates())} MCP server templates in memory")

    # The MCP admission policy's background work, once per process (none where no admin approves MCP tools).
    from app.harness.mcp_hub.tool_admission import mcp_tool_admission
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    _ = mcp_tool_admission().start(app_container.config_service(), app.state, at_ms=get_epoch_timestamp_in_ms())

    from app.harness.inline import drain_on_termination

    drain_on_termination(app.state)
    # The agent's navigate tool lists through the Knowledge Hub, and this service runs no plan keeper.
    from app.containers.connector import kh_warm_before_serving

    await kh_warm_before_serving(graph_provider, logger)
    # Record rows' reads planned and cached, at start and after a store restart, so a first answer does not run past its
    # deadline; start-up waits a bounded time for the first run.
    from app.modules.record_rows.warm import start_rows_warmup

    app.state.rows_warmup_task = await start_rows_warmup(graph_provider, app_container.config_service(), logger)
    # Each answer allocates and drops many short-lived objects; a gen-0 threshold
    # of 10,000 (default 700) makes young collections rarer while generations 1
    # and 2 keep their default ratios.
    gc.set_threshold(10_000, 10, 10)
    # Every chat shares this loop: a step that holds it makes every other request's awaits (a sign-in read's 1.5 s budget) look slow.
    loop_lag_monitor = loop_lag_monitor_from_env(logger, "query-main")
    if loop_lag_monitor is not None:
        loop_lag_monitor.start()

    yield
    # Shutdown
    logger.info("Shutting down application")
    if loop_lag_monitor is not None:
        loop_lag_monitor.stop()

    from app.harness.inline import InlineClaimer

    inline_claimer = getattr(app.state, "harness_inline", None)
    if isinstance(inline_claimer, InlineClaimer):
        # Running inline attempts yield at their next boundary (drain).
        await inline_claimer.aclose()

    from app.harness.mcp_hub.hub import process_mcp_hub
    from app.harness.mcp_runner.process import process_mcp_runner

    try:
        # Pooled sessions first: a pooled STDIO session holds its runner open.
        await process_mcp_hub.aclose()
    except Exception as e:
        logger.error(f"Error closing pooled MCP sessions: {type(e).__name__}")
    try:
        await process_mcp_runner.aclose()
    except Exception as e:
        logger.error(f"Error stopping MCP runners: {type(e).__name__}")

    await plugin_host.stop()

    stop_cleanup_task()

    # Cancel background warmup tasks if still running.
    for _warmup_attr in (
        "embedding_warmup_task", "knn_warmup_task", "sandbox_warmup_task", "rows_warmup_task",
        "lexical_reconcile_task", "manifest_heal_task", "entity_store_warmup_task", "skills_seed_task",
        "sandbox_alert_task", "orphan_view_sweep_task",
    ):
        warmup_task: asyncio.Task | None = getattr(app.state, _warmup_attr, None)
        if warmup_task is not None and not warmup_task.done():
            warmup_task.cancel()
            try:
                await warmup_task
            except (asyncio.CancelledError, Exception):
                pass

    try:
        # The record query's role-carrier backfill worker; its connector goes back to the queue as it stops.
        from app.modules.retrieval.record_query.role_carriers import (
            stop_role_carrier_backfills,
        )

        await stop_role_carrier_backfills()
    except Exception as e:
        logger.error(f"Error stopping the role-carrier backfill: {type(e).__name__}")

    try:
        from app.agent_loop_lib.sandbox.live_limit import get_live_limit

        live_limit = get_live_limit()
        if live_limit is not None:
            await live_limit.stop()
    except Exception as e:
        logger.error(f"Error stopping the sandbox live limit: {error_text(e)}")

    try:
        from app.agent_loop_lib.sandbox.load_ledger import peek_default_load_ledger

        load_ledger = peek_default_load_ledger()
        if load_ledger is not None:
            await asyncio.to_thread(load_ledger.close)
    except Exception as e:
        logger.error(f"Error flushing the sandbox load ledger: {error_text(e)}")

    try:
        await app.state.query_rate.close()
    except Exception as e:
        logger.error(f"Error stopping the embedding rate limiter binding: {type(e).__name__}")

    # Stop all message consumers
    try:
        await stop_kafka_consumers(app_container)
        logger.info("All message consumers stopped")
    except Exception as e:
        logger.error(f"Error stopping message consumers: {error_text(e)}")

    try:
        from app.services.permissions.wiring import stop_scope_generation_follower

        await stop_scope_generation_follower()
    except Exception as e:
        error_class.log_failure(logger, "scope_generation.follower_stop_failed", e, include_error_text=False)

    # Close configuration service (stops Redis Pub/Sub subscription)
    try:
        config_service = app_container.config_service()
        await config_service.close()
    except Exception as e:
        logger.error(f"Error closing configuration service: {error_text(e)}")

    try:
        from app.modules.parsers import parse_pool
        parse_pool.set_resource_governor(None)
        if parse_pool.shutdown_parse_pool():
            logger.info("Parse worker pool shut down")
    except Exception as e:
        logger.error(f"Error shutting down the parse worker pool: {error_text(e)}")

    try:
        from app.modules.parsers.pdf.pdf_rasterizer import shutdown_pdf_raster_pool
        if shutdown_pdf_raster_pool():
            logger.info("PDF rasterization process pool shut down")
    except Exception as e:
        logger.error(f"Error shutting down PDF rasterization pool: {error_text(e)}")

    try:
        from app.connectors.sources.web.crawl4ai_fetcher import close_shared_fetcher
        await close_shared_fetcher()
    except Exception as e:
        logger.error(f"Error closing the shared headless browser: {error_text(e)}")

    try:
        from app.modules.transformers.blob_storage import (
            close_shared_redis,
            close_shared_session,
        )
        await close_shared_session()
        await close_shared_redis()
        logger.info("Blob storage session closed")
    except Exception as e:
        logger.error(f"Error closing blob storage session: {error_text(e)}")

    try:
        await close_dashboard_limits(app)
    except Exception as e:
        error_class.log_failure(logger, "dashboards.limits_close_failed", e, include_error_text=False)

    try:
        accessible_records_cache = await app_container.accessible_records_cache()
        await accessible_records_cache.close()
        logger.info("Accessible-records cache closed")
    except Exception as e:
        logger.error(f"Error closing accessible-records cache: {error_text(e)}")


# Create FastAPI app with lifespan
_app_dependencies = [Depends(get_initialized_container)]
if ensure_org_context is not None:
    _app_dependencies.append(Depends(ensure_org_context))

def _boot_store(app: FastAPI) -> object | None:
    container = getattr(app, "container", None)
    return container.key_value_store() if container is not None else None


app = FastAPI(
    title="Retrieval API",
    description="API for retrieving information from vector store",
    version="1.0.0",
    lifespan=boot_guard("query", lifespan, _boot_store, logging.getLogger("query.boot")),
    redirect_slashes=False,
    dependencies=_app_dependencies,
)
configure_app(app, "query")

# /health for monitoring; /api/v1/harness authenticates with the worker credential itself.
EXCLUDE_PATHS = ["/health", "/api/v1/harness/"]


def _is_open(path: str) -> bool:
    return any(path.startswith(open_path) for open_path in EXCLUDE_PATHS)


class AuthenticateRequests:
    """Authenticates every request outside EXCLUDE_PATHS.

    Plain ASGI rather than ``@app.middleware("http")``: ``BaseHTTPMiddleware``
    pushes every chunk of a streamed answer through an anyio memory stream.
    A route's exception is logged and answered by http.request.end (request_log).
    """

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Auth may read the body (the replaceUnreadable flag); what it read is replayed to the app, which would
        # otherwise wait forever on a drained receive.
        read: list[dict] = []

        async def recording_receive() -> dict:
            message = await receive()
            if message["type"] == "http.request":
                read.append(message)
            return message

        request = Request(scope, recording_receive)
        if _is_open(request.url.path):
            await self.app(scope, receive, send)
            return
        try:
            # request.state lives in the scope, so the route sees what auth set.
            await authMiddleware(request)
        except HTTPException as exc:
            mark_request_failure(request, exc)
            await JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)(scope, receive, send)
            return
        await self.app(scope, _replaying(read, receive) if read else receive, send)


def _replaying(messages: list[dict], receive: Callable) -> Callable:
    """``receive`` that first hands out the body messages already read, then the live ones (a disconnect)."""
    pending = list(messages)

    async def replay() -> dict:
        return pending.pop(0) if pending else await receive()

    return replay


app.add_middleware(TurnGate)      # inside sign-in: only a caller who may ask waits for a turn
app.add_middleware(AuthenticateRequests)
app.add_middleware(AuthenticateWebSockets, authenticate=authMiddleware, is_open=_is_open)


# Trace context and the request line — outside auth, so both see every request.
install_request_logging(app)
# Plug-ins (app.plugins_manifest) add their request middleware here; started and stopped in lifespan.
plugin_host = load_plugins("query_service")
plugin_host.install(app)


@app.get("/health")
async def health_check() -> JSONResponse:
    """Health check endpoint for the query service itself"""
    try:
        return JSONResponse(
            status_code=200,
            content={
                "status": "healthy",
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )
    except Exception:
        logging.getLogger(__name__).error("Health check failed", exc_info=True)
        return JSONResponse(
            status_code=500,
            content={
                "status": "unhealthy",
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )

install_secret_unavailable_handlers(app)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Answer a malformed request in plain words, keeping FastAPI's ``detail`` list shape."""
    errors = jsonable_encoder(exc.errors())
    # No URL: its query can carry an email or a token. The request's http.request.end has the method and status.
    logging.getLogger(__name__).warning(
        "Request validation failed: %s",
        log_safe_validation_errors(errors),
        extra={"route": route_template(request.scope)},
    )
    message, detail = friendly_validation_errors(errors)
    return JSONResponse(status_code=422, content={"message": message, "detail": detail})


# Include routes from routes.py
# Edition routes first: some sit beside `/agent/{agent_id}` and must match before it.
if query_extension_router is not None:
    app.include_router(query_extension_router, prefix="/api/v1")
app.include_router(search_router, prefix="/api/v1")
app.include_router(knowledge_search_router, prefix="/api/v1")
app.include_router(entity_tools_router, prefix="/api/v1")
app.include_router(records_router, prefix="/api/v1")
app.include_router(record_rows_router, prefix="/api/v1")
if DASHBOARDS_AVAILABLE:  # not mounted at all while off: every method at its addresses answers 404
    app.include_router(dashboard_tiles_router, prefix="/api/v1")
app.include_router(chatbot_router, prefix="/api/v1")
app.include_router(speech_router, prefix="/api/v1")
app.include_router(agent_router, prefix="/api/v1/agent")
app.include_router(skills_router, prefix="/api/v1/skills")
app.include_router(toolsets_router)
app.include_router(code_graph_router, prefix="/api/v1")
app.include_router(graph_view_router, prefix="/api/v1")
if data_explorer_enabled():  # not mounted at all while off: every route answers 404
    app.include_router(data_explorer_router, prefix="/api/v1")
# These routes call whatever provider URL the body names, so only admins may reach them.
app.include_router(health_router, prefix="/api/v1", dependencies=[Depends(require_admin_caller)])
# The in-process claimer of durable runs exists only with the agent harness switched on (ADR-OPS-06).
if env_flag(AGENT_HARNESS_WORKER_ENABLED):
    app.include_router(harness_router, prefix="/api/v1/harness")
    # Node's citation checks (MEM-V2-CIT-3b) run only for harness orgs: switched off, the route does not exist.
    app.include_router(citation_verification_router, prefix="/api/v1")
app.include_router(record_access_router, prefix="/api/v1")
app.include_router(control_plane_drivers_router, prefix="/api/v1/control-plane/drivers")
app.include_router(knowledge_publications_router, prefix="/api/v1")
app.include_router(ai_models_registry_router, prefix="/api/v1")
# OpenAI clients call ``{base}/models``. Base may be ``{origin}/v1`` or the
# query service's ``{origin}/api/v1``.
app.include_router(openai_models_router, prefix="/v1")
app.include_router(openai_models_router, prefix="/api/v1")
if agent_sharing_router is not None:
    app.include_router(agent_sharing_router, prefix="/api/v1/agent")

_EXEC_SENTINEL = "QUERY_UVICORN_EXECED"


def configured_worker_count() -> int:
    """Worker count for this process, tolerant of a malformed value (``worker_count``).

    ``WEB_CONCURRENCY`` is honoured as a fallback because uvicorn reads it whenever
    ``workers`` is left unset, which is what this module used to do.
    """
    return worker_count("QUERY_UVICORN_WORKERS", "WEB_CONCURRENCY")


def run(host: str | None = None, port: int | None = None, *, workers: int | None = None, reload: bool = True) -> None:
    """Run the application"""
    from app.utils.env_utils import bind_host, bind_port

    run_uvicorn(
        "app.query_main:app", workers_env="QUERY_UVICORN_WORKERS", exec_sentinel=_EXEC_SENTINEL,
        host=host or bind_host(), port=port if port is not None else bind_port(8000),
        workers=workers or configured_worker_count(), reload=reload,
    )

if __name__ == "__main__":
    run(reload=False)

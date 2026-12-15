import app.utils.runtime_threads  # noqa: E402 - must precede all ML library imports

import asyncio
import logging
import os
import signal
import sys
import types
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.validation_errors import input_free_422
from app.config.constants.http_status_code import HttpStatusCode
from app.containers.docling import DoclingAppContainer, initialize_container
from app.edition import check_runtime_settings
from app.modules.parsers.pdf.docling_processor import (
    shutdown_docling_pool,
    set_resource_governor as set_docling_processor_governor,
)
from app.modules.parsers.pdf.pdf_rasterizer import (
    set_resource_governor as set_pdf_rasterizer_governor,
)
from app.services.docling.docling_service import (
    DoclingService,
    set_docling_service,
    set_resource_governor,
)
from app.services.docling.docling_service import (
    app as docling_app,
)
from app.services.messaging.config import messaging_env
from app.services.resource_governor import ResourceGovernor
from app.services.resource_governor.controller import run_for_health
from app.services.resource_governor.policy import docling_working_set_gb
from app.telemetry.setup import setup_telemetry
from app.utils.env_utils import bind_host, bind_port, hf_hub_offline, uvicorn_worker_healthcheck_timeout
from app.utils.error_class import log_failure
from app.utils.gc_startup import freeze_startup_heap
from app.utils.logger import install_log_redaction
from app.utils.memory_release import limit_malloc_arenas
from app.utils.process_hardening import mark_process_non_dumpable
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from harness_core.logs import HarnessLog

# Stop at load on a store setting this edition does not run.
check_runtime_settings()


# Only for development/debugging
def handle_sigterm(signum: int, frame: types.FrameType | None) -> None:
    logging.getLogger(__name__).info("Received signal %s, %s; shutting down gracefully", signum, frame)
    sys.exit(0)

signal.signal(signal.SIGTERM, handle_sigterm)
signal.signal(signal.SIGINT, handle_sigterm)

# Initialize container like other services
container = DoclingAppContainer.init("docling_service")
container_lock = asyncio.Lock()

async def get_initialized_container() -> DoclingAppContainer:
    """Dependency provider for initialized container"""
    if not hasattr(get_initialized_container, "initialized"):
        async with container_lock:
            if not hasattr(get_initialized_container, "initialized"):
                await initialize_container(container)
                container.wire(modules=["app.services.docling.docling_service"])
                setattr(get_initialized_container, "initialized", True)
    return container

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Lifespan context manager for FastAPI"""
    mark_process_non_dumpable()
    install_log_redaction()
    # What the imports built lives as long as the process: frozen out of the cyclic collector, so no generation-2 collection
    # walks it again (up to 700 ms each on the imported app). Frozen before anything starts, so no work in flight is kept for good.
    _ = freeze_startup_heap(HarnessLog(logging.getLogger(__name__)))
    # Before the first conversion starts the threads that would take arenas.
    limit_malloc_arenas(2)

    # Initialize container and Docling service
    logger = None
    try:
        app_container = await get_initialized_container()
        app.container = app_container

        # Initialize Docling service with proper dependencies
        config_service = app_container.config_service()
        logger = app_container.logger()
        from app.modules.indexing.replay_set import check_main_redis_eviction_policy

        await check_main_redis_eviction_policy(config_service, logger, "docling")
        app.state.docling_service = DoclingService(
            config_service=config_service, logger=logger
        )
        await app.state.docling_service.initialize()
        # Wire the initialized instance into the mounted routes
        set_docling_service(app.state.docling_service)
        if hf_hub_offline():
            # Docling loads its models at the first parse; name the fix now, not in a parse failure later.
            from app.ai_mode.prefetch import DOCLING_REPOS, PREFETCH_COMMAND, missing

            from app.modules.parsers.pdf.docling_models import operator_artifacts_path

            # With DOCLING_ARTIFACTS_PATH set Docling reads that directory only, and the fill command refuses to run.
            fix = (
                f"fill the directory DOCLING_ARTIFACTS_PATH names ({operator_artifacts_path()}) or unset it"
                if operator_artifacts_path() else PREFETCH_COMMAND
            )
            for repo in (r for r in missing() if r in DOCLING_REPOS):
                logger.error("ai_mode.model_missing", extra={"model": repo, "fetch_command": fix})
    except Exception as e:
        if logger is not None:
            log_failure(logger, "docling.start_failed", e)
        raise

    try:
        await telemetry.bind(config_service, logger).start()
    except Exception as e:
        logger.warning(f"❌ Failed to start telemetry pusher: {e}")

    # One governor per process, sharing the HEAVY_PARSE ceiling/adaptation
    # concept with the Parsing Service but sized from *this* container's own
    # cgroup/CPU limits (Docling typically runs in its own, differently
    # sized container). Wired into the mounted docling_service module via a
    # module-level singleton since it has its own FastAPI app/state (see
    # set_resource_governor's docstring).
    worker_count = max(1, int(os.getenv("DOCLING_UVICORN_WORKERS", "1")))
    # Imported here: this module pulls in the LLM provider libraries, which this service
    # otherwise never loads.
    from app.utils.llm import is_local_cpu_embedding_configured

    governor = ResourceGovernor(
        logger=logger,
        env_parse=messaging_env.env_max_concurrent_parsing,
        worker_count=worker_count,
        reserve_embedding_cpus=await is_local_cpu_embedding_configured(
            config_service, logger
        ),
        # Every permit here is a Docling conversion: its own working set, whatever the
        # PdfPlumber parent base or the lane charges are.
        heavy_working_set_gb=docling_working_set_gb(),
    )
    app.state.governor = governor
    set_resource_governor(governor)
    # Both leaf modules run a worker-process OOM-kill (BrokenProcessPool)
    # straight into the governor's fast incident path instead of only the
    # periodic sampler noticing the pressure it already caused.
    set_docling_processor_governor(governor)
    set_pdf_rasterizer_governor(governor)
    governor_task = asyncio.create_task(governor.run())

    yield

    # Shutdown
    logger.info("🔄 Shutting down Docling service")
    shutdown_docling_pool()
    governor.stop()
    governor_task.cancel()
    try:
        await governor_task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Error during resource governor shutdown")
    governor.close()
    if telemetry.pusher is not None:
        await telemetry.pusher.stop()

    # Close configuration service (stops Redis Pub/Sub subscription)
    try:
        config_service = app_container.config_service()
        await config_service.close()
    except Exception as e:
        logger.error(f"❌ Error closing configuration service: {e}")


from app.api.middlewares.request_context import RequestContextMiddleware
from app.utils.request_context import set_service_suffix

set_service_suffix("-ds")

app = FastAPI(
    lifespan=lifespan,
    title="Docling Processing Service",
    description="Microservice for PDF processing using Docling",
    version="1.0.0",
    exception_handlers={RequestValidationError: input_free_422},
)

# Trace context — outermost.
app.add_middleware(RequestContextMiddleware)

# The mounted app answers its own routes' 422s, so it needs the handler too.
docling_app.add_exception_handler(RequestValidationError, input_free_422)
# Mount the Docling service routes
app.mount("/", docling_app)

# Telemetry: metrics middleware + pusher (started/stopped in lifespan).
telemetry = setup_telemetry(app, service_name="docling_service")

@app.get("/health")
async def health_check() -> JSONResponse:
    """Health check endpoint"""
    try:
        # Check if Docling service is healthy
        svc = getattr(app.state, "docling_service", None)
        if not svc:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "service": "docling",
                    "error": "DoclingService not initialized",
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )

        # Check if service has health_check method and call it
        if not hasattr(svc, "health_check"):
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "service": "docling",
                    "error": "DoclingService does not have health_check method",
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )

        # Call the health check method
        is_healthy = await svc.health_check()

        if is_healthy:
            content: dict = {
                "status": "healthy",
                "service": "docling",
                "timestamp": get_epoch_timestamp_in_ms(),
            }
            governor: ResourceGovernor | None = getattr(app.state, "governor", None)
            if governor is not None:
                try:
                    content["resource_governor"] = await run_for_health(governor.stats)
                except Exception as stats_error:
                    # Observability failure must not fail the liveness
                    # probe — the service itself is still healthy.
                    container.logger().warning("Resource governor stats failed: %s", stats_error)
                    content["resource_governor"] = {"error": "unavailable"}
            return JSONResponse(
                status_code=HttpStatusCode.SUCCESS.value,
                content=content,
            )
        else:
            return JSONResponse(
                status_code=HttpStatusCode.UNHEALTHY.value,
                content={
                    "status": "unhealthy",
                    "service": "docling",
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )
    except Exception:
        container.logger().exception("Health check failed")
        return JSONResponse(
            status_code=500,
            content={
                "status": "fail",
                "error": "Health check failed",
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )

def run(host: str | None = None, port: int | None = None, *, reload: bool = False) -> None:
    """Run the Docling service"""
    host = host or bind_host()
    port = port if port is not None else bind_port(8081)
    workers = max(1, int(os.getenv("DOCLING_UVICORN_WORKERS", "1")))
    if reload and workers > 1:
        workers = 1
    uvicorn.run(
        "app.docling_main:app",
        host=host,
        port=port,
        log_level="info",
        reload=reload,
        workers=workers,
        timeout_worker_healthcheck=uvicorn_worker_healthcheck_timeout(),
    )

if __name__ == "__main__":
    run(reload=False)

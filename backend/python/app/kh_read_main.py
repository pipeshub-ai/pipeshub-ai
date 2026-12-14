"""The Knowledge Hub read service: the connectors service's Knowledge Hub routes, served by worker processes that only read.

It mounts the Knowledge Hub router and ``/health``, with the connectors service's request authentication. It runs no sync, consumer,
migration, schema step or background job, except the Knowledge Hub plan keeper (plans are kept per database connection and connector class indexes per process, so each worker
keeps its own). Every write unit of work in it is refused (``refuse_writes``), and its read units run ``READ ONLY``. It needs a database the
connectors service has already set up: it never sets one up itself. ``KH_READ_WORKERS`` (``app.capacity.kh_read``) says how many worker
processes the supervisor starts; 0 starts none, and the connectors service keeps serving these routes either way.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress

from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

import app.utils.runtime_threads  # must precede all ML library imports
from app.api.middlewares.request_log import install_request_logging
from app.api.middlewares.service_auth import install_service_auth
from app.api.validation_errors import input_free_422
from app.capacity.kh_read import KNOB, kh_read_workers
from app.core.db import refuse_writes
from app.core.org_context import spawn_detached
from app.edition_config import (
    check_knowledge_hub_listing,
    ensure_org_context,
    knowledge_hub_service_factory,
)
from app.utils.logger import install_log_redaction
from app.utils.request_context import set_service_suffix

set_service_suffix("-kh")
from app.connectors.sources.localKB.api.knowledge_hub_router import (  # noqa: E402 - after set_service_suffix, like the imports around it
    get_knowledge_hub_service,
    knowledge_hub_router,
)
from app.containers.connector import _kh_plan_keeper, kh_warm_before_serving  # noqa: E402
from app.edition import check_runtime_settings  # noqa: E402
from app.edition_containers import ConnectorAppContainer  # noqa: E402
from app.edition_services import configure_app  # noqa: E402
from app.modules.indexing.replay_set import check_main_redis_eviction_policy  # noqa: E402
from app.services.permissions.wiring import (  # noqa: E402
    register_permission_epochs,
    register_viewer_scope_version,
)
from app.utils import error_class  # noqa: E402
from app.utils.process_hardening import mark_process_non_dumpable  # noqa: E402
from app.utils.time_conversion import get_epoch_timestamp_in_ms  # noqa: E402
from app.utils.uvicorn_launcher import run_uvicorn, worker_count  # noqa: E402
from app.utils.worker_scaling import set_process_worker_count  # noqa: E402

check_runtime_settings()

container = ConnectorAppContainer.init("kh_read_service")

_EXEC_SENTINEL = "KH_READ_UVICORN_EXECED"
OPEN_PATHS = ("/health",)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    # Before anything can open a unit of work: a write anywhere in this process is a bug in the read path, never a silent write.
    refuse_writes()
    mark_process_non_dumpable()
    install_log_redaction()
    set_process_worker_count(worker_count(KNOB))
    logger = container.logger()
    data_store = await container.data_store()
    if not data_store:
        raise RuntimeError("the data store could not be initialized")
    container.wire(modules=["app.connectors.sources.localKB.api.knowledge_hub_router"])
    app.container = container  # type: ignore[attr-defined]
    config_service = container.config_service()
    app.state.config_service = config_service
    # It writes to the main Redis too (the viewer-scope cache), so it refuses an evicting one as the connectors service does.
    await check_main_redis_eviction_policy(config_service, logger, "kh_read")
    app.state.graph_provider = data_store.graph_provider
    # The same permission caches the connectors service reads through, shared in Redis.
    await register_viewer_scope_version(config_service, logger)
    await register_permission_epochs(config_service, logger)
    await kh_warm_before_serving(data_store.graph_provider, logger)
    plan_keeper = spawn_detached(_kh_plan_keeper(data_store.graph_provider, config_service, logger), name="kh_plan_keeper")
    logger.info("kh_read.ready")
    try:
        yield
    finally:
        plan_keeper.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await plan_keeper
        try:
            await config_service.close()
        except Exception as e:
            error_class.log_failure(logger, "kh_read.config_close_failed", e, level=logging.WARNING, include_error_text=False)


_app_dependencies = [Depends(ensure_org_context)] if ensure_org_context is not None else []

app = FastAPI(
    title="Knowledge Hub Read Service",
    description="The Knowledge Hub routes of the connectors service, read only",
    version="1.0.0",
    lifespan=lifespan,
    dependencies=_app_dependencies,
    exception_handlers={RequestValidationError: input_free_422},
)
configure_app(app, "kh_read")
authenticate_requests = install_service_auth(app, OPEN_PATHS)
install_request_logging(app)


@app.get("/health")
async def health_check() -> JSONResponse:
    """Healthy once the lifespan has opened the graph store; until then (or if it failed) 503."""
    if getattr(app.state, "graph_provider", None) is None:
        return JSONResponse(status_code=503, content={"status": "fail", "timestamp": get_epoch_timestamp_in_ms()})
    return JSONResponse(status_code=200, content={"status": "healthy", "timestamp": get_epoch_timestamp_in_ms()})


check_knowledge_hub_listing()
app.include_router(knowledge_hub_router)
if knowledge_hub_service_factory is not None:
    app.dependency_overrides[get_knowledge_hub_service] = knowledge_hub_service_factory


def run(host: str | None = None, port: int | None = None, *, workers: int | None = None, reload: bool = False) -> None:
    """Serve on ``port`` (default 8089) with ``workers`` processes (default ``KH_READ_WORKERS``, at least one once started)."""
    from app.utils.env_utils import bind_host, bind_port

    run_uvicorn(
        "app.kh_read_main:app", workers_env=KNOB, exec_sentinel=_EXEC_SENTINEL,
        host=host or bind_host(), port=port if port is not None else bind_port(8089),
        workers=workers or max(1, kh_read_workers()), reload=reload,
    )


if __name__ == "__main__":
    run()

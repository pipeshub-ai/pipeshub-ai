"""Paid-call endpoint entry point (port 8094, in the application pod).

The trusted core's side of ``PaidCalls``: it decides nothing a parse could decide for itself. It verifies the parse
grant, recomputes the record's plan, and makes the paid call with the org's own model, the gateway, and the paid-result
cache, under the grant's identity. See ``app/services/paid_calls/AGENTS.md``.
"""
import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager, suppress
from typing import Any

import uvicorn
from fastapi import FastAPI

import app.utils.runtime_threads
from app.containers.extraction import ExtractionAppContainer, initialize_container
from app.edition import check_runtime_settings
from app.edition_services import configure_app
from app.modules.parsers.pdf.vlm_ocr_strategy import vlm_ocr_max_pages
from app.services.llm_gateway.fleet_redis import (
    bind_fleet_redis,
    bind_service_fleet,
    get_fleet_redis,
)
from app.services.paid_calls.admission import BytesAdmission, max_inflight_bytes
from app.services.paid_calls.app import build_app
from app.services.paid_calls.ceilings import RedisCounters, SpendCeilings
from app.services.paid_calls.endpoint import EndpointDeps, scoped_secret
from app.services.paid_calls.plan import compute_caps
from app.services.paid_calls.run_state import RunStore
from app.utils.env_utils import bind_host, bind_port
from app.utils.logger import install_log_redaction
from app.utils.process_hardening import mark_process_non_dumpable

logger = logging.getLogger("paid_calls_main")

#: The endpoint serves TLS when the pod mounts a certificate and key (the chart's ``parsing.paidCalls.tlsSecretName``): the
#: grant, the run reference and the page images cross the cluster network on this hop.
TLS_CERT_ENV = "PAID_CALLS_TLS_CERT_FILE"
TLS_KEY_ENV = "PAID_CALLS_TLS_KEY_FILE"


def tls_options(env: Mapping[str, str]) -> dict[str, str]:
    """uvicorn's TLS arguments from the environment: none for plain HTTP, both files for TLS. One of the two is a
    misconfiguration that stops the start rather than serving a plaintext port the operator believes is encrypted."""
    cert, key = env.get(TLS_CERT_ENV, "").strip(), env.get(TLS_KEY_ENV, "").strip()
    if bool(cert) != bool(key):
        raise RuntimeError(f"{TLS_CERT_ENV} and {TLS_KEY_ENV} must be set together")
    return {"ssl_certfile": cert, "ssl_keyfile": key} if cert else {}

check_runtime_settings()

# The same DI container as the other model-calling services: a configuration service over the encrypted store.
container = ExtractionAppContainer.init("paid_calls_service")
container_lock = asyncio.Lock()


async def _get_initialized_container() -> ExtractionAppContainer:
    if not hasattr(_get_initialized_container, "initialized"):
        async with container_lock:
            if not hasattr(_get_initialized_container, "initialized"):
                await initialize_container(container)
                setattr(_get_initialized_container, "initialized", True)
    return container


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    mark_process_non_dumpable()
    install_log_redaction()
    app_container = await _get_initialized_container()
    config_service = app_container.config_service()
    app_logger = app_container.logger()
    from app.modules.indexing.replay_set import check_main_redis_eviction_policy

    # Run state, the reply memo and the spend counters live in this Redis: an evicting policy would drop them mid-run.
    await check_main_redis_eviction_policy(config_service, app_logger, "paid_calls")
    from app.modules.pipeline.ai_mode import install_indexing_gate

    install_indexing_gate(config_service)
    # The provider breaker is the fleet's: shared through Redis with every other process that calls a model.
    fleet_registry = await bind_service_fleet(config_service, app_logger)
    fleet = get_fleet_redis()
    assert fleet is not None
    app.state.paid_calls_deps = EndpointDeps(
        config_service=config_service,
        run_store=RunStore(fleet.client, fleet.key),
        ceilings=SpendCeilings(RedisCounters(fleet.client, fleet.key), max_pages=vlm_ocr_max_pages),
        admission=BytesAdmission(max_inflight_bytes()),
        plan_for_org=lambda org_id: compute_caps(config_service, org_id),
        secret=lambda: scoped_secret(config_service),
        log=app_logger,
    )
    app_logger.info("Paid-call endpoint started")
    yield
    bind_fleet_redis(None)
    await fleet_registry.aclose()
    with suppress(Exception):
        await config_service.close()


def _create_app() -> FastAPI:
    deps_placeholder: Any = None
    app = build_app(deps_placeholder)  # type: ignore[arg-type]  # replaced in the lifespan, before any request
    app.router.lifespan_context = lifespan
    configure_app(app, "paid_calls")
    return app


app = _create_app()


def run(host: str | None = None, port: int | None = None) -> None:
    uvicorn.run(
        "app.paid_calls_main:app",
        host=host or bind_host(),
        port=port if port is not None else bind_port(8094, "PAID_CALLS_PORT"),
        log_level="info",
        **tls_options(os.environ),
    )


if __name__ == "__main__":
    run()

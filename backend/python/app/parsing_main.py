"""Parsing Service entry point.

Standalone FastAPI microservice (port 8092) that accepts file bytes and
returns a ``BlocksContainer`` JSON.  All parser implementations live in
``app/services/parsing/providers/``.  The :class:`ParserRegistry` maps
(format_key, provider) to the correct :class:`IParser`.
"""
import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse

import app.utils.runtime_threads  # noqa: E402 - must precede ML imports
from app.api.routes.parsing import parse_admission_stats
from app.api.routes.parsing import router as parsing_router
from app.api.validation_errors import input_free_422
from app.config.configuration_service import ConfigurationService
from app.config.constants.ai_models import OCRProvider
from app.containers.parsing import ParsingAppContainer, initialize_container
from app.core.org_context import spawn_in_request
from app.edition import check_runtime_settings
from app.edition_services import configure_app
from app.modules.parsers.blocks.blocks_parser import BlocksParser
from app.modules.parsers.code_parser.code_file_parser import CodeFileParser
from app.modules.parsers.csv.csv_parser import CSVParser
from app.modules.parsers.docx.docparser import DocParser
from app.modules.parsers.email.msg_parser import EmlParser, MsgParser
from app.modules.parsers.epub.epub_parser import EPUBParser
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.modules.parsers.excel.xls_parser import XLSParser
from app.modules.parsers.html_parser.docling_html_parser import DoclingHtmlParser
from app.modules.parsers.html_parser.selectolax_html_parser import SelectolaxHtmlParser
from app.modules.parsers.image_parser.image_parser import ImageParser
from app.modules.parsers.json.json_parser import JSONParser
from app.modules.parsers.markdown.docling_markdown_parser import DoclingMarkdownParser
from app.modules.parsers.markdown.markdown_it_parser import MarkdownItParser
from app.modules.parsers.markdown.mdx_parser import MDXParser
from app.modules.parsers.ooxml.ooxml_package_parser import OoxmlPackageParser
from app.modules.parsers.parse_pool import (
    set_resource_governor as set_parse_pool_governor,
)
from app.modules.parsers.parse_pool import shutdown_parse_pool
from app.modules.parsers.pdf.docling_processor import (
    DoclingProcessor,
    enable_recycled_conversions,
    recycled_local_docling,
    shutdown_docling_pool,
)
from app.modules.parsers.pdf.docling_processor import (
    set_resource_governor as set_docling_processor_governor,
)
from app.modules.parsers.pdf.pdf_rasterizer import (
    pdf_raster_pool_size,
)
from app.modules.parsers.pdf.pdf_rasterizer import (
    set_resource_governor as set_pdf_rasterizer_governor,
)
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from app.modules.parsers.pdf.table_hybrid_flow import shutdown_shadow
from app.modules.parsers.pptx.ppt_parser import PPTParser
from app.modules.parsers.sql.sql_table_parser import SQLTableParser
from app.modules.parsers.sql.sql_view_parser import SQLViewParser
from app.modules.parsers.text.plain_text_parser import PlainTextParser
from app.modules.parsers.yaml.yaml_parser import YAMLParser
from app.services.docling.client import DoclingClient
from app.services.llm_gateway.fleet_redis import bind_fleet_redis, bind_service_fleet
from app.services.llm_gateway.gateway import get_llm_gateway
from app.services.llm_gateway.wire import hook_status as wire_hook_status
from app.services.messaging.config import messaging_env
from app.services.paid_calls.paths import path_stats
from app.services.paid_calls.pod_mode import pod_mode
from app.services.paid_calls.tripwire import in_process_paid_calls, install_for_pod_mode
from app.services.parsing.drain import (
    CANCEL_CLEANUP_WAIT_S,
    UNWIND_JOIN_SECONDS,
    drain_answer_seconds,
    join_unwinding_parses,
    set_drain_notice,
)
from app.services.parsing.interface import ParserProvider
from app.services.parsing.load import parse_load, render_metrics
from app.services.parsing.pod_memory_wiring import build_pod_memory_guard
from app.services.parsing.providers.docling_service_parser import DoclingServiceParser
from app.services.parsing.providers.local_docling_parser import LocalDoclingParser
from app.services.parsing.providers.ocr_parser import OCRParser
from app.services.parsing.providers.pdfplumber_parser import PdfPlumberParser
from app.services.parsing.providers.smart_pdf_parser import SmartPDFParser
from app.services.parsing.registry import ParserRegistry
from app.services.parsing.shutdown_gate import (
    get_shutdown_gate,
    inflight_drain_seconds,
    install_shutdown_gate,
)
from app.services.resource_governor import ResourceGovernor
from app.services.resource_governor.controller import run_for_health
from app.services.resource_governor.lanes import lanes_health
from app.services.resource_governor.pod_footprint import PDF_ROUTE_POOL
from app.services.resource_governor.probe import (
    effective_cpu_count,
    effective_cpu_source,
)
from app.utils.env_utils import bind_host, bind_port, uvicorn_worker_healthcheck_timeout
from app.utils.error_class import log_failure
from app.utils.gc_startup import freeze_startup_heap
from app.utils.llm import is_local_cpu_embedding_configured
from app.utils.logger import install_log_redaction
from app.utils.process_hardening import mark_process_non_dumpable
from harness_core.logs import HarnessLog

logger = logging.getLogger("parsing_main")

# Headroom on top of (heavy + light) permits so a request's own sequential
# to_thread hops (e.g. LibreOffice write, then Excel/CSV parse) don't starve
# for a slot while another request is mid-parse.
PARSE_THREAD_POOL_HEADROOM = 4


# No SIGTERM/SIGINT handler is installed at import. uvicorn installs its own while it serves and drains
# in-flight requests before it exits; this module is imported again behind uvicorn's import string
# (``app.parsing_main:app``), so a handler set at import would be a second owner of those signals. The lifespan startup
# (which runs once uvicorn has installed its handlers) only wraps them, so that a stop runs in one order: not ready
# first, serving for ``PARSING_DRAIN_DELAY_SECONDS``, then the stop notice for the parse route (``app.services.parsing.drain``)
# and uvicorn's own shutdown (``app.services.parsing.shutdown_gate``). uvicorn stays the owner of the shutdown.

# Stop at load on a store setting this edition does not run.
check_runtime_settings()

container = ParsingAppContainer.init("parsing_service")
container_lock = asyncio.Lock()


async def _get_initialized_container() -> ParsingAppContainer:
    if not hasattr(_get_initialized_container, "initialized"):
        async with container_lock:
            if not hasattr(_get_initialized_container, "initialized"):
                await initialize_container(container)
                setattr(_get_initialized_container, "initialized", True)
    return container


def _build_registry(config_service: ConfigurationService, app_logger: logging.Logger) -> ParserRegistry:
    """Build and configure the :class:`ParserRegistry` with all providers."""

    registry = ParserRegistry()

    # ----------------------------------------------------------------
    # Shared parser instances
    # ----------------------------------------------------------------
    docling_client = DoclingClient(
        service_url=os.getenv("DOCLING_SERVICE_URL", "http://localhost:8081"),
        config_service=config_service,
    )
    docling_processor = DoclingProcessor(logger=app_logger, config=config_service)
    
    image_parser = ImageParser(app_logger)
    default_html_parser = SelectolaxHtmlParser()
    docling_html_parser = DoclingHtmlParser()
    csv_parser = CSVParser(config_service=config_service)
    tsv_parser = CSVParser(config_service=config_service, delimiter="\t")
    excel_parser = ExcelParser(app_logger, config_service)
    xls_parser = XLSParser(excel_parser)
    sql_table_parser = SQLTableParser()
    sql_view_parser = SQLViewParser()

    default_md_parser = MarkdownItParser()
    docling_md_parser = DoclingMarkdownParser(app_logger, config_service)

    default_mdx_parser = MDXParser(default_md_parser)
    docling_mdx_parser = MDXParser(docling_md_parser)

    # Build provider instances
    docling_svc_parser = DoclingServiceParser(docling_client)
    local_docling_parser = LocalDoclingParser(docling_processor)
    doc_parser = DocParser(local_docling_parser)
    ppt_parser = PPTParser(local_docling_parser)
    pdfplumber_parser = PdfPlumberParser(PDFPlumberOpenCVProcessor(app_logger, config_service))

    from app.modules.parsers.pdf.ocr_handler import OCRHandler  # noqa: PLC0415
    ocr_handler = OCRHandler(app_logger, OCRProvider.VLM_OCR.value, config=config_service)
    from app.ai_mode.runtime import shared_resolver
    # A private AI mode's OCR policy is applied by the in-process indexing path; here OCR is refused for it.
    ai_mode_resolver = shared_resolver(config_service)
    default_ocr_parser = OCRParser(ocr_handler, docling_md_parser, ai_mode_resolver)
    docling_ocr_parser = OCRParser(ocr_handler, docling_md_parser, ai_mode_resolver)
    
    registry.register("blocks", ParserProvider.DEFAULT, BlocksParser(app_logger, config_service))

    # ----------------------------------------------------------------
    # JSON / YAML — deterministic, schema-aware natural-language chunking
    # ----------------------------------------------------------------
    json_parser = JSONParser()
    registry.register("json", ParserProvider.DEFAULT, json_parser)
    registry.register("yaml", ParserProvider.DEFAULT, YAMLParser(json_parser))
    # ----------------------------------------------------------------
    # PDF
    # ----------------------------------------------------------------
    smart_pdf_docling = SmartPDFParser(docling_svc_parser, docling_ocr_parser)
    # Same flag as the in-process indexing path (app/events/events.py).
    use_pdfplumber = os.environ.get("ENABLE_PDFPLUMBER_PROCESSOR", "false").lower() == "true"
    if use_pdfplumber:
        smart_pdf_default = SmartPDFParser(pdfplumber_parser, default_ocr_parser, primary_route=PDF_ROUTE_POOL)
    else:
        smart_pdf_default = SmartPDFParser(
            docling_svc_parser, default_ocr_parser, large_pdf_parser=pdfplumber_parser
        )
    registry.register("pdf", ParserProvider.DOCLING, smart_pdf_docling)
    registry.register("pdf", ParserProvider.DEFAULT, smart_pdf_default)

    # EPUB chapters are XHTML, so each book goes through the HTML parser of
    # the same provider.
    registry.register("epub", ParserProvider.DOCLING, EPUBParser(docling_html_parser))
    registry.register("epub", ParserProvider.DEFAULT, EPUBParser(default_html_parser))

    # ----------------------------------------------------------------
    # DOCX / DOC — local Docling handles these in-process
    # ----------------------------------------------------------------
    registry.register("docx", ParserProvider.DOCLING, local_docling_parser)
    registry.register("docx", ParserProvider.DEFAULT, local_docling_parser)
    registry.register("doc", ParserProvider.DOCLING, doc_parser)
    registry.register("doc", ParserProvider.DEFAULT, doc_parser)
    odt_parser = DocParser(local_docling_parser, input_ext="odt")
    registry.register("odt", ParserProvider.DOCLING, odt_parser)
    registry.register("odt", ParserProvider.DEFAULT, odt_parser)
    rtf_parser = DocParser(local_docling_parser, input_ext="rtf")
    registry.register("rtf", ParserProvider.DOCLING, rtf_parser)
    registry.register("rtf", ParserProvider.DEFAULT, rtf_parser)
    # A macro-enabled document or a template, rewritten as the plain package it holds.
    word_package_parser = OoxmlPackageParser(local_docling_parser, "word")
    registry.register("docm", ParserProvider.DOCLING, word_package_parser)
    registry.register("docm", ParserProvider.DEFAULT, word_package_parser)
    registry.register("dotx", ParserProvider.DOCLING, word_package_parser)
    registry.register("dotx", ParserProvider.DEFAULT, word_package_parser)
    slides_package_parser = OoxmlPackageParser(local_docling_parser, "slides")
    registry.register("potx", ParserProvider.DOCLING, slides_package_parser)
    registry.register("potx", ParserProvider.DEFAULT, slides_package_parser)


    # ----------------------------------------------------------------
    # PPTX / PPT
    # ----------------------------------------------------------------
    registry.register("pptx", ParserProvider.DOCLING, local_docling_parser)
    registry.register("pptx", ParserProvider.DEFAULT, local_docling_parser)
    registry.register("ppt", ParserProvider.DOCLING, ppt_parser)
    registry.register("ppt", ParserProvider.DEFAULT, ppt_parser)
    
    # ----------------------------------------------------------------
    # TXT
    # ----------------------------------------------------------------
    registry.register("txt", ParserProvider.DEFAULT, default_md_parser)
    registry.register("txt", ParserProvider.DOCLING, docling_md_parser)
    # ----------------------------------------------------------------
    # CODE (tree-sitter)
    # ----------------------------------------------------------------
    registry.register("code", ParserProvider.DEFAULT, CodeFileParser())
    # ----------------------------------------------------------------
    # MDX
    # ----------------------------------------------------------------
    registry.register("mdx", ParserProvider.DEFAULT, default_mdx_parser)
    registry.register("mdx", ParserProvider.DOCLING, docling_mdx_parser)

    registry.register("md", ParserProvider.DEFAULT, default_md_parser)
    registry.register("md", ParserProvider.DOCLING, docling_md_parser)

    # ----------------------------------------------------------------
    # HTML
    # ----------------------------------------------------------------
    registry.register("html", ParserProvider.DEFAULT, default_html_parser)
    registry.register("html", ParserProvider.DOCLING, docling_html_parser)

    # ----------------------------------------------------------------
    # Mail files; logs and configuration files (plain text, never Markdown)
    # ----------------------------------------------------------------
    msg_parser = MsgParser(SelectolaxHtmlParser(allow_remote_fetch=False))
    registry.register("msg", ParserProvider.DEFAULT, msg_parser)
    registry.register("msg", ParserProvider.DOCLING, MsgParser(DoclingHtmlParser(allow_remote_fetch=False)))
    registry.register("eml", ParserProvider.DEFAULT, EmlParser(SelectolaxHtmlParser(allow_remote_fetch=False)))
    registry.register("eml", ParserProvider.DOCLING, EmlParser(DoclingHtmlParser(allow_remote_fetch=False)))
    plain_text_parser = PlainTextParser()
    registry.register("log", ParserProvider.DEFAULT, plain_text_parser)
    registry.register("cfg", ParserProvider.DEFAULT, plain_text_parser)

    # ----------------------------------------------------------------
    # CSV / TSV
    # ----------------------------------------------------------------
    registry.register("csv", ParserProvider.DEFAULT, csv_parser)
    registry.register("tsv", ParserProvider.DEFAULT, tsv_parser)

    # ----------------------------------------------------------------
    # Excel
    # ----------------------------------------------------------------
    registry.register("xlsx", ParserProvider.DEFAULT, excel_parser)
    registry.register("xls", ParserProvider.DEFAULT, xls_parser)

    # ----------------------------------------------------------------
    # Images
    # ----------------------------------------------------------------
    for fmt in ("png", "jpg", "jpeg", "webp", "svg", "gif", "bmp", "tiff", "tif", "heic", "heif"):
        registry.register(fmt, ParserProvider.DEFAULT, image_parser)

    # ----------------------------------------------------------------
    # SQL tables / views
    # ----------------------------------------------------------------
    registry.register("sql_table", ParserProvider.DEFAULT, sql_table_parser)
    registry.register("sql_view", ParserProvider.DEFAULT, sql_view_parser)

    return registry


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    mark_process_non_dumpable()
    install_log_redaction()
    # What the imports built lives as long as the process: frozen out of the cyclic collector, so no generation-2 collection
    # walks it again (up to 700 ms each on the imported app). Frozen before anything starts, so no work in flight is kept for good.
    _ = freeze_startup_heap(HarnessLog(logging.getLogger(__name__)))
    install_shutdown_gate(on_stop=set_drain_notice)
    app_container = await _get_initialized_container()
    app.container = app_container  # type: ignore[attr-defined]

    config_service = app_container.config_service()
    app_logger = app_container.logger()
    from app.modules.indexing.replay_set import check_main_redis_eviction_policy

    await check_main_redis_eviction_policy(config_service, app_logger, "parsing")
    from app.modules.pipeline.ai_mode import install_indexing_gate

    # Table summaries made while parsing follow the org's AI mode.
    install_indexing_gate(config_service)

    app_logger.info("Paid-call pod mode: %s", pod_mode().value)   # an unknown podMode stops the start, here

    enable_recycled_conversions(recycled_local_docling())
    app.state.parser_registry = _build_registry(config_service, app_logger)

    # ------------------------------------------------------------------
    # Resource-adaptive admission: one governor per process, derives
    # heavy/light parse ceilings from cgroup/CPU limits (falling back to
    # the operator's MAX_CONCURRENT_PARSING when set) and adapts the
    # effective limits within them as load changes. The route resolves the
    # matching gate per request (see api/routes/parsing.py).
    # ------------------------------------------------------------------
    worker_count = max(1, int(os.getenv("PARSING_UVICORN_WORKERS", "1")))
    governor = ResourceGovernor(
        logger=app_logger,
        env_parse=messaging_env.env_max_concurrent_parsing,
        worker_count=worker_count,
        reserve_embedding_cpus=await is_local_cpu_embedding_configured(
            config_service, app_logger
        ),
    )
    app.state.governor = governor
    app.state.pod_memory = await build_pod_memory_guard(governor, worker_count=worker_count, logger=app_logger)
    governor_task = asyncio.create_task(governor.run())
    # Both leaf modules run a worker-process OOM-kill (BrokenProcessPool)
    # straight into the governor's fast incident path instead of only the
    # periodic sampler noticing the pressure it already caused.
    set_docling_processor_governor(governor)
    set_pdf_rasterizer_governor(governor)
    set_parse_pool_governor(governor)

    # Size the loop's default executor (used by every asyncio.to_thread
    # offload) to the combined heavy+light ceiling so CPU-bound parsers
    # can't oversubscribe the box even before the adaptive limits ramp up
    # from their conservative warm-start floor.
    ceilings = governor.ceilings
    thread_pool_size = ceilings.heavy + ceilings.light + PARSE_THREAD_POOL_HEADROOM
    executor = ThreadPoolExecutor(
        max_workers=thread_pool_size,
        thread_name_prefix="parsing-worker",
    )
    asyncio.get_running_loop().set_default_executor(executor)
    app.state.parse_executor = executor

    # The model providers' circuit breaker is the fleet's: shared with the indexing service through Redis, so every
    # process and pod sees the same outage.
    fleet_registry = await bind_service_fleet(config_service, app_logger)

    app_logger.info(
        "Parsing Service started — %d formats registered | "
        "heavy_parse_ceiling=%d light_parse_ceiling=%d (worker_count=%d) | thread_pool_size=%d | "
        "LOCAL_DOCLING_PARSE_WORKERS=%s | PDF_RASTER_WORKERS=%s | PARSING_UVICORN_WORKERS=%s",
        len(app.state.parser_registry.list_all_formats()),
        ceilings.heavy,
        ceilings.light,
        worker_count,
        thread_pool_size,
        os.getenv("LOCAL_DOCLING_PARSE_WORKERS", "1"),
        os.getenv("PDF_RASTER_WORKERS", "auto"),
        os.getenv("PARSING_UVICORN_WORKERS", "1"),
    )

    # Last, after everything that sets the gateway and the fleet breaker up: in a remotePaidCore pod the paid entry points
    # now raise unless a record fell back to this process's own route (``paid_calls.tripwire``).
    install_for_pod_mode()

    yield

    app_logger.info("Parsing Service shutting down")
    # A parse cut at the drain deadline may still be flushing its manifest through the stores closed below.
    await join_unwinding_parses(UNWIND_JOIN_SECONDS)
    bind_fleet_redis(None)
    await fleet_registry.aclose()
    # The pool goes first: its workers hold leases and tokens of the governor's
    # lane budget, and closing the budget under them strands the waiters.
    # Cleared first, or the next submit in this process starts a new pool.
    set_parse_pool_governor(None)
    shutdown_parse_pool()
    await shutdown_shadow()
    shutdown_docling_pool()
    governor.stop()
    governor_task.cancel()
    try:
        await governor_task
    except asyncio.CancelledError:
        pass
    except Exception:
        app_logger.exception("Error during resource governor shutdown")
    governor.close()
    executor.shutdown(wait=False, cancel_futures=True)
    try:
        config_service.close()
    except Exception:
        pass


from app.api.middlewares.request_context import RequestContextMiddleware

app = FastAPI(
    title="PipesHub Parsing Service",
    description="Parses documents into BlocksContainer format",
    version="2.0.0",
    lifespan=lifespan,
    exception_handlers={RequestValidationError: input_free_422},
)
configure_app(app, "parsing")

# Trace context — outermost, so log lines correlate with the caller's request.
app.add_middleware(RequestContextMiddleware)

app.include_router(parsing_router)


@app.get("/metrics", include_in_schema=False)
async def metrics() -> PlainTextResponse:
    """In-flight and saturation counters in Prometheus text format, for a dashboard or an alert to read."""
    governor: ResourceGovernor | None = getattr(app.state, "governor", None)
    default_capacity = governor.ceilings.heavy if governor is not None else None
    return PlainTextResponse(
        render_metrics(default_capacity=default_capacity),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


def _health_deadline_seconds() -> float:
    """One deadline over every statistics section of ``/health``; below the 5 s startup-probe timeout."""
    try:
        value = float(os.getenv("PARSING_HEALTH_STATS_DEADLINE_SECONDS", "2"))
    except ValueError:
        return 2.0
    return value if value > 0 else 2.0


# Sections whose job from an earlier /health call is still running. A section in here is not submitted again, so
# jobs stuck behind a held lock cannot queue up on the two health threads.
_PENDING_HEALTH_SECTIONS: dict[str, asyncio.Future] = {}


def _start_health_section(name: str, fn: Callable[..., Any], *args: object) -> asyncio.Future | None:
    """Run ``fn`` on the health executor. ``None`` when this section's earlier job has not finished."""
    if name in _PENDING_HEALTH_SECTIONS:
        return None
    job = spawn_in_request(run_for_health(fn, *args), name=f"health-{name}")
    _PENDING_HEALTH_SECTIONS[name] = job

    def _finished(done: asyncio.Future) -> None:
        if _PENDING_HEALTH_SECTIONS.get(name) is done:
            del _PENDING_HEALTH_SECTIONS[name]
        if not done.cancelled():
            done.exception()  # retrieved, so a late failure is not reported as "never retrieved"

    job.add_done_callback(_finished)
    return job


def _gateway_stats() -> dict:
    # A read of counters, not a paid call: the tripwire of a remotePaidCore pod is lifted for it.
    with in_process_paid_calls():
        return {"llm_gateway": get_llm_gateway().stats(), "llm_wire_hooks": wire_hook_status()}


async def _gather_health_sections(jobs: dict[str, asyncio.Future | None]) -> dict[str, tuple[bool, Any]]:
    """Wait once, up to the deadline, for every started section. ``(ok, value_or_error)`` per section.

    A finished section keeps its data; an unfinished one (or one not started) is not ok. A job still running
    is left alone: its thread cannot be stopped, and its entry in ``_PENDING_HEALTH_SECTIONS`` stops a resubmit.
    """
    started = [job for job in jobs.values() if job is not None]
    if started:
        await asyncio.wait(started, timeout=_health_deadline_seconds())
    out: dict[str, tuple[bool, Any]] = {}
    for name, job in jobs.items():
        if job is None or not job.done():
            out[name] = (False, TimeoutError("statistics did not answer in time"))
        elif job.cancelled():
            out[name] = (False, asyncio.CancelledError())
        elif job.exception() is not None:
            out[name] = (False, job.exception())
        else:
            out[name] = (True, job.result())
    return out


@app.get("/health/live", include_in_schema=False)
async def liveness() -> JSONResponse:
    """The process answers. It reads no state, takes no lock, uses no executor and awaits nothing, so nothing a
    parse holds can make it late. The chart's liveness probe uses it where the image has it."""
    return JSONResponse(content={"status": "alive"})


@app.get("/health")
async def health_check() -> JSONResponse:
    registry: ParserRegistry = app.state.parser_registry
    content: dict = {
        "status": "healthy",
        "service": "parsing",
        "formats": list(registry.list_all_formats().keys()),
        "load": parse_load().snapshot(),
        "cpu": {
            "effective_cpus": effective_cpu_count(),
            "source": effective_cpu_source(),
            "pdf_raster_workers": pdf_raster_pool_size(),
        },
    }
    governor: ResourceGovernor | None = getattr(app.state, "governor", None)
    pod_memory = getattr(app.state, "pod_memory", None)
    if pod_memory is not None:
        content["pod_memory"] = pod_memory.stats()
    # Every section reads in a thread of the health executor, and all share one deadline: a held governor lock or
    # a slow statistic cannot hold the event loop, and cannot hold this answer past the startup probe's timeout.
    jobs: dict[str, asyncio.Future | None] = {
        "lanes": _start_health_section("lanes", lanes_health, governor, effective_cpu_count()),
        "parse_admission": _start_health_section("parse_admission", parse_admission_stats),
        "gateway": _start_health_section("gateway", _gateway_stats),
    }
    if governor is not None:
        jobs["resource_governor"] = _start_health_section("resource_governor", governor.stats)
        jobs["governor_admission"] = _start_health_section("governor_admission", governor.admission_explain)
    results = await _gather_health_sections(jobs)

    ok, value = results["lanes"]
    if ok:
        content["lanes"] = value
    else:
        log_failure(container.logger(), "parsing.health.lanes_unavailable", value, level=logging.WARNING, include_error_text=False)
        content["lanes"] = {"error": "unavailable"}
    if governor is not None:
        ok, value = results["resource_governor"]
        if ok:
            content["resource_governor"] = value
        else:
            # Observability failure must not fail the liveness probe: the service itself is still healthy.
            log_failure(container.logger(), "parsing.health.governor_stats_unavailable", value, level=logging.WARNING, include_error_text=False)
            content["resource_governor"] = {"error": "unavailable"}
    # Why the pools admit what they admit, and which requests were refused and why.
    parse_ok, parse_value = results["parse_admission"]
    governor_ok, governor_value = results.get("governor_admission", (True, None))
    if parse_ok and governor_ok:
        content["admission"] = {"governor": governor_value, "parse": parse_value}
    else:
        log_failure(
            container.logger(), "parsing.health.admission_unavailable",
            governor_value if not governor_ok else parse_value, level=logging.WARNING, include_error_text=False,
        )
        content["admission"] = {"error": "unavailable"}
    content["paid_calls"] = {"pod_mode": pod_mode().value, "records_by_path": path_stats()}
    # Table summaries, image descriptions and VLM OCR call models through this process's gateway.
    ok, value = results["gateway"]
    if ok:
        content.update(value)
    else:
        # Logged, not returned: exception text does not belong in /health.
        log_failure(container.logger(), "parsing.health.gateway_stats_unavailable", value, level=logging.WARNING, include_error_text=False)
        content["llm_gateway"] = {"error": "unavailable"}
    return JSONResponse(content=content)


DOCLING_READY_TIMEOUT_SECONDS = 2.0


@app.get("/health/ready")
async def readiness() -> JSONResponse:
    """Ready to take parses: this process is up and the Docling service it calls on localhost answers.

    ``/health`` stays the liveness signal and does not look at Docling, so a busy Docling cannot get a
    pod restarted; this one is for readiness probes, which only take the pod out of rotation. Once the process has been
    told to stop it answers 503 at once, so the router stops sending work while the service still serves what arrives.
    """
    import httpx

    if get_shutdown_gate().draining:
        return JSONResponse(status_code=503, content={"status": "draining"})

    url = os.getenv("DOCLING_SERVICE_URL", "http://localhost:8081").rstrip("/") + "/health"
    try:
        async with httpx.AsyncClient(timeout=DOCLING_READY_TIMEOUT_SECONDS) as client:
            response = await client.get(url)
        ready = response.status_code == 200
    except httpx.HTTPError:
        ready = False
    # A stop signal can land while Docling is being asked; the probe must not report ready after it.
    if get_shutdown_gate().draining:
        return JSONResponse(status_code=503, content={"status": "draining"})
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "unavailable", "docling": "ok" if ready else "unavailable"},
    )


# Room kept inside the in-flight bound beyond the answer window and the wait for a cancelled parse to unwind: uvicorn
# starts its bound a moment after the stop begins, and the event loop can lag at the answer deadline.
DRAIN_BOUND_MARGIN_SECONDS = 5.0


def _graceful_shutdown_seconds() -> int | None:
    """The in-flight bound given to uvicorn, in whole seconds; None (unset) waits without a bound.

    uvicorn cancels what is still running when the bound ends, and a parse can only be answered with the marked 503
    (``until_drain_deadline``) if the answer window, the wait for the cancelled parse to unwind and a safety margin end first. A bound
    that leaves no room for that is refused at start, so the cut is never silent."""
    seconds = inflight_drain_seconds()
    if seconds is None:
        return None
    bound = max(1, int(seconds))
    needed = drain_answer_seconds() + CANCEL_CLEANUP_WAIT_S + DRAIN_BOUND_MARGIN_SECONDS
    if needed > bound:
        raise ValueError(
            f"PARSING_DRAIN_INFLIGHT_SECONDS={bound} is shorter than PARSING_DRAIN_ANSWER_SECONDS plus "
            f"{CANCEL_CLEANUP_WAIT_S:g} s plus a {DRAIN_BOUND_MARGIN_SECONDS:g} s margin ({needed:g} s): a parse still running "
            "could be cut before it could be answered. "
            "Raise the bound or lower the answer window."
        )
    return bound


def run(host: str | None = None, port: int | None = None, workers: int | None = None, *, reload: bool = False) -> None:
    """Run the Parsing Service.

    ``PARSING_UVICORN_WORKERS`` (default 1) scales the service across
    multiple processes; it's also passed to each process's own
    ``ResourceGovernor`` so per-process heavy/light ceilings (derived from
    cgroup/CPU limits, or from ``MAX_CONCURRENT_PARSING`` when set) are
    divided by the worker count instead of every worker independently
    claiming the whole box's resources (see ``lifespan``).
    """
    host = host or bind_host()
    port = port if port is not None else bind_port(8092, "PARSING_SERVICE_PORT")
    workers = workers or max(1, int(os.getenv("PARSING_UVICORN_WORKERS", "1")))
    if reload and workers > 1:
        logger.warning(
            "PARSING_UVICORN_WORKERS>1 is not compatible with reload=True; falling back to 1 worker."
        )
        workers = 1
    # Uvicorn's own startup banner only goes to the console, not our log
    # files; log it ourselves so it shows up wherever parsing_main's logger
    # is configured to write (see app/utils/logger.py).
    logger.info(
        "Parsing Service listening on %s:%d (workers=%d, reload=%s)",
        host, port, workers, reload,
    )
    uvicorn.run(
        "app.parsing_main:app",
        host=host,
        port=port,
        log_level="info",
        reload=reload,
        workers=workers,
        timeout_worker_healthcheck=uvicorn_worker_healthcheck_timeout(),
        # None (the default) waits for in-flight requests without a bound.
        timeout_graceful_shutdown=_graceful_shutdown_seconds(),
    )


if __name__ == "__main__":
    run()

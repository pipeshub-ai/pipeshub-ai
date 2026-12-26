"""``PARSE_LANES`` off leaves local Docling and the Docling service exactly as they were (T75).

The Docling PDF models now ship in the image: ``_get_converter`` passes the directory as ``artifacts_path``, and a PDF
goes through ``_converter_for`` / ``_pdf_converter``, which check the pipeline once. Both functions that gained a
line are re-pinned below, the new names are listed in ``BAKED_MODELS_ADDED``, and the traces still replay.

The recorded trace holds, from main: the order of executor creation and submission, the answers of
the worker-count settings (``auto`` reads as 1), and the status code, body and permit calls of the
endpoint and of ``_parse_holding_gate`` for success, a failed parse, a failed serialization,
backpressure and a caller timeout.
"""
from __future__ import annotations

import ast
from typing import TYPE_CHECKING

import pytest

from tests.unit.modules.parsers.docling_raster_trace import (
    record_docling,
    record_service,
)
from tests.unit.modules.parsers.off_pin_support import (
    ROOT,
    TRACE,
    body_without_lane_branch,
    changed,
    current_hashes,
    imports,
    plain,
    top_names,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

PROCESSOR = "docling_processor.py"
SERVICE = "docling_service.py"
PROCESSOR_MODIFIED = {"DoclingProcessor.parse_document"}  # a first statement; the rest is pinned below
PROCESSOR_ADDED = {
    "AUTO_IDLE_SECONDS", "AUTO_IDLE_TICK_SECONDS", "_lease_wait", "_lease_cancelled", "_leases", "_auto_lock", "_auto",
    "lease_scope", "lanes_active", "conversion_weight", "_lane_mode", "_Leases", "_Held",
    "_DoclingExecutor", "_get_auto_executor", "shutdown_docling_pool", "docling_lane_stats", "_parse_on_lanes",
    "_convert_in_thread", "_convert_in_executor",
    # The spool file (a large download read in place): a path job beside the bytes job, its helpers, and
    # ``DoclingProcessor.parse_spooled``. ``parse_document`` and ``_parse_document_in_worker`` are untouched, so the
    # traces below still replay them; a record with no spool file never reaches any of these.
    "_source_of", "_job_input", "_head", "_parse_document_file_in_worker", "DoclingProcessor", "_LINK_FALLBACK_SAID",
}
# The models in the image: where the PDF pipeline reads them, the once-per-process check of that directory (a lock and
# two flags, and the lock the shared converter is built and dropped under), and the choice of converter by format. A document that is not a PDF takes the same path as before.
BAKED_MODELS_ADDED = {
    "_log", "_baked_lock", "_baked_verified", "_baked_disabled", "_pdf_probe_lock", "_pdf_probe_done", "_table_mode_name",
    "_baked_choice", "_baked_artifacts_path", "_pdf_converter", "_converter_for", "_source_identity",
    "_ALLOCATION_FAILURE_TEXT", "_is_out_of_memory", "_BYTES_ATTRIBUTE",
    # the shared converter under one lock (built and dropped under it), so a build in flight cannot outlive a rejection
    "_converter_lock", "_converter", "_converter_choice", "_reset_converter", "_build_converter", "_ZIP_MAGIC",
    "_get_converter",  # the ``_get_converter.cache_clear`` assignment (the function itself is re-pinned below)
    # DOCLING_PRELOAD_MODELS (a parse pod sets it): the settings, what ``/health`` says about the models and this start, and the
    # warm-up through ``_pdf_converter``. Unset, none of it runs and ``models_state`` is only read by ``/health``.
    "PRELOAD_ENV", "PRELOAD_SECONDS_ENV", "DEFAULT_PRELOAD_SECONDS", "preload_enabled", "preload_seconds",
    "docling_worker_count", "is_out_of_memory", "_START_ID", "_models_ready", "models_state", "_pdf_pipeline_initialized", "warm_up_pdf_models",
    "pdfs_convert_in_worker_processes",  # the preload is skipped when PDFs convert in the spawned pool
    # LOCAL_DOCLING_RECYCLED (the parsing role sets it): the setting, the on-demand reap and the conversion in an idle-exiting worker.
    "RECYCLED_ENV", "recycled_local_docling", "reap_recycled_docling_workers", "_convert_recycled",
    "_recycled_default", "enable_recycled_conversions", "recycled_conversions_enabled",
    "_recycled_slot", "_recycled_lock", "_worker_priced", "worker_priced_by_caller", "mark_worker_priced", "unmark_worker_priced", "RECYCLED_WORKER_BYTES", "_ask_for_recycled_worker",
}
# ``DoclingProcessor`` above admits only these new methods: another one needs its own look at the off path.
PROCESSOR_CLASS_ADDED = {"DoclingProcessor.parse_spooled", "DoclingProcessor.warm_up"}
# What deferring the ``docling`` import changed in this module (the processor imports nothing from
# ``docling`` at load). It is not part of the lane work, so it is listed apart from it:
#  - the docling import lines are gone or moved into the functions that use them;
#  - ``parse_document`` awaits ``ensure_docling()`` and calls the converter through a helper that
#    runs in the worker thread: the off-path test below reverses exactly those edits and compares
#    the body with main's;
#  - the table-structure mode is a behaviour change, not an import move: ``_get_table_mode`` (added)
#    reads PDF_DOCLING_TABLE_MODE and ``_get_converter`` passes its result, so the default model is
#    ACCURATE where main used FAST. ``test_docling_table_mode.py`` pins that behaviour;
#  - the other entries are re-pinned to the hash they have now. Apart from the table mode above,
#    each differs from main only by the moved imports (``_get_converter``,
#    ``_parse_document_in_worker``), by the lazily built
#    converter (``__init__`` no longer builds it) or by the type-only import block. The traces
#    below still replay the behaviour of all of them.
LAZY_IMPORT_IMPORTS = {
    "import:from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend",
    "import:from docling.datamodel.base_models import DocumentStream, InputFormat",
    "import:from docling.datamodel.pipeline_options import TableFormerMode, TableStructureOptions, ThreadedPdfPipelineOptions",
    "import:from docling.document_converter import DocumentConverter, MarkdownFormatOption, PdfFormatOption, WordFormatOption",
}
LAZY_IMPORT_REPINNED = {
    "DoclingProcessor.__init__": "2530d7f496cd4485",
    "if:TYPE_CHECKING": "e2172f92759e8033",
    "_get_converter": "dee69babc587678b",
    "_parse_document_in_worker": "548169b9256e465e",
    "assign:DOCLING_ROUTED_FORMATS": None,  # removed: ``docling_routed_formats()`` returns the same tuple
}
LAZY_IMPORT_ADDED = {
    "DoclingProcessor._converter", "DoclingProcessor.converter", "DoclingProcessor._convert_in_process",
    "docling_routed_formats", "_get_table_mode",
}
# The service: the functions that gained a lane branch hold legacy behaviour too, so they are
# pinned by the behaviour traces below rather than by hash.
SERVICE_MODIFIED = {"parse_pdf_endpoint", "_parse_holding_gate", "health_check"}  # health_check: models_loaded and start_id
# Re-pinned to their hash now. ``initialize`` gained one statement, ``await ensure_docling()`` (the service
# loads Docling at start instead of on the first request); it runs before the endpoint takes requests. Then
# these four changed only their log lines (a failure is raised, and logged once by the route or the caller).
# The endpoint traces below are unaffected.
SERVICE_REPINNED = {
    "DoclingService.initialize": "bf3ec33f7812c0d4",
    "DoclingService.parse_pdf_only": "c515111851b066ea",
    "DoclingService.health_check": "e116845d3e06f371",
    "_parse_task_done": "aebc5d2734270fc3",
}
# Added: imports, DoclingService._preload_models (DOCLING_PRELOAD_MODELS; unset it returns at once), the parse route's
# service-token check (#7977), a dependency of the endpoint ahead of the lane code it leaves alone; and the
# table-structure endpoint (``/table-structure``) with the helpers only it uses. They touch none of the conversion
# routes above; the endpoint's own tests are tests/unit/services/docling/test_table_structure_endpoint.py.
SERVICE_ADDED: set[str] = {
    "DoclingService", "require_parse_token",
    "_table_error", "_table_permit", "table_structure_endpoint", "_read_table_form", "_TABLE_BODY_LIMIT",
    "_table_body_limited", "_TableBodyTooLarge",
}


def _lazy_import_split(modified: set[str]) -> tuple[set[str], set[str]]:
    """``(the lane work's modified entries, the entries the lazy import changed)``."""
    lazy = (modified & set(LAZY_IMPORT_REPINNED)) | (modified & LAZY_IMPORT_IMPORTS)
    return modified - lazy, lazy


def test_off_pin_covers_whole_module_except_allowlist() -> None:
    modified, added = changed(PROCESSOR)
    modified, lazy = _lazy_import_split(modified)
    assert imports(modified) <= {"import:from concurrent.futures import ProcessPoolExecutor"}  # merged with Future
    assert modified - imports(modified) <= PROCESSOR_MODIFIED, sorted(modified)
    assert top_names(added - LAZY_IMPORT_ADDED) <= PROCESSOR_ADDED | BAKED_MODELS_ADDED, sorted(
        top_names(added - LAZY_IMPORT_ADDED) - PROCESSOR_ADDED - BAKED_MODELS_ADDED
    )
    assert {name for name in added - LAZY_IMPORT_ADDED if name.startswith("DoclingProcessor.")} == PROCESSOR_CLASS_ADDED
    modified, added = changed(SERVICE)
    assert imports(modified) <= {
        "import:from app.modules.parsers.pdf.docling_processor import DoclingProcessor",
        # the optional X-Parse-Class header (PIPESHUB_CAPACITY_PROFILE=auto only; absent, the route is as before)
        "import:from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, UploadFile",
        "import:from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile",  # the line it replaced
        "import:from pydantic import BaseModel",  # the line it replaced (the endpoint validates its form with ValidationError)
        "import:from app.core.org_context import spawn_in_request",  # the line it replaced (the model preload starts detached)
    }
    assert modified - imports(modified) - set(SERVICE_REPINNED) <= SERVICE_MODIFIED, sorted(modified)
    assert top_names(added) == SERVICE_ADDED


def test_off_pin_allowlist_is_not_padded() -> None:
    modified, added = changed(PROCESSOR)
    modified, lazy = _lazy_import_split(modified)
    assert modified - imports(modified) == PROCESSOR_MODIFIED
    assert lazy == set(LAZY_IMPORT_REPINNED) | LAZY_IMPORT_IMPORTS
    assert added & LAZY_IMPORT_ADDED == LAZY_IMPORT_ADDED
    assert top_names(added - LAZY_IMPORT_ADDED) == PROCESSOR_ADDED | BAKED_MODELS_ADDED
    modified, _ = changed(SERVICE)
    assert modified - imports(modified) == SERVICE_MODIFIED | set(SERVICE_REPINNED)
    assert {name: current_hashes(SERVICE)[name] for name in SERVICE_REPINNED} == SERVICE_REPINNED


def test_off_pin_lazy_import_entries_stay_where_they_were_re_pinned() -> None:
    """A later edit to one of these functions must come with a new look at the off path."""
    now = current_hashes(PROCESSOR)
    for key, digest in LAZY_IMPORT_REPINNED.items():
        assert now.get(key) == digest, key


def test_off_pin_parse_document_gained_only_the_lane_branch_and_the_lazy_import() -> None:
    now = body_without_lane_branch(PROCESSOR, "DoclingProcessor.parse_document", undo_lazy_import=True)
    assert now == TRACE["bodies"]["DoclingProcessor.parse_document"]


@pytest.fixture(params=["unset", "off", "empty", "junk"])
def lanes_off(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if request.param == "unset":
        monkeypatch.delenv("PARSE_LANES", raising=False)
    else:
        monkeypatch.setenv("PARSE_LANES", {"off": "off", "empty": "", "junk": "yes"}[request.param])
    yield


def test_off_replays_the_recorded_docling_trace(lanes_off: None) -> None:
    assert plain(record_docling()) == TRACE["docling"]


def test_off_trace_docling_endpoint(lanes_off: None) -> None:
    now = plain(record_service())
    for case in ("success", "parse_error", "serialization_error", "backpressure", "timeout"):
        assert now[case] == TRACE["service"][case], case


def test_off_trace_parse_holding_gate(lanes_off: None) -> None:
    assert plain(record_service())["holding_gate"] == TRACE["service"]["holding_gate"]


def test_off_abandon_event_does_not_stop_a_running_task(lanes_off: None) -> None:
    """In off the endpoint still sets an abandon event, and nothing reads it."""
    import asyncio
    from unittest.mock import MagicMock

    import app.services.docling.docling_service as mod

    released: list[int] = []
    finish = asyncio.Event()

    async def slow(*a: object, **k: object) -> MagicMock:
        await finish.wait()
        return MagicMock(model_dump_json=lambda: "{}")

    async def run() -> str:
        service = MagicMock()
        service.parse_pdf_only = slow
        abandon = asyncio.Event()
        abandon.set()  # already abandoned
        from unittest.mock import patch

        with patch.object(mod, "_release_docling_gate", released.append):
            task = asyncio.ensure_future(mod._parse_holding_gate(service, "a.pdf", b"x", None, 4, abandon))
            await asyncio.sleep(0.05)
            finish.set()
            return await task

    assert asyncio.run(run()) == "{}"
    assert released == [4]


def test_off_auto_reads_as_one() -> None:
    assert TRACE["docling"]["grid"]["docling/'auto'"] == 1
    assert TRACE["docling"]["grid"]["docling/'AUTO'"] == 1


def test_the_service_module_still_calls_the_processor_the_same_way() -> None:
    tree = ast.parse((ROOT / "app/services/docling/docling_service.py").read_text())
    calls = [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func).endswith("parse_document")]
    assert calls == ["self.processor.parse_document(record_name, pdf_binary, page_range=page_range)"]

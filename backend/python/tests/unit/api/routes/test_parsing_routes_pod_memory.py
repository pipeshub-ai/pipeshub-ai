"""The memory guard through the real parse route: both refusals, the ticket's whole life, unguarded kinds."""
from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.api.routes import parsing as parsing_route
from app.services.parsing.interface import ParseError, ParseErrorCode
from app.services.parsing.registry import ParserRegistry
from app.services.resource_governor import ParseTier, gate_pool
from app.services.resource_governor.pod_memory import Mode, PodMemoryGuard
from tests.unit.api.routes.test_parsing_routes import _build_app, _ok_result
from tests.unit.services.resource_governor.pod_memory_fakes import (
    MIB,
    SETTLED_WARM,
    FakeDocling,
    FakeReclaimer,
    FakeView,
    FixedFootprint,
)

PDF_FOOTPRINT = 1085 * MIB


def _post(client: TestClient, name: str = "a.pdf", ext: str = "pdf", mime: str = "application/pdf"):  # noqa: ANN202
    return client.post(
        "/api/v1/parse", files={"file": (name, b"%PDF-1.4", mime)},
        data={"mime_type": mime, "extension": ext, "provider": "default"},
    )


def _app(limit_mib: int, used_mib: int, *, parser: MagicMock | None = None, mode: Mode = Mode.ENFORCE):  # noqa: ANN202
    registry = MagicMock(spec=ParserRegistry)
    parser = parser or MagicMock()
    if not isinstance(parser.parse, AsyncMock):
        parser.parse = AsyncMock(return_value=_ok_result())
    registry.resolve = MagicMock(return_value=parser)
    app = _build_app(registry)
    view = FakeView(limit_mib * MIB, used_mib * MIB)
    guard = PodMemoryGuard(view, FixedFootprint({"pdf": PDF_FOOTPRINT}), FakeReclaimer(), FakeDocling(), mode=mode)
    app.state.pod_memory = guard
    return app, guard, parser, view


def _in_use(app) -> int:
    return app.state.governor.gate(gate_pool(ParseTier.HEAVY)).in_use


def test_full_is_a_429_and_the_parser_never_runs() -> None:
    app, guard, parser, _ = _app(4096, 2900)
    before = parsing_route.parse_admission_stats()["rejected"]["heavy"]["pod_memory"]
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 429
    error = r.json()["error"]
    assert error["code"] == "PARSE_BACKPRESSURE" and error["details"]["reason"] == "pod_memory"
    assert {"needed_bytes", "occupied_bytes", "limit_bytes"} <= set(error["details"])
    assert r.headers["Retry-After"]
    parser.parse.assert_not_awaited()
    assert _in_use(app) == 0
    assert parsing_route.parse_admission_stats()["rejected"]["heavy"]["pod_memory"] == before + 1
    assert guard.stats()["in_flight_bytes"] == 0


def test_never_fits_is_a_terminal_422_with_its_sentence() -> None:
    app, _, parser, _ = _app(1500, 1100)
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 422
    error = r.json()["error"]
    assert error["code"] == ParseErrorCode.POD_MEMORY_TOO_SMALL.value
    assert "administrator" in error["details"]["user_reason"] and "GiB" in error["details"]["user_reason"]
    assert error["details"]["min_limit_bytes"] > error["details"]["limit_bytes"]
    assert "Retry-After" not in r.headers
    parser.parse.assert_not_awaited()
    assert _in_use(app) == 0


def test_a_parse_that_fits_runs_and_frees_its_ticket() -> None:
    app, guard, parser, _ = _app(4096, int(SETTLED_WARM / MIB))
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 200
    parser.parse.assert_awaited_once()
    assert guard.stats()["in_flight_bytes"] == 0 and _in_use(app) == 0


@pytest.mark.parametrize("failure", [ParseError(ParseErrorCode.PARSE_FAILED, "x"), RuntimeError("boom")])
def test_the_ticket_follows_the_permit_on_a_failed_parse(failure: Exception) -> None:
    parser = MagicMock()
    parser.parse = AsyncMock(side_effect=failure)
    app, guard, _, _ = _app(4096, int(SETTLED_WARM / MIB), parser=parser)
    with TestClient(app, raise_server_exceptions=False) as client:
        _post(client)
    assert guard.stats()["in_flight_bytes"] == 0 and _in_use(app) == 0


def test_a_text_kind_is_unguarded_but_counted_while_it_runs() -> None:
    seen: list[int] = []
    parser = MagicMock()

    async def parse(*_a: object, **_k: object):  # noqa: ANN202
        seen.append(guard.stats()["unguarded_in_flight"])
        return _ok_result()

    app, guard, _, view = _app(1024, 1000, parser=parser)  # a full pod: a text file still parses
    parser.parse = parse
    with TestClient(app) as client:
        r = _post(client, "a.txt", "txt", "text/plain")
    assert r.status_code == 200 and seen == [1]
    assert guard.stats()["unguarded_in_flight"] == 0 and view.reads == 0


def test_a_cancel_during_the_probe_read_leaks_nothing() -> None:
    app, guard, parser, view = _app(4096, 1200)

    async def cancelled() -> None:
        raise asyncio.CancelledError

    view.read = cancelled  # type: ignore[method-assign]
    with TestClient(app, raise_server_exceptions=False) as client:
        with contextlib.suppress(BaseException):  # the cancel may surface as a transport error
            _post(client)
    assert _in_use(app) == 0 and guard.stats()["in_flight_bytes"] == 0


def test_observe_mode_never_refuses() -> None:
    app, guard, parser, _ = _app(1500, 1100, mode=Mode.OBSERVE)
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 200
    assert guard.stats()["would_refuse"]["never_fits"] == 1


def test_a_route_with_no_guard_parses_as_before() -> None:
    app, _, parser, _ = _app(1500, 1100)
    del app.state.pod_memory
    with TestClient(app) as client:
        assert _post(client).status_code == 200


def test_a_fallback_the_pod_cannot_hold_is_a_429_and_frees_the_ticket() -> None:
    from app.services.resource_governor.pod_memory import Full as FullRefusal
    from app.services.resource_governor.pod_memory import PodMemoryFull

    parser = MagicMock()
    parser.parse = AsyncMock(side_effect=PodMemoryFull(940 * MIB, 1700 * MIB, 2560 * MIB))
    app, guard, _, _ = _app(4096, int(SETTLED_WARM / MIB), parser=parser)
    before = parsing_route.parse_admission_stats()["rejected"]["heavy"]["pod_memory"]
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 429 and r.json()["error"]["details"]["reason"] == "pod_memory"
    assert parsing_route.parse_admission_stats()["rejected"]["heavy"]["pod_memory"] == before + 1
    assert guard.stats()["in_flight_bytes"] == 0 and _in_use(app) == 0
    assert FullRefusal is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "counts"), [("observe", False), ("off", False), ("enforce", True)])
async def test_only_an_enforcing_guard_counts_a_pdfs_pages(mode: str, counts: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.routes import parsing as route
    from app.services.resource_governor.pod_memory import Mode

    calls: list[int] = []
    monkeypatch.setattr(route, "get_pdf_page_count", lambda content: calls.append(1) or 7)
    guard = MagicMock()
    guard.mode = Mode(mode)
    pages = await route._pdf_page_count("pdf", b"%PDF-", guard)
    assert bool(calls) is counts and (pages == 7) is counts


def test_the_request_key_reaches_the_guard_and_is_bounded() -> None:
    app, guard, _, _ = _app(4096, 1200)
    seen: list[object] = []
    original = guard.admit

    async def spy(reader, size, pages=None, *, request_key=None, pdf_route=None) -> object:
        seen.append(request_key)
        return await original(reader, size, pages, request_key=request_key, pdf_route=pdf_route)

    guard.admit = spy  # type: ignore[method-assign]
    with TestClient(app) as client:
        for key in ("rec-1", "x" * 500, ""):
            client.post(
                "/api/v1/parse", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
                data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default", "request_key": key},
            )
        _post(client)  # an old client sends none
    assert seen == ["rec-1", "x" * 128, None, None]


@pytest.mark.parametrize(
    ("name", "ext", "mime", "priced"),
    [
        ("a.docx", "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", True),
        ("a.doc", "doc", "application/msword", False),
    ],
)
def test_only_a_ticket_that_includes_the_recycled_worker_marks_it_priced(name: str, ext: str, mime: str, priced: bool) -> None:
    from app.modules.parsers.pdf import docling_processor as dp

    seen: list[bool] = []
    parser = MagicMock()

    async def parse(*_a: object, **_k: object):  # noqa: ANN202
        seen.append(dp._worker_priced.get())
        return _ok_result()

    app, guard, _, _ = _app(4096, int(SETTLED_WARM / MIB), parser=parser)
    guard._footprint = FixedFootprint({"pdf": PDF_FOOTPRINT, "docx": 600 * MIB})
    parser.parse = parse
    with TestClient(app) as client:
        r = client.post(
            "/api/v1/parse", files={"file": (name, b"PK\x03\x04", mime)},
            data={"mime_type": mime, "extension": ext, "provider": "default"},
        )
    assert r.status_code == 200 and seen == [priced]
    assert dp._worker_priced.get() is False


def test_a_markdown_parse_the_pod_has_no_memory_for_is_a_429_not_plain_text() -> None:
    from app.services.resource_governor.pod_memory import PodMemoryFull

    parser = MagicMock()
    parser.parse = AsyncMock(side_effect=PodMemoryFull(460 * MIB, 1700 * MIB, 2560 * MIB))
    app, guard, _, _ = _app(4096, int(SETTLED_WARM / MIB), parser=parser)
    with TestClient(app) as client:
        r = client.post(
            "/api/v1/parse", files={"file": ("a.md", b"# title\n\ntext", "text/markdown")},
            data={"mime_type": "text/markdown", "extension": "md", "provider": "docling"},
        )
    assert r.status_code == 429 and r.json()["error"]["details"]["reason"] == "pod_memory"
    assert guard.stats()["unguarded_in_flight"] == 0


@pytest.mark.parametrize(
    ("provider", "pdfplumber", "pages", "route"),
    [
        ("docling", False, 49, "docling"),  # an explicit Docling provider sends a long PDF to Docling in batches
        ("default", False, 49, "pool"),  # the default provider hands it to PdfPlumber
        ("default", False, 10, "docling"),
        ("default", True, 10, "pool"),  # ENABLE_PDFPLUMBER_PROCESSOR: every text PDF goes to PdfPlumber
    ],
)
def test_the_guard_prices_the_pdf_route_the_resolved_parser_takes(provider: str, pdfplumber: bool, pages: int, route: str) -> None:
    from app.services.parsing.interface import ParserProvider
    from app.services.parsing.providers.smart_pdf_parser import SmartPDFParser
    from app.services.resource_governor.pod_footprint import PDF_ROUTE_POOL

    docling, plumber, ocr = MagicMock(), MagicMock(), MagicMock()
    if provider == "docling":
        parser = SmartPDFParser(docling, ocr)
    elif pdfplumber:
        parser = SmartPDFParser(plumber, ocr, primary_route=PDF_ROUTE_POOL)
    else:
        parser = SmartPDFParser(docling, ocr, large_pdf_parser=plumber)
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=parser)
    assert parsing_route._pdf_route(registry, "application/pdf", "pdf", ParserProvider(provider), 157_000, pages) == route

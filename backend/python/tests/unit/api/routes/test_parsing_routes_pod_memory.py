"""The memory guard through the real parse route: both refusals, the ticket's whole life, unguarded kinds."""
from __future__ import annotations

import asyncio
import contextlib
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.api.routes import parsing as parsing_route
from app.services.parsing.interface import ParseError, ParseErrorCode
from app.services.parsing.providers.smart_pdf_parser import SmartPDFParser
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


def test_the_request_key_reaches_the_guard_and_is_bounded() -> None:
    app, guard, _, _ = _app(4096, 1200)
    seen: list[object] = []
    original = guard.admit

    async def spy(reader, size, pages=None, *, request_key=None, pdf_route=None, needs_ocr=False) -> object:
        seen.append(request_key)
        return await original(reader, size, pages, request_key=request_key, pdf_route=pdf_route, needs_ocr=needs_ocr)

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


class _Recorded:
    """A PDF parser leg that records that it ran."""

    def __init__(self, name: str, ran: list[str]) -> None:
        self.name, self.ran = name, ran

    async def parse(self, content: bytes, record_name: str, config: object) -> object:
        self.ran.append(self.name)
        return _ok_result()


def _pdf_route_app(monkeypatch: pytest.MonkeyPatch, mode: Mode, provider: str, pdfplumber: bool,
                   plumber_pages: int | None, pdfium_pages: object, docling_leg: object | None = None,
                   limit_mib: int = 8192, needs_ocr: bool = False,
                   ocr_leg: object | None = None) -> tuple[object, list, list, list]:
    """The real route and a real SmartPDFParser. pdfplumber's look returns *plumber_pages*; pdfium (a second counter, if
    the route still used one) returns or raises *pdfium_pages*. Returns the app, what the guard was asked, what ran, and
    how many looks were taken."""
    from app.services.parsing.providers import smart_pdf_parser as spp
    from app.services.resource_governor.pod_footprint import PDF_ROUTE_POOL

    looks: list[int] = []
    monkeypatch.setattr(spp, "_detect_needs_ocr", lambda content: looks.append(1) or (needs_ocr, plumber_pages))

    def pdfium(content: bytes) -> int:
        if isinstance(pdfium_pages, Exception):
            raise pdfium_pages
        return pdfium_pages  # type: ignore[return-value]

    monkeypatch.setattr(parsing_route, "get_pdf_page_count", pdfium, raising=False)
    ran: list[str] = []
    docling = docling_leg if docling_leg is not None else _Recorded("docling", ran)
    pool, ocr = _Recorded("pool", ran), ocr_leg if ocr_leg is not None else _Recorded("ocr", ran)
    if provider == "docling":
        parser = SmartPDFParser(docling, ocr)
    elif pdfplumber:
        parser = SmartPDFParser(pool, ocr, primary_route=PDF_ROUTE_POOL)
    else:
        parser = SmartPDFParser(docling, ocr, large_pdf_parser=pool)
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=parser)
    app = _build_app(registry)
    guard = PodMemoryGuard(FakeView(limit_mib * MIB, 1100 * MIB), FixedFootprint({"pdf": PDF_FOOTPRINT}), FakeReclaimer(),
                           FakeDocling(), mode=mode)
    asked: list[tuple[object, object]] = []
    original = guard.admit

    async def spy(reader, size, pages=None, *, request_key=None, pdf_route=None, needs_ocr=False) -> object:
        asked.append((pages, pdf_route))
        return await original(reader, size, pages, request_key=request_key, pdf_route=pdf_route, needs_ocr=needs_ocr)

    guard.admit = spy  # type: ignore[method-assign]
    app.state.pod_memory = guard
    return app, asked, ran, looks


@pytest.mark.parametrize(
    ("plumber_pages", "pdfium_pages", "route"),
    [
        (None, 49, "docling"),  # pdfplumber cannot open it, pdfium counts 49: the parser sends an unknown count to Docling
        (49, RuntimeError("pdfium cannot read it"), "pool"),  # pdfplumber counts 49: the parser hands it to PdfPlumber
    ],
)
def test_the_guard_prices_the_parser_that_runs_from_the_one_page_count_the_parse_uses(
    monkeypatch: pytest.MonkeyPatch, plumber_pages: int | None, pdfium_pages: object, route: str,
) -> None:
    app, asked, ran, looks = _pdf_route_app(monkeypatch, Mode.ENFORCE, "default", False, plumber_pages, pdfium_pages)
    with TestClient(app) as client:
        assert _post(client).status_code == 200
    assert asked == [(plumber_pages, route)] and ran == [route]
    assert looks == [1]  # one look, taken before admission and carried to the parse: no second count


@pytest.mark.parametrize(
    ("provider", "pdfplumber", "pages", "route"),
    [
        ("docling", False, 49, "docling"),  # an explicit Docling provider sends a long PDF to Docling in batches
        ("default", False, 49, "pool"),  # the default provider hands it to PdfPlumber
        ("default", False, 10, "docling"),
        ("default", True, 10, "pool"),  # ENABLE_PDFPLUMBER_PROCESSOR: every text PDF goes to PdfPlumber
    ],
)
@pytest.mark.parametrize("mode", [Mode.ENFORCE, Mode.OBSERVE])
def test_the_guard_prices_the_pdf_route_the_resolved_parser_takes_in_either_mode(
    monkeypatch: pytest.MonkeyPatch, mode: Mode, provider: str, pdfplumber: bool, pages: int, route: str,
) -> None:
    app, asked, ran, looks = _pdf_route_app(monkeypatch, mode, provider, pdfplumber, pages, pages)
    with TestClient(app) as client:
        assert _post(client).status_code == 200
    assert asked == [(pages, route)] and ran == [route] and looks == [1]


@pytest.mark.parametrize(("needs_ocr", "status", "ran"), [(False, 422, []), (True, 200, ["ocr"])])
def test_a_scanned_pdf_is_never_refused_for_good_by_its_text_routes_measured_price(
    monkeypatch: pytest.MonkeyPatch, needs_ocr: bool, status: int, ran: list[str],
) -> None:
    """A pod that cannot hold the text route's measured price even when fresh refuses a text PDF for good (422). A PDF
    the look sends to OCR may not take that route, so the same price is not measured: alone on the pod it is admitted."""
    # 1500 MiB: the pod base + the 1085 MiB price + the 160 MiB idle headroom never fit, even on a fresh pod
    app, asked, legs, _ = _pdf_route_app(monkeypatch, Mode.ENFORCE, "default", False, 10, 10, limit_mib=1500,
                                         needs_ocr=needs_ocr)
    guard = app.state.pod_memory
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == status and legs == ran and asked == [(10, "docling")]
    if status == 422:
        assert r.json()["error"]["code"] == ParseErrorCode.POD_MEMORY_TOO_SMALL.value
    assert guard.stats()["in_flight_bytes"] == 0 and _in_use(app) == 0


class _OcrDeclines:
    """The OCR leg when no model can read images (or the org is in a private mode): the parser falls back to text."""

    def __init__(self, ran: list[str], declined: Exception) -> None:
        self.ran, self.declined = ran, declined

    async def parse(self, content: bytes, record_name: str, config: object) -> object:
        self.ran.append("ocr")
        raise self.declined


def _declines(kind: str) -> Exception:
    from app.exceptions.indexing_exceptions import MultimodalModelNotConfiguredError
    from app.services.parsing.providers.ocr_parser import OcrRefusedInPrivateModeError

    return OcrRefusedInPrivateModeError() if kind == "private" else MultimodalModelNotConfiguredError("no model")


@pytest.mark.parametrize("declined", ["no_model", "private"])
def test_a_pdf_whose_ocr_declines_is_refused_for_good_when_its_text_route_never_fits(
    monkeypatch: pytest.MonkeyPatch, declined: str,
) -> None:
    """The OCR look admitted the file unpriced; OCR then declines and the text route runs. Its measured price does not fit
    even a fresh 1500 MiB pod, so the text parser never starts and the answer is the same 422 a text PDF gets."""
    ran: list[str] = []
    app, asked, legs, _ = _pdf_route_app(monkeypatch, Mode.ENFORCE, "default", False, 10, 10, limit_mib=1500,
                                         needs_ocr=True, ocr_leg=_OcrDeclines(ran, _declines(declined)))
    guard = app.state.pod_memory
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 422 and r.json()["error"]["code"] == ParseErrorCode.POD_MEMORY_TOO_SMALL.value
    assert ran == ["ocr"] and legs == [] and asked == [(10, "docling")]
    assert guard.stats()["refused"]["never_fits"] == 1
    assert guard.stats()["in_flight_bytes"] == 0 and _in_use(app) == 0


def test_a_pdf_whose_ocr_declines_waits_on_a_pod_full_of_leftovers_like_a_text_pdf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quiet pod that holds only leftovers: a fresh pod would hold the text route's measured price, this one does not
    yet. The unpriced OCR look is admitted alone; once OCR declines, the text route gets a text PDF's answer: 429 (a
    measured price is given five minutes of refusals before the pod is taken as it is)."""
    ran: list[str] = []
    app, _, legs, _ = _pdf_route_app(monkeypatch, Mode.ENFORCE, "default", False, 10, 10, limit_mib=4096,
                                     needs_ocr=True, ocr_leg=_OcrDeclines(ran, _declines("no_model")))
    guard = app.state.pod_memory
    guard._view.used = 3500 * MIB
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 429 and r.json()["error"]["details"]["reason"] == "pod_memory"
    assert ran == ["ocr"] and legs == []
    assert guard.stats()["admitted_alone"]["unpriced"] == 1 and guard.stats()["refused"]["full"] == 1
    assert guard.stats()["in_flight_bytes"] == 0 and _in_use(app) == 0


def test_a_pdf_whose_ocr_declines_reads_its_text_when_the_pod_holds_the_text_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.parsing.interface import ParseResult

    ran: list[str] = []
    legs: list[str] = []

    class _TextLayer:
        async def parse(self, content: bytes, record_name: str, config: object) -> ParseResult:
            legs.append("docling")
            return ParseResult(raw_document='{"texts": [{"text": "the text layer"}]}')

    app, _, _, _ = _pdf_route_app(monkeypatch, Mode.ENFORCE, "default", False, 10, 10, docling_leg=_TextLayer(),
                                  needs_ocr=True, ocr_leg=_OcrDeclines(ran, _declines("no_model")))
    guard = app.state.pod_memory
    held: list[int] = []
    original = guard.price_text_route

    async def spy(ticket, *args):  # noqa: ANN202
        refusal = await original(ticket, *args)
        held.append(ticket.nbytes)
        return refusal

    guard.price_text_route = spy  # type: ignore[method-assign]
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 200 and ran == ["ocr"] and legs == ["docling"]
    assert held == [PDF_FOOTPRINT]  # the text parse runs on a ticket that carries its price
    assert guard.stats()["in_flight_bytes"] == 0 and _in_use(app) == 0


@pytest.mark.parametrize("mode", [Mode.ENFORCE, Mode.OBSERVE])
def test_the_look_before_admission_is_thread_work_of_the_parse(monkeypatch: pytest.MonkeyPatch, mode: Mode) -> None:
    from app.services.parsing import thread_work
    from app.services.parsing.providers import smart_pdf_parser as spp

    app, asked, ran, _ = _pdf_route_app(monkeypatch, mode, "default", False, 10, 10)
    tracked: list[bool] = []

    def look(content: bytes) -> tuple[bool, int | None]:
        tracked.append(thread_work._current.get() is not None)  # a cancel then holds the permit until this returns
        return False, 10

    monkeypatch.setattr(spp, "_detect_needs_ocr", look)
    with TestClient(app) as client:
        assert _post(client).status_code == 200
    assert tracked == [True] and ran == ["docling"]


def test_an_off_guard_takes_no_look_before_the_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    app, asked, ran, looks = _pdf_route_app(monkeypatch, Mode.OFF, "default", False, 49, 49)
    with TestClient(app) as client:
        assert _post(client).status_code == 200
    assert asked == [(None, None)] and ran == ["pool"] and looks == [1]  # the parse's own look, as before the guard


def test_a_pdf_that_needs_a_password_is_answered_by_the_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.exceptions.indexing_exceptions import PasswordProtectedError

    app, asked, ran, looks = _pdf_route_app(monkeypatch, Mode.ENFORCE, "default", False, 10, 10)
    from app.services.parsing.providers import smart_pdf_parser as spp

    def locked(content: bytes) -> tuple[bool, int | None]:
        looks.append(1)
        raise PasswordProtectedError("needs a password")

    monkeypatch.setattr(spp, "_detect_needs_ocr", locked)
    view = app.state.pod_memory._view
    view.limit, view.used = 1536 * MIB, 1100 * MIB  # a quiet pod that would answer POD_MEMORY_TOO_SMALL for any PDF price
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 422 and r.json()["error"]["code"] == ParseErrorCode.PASSWORD_REQUIRED.value
    # The look's password verdict is kept: the guard is not asked, and the request answers it without a second look.
    assert ran == [] and asked == [] and looks == [1]


def test_a_known_password_verdict_is_a_422_even_when_the_memory_budget_would_refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    """A measured permit source reserves memory beyond the file bytes, and the reserve fails. The password is a fact about the file: the
    answer is 422 PASSWORD_REQUIRED, not a 429 the caller would retry, and the budget is never asked."""
    from app.exceptions.indexing_exceptions import PasswordProtectedError
    from app.services.parsing.providers import smart_pdf_parser as spp

    app, asked, ran, looks = _pdf_route_app(monkeypatch, Mode.ENFORCE, "default", False, 10, 10)

    def locked(content: bytes) -> tuple[bool, int | None]:
        looks.append(1)
        raise PasswordProtectedError("needs a password")

    monkeypatch.setattr(spp, "_detect_needs_ocr", locked)
    monkeypatch.setattr(parsing_route, "permit_excess_bytes", lambda *a, **k: 10**15)  # what a measured source reserves beyond the base
    reserve = AsyncMock(return_value=False)
    app.state.governor.memory_budget.reserve = reserve
    before = parsing_route.parse_admission_stats()["rejected"]["heavy"].get("memory_excess", 0)
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == ParseErrorCode.PASSWORD_REQUIRED.value
    reserve.assert_not_awaited()
    assert parsing_route.parse_admission_stats()["rejected"]["heavy"].get("memory_excess", 0) == before
    assert ran == [] and asked == [] and looks == [1] and _in_use(app) == 0


def test_a_known_password_verdict_is_not_looked_at_again_under_the_remaining_stage_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first look spends nearly the whole stage deadline and finds the password. The parse must not repeat the look
    under the sliver left (it would time out and answer 504 instead of PASSWORD_REQUIRED)."""
    from app.exceptions.indexing_exceptions import PasswordProtectedError
    from app.services.parsing.providers import smart_pdf_parser as spp

    app, asked, ran, looks = _pdf_route_app(monkeypatch, Mode.ENFORCE, "default", False, 10, 10)
    clock = _FakeClock(monkeypatch)
    monkeypatch.setattr(parsing_route.lock_limits, "stage_deadline_for", lambda budget: 0.25)

    def locked(content: bytes) -> tuple[bool, int | None]:
        looks.append(1)
        clock.now += 0.249  # the look used almost the whole stage budget
        if len(looks) > 1:
            raise AssertionError("the password verdict was looked up a second time")
        raise PasswordProtectedError("needs a password")

    monkeypatch.setattr(spp, "_detect_needs_ocr", locked)
    with TestClient(app) as client:
        r = _post(client)
    assert r.status_code == 422 and r.json()["error"]["code"] == ParseErrorCode.PASSWORD_REQUIRED.value
    assert looks == [1] and ran == [] and asked == []


class _FakeClock:
    """``time.monotonic`` as the parsing route sees it, and a record of each ``asyncio.timeout`` it opens. The look
    advances the clock by what it "spends"; nothing sleeps."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio as real_asyncio
        import time as real_time

        self.now = 1000.0
        self.timeouts: list[float] = []
        clock = self

        class _Time:
            def monotonic(self) -> float:
                return clock.now

            def __getattr__(self, name: str) -> object:
                return getattr(real_time, name)

        class _Asyncio:
            def timeout(self, delay: float) -> object:
                clock.timeouts.append(delay)
                return real_asyncio.timeout(delay)

            def __getattr__(self, name: str) -> object:
                return getattr(real_asyncio, name)

        monkeypatch.setattr(parsing_route, "time", _Time())
        monkeypatch.setattr(parsing_route, "asyncio", _Asyncio())


class _Blocked(_Recorded):
    """A parse that starts, then waits until the stage deadline cancels it."""

    def __init__(self, name: str, ran: list[str]) -> None:
        super().__init__(name, ran)
        self.started = threading.Event()

    async def parse(self, content: bytes, record_name: str, config: object) -> object:
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


@pytest.mark.parametrize("mode", [Mode.OBSERVE, Mode.ENFORCE])
def test_the_parse_gets_only_the_stage_budget_the_look_left(monkeypatch: pytest.MonkeyPatch, mode: Mode) -> None:
    """The look and the parse share one stage deadline: the parse starts, under what the look left, and a parse that
    outlives it is the 504 a slow parse gets."""
    from app.services.parsing.providers import smart_pdf_parser as spp

    leg = _Blocked("docling", [])
    app, _, ran, _ = _pdf_route_app(monkeypatch, mode, "default", False, 10, 10, docling_leg=leg)
    clock = _FakeClock(monkeypatch)
    monkeypatch.setattr(parsing_route.lock_limits, "stage_deadline_for", lambda budget: 0.25)

    def look(content: bytes) -> tuple[bool, int | None]:
        clock.now += 0.15  # the look "spends" 0.15 s of the 0.25 s stage budget
        return False, 10

    monkeypatch.setattr(spp, "_detect_needs_ocr", look)
    with TestClient(app) as client:
        r = _post(client)
    assert leg.started.is_set()  # the parse did start, under the reduced budget
    assert r.status_code == 504 and r.json()["error"]["message"] == "Parsing took longer than the service allows"
    look_limit, parse_limit = clock.timeouts[0], clock.timeouts[-1]
    assert look_limit == 0.25 and parse_limit == pytest.approx(0.10, abs=1e-6)  # the parse gets what the look left
    assert ran == []


@pytest.mark.parametrize("mode", [Mode.OBSERVE, Mode.ENFORCE])
def test_a_look_that_outlives_the_stage_deadline_is_a_504_and_nothing_parses(
    monkeypatch: pytest.MonkeyPatch, mode: Mode,
) -> None:
    from app.services.parsing.providers import smart_pdf_parser as spp

    app, _, ran, _ = _pdf_route_app(monkeypatch, mode, "default", False, 10, 10)
    monkeypatch.setattr(parsing_route.lock_limits, "stage_deadline_for", lambda budget: 0.05)
    release = threading.Event()  # the look waits on an event, not a sleep; the test frees its thread afterwards

    def look(content: bytes) -> tuple[bool, int | None]:
        release.wait(10)
        return False, 10

    monkeypatch.setattr(spp, "_detect_needs_ocr", look)
    try:
        with TestClient(app) as client:
            r = _post(client)
            release.set()
    finally:
        release.set()
    assert r.status_code == 504 and r.json()["error"]["message"] == "Parsing took longer than the service allows"
    assert ran == []

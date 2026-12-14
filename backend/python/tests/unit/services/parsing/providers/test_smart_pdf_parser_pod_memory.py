"""The PdfPlumber fallback after Docling fails is priced with the pod's memory guard, and a refusal never sends a text PDF to OCR."""
from __future__ import annotations

import pytest

from app.services.parsing.interface import ParseError, ParseErrorCode
from app.services.parsing.providers.smart_pdf_parser import SmartPDFParser
from app.services.resource_governor import pod_memory as pm
from app.services.resource_governor.pod_footprint import (
    MIB,
    TableFootprint,
    fallback_pdf_bytes,
)
from app.services.resource_governor.pod_memory import (
    DoclingView,
    MemoryReading,
    Mode,
    PodMemoryGuard,
    Ticket,
)


class _Pod:
    """Memory view, reclaimer and Docling state in one: Docling's failed parse keeps ``kept`` MiB."""

    def __init__(self, limit_mib: int, used_mib: int) -> None:
        self.limit, self.used = limit_mib, used_mib

    async def read(self) -> MemoryReading:
        return MemoryReading(self.limit * MIB, self.used * MIB, "mem=cgroup_v2")

    async def reclaim(self) -> None:
        return None

    async def view(self) -> DoclingView:
        return DoclingView(True, True, "a")


class _Docling:
    def __init__(self, pod: _Pod | None, error: Exception, kept_mib: int = 313) -> None:
        self.pod, self.error, self.kept = pod, error, kept_mib
        self.calls = 0

    async def parse(self, content: bytes, name: str, config: object) -> str:
        self.calls += 1
        if self.pod is not None:
            self.pod.used += self.kept
        raise self.error


class _Layout:
    def __init__(self) -> None:
        self.calls = 0

    async def parse(self, content: bytes, name: str, config: object) -> str:
        self.calls += 1
        return "TEXT-LAYER"


class _Ocr:
    def __init__(self) -> None:
        self.calls = 0

    async def parse(self, content: bytes, name: str, config: object) -> str:
        self.calls += 1
        raise AssertionError("a text PDF must not be sent to OCR because of memory")


def _parse_error() -> ParseError:
    return ParseError(ParseErrorCode.PARSE_FAILED, "docling could not convert")


async def _bound_guard(pod: _Pod) -> tuple[PodMemoryGuard, Ticket, object]:
    guard = PodMemoryGuard(pod, TableFootprint(), pod, pod, mode=Mode.ENFORCE, clock=lambda: 0.0)
    held = await guard.admit("pdf", 42_000, 30)
    assert isinstance(held, Ticket)
    token = pm.bind_fallback_memory(lambda extra, held=held: guard.extend(held, extra))
    return guard, held, token


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_mib", [2560, 3072])
async def test_a_declined_fallback_reads_the_text_layer_and_never_goes_to_ocr(limit_mib: int) -> None:
    pod = _Pod(limit_mib, 1156)
    primary, large, ocr = _Docling(pod, _parse_error()), _Layout(), _Ocr()
    parser = SmartPDFParser(primary, ocr, large_pdf_parser=large)
    guard, held, token = await _bound_guard(pod)
    try:
        # 1156 idle + Docling's 313 + 940 does not fit 2560 beside the headroom; at 3072 it fits: both read the text layer
        assert await parser._parse_text(b"x" * 42_000, "f.pdf", None, 30) == "TEXT-LAYER"
    finally:
        pm.unbind_fallback_memory(token)
        held.release()
    assert (primary.calls, large.calls, ocr.calls) == (1, 1, 0)


@pytest.mark.asyncio
async def test_a_declined_fallback_after_docling_is_unavailable_runs_it_too() -> None:
    from app.services.docling.client import DoclingUnavailableError

    pod = _Pod(2560, 1156)
    primary, large, ocr = _Docling(pod, DoclingUnavailableError("down")), _Layout(), _Ocr()
    parser = SmartPDFParser(primary, ocr, large_pdf_parser=large)
    guard, held, token = await _bound_guard(pod)
    try:
        assert await parser._parse_text(b"x" * 42_000, "f.pdf", None, 30) == "TEXT-LAYER"
    finally:
        pm.unbind_fallback_memory(token)
        held.release()
    assert large.calls == 1 and ocr.calls == 0


@pytest.mark.asyncio
async def test_the_fallback_is_asked_for_with_its_own_price_when_it_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []

    async def ask(extra: int) -> None:
        asked.append(extra)

    primary, large, ocr = _Docling(None, _parse_error()), _Layout(), _Ocr()
    parser = SmartPDFParser(primary, ocr, large_pdf_parser=large)
    token = pm.bind_fallback_memory(ask)
    try:
        assert await parser._parse_text(b"x" * 42_000, "f.pdf", None, 30) == "TEXT-LAYER"
    finally:
        pm.unbind_fallback_memory(token)
    assert asked == [fallback_pdf_bytes(42_000)]


@pytest.mark.asyncio
async def test_another_parse_in_flight_answers_pod_memory_full_and_the_fallback_does_not_run() -> None:
    pod = _Pod(2560, 1156)
    primary, large, ocr = _Docling(pod, _parse_error()), _Layout(), _Ocr()
    parser = SmartPDFParser(primary, ocr, large_pdf_parser=large)
    guard, held, token = await _bound_guard(pod)
    other = await guard.admit("pdf", 42_000, 30)
    assert isinstance(other, Ticket)
    try:
        with pytest.raises(pm.PodMemoryFull):
            await parser._parse_text(b"x" * 42_000, "f.pdf", None, 30)
    finally:
        pm.unbind_fallback_memory(token)
        held.release()
        other.release()
    assert large.calls == 0 and ocr.calls == 0


@pytest.mark.asyncio
async def test_the_fallback_after_docling_is_unavailable_is_asked_for_with_its_price_too() -> None:
    from app.services.docling.client import DoclingUnavailableError

    asked: list[int] = []

    async def ask(extra: int) -> None:
        asked.append(extra)

    primary, large, ocr = _Docling(None, DoclingUnavailableError("down")), _Layout(), _Ocr()
    parser = SmartPDFParser(primary, ocr, large_pdf_parser=large)
    token = pm.bind_fallback_memory(ask)
    try:
        assert await parser._parse_text(b"x" * 42_000, "f.pdf", None, 30) == "TEXT-LAYER"
    finally:
        pm.unbind_fallback_memory(token)
    assert asked == [fallback_pdf_bytes(42_000)]


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [False, True])
async def test_a_declined_fallback_logs_one_static_event_without_the_file_name(
    unavailable: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from app.services.docling.client import DoclingUnavailableError
    from tests.support.log_capture import log_record_fields

    caplog.set_level(logging.WARNING, logger="app.services.parsing.providers.smart_pdf_parser")
    pod = _Pod(2560, 1156)
    error = DoclingUnavailableError("down") if unavailable else _parse_error()
    parser = SmartPDFParser(_Docling(pod, error), _Ocr(), large_pdf_parser=_Layout())
    _, held, token = await _bound_guard(pod)
    try:
        assert await parser._parse_text(b"x" * 42_000, "secret-name.pdf", None, 30) == "TEXT-LAYER"
    finally:
        pm.unbind_fallback_memory(token)
        held.release()
    lines = [r for r in caplog.records if r.getMessage() == "parse.fallback_declined"]
    assert len(lines) == 1 and lines[0].levelno == logging.WARNING
    assert log_record_fields(lines[0])["after"] == ("docling_unavailable" if unavailable else "docling_failed")
    declined = [r for r in caplog.records if "headroom" in r.getMessage() or "fallback_declined" in r.getMessage()]
    assert all("secret-name" not in r.getMessage() for r in declined)

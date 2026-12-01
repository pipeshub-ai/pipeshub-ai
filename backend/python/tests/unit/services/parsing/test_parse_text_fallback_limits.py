"""What may fall back to text, and what the text is: the fallback reads the bytes the typed parser refused, whole.

Parse-pool stops (a worker's timeout, OOM kill, missing worker, a pool shutting down, MemoryError) are not facts
about the file and keep their old answers. Binary is decided over the whole file. Nothing is cut and no base64 image
reaches a TEXT block.
"""
from __future__ import annotations

import asyncio
import base64
import gc
import gzip
import logging
import pickle
import random
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.modules.parsers.json.json_parser import JSONParser
from app.modules.parsers.parse_pool import ParseAbandonedError, ParseWorkerError
from app.modules.transformers.block_container_validator import BlockContainerValidator
from app.services.parsing.interface import ParserProvider
from app.services.parsing.registry import ParserRegistry
from app.services.parsing.text_fallback import text_fallback_stats
from tests.support.parsing_app import build_app

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from httpx import Response

_GATE = "app.api.routes.parsing.acquire_gate_with_backpressure"
SEEDS = (918273, 55501)


class _Raises:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def parse(self, content: bytes, record_name: str, config: dict | None = None) -> object:
        raise self._exc


def _registry(**typed: object) -> ParserRegistry:
    registry = ParserRegistry()
    registry.register("json", ParserProvider.DEFAULT, JSONParser())
    for fmt, parser in typed.items():
        registry.register(fmt, ParserProvider.DEFAULT, parser)  # type: ignore[arg-type]
    return registry


def _post(registry: ParserRegistry, name: str, body: bytes, ext: str) -> Response:
    client = TestClient(build_app(registry))
    with patch(_GATE, AsyncMock(return_value=True)):
        return client.post(
            "/api/v1/parse",
            files={"file": (name, body, "application/octet-stream")},
            data={"record_name": name, "extension": ext, "provider": "default"},
        )


def _text(response) -> str:
    return "\n".join(b["data"] for b in response.json()["block_container"]["blocks"])


def _validate(response) -> None:
    from app.models.blocks import BlocksContainer

    container = BlocksContainer(**response.json()["block_container"])
    BlockContainerValidator(logger=logging.getLogger("t"), record_id="r", virtual_record_id="v", record_name="x").validate(container)


# ---- QA-G57-1 --------------------------------------------------------------------------------------------------

def _stops() -> dict[str, BaseException]:
    return {
        "worker_timed_out": ParseWorkerError("Processing timed out", "timed_out"),
        "worker_crashed_retrying": ParseWorkerError("killed, retrying", "crashed", retrying=True),
        "worker_at_memory_limit": ParseWorkerError("out of memory", "at_memory_limit"),
        "no_worker": ParseWorkerError("No parse worker process is available", "no_worker"),
        "worker_unavailable": ParseWorkerError("could not start", "unavailable"),
        "pool_shutting_down": ParseAbandonedError("parse abandoned while it was running"),
        "memory_error": MemoryError(),
        "wrapped_worker_stop": RuntimeError("parse failed"),
    }


@pytest.mark.parametrize("fmt", ["md", "csv", "html"])
@pytest.mark.parametrize("case", list(_stops()))
def test_a_pool_stop_is_not_read_as_text(case: str, fmt: str) -> None:
    exc = _stops()[case]
    if case == "wrapped_worker_stop":
        exc.__cause__ = ParseWorkerError("Processing timed out", "timed_out")
    response = _post(_registry(**{fmt: _Raises(exc)}), f"big.{fmt}", b"# heading\nplain readable text\n" * 50, fmt)
    assert response.status_code != 200, response.json().get("metadata")


def test_a_worker_stop_keeps_its_facts_in_the_422() -> None:
    response = _post(
        _registry(md=_Raises(ParseWorkerError("Processing timed out", "timed_out"))), "a.md", b"# t\ntext\n", "md",
    )
    assert response.status_code == 422
    assert response.json()["error"]["details"]["parse_worker"] == "timed_out"


# ---- QA-G57-2 --------------------------------------------------------------------------------------------------

def test_a_base64_image_in_the_fallback_text_is_left_out() -> None:
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 12).decode()
    body = ('{"name": "logo", "uri": "data:image/png;base64,' + png + '" "broken": 1').encode()
    response = _post(_registry(), "logo.json", body, "json")
    assert response.status_code == 200
    assert response.json()["metadata"]["indexed_as_text"] is True
    assert png[:40] not in _text(response)
    assert '"name": "logo"' in _text(response)
    _validate(response)


# ---- QA-G57-3 --------------------------------------------------------------------------------------------------

def test_a_large_fallback_is_indexed_whole() -> None:
    line = b'{"key_%07d": "value", "n": 1 "oops"}\n'
    body = b"".join(line.replace(b"%07d", b"%07d" % i) for i in range(60000))
    response = _post(_registry(), "big.json", body, "json")
    assert response.status_code == 200
    text = _text(response)
    assert text.count("key_") == 60000
    assert "omitted" not in text
    assert all(len(b["data"]) <= 4000 for b in response.json()["block_container"]["blocks"])


# ---- QA-G57-5 --------------------------------------------------------------------------------------------------

def _binary_cases(seed: int) -> dict[str, bytes]:
    rnd = random.Random(seed)
    return {
        "nul_free_random_8k": bytes(rnd.randrange(1, 256) for _ in range(8192)),
        "latin1_high_bytes_no_nul": bytes(rnd.randrange(0x80, 0x100) for _ in range(4096)),
        "text_head_then_binary_tail": b'{"a": 1,\n' * 1200 + bytes(rnd.randrange(0, 256) for _ in range(20000)),
        "gzip": gzip.compress(b"x" * 1000 + bytes(range(256)) * 10),
        "png_header": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(rnd.randrange(0, 256) for _ in range(2000)),
        "nul_heavy": b"\x00" * 4000 + b"abc",
        "text_with_many_controls": bytes(rnd.choice(b"abc \n\x01\x02\x03\x04\x05\x06\x07\x0e\x0f") for _ in range(6000)),
    }


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("case", list(_binary_cases(1)))
def test_bytes_that_are_not_text_keep_the_typed_error(seed: int, case: str) -> None:
    response = _post(_registry(), f"{case}.json", _binary_cases(seed)[case], "json")
    assert response.status_code == 422, f"{case}: indexed as text"


@pytest.mark.parametrize(
    "body",
    [
        '{"name": "guest", "x": 1 "broken"}\n'.encode("utf-16-le") * 30,
        ('{"name": "café", "x": 1 "broken"}\n' * 50).encode("cp1252"),
        ('{"name": "日本語のテキスト", "x": 1 "broken"}\n' * 50).encode("shift_jis"),
        b"\xef\xbb\xbf" + '{"name": "bom", "x": 1 "broken"}\n'.encode() * 20,
    ],
    ids=["utf16-no-bom", "cp1252", "shift-jis", "utf8-bom"],
)
def test_text_in_any_common_encoding_is_read(body: bytes) -> None:
    response = _post(_registry(), "w.json", body, "json")
    assert response.status_code == 200
    assert "name" in _text(response) and "\x00" not in _text(response)


# ---- QA-G57-4 --------------------------------------------------------------------------------------------------

def test_fallbacks_are_counted_by_parser_and_extension(caplog: pytest.LogCaptureFixture) -> None:
    before = text_fallback_stats()
    with caplog.at_level(logging.WARNING):
        _post(_registry(), "a.json", b'{"a": 1 "b"', "json")
        _post(_registry(), "b.json", b'{"a": 1 "b"', "json")
        _post(_registry(), "ok.json", b'{"a": 1}', "json")
    after = text_fallback_stats()
    key = "json/json"
    assert after["fallbacks"].get(key, 0) - before["fallbacks"].get(key, 0) == 2
    assert after["parses"]["json"] - before["parses"].get("json", 0) == 3
    assert any("rate=" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


# ---- QA-G57-8 / 14 ---------------------------------------------------------------------------------------------

async def _heartbeat_gaps(work: Callable[[], Awaitable[object]]) -> list[float]:
    """The intervals between 1 ms heartbeats of the loop while *work* ran."""
    gaps: list[float] = []
    running = True

    async def heartbeat() -> None:
        last = time.monotonic()
        while running:
            await asyncio.sleep(0.001)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.01)
    gaps.clear()
    try:
        await work()
    finally:
        running = False
        await beat
    return gaps


def _unpickle_time() -> float:
    """The fastest of five unpicklings of 20,000 small block-like records here: the kind of work the parent does for
    a pool result, so it scales with the host as that pause does (3.5-5 ms on a dev host)."""
    blob = pickle.dumps([{"index": i, "text": "value value value value", "kind": "text"} for i in range(20_000)])
    best = float("inf")
    for _ in range(5):
        started = time.perf_counter()
        pickle.loads(blob)
        best = min(best, time.perf_counter() - started)
    return best


@pytest.fixture
def real_parse_pool(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The parse service's pool of one real worker process, as the parsing service runs it."""
    from types import SimpleNamespace

    from app.modules.parsers import parse_pool

    monkeypatch.setenv(parse_pool.WORKERS_ENV, "1")
    governor = MagicMock()
    governor.ceilings = SimpleNamespace(heavy=4)
    parse_pool.set_resource_governor(governor)
    try:
        yield
    finally:
        parse_pool.shutdown_parse_pool()
        parse_pool.set_resource_governor(None)


@pytest.mark.asyncio
@pytest.mark.timeout(300)
async def test_a_64_mb_fallback_in_the_real_parse_pool_leaves_the_event_loop_free(real_parse_pool: None) -> None:
    """While a 64 MB file is read in the pool, no interval of the loop is long next to this host's own speed. The
    parent does pause for the result (it unpickles thousands of blocks, ~30 ms on a dev host): that pause is CPU
    work, so it is held to a multiple of the same kind of work timed here first. An idle loop's heartbeat is not a
    measure of that: it is the 1 ms timer on any host, so a runner a third as fast took the pause past 90 of them
    (93) while nothing regressed. A pause that blocks the loop for seconds (the whole result held, a collection of
    the parent's heap) is still far past the bound."""
    from app.services.parsing.text_fallback import read_as_text

    line = b'{"key": "value value value value", "n": 1 "oops"}\n'
    body = line * (64 * 1024 * 1024 // len(line))

    async def read() -> None:
        result = await read_as_text(
            body, "big.json", fmt="json", extension="json", provider=ParserProvider.DEFAULT, rejection=ValueError("x"),
        )
        assert result is not None and len(result.block_container.blocks) > 10_000

    await read_as_text(
        line * 20, "warm.json", fmt="json", extension="json", provider=ParserProvider.DEFAULT, rejection=ValueError("x"),
    )
    unpickle = _unpickle_time()
    gc.collect()  # start from a collected heap, as a service that has run a while is, without freezing anything
    gaps = await _heartbeat_gaps(read)
    # The reference is itself timed: on a host slow or busy enough to make it 30 ms, 40 of them would let a whole
    # second through, so the bound never passes half a second.
    bound = min(40 * unpickle, 0.5)  # wall-clock-ok: five times the longest pause CI has shown (~95 ms)
    assert max(gaps) < bound, (
        f"longest interval {max(gaps) * 1000:.0f} ms, bound {bound * 1000:.0f} ms "
        f"({max(gaps) / unpickle:.0f} times this host's unpickling of 20,000 small blocks)"
    )


def test_the_text_is_cut_in_slices_so_no_single_call_sees_the_whole_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """In a thread (no pool) the GIL-holding scans are bounded by the slice, about 1 MiB of text a call."""
    from app.services.parsing import text_fallback

    seen: list[int] = []
    real = text_fallback.strip_base64_images
    monkeypatch.setattr(text_fallback, "strip_base64_images", lambda piece: seen.append(len(piece)) or real(piece))
    body = b'{"a": 1 "b": 2}\n' * (5 * 65536)
    container = text_fallback.text_blocks(body)
    assert container is not None and container.blocks
    assert len(seen) >= 5 and max(seen) <= 1024 * 1024 + 64
    assert sum(seen) == len(body)
    assert [b.index for b in container.blocks] == list(range(len(container.blocks)))


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [100, 5_000_000])
async def test_the_fallback_always_goes_to_the_parse_pool_charged_by_size(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    from app.api.routes import parsing as route
    from app.modules.parsers import parse_pool

    seen: dict[str, object] = {}

    async def fake_submit(fn: Callable[..., Any], *args: object, **kwargs: object) -> object:
        seen.update(kwargs)
        return fn(*args)

    monkeypatch.setattr(parse_pool, "submit", fake_submit)
    body = (b'{"a": 1 "b": 2}\n' * (size // 16 + 1))[:size]
    result = await route._parse_or_read_as_text(
        ParserRegistry(), JSONParser(), body, "a.json", {}, fmt="json", extension="json", provider=ParserProvider.DEFAULT,
    )
    assert result.metadata["indexed_as_text"] is True
    assert seen["size"] == len(body) and seen["label"] == "a.json"


def test_the_text_formats_come_from_the_registry() -> None:
    from app.services.parsing.text_fallback import TEXT_FALLBACK_FORMATS

    assert {"json", "yaml", "html", "md", "mdx", "txt", "csv", "tsv", "msg", "code"} <= TEXT_FALLBACK_FORMATS
    assert not {"pdf", "docx", "xlsx", "pptx", "png"} & TEXT_FALLBACK_FORMATS


# ---- QA-G57-9 --------------------------------------------------------------------------------------------------

def test_a_nul_after_the_first_8k_keeps_the_typed_error() -> None:
    body = b'{"a": 1 "b": 2}\n' * 70000 + b"\x00\x00\x00\x00" + b"tail\n" * 20
    response = _post(_registry(), "late-nul.json", body, "json")
    assert response.status_code == 422


def test_no_block_of_a_fallback_holds_a_nul() -> None:
    """PostgreSQL ``text`` columns refuse U+0000: no block text may carry one."""
    response = _post(_registry(), "ok.json", b'{"a": 1 "b": 2}\n' * 50, "json")
    assert response.status_code == 200
    assert all("\x00" not in b["data"] for b in response.json()["block_container"]["blocks"])


# ---- QA-G57-11 -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("fmt", ["html", "md", "mdx", "txt"])
def test_a_docling_content_refusal_falls_back(fmt: str) -> None:
    from app.exceptions.indexing_exceptions import DocumentProcessingError

    refusal = DocumentProcessingError("Failed to parse HTML: failure", details={"status": "failure"})
    response = _post(_registry(**{fmt: _Raises(refusal)}), f"a.{fmt}", b"# title\nreadable text\n", fmt)
    assert response.status_code == 200
    assert "readable text" in _text(response)


def test_other_document_processing_errors_are_not_content_refusals() -> None:
    from app.exceptions.indexing_exceptions import (
        MultimodalModelNotConfiguredError,
        PasswordProtectedError,
    )

    for exc in (PasswordProtectedError("locked"), MultimodalModelNotConfiguredError("no model")):
        response = _post(_registry(html=_Raises(exc)), "a.html", b"<p>text</p>", "html")
        assert response.status_code != 200


# ---- QA-G57-12 -------------------------------------------------------------------------------------------------

def test_one_stray_legacy_byte_in_a_utf8_file_is_read() -> None:
    body = ('{"name": "naïve café", "x": 1 "broken"}\n' * 4000).encode() + b'caf\xe9\n' + b'{"more": 1 "x"}\n' * 4000
    assert len(body) > 64 * 1024
    response = _post(_registry(), "mixed.json", body, "json")
    assert response.status_code == 200
    assert "naïve café" in _text(response)


def test_a_file_that_is_mostly_invalid_utf8_is_still_refused() -> None:
    rnd = random.Random(7)
    body = b'{"a": 1 "b": 2}\n' * 6000 + bytes(rnd.randrange(0x80, 0x100) for _ in range(5000))
    assert _post(_registry(), "tail.json", body, "json").status_code == 422


# ---- QA-G57-15 -------------------------------------------------------------------------------------------------

def test_a_binary_tail_on_a_large_text_file_is_refused_whatever_its_share() -> None:
    rnd = random.Random(5)
    body = b'{"a": 1 "b": 2}\n' * 65536 + bytes(rnd.randrange(1, 256) for _ in range(5000))
    assert len(body) > 1_000_000
    assert _post(_registry(), "big-tail.json", body, "json").status_code == 422


def test_a_few_stray_bytes_in_a_large_text_file_are_read() -> None:
    body = b'{"a": 1 "b": 2}\n' * 65536 + b"caf\xe9 \xe8 \xf1\n" + b'{"c": 1 "d"}\n' * 100
    response = _post(_registry(), "big-stray.json", body, "json")
    assert response.status_code == 200
    assert _text(response).count("\ufffd") == 3


def test_a_large_file_is_read_in_pieces_that_equal_the_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.parsing import text_fallback

    body = ('{"a": 1 "b": "café ' + "x" * 60 + '"}\n').encode() * 4000
    assert text_fallback.text_plan(body) is True
    monkeypatch.setattr(text_fallback, "_PIECE_BYTES", 50_000)
    whole = text_fallback.text_windows(body)
    cut = [w for piece in text_fallback._byte_pieces(body) for w in text_fallback.piece_windows(piece)]
    # Windows end at a piece's last line instead of continuing into the next piece's first: the text is the same.
    assert "".join(cut).replace("\n", "") == "".join(whole).replace("\n", "")
    assert len(cut) > 1 and all(len(w) <= 4000 for w in cut)


def test_other_encodings_are_not_cut_into_pieces() -> None:
    from app.services.parsing import text_fallback

    assert text_fallback.text_plan(('{"a": 1 "b"}\n' * 200).encode("utf-16-le")) is False
    assert text_fallback.text_plan(bytes(range(1, 256)) * 20) is None

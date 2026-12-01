"""One large file through the parse path, with the memory of the whole process tree sampled.

Two sub-commands, both only run when started by hand::

    python -m tests.perf.parse_bench.one_file gen --type pdf --size-mb 30 --out /tmp/x.pdf
    python -m tests.perf.parse_bench.one_file run --type pdf --file /tmp/x.pdf --copies 1 --out run.json

``run`` is the in-process parse path of the indexing consumer: the file's bytes are read into
memory (as the download leaves them) and handed to the parser the registry picks for the type,
then the blocks are built. It reads the file once per copy, so ``--copies 2`` is two records at
once. The corpus file is dropped from the page cache first (``posix_fadvise DONTNEED``).
Inside a cgroup scope the scope's ``memory.current``, ``memory.peak`` and ``anon``/``file`` are
sampled with the tree's Pss (``spool_sampler``). Each copy is admitted through the governor's gate
as the consumer admits it (``admit``); the HTTP hop is not in this mode, and the parse is not
serialised to JSON (the consumer uses the container directly).

Run from backend/python.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import os
import platform
import random
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tests.perf.parse_bench import corpus, spool_sampler

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger("one_file")
MIB = 1024 * 1024
TYPES = ("pdf", "docx", "pptx", "xlsx", "csv", "txt", "log", "html", "json")
EXT = {"log": "log"}
# The text/log hard limit the gate enforces (app/config/file_types.py TEXT_LOG_HARD_LIMIT_BYTES).
TEXT_LOG_HARD_LIMIT = 50 * MIB


# -- generation ---------------------------------------------------------------


def _stream(path: Path, target: int, head: bytes, chunk: Callable[[int], bytes], tail: bytes = b"") -> None:
    """Write head, then chunks until *target* bytes, then tail; one chunk in memory at a time."""
    with path.open("wb") as fh:
        fh.write(head)
        written, i = len(head), 0
        while written < target:
            piece = chunk(i)
            fh.write(piece)
            written += len(piece)
            i += 1
        fh.write(tail)


def _noise_png(rng: Any, side: int) -> bytes:  # noqa: ANN401
    import numpy as np
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(rng.integers(0, 256, size=(side, side, 3), dtype=np.uint8)).save(buf, "PNG", compress_level=1)
    return buf.getvalue()


def gen_pdf(path: Path, target: int, seed: int) -> None:
    """Text and a noise image per page (about 4.7 MiB a page), as many pages as the size needs."""
    import numpy as np
    from PIL import Image
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    words = corpus.Words(random.Random(seed))
    rng = np.random.default_rng(seed)
    factor = corpus.LARGE_FILE_FACTOR  # PDF bytes per raw pixel byte of noise
    full_rows = 1100  # 1100 x 1100 x 3 = 3.5 MiB of pixels, 4.7 MiB in the file
    pages = max(1, round(target / (full_rows * 1100 * 3 * factor)))
    rows = full_rows if pages > 1 or target >= full_rows * 1100 * 3 * factor else max(16, int(target / factor / 3 / 1100))
    pdf = canvas.Canvas(str(path), pagesize=A4, invariant=1)
    for _ in range(min(pages, 500)):
        noise = rng.integers(0, 256, size=(rows, 1100, 3), dtype=np.uint8)
        pdf.drawImage(ImageReader(Image.fromarray(noise)), 20, 150, width=A4[0] - 40, height=400)
        for line in range(12):
            pdf.drawString(50, 780 - line * 15, words.sentence(8, 14))
        pdf.showPage()
    pdf.save()


def gen_docx(path: Path, target: int, seed: int) -> None:
    import docx

    words = corpus.Words(random.Random(seed))
    import numpy as np

    rng = np.random.default_rng(seed)
    doc = docx.Document()
    size = 0
    side = 600
    while size < target * 0.97:
        doc.add_heading(words.title(), 2)
        doc.add_paragraph(words.paragraph(6))
        png = _noise_png(rng, side)
        doc.add_picture(io.BytesIO(png), width=docx.shared.Inches(3))
        size += len(png) + 800
    doc.save(str(path))


def gen_pptx(path: Path, target: int, seed: int) -> None:
    import numpy as np
    import pptx
    from pptx.util import Inches

    words = corpus.Words(random.Random(seed))
    rng = np.random.default_rng(seed)
    prs = pptx.Presentation()
    size = 0
    while size < target * 0.97:
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        slide.shapes.title.text = words.title()
        png = _noise_png(rng, 600)
        slide.shapes.add_picture(io.BytesIO(png), Inches(1), Inches(2), width=Inches(4))
        tb = slide.shapes.add_textbox(Inches(1), Inches(6), Inches(6), Inches(1))
        tb.text_frame.text = words.paragraph(3)
        size += len(png) + 3000
    prs.save(str(path))


def gen_xlsx(path: Path, target: int, seed: int) -> None:
    path.write_bytes(corpus._xlsx_rows(seed, max(100, int(target / 150))))


def gen_csv(path: Path, target: int, seed: int) -> None:
    words = corpus.Words(random.Random(seed))

    def chunk(i: int) -> bytes:
        return "".join(
            f'{i * 100 + k},{words.title()},"{words.sentence()}",{words.rng.random() * 1000:.2f},'
            f"2026-{1 + k % 12:02d}-{1 + k % 28:02d}\n" for k in range(100)).encode()

    _stream(path, target, b"id,name,description,amount,date\n", chunk)


def gen_txt(path: Path, target: int, seed: int) -> None:
    words = corpus.Words(random.Random(seed))
    _stream(path, target, b"", lambda _i: ("\n\n".join(words.paragraph(6) for _ in range(20)) + "\n\n").encode())


def gen_log(path: Path, target: int, seed: int) -> None:
    words = corpus.Words(random.Random(seed))

    def chunk(i: int) -> bytes:
        return "".join(
            f"2026-01-{1 + k % 28:02d}T10:{k % 60:02d}:{k % 60:02d}Z INFO req={i * 200 + k} {words.sentence(6, 12)}\n"
            for k in range(200)).encode()

    _stream(path, target, b"", chunk)


def gen_html(path: Path, target: int, seed: int) -> None:
    words = corpus.Words(random.Random(seed))
    _stream(path, target, b"<!doctype html><html><head><title>t</title></head><body>",
            lambda _i: "".join(f"<h2>{words.title()}</h2><p>{words.paragraph(5)}</p>" for _ in range(20)).encode(),
            b"</body></html>")


def gen_json(path: Path, target: int, seed: int) -> None:
    words = corpus.Words(random.Random(seed))

    def chunk(i: int) -> bytes:
        rows = [{"id": i * 50 + k, "name": words.title(), "tags": words.rng.sample(words.vocab, 3),
                 "body": words.paragraph(2), "score": round(words.rng.random(), 4)} for k in range(50)]
        return ((b"," if i else b"") + json.dumps(rows)[1:-1].encode())

    _stream(path, target, b'{"items":[', chunk, b"]}")


GENERATORS: dict[str, Callable[[Path, int, int], None]] = {
    "pdf": gen_pdf, "docx": gen_docx, "pptx": gen_pptx, "xlsx": gen_xlsx, "csv": gen_csv,
    "txt": gen_txt, "log": gen_log, "html": gen_html, "json": gen_json,
}


# -- parse --------------------------------------------------------------------


def build_registry_for_one_file() -> Any:  # noqa: ANN401
    """The bench registry (``driver.build_registry``) plus the HTML reader, as the service registers it."""
    from app.modules.parsers.html_parser.selectolax_html_parser import (
        SelectolaxHtmlParser,
    )
    from app.services.parsing.interface import ParserProvider
    from tests.perf.parse_bench import driver

    registry = driver.build_registry("pdfplumber", 0.0)
    registry.register("html", ParserProvider.DEFAULT, SelectolaxHtmlParser())
    registry.register("pptx", ParserProvider.DEFAULT, registry.resolve("", "docx", ParserProvider.DEFAULT))
    return registry


def start_governor() -> tuple[Any, asyncio.Task]:
    """What the indexing process does at start-up: one governor (cgroup-aware probe), the parse pool turned on."""
    from app.modules.parsers import parse_pool
    from app.modules.parsers.pdf import docling_processor, pdf_rasterizer
    from app.services.resource_governor import ResourceGovernor

    governor = ResourceGovernor(logger=log, env_parse=None, worker_count=1, reserve_embedding_cpus=0)
    parse_pool.set_resource_governor(governor)
    docling_processor.set_resource_governor(governor)
    pdf_rasterizer.set_resource_governor(governor)
    return governor, asyncio.create_task(governor.run())


def fadvise_dontneed(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)


async def admit(governor: Any, ext: str, mime: str, size: int, name: str, max_wait: float) -> dict[str, Any]:  # noqa: ANN401
    """The consumer's admission: classify, price and take the permits from the governor's gate."""
    from app.services.resource_governor import (
        acquire_gate_with_backpressure,
        classify,
        gate_pool,
        parse_cost,
    )

    tier = classify(ext, mime)
    gate = gate_pool(tier)
    cost = parse_cost(tier, size)
    gate_obj = governor.gate(gate)
    t0 = time.monotonic()
    ok = await acquire_gate_with_backpressure(
        gate_obj, cost, tier, name, logger=log, log_prefix="one_file",
        queue_wait_warn_seconds=1e9, gate_timeout_seconds=max_wait,
    )
    return {"admitted": ok, "tier": str(getattr(tier, "value", tier)), "pool": str(getattr(gate, "value", gate)),
            "cost": cost, "gate_limit": getattr(gate_obj, "limit", None), "wait_s": round(time.monotonic() - t0, 2),
            "release": (lambda: gate_obj.release(cost)) if ok else (lambda: None)}


def _public(admission: dict[str, Any] | None) -> dict[str, Any]:
    """The admission as the result file keeps it: without its ``release`` callable, which JSON cannot hold."""
    return {k: v for k, v in (admission or {}).items() if k != "release"}


async def parse_one(registry: Any, kind: str, path: Path, governor: Any = None, max_wait: float = 120.0) -> dict[str, Any]:  # noqa: ANN401
    from app.services.parsing.interface import ParserProvider

    ext = "txt" if kind == "log" else kind
    mime = {**corpus.MIME, "csv": "text/csv"}[ext]
    data = await asyncio.to_thread(path.read_bytes)
    held = len(data)
    admission = await admit(governor, ext, mime, len(data), path.name, max_wait) if governor is not None else None
    if admission is not None and not admission["admitted"]:
        return {"bytes_read": held, "seconds": 0.0, "blocks": 0, "error": "not admitted (429 backpressure)",
                "admission": _public(admission)}
    if kind == "log":
        from app.modules.parsers.text.capped_text import CappedText, prepare_capped_text

        prepared = await asyncio.to_thread(prepare_capped_text, data)
        if not isinstance(prepared, CappedText):  # refused as binary: measuring the whole file would be another path
            if admission is not None:
                admission["release"]()
            return {"bytes_read": held, "seconds": 0.0, "blocks": 0, "error": "refused as binary",
                    "admission": _public(admission)}
        data = prepared.text.encode("utf-8")
    parser = registry.resolve(mime, ext, ParserProvider.DEFAULT)
    started = time.monotonic()
    error = None
    blocks = 0
    try:
        if kind in ("docx", "pptx"):
            # The consumer calls the processor itself (process_docx_document / process_pptx_document):
            # parse_document, then create_blocks. The provider would add a JSON dump of the document.
            from app.modules.parsers.pdf.docling_processor import DoclingProcessor

            processor = DoclingProcessor(logger=log, config=None)
            conv = await processor.parse_document(path.name, data)
            data = b""
            container = await processor.create_blocks(conv, skip_table_enrichment=True)
        else:
            result = await parser.parse(data, path.name, {"extension": ext, "skip_table_enrichment": True})
            container = result.block_container
        blocks = len(container.blocks) if container is not None else 0
    except Exception as exc:  # recorded as the outcome of the cell
        error = f"{type(exc).__name__}: {str(exc)[:160]}"
    finally:
        if admission is not None:
            admission["release"]()
    return {"bytes_read": held, "seconds": round(time.monotonic() - started, 2), "blocks": blocks, "error": error,
            "admission": _public(admission)}


async def run_cell(args: argparse.Namespace) -> dict[str, Any]:
    path = Path(args.file)
    size = path.stat().st_size
    out: dict[str, Any] = {"type": args.type, "file": path.name, "size_bytes": size, "copies": args.copies,
                           "python": platform.python_version(), "path": "in-process",
                           "cpus_affinity": sorted(os.sched_getaffinity(0))}
    if args.type == "log" and size > TEXT_LOG_HARD_LIMIT:
        out.update(outcome="refused", refused_at_bytes=TEXT_LOG_HARD_LIMIT,
                   refused_by="file_types.TEXT_LOG_HARD_LIMIT_BYTES (gate_decision, too_large)")
        return out
    cg = spool_sampler.own_cgroup_dir()
    if cg is not None and not (cg / "memory.max").exists():
        cg = None  # the root of the hierarchy has no limit files: not a scope
    peak_reader = None
    if cg is not None:
        from tests.perf.parse_bench import report

        peak_reader = report.PeakReader(cg)
    registry = build_registry_for_one_file()
    governor, governor_task = start_governor()
    sampler = spool_sampler.MemorySampler(cgroup=cg, interval=0.1)
    sampler.keep_series = bool(args.series)
    idle = sampler.idle()
    if args.out:
        # Tells spool_matrix that start-up is over: its outside reading of the scope begins here, as this one does.
        Path(f"{args.out}.idle").touch()
    if args.fadvise:
        fadvise_dontneed(path)
    sampler.start()
    t0 = time.monotonic()
    results = await asyncio.gather(
        *(parse_one(registry, args.type, path, governor, args.max_wait) for _ in range(args.copies)))
    wall = time.monotonic() - t0
    await asyncio.sleep(0.25)
    out["governor"] = {"ceilings": str(governor.ceilings), "limits": governor.stats().get("limits"),
                       "mem_limit_bytes": governor.stats().get("mem_limit_bytes")}
    sampler.stop()
    sampler.join(timeout=2)
    governor_task.cancel()
    governor.stop()
    from app.modules.parsers import parse_pool

    parse_pool.shutdown_parse_pool()
    out.update(
        outcome="error" if any(r["error"] for r in results) else "ok",
        parses=results, wall_s=round(wall, 2),
        memory=sampler.summary(idle),
        cgroup=str(cg) if cg is not None else None,
        cgroup_memory_peak_mib=round(peak_reader.read() / MIB, 1) if peak_reader and peak_reader.read() else None,
    )
    if peak_reader is not None:
        peak_reader.close()
    if args.series:
        out["series"] = sampler.series
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen")
    g.add_argument("--type", choices=TYPES, required=True)
    g.add_argument("--size-mb", type=float, required=True)
    g.add_argument("--out", required=True)
    g.add_argument("--seed", type=int, default=1)
    r = sub.add_parser("run")
    r.add_argument("--type", choices=TYPES, required=True)
    r.add_argument("--file", required=True)
    r.add_argument("--copies", type=int, default=1)
    r.add_argument("--fadvise", action=argparse.BooleanOptionalAction, default=True)
    r.add_argument("--series", action="store_true")
    r.add_argument("--max-wait", type=float, default=120.0, help="seconds to wait for the governor gate before giving up")
    r.add_argument("--out")
    args = ap.parse_args(argv)
    if args.cmd == "gen":
        path = Path(args.out)
        GENERATORS[args.type](path, int(args.size_mb * MIB), args.seed)
        print(json.dumps({"type": args.type, "path": str(path), "bytes": path.stat().st_size}))
        return 0
    result = asyncio.run(run_cell(args))
    text = json.dumps(result, indent=1)
    if args.out:
        Path(args.out).write_text(text)
    print(text if not args.out else json.dumps({k: result.get(k) for k in ("type", "size_bytes", "outcome", "wall_s")}))
    return 0 if result["outcome"] in ("ok", "refused") else 1


if __name__ == "__main__":
    sys.exit(main())

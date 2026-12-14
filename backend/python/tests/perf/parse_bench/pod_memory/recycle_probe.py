"""A DOCX, then a long PDF, on an idle pod; and the Docling-then-PdfPlumber fallback as it really runs, in a real cgroup.

Run through ``run_container.sh`` with DRIVER=recycle_probe.py and LOCAL_DOCLING_RECYCLED=1 (the parsing role's default). Prints one
JSON line per step: the governor probe's working set, the cgroup's ``oom_kill``, the guard's answer, and for the fallback the
reading before it starts, the highest in-parse reading and the one after.
"""
import asyncio
import json
import logging
import os
import sys
import threading
import time
from unittest.mock import MagicMock

import app.parsing_main as pm
from app.services.messaging.config import messaging_env
from app.services.parsing.interface import ParseError, ParseErrorCode, ParserProvider
from app.services.parsing.pod_memory_wiring import PoolReclaimer, build_pod_memory_guard
from app.services.resource_governor import ResourceGovernor
from app.services.resource_governor.pod_footprint import layout_pdf_bytes
from app.services.resource_governor.pod_memory import Ticket
from app.services.resource_governor.probe import build_probe
from app.utils.pdf_utils import get_pdf_page_count

MB = 1 << 20
probe = build_probe()


def ws() -> int:
    s = probe.snapshot()
    return round((s.mem_working_set_raw_bytes or 0) / MB)


def oom() -> int | None:
    try:
        return dict((ln.split()[0], int(ln.split()[1])) for ln in open("/sys/fs/cgroup/memory.events"))["oom_kill"]
    except Exception:
        return None


def say(step: str, **kw: object) -> None:
    print(json.dumps({"step": step, "ws": ws(), "oom_kill": oom(), **kw}), flush=True)


async def main() -> None:
    corpus = sys.argv[1]
    lg = logging.getLogger("rp")
    registry = pm._build_registry(MagicMock(), lg)
    # What the parsing service's startup does (parsing_main): without it the DOCX converts in this process, not a worker.
    pm.enable_recycled_conversions(pm.recycled_local_docling())
    governor = ResourceGovernor(logger=lg, env_parse=messaging_env.env_max_concurrent_parsing, worker_count=1, reserve_embedding_cpus=False)
    task = asyncio.create_task(governor.run())
    guard = await build_pod_memory_guard(governor, worker_count=1, logger=lg, environ={**os.environ, "PIPESHUB_ROLE": "parsing"})
    await asyncio.sleep(2)
    say("idle pod, models loaded", recycled=os.environ.get("LOCAL_DOCLING_RECYCLED"))

    docx = open(os.path.join(corpus, "doc.docx"), "rb").read()
    parser = registry.resolve("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx", ParserProvider.DEFAULT)
    peak = [0]
    stop = [False]

    def sample() -> None:
        while not stop[0]:
            peak[0] = max(peak[0], ws())
            time.sleep(0.1)

    threading.Thread(target=sample, daemon=True).start()
    peak[0] = 0
    await parser.parse(docx, "doc.docx", {})
    say("after the DOCX parse (worker still alive)", in_parse_peak=peak[0], parsing_process_rss=round(__import__("psutil").Process().memory_info().rss / MB))
    await PoolReclaimer().reclaim()
    await asyncio.sleep(1)
    say("after reclaim")
    long_pdf = open(os.path.join(corpus, "text49b.pdf"), "rb").read()
    result = await guard.admit("pdf", len(long_pdf), get_pdf_page_count(long_pdf))
    say("long PDF admitted after the DOCX?", answer=type(result).__name__, settled=guard.stats()["settled_bytes"] // MB if guard.stats()["settled_bytes"] else None)
    if isinstance(result, Ticket):
        result.release()

    # the fallback as it really runs: Docling does the whole conversion, then fails; the pool parses beside what Docling holds
    pdf = open(os.path.join(corpus, "text30.pdf"), "rb").read()
    smart = registry.resolve("application/pdf", "pdf", ParserProvider.DEFAULT)
    primary = smart._primary
    real = primary.parse
    state: dict[str, int] = {}

    async def docling_then_fail(content: bytes, name: str, config: dict | None = None):
        await real(content, name, config)
        state["docling_done"] = ws()
        peak[0] = 0
        raise ParseError(ParseErrorCode.PARSE_FAILED, "forced after a real Docling parse")

    primary.parse = docling_then_fail  # type: ignore[method-assign]
    before = ws()
    peak[0] = 0
    await smart.parse(pdf, "text30.pdf", {})
    say("fallback: Docling parsed then failed, PdfPlumber pool parsed", before=before, docling_done=state.get("docling_done"),
        fallback_in_parse_peak=peak[0], fallback_growth_over_docling_done=peak[0] - state["docling_done"],
        layout_price_mib=round(layout_pdf_bytes(len(pdf)) / MB))
    stop[0] = True
    governor.stop()
    task.cancel()


if __name__ == "__main__":  # the recycled worker is spawned: this module is imported again there
    asyncio.run(main())

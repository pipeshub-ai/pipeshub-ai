"""What the real guard decides in a real cgroup: the real governor probe, the real Docling service beside it (models loaded),
every corpus PDF admitted one at a time and released. Run through ``run_container.sh`` with DRIVER=guard_probe.py."""
import asyncio
import json
import logging
import os
import sys

from app.services.messaging.config import messaging_env
from app.services.parsing.pod_memory_wiring import build_pod_memory_guard
from app.services.resource_governor import ResourceGovernor
from app.services.resource_governor.pod_memory import Ticket
from app.utils.pdf_utils import get_pdf_page_count


async def main() -> None:
    lg = logging.getLogger("gp")
    governor = ResourceGovernor(logger=lg, env_parse=messaging_env.env_max_concurrent_parsing, worker_count=1, reserve_embedding_cpus=False)
    task = asyncio.create_task(governor.run())
    guard = await build_pod_memory_guard(governor, worker_count=1, logger=lg, environ={**os.environ, "PIPESHUB_ROLE": "parsing"})
    await asyncio.sleep(2)
    for name in sys.argv[2:]:
        data = open(os.path.join(sys.argv[1], name), "rb").read()
        pages = get_pdf_page_count(data) if name.endswith(".pdf") else None
        reader = name.rsplit(".", 1)[1]
        result = await guard.admit(reader, len(data), pages)
        kind = type(result).__name__
        if isinstance(result, Ticket):
            result.release()
        stats = guard.stats()
        print(json.dumps({"file": name, "pages": pages, "answer": kind, "limit": stats["limit_bytes"] // 2**20,
                          "used": stats["used_bytes"] // 2**20, "settled": (stats["settled_bytes"] or 0) // 2**20,
                          "floor": (stats["floor_bytes"] or 0) // 2**20, "mode": stats["mode"]}), flush=True)
    governor.stop(); task.cancel()


asyncio.run(main())

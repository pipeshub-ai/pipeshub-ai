"""Start-up and first use of the Private-mode models, recording every attempt to reach a host that is not this machine.

    python tests/perf/hub_call_probe.py PDF

Loads the embedding server's model manager and reranker, embeds, reranks and parses ``PDF`` with Docling's PDF
pipeline, as the services do on their first request. A Python audit hook sees every name lookup and connect, whatever
the client library (httpx, requests, urllib), and refuses any to a non-loopback host, so nothing leaves even where
the network is open. Prints one JSON line: ``{"outbound": [...], "steps": {...}}``; exit 1 if anything was attempted.
Run it with the environment ``process_monitor.sh`` gives a Private mode (HF_HUB_OFFLINE=1 and the rest), set before
the interpreter starts: the hub clients read it on import. Used by test_local_cpu_models.py and the live check.
"""

from __future__ import annotations

import asyncio
import json
import sys

_LOCAL = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "", None}
outbound: list[str] = []


def _host(event: str, args: tuple) -> str | None:
    if event == "socket.getaddrinfo":
        host = args[0].decode() if isinstance(args[0], bytes) else args[0]
        return None if host in _LOCAL else f"lookup {host}:{args[1]}"
    address = args[1]
    if isinstance(address, tuple) and address and address[0] not in _LOCAL:
        return f"connect {address[0]}:{address[1]}"
    return None


def _audit(event: str, args: tuple) -> None:
    if event in ("socket.getaddrinfo", "socket.connect"):
        attempt = _host(event, args)
        if attempt:
            outbound.append(attempt)
            raise OSError(f"hub_call_probe refused {attempt}")


async def _first_use(pdf: str) -> dict[str, object]:
    from app.config.constants.ai_models import PRIVATE_MODE_EMBEDDING_MODEL
    from app.embedding_main import local_reranker, model_manager
    from app.modules.parsers.pdf.docling_processor import _parse_document_file_in_worker
    from app.modules.reranker.local_model import CPU_RERANKER_MODEL
    from app.utils.lazy_heavy import ensure_docling

    vectors = await model_manager.encode(PRIVATE_MODE_EMBEDDING_MODEL, ["where is the invoice?", "Rechnung"])
    scores = await local_reranker.scores(CPU_RERANKER_MODEL, "where is the invoice?", ["the invoice is attached", "weather"])
    await ensure_docling()  # the converter choice refuses to import docling on the loop thread
    parsed = await asyncio.to_thread(_parse_document_file_in_worker, "probe.pdf", pdf)
    return {
        "embed_dims": [len(v) for v in vectors],
        "rerank_scores": len(scores),
        "reranker_runtime": local_reranker.runtime,
        "docling_chars": len(parsed),
    }


def main(pdf: str) -> int:
    sys.addaudithook(_audit)
    steps = asyncio.run(_first_use(pdf))
    print(json.dumps({"outbound": outbound, "steps": steps}))  # the result
    return 1 if outbound else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))

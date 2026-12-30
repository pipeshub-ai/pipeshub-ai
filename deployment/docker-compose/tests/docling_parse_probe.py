"""Runs inside an app image: parses the PDFs named on the command line through the parser's own Docling path and prints
one JSON line each (name, table mode, seconds of the parse call alone, sha256 of the document's JSON, text and table
counts). Logging goes to stderr so the ``docling.models.source`` line can be read. Used by docling_offline_first_parse.sh.

    python docling_parse_probe.py FILE... (env PDF_DOCLING_TABLE_MODE=accurate|fast)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, "/app/python")
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s %(message)s")

from app.modules.parsers.pdf.docling_processor import DoclingProcessor  # noqa: E402


async def main(files: list[str]) -> int:
    processor = DoclingProcessor(logging.getLogger("probe"), None)
    for name in files:
        content = Path(name).read_bytes()
        started = time.monotonic()
        document = await processor.parse_document(Path(name).name, content)
        seconds = time.monotonic() - started
        digest = hashlib.sha256(document.model_dump_json().encode()).hexdigest()
        print(  # noqa: T201 - result line
            json.dumps({
                "file": Path(name).name,
                "mode": os.environ.get("PDF_DOCLING_TABLE_MODE", "accurate"),
                "seconds": round(seconds, 3),
                "sha256": digest,
                "texts": len(document.texts),
                "tables": len(document.tables),
            }),
            flush=True,
        )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))

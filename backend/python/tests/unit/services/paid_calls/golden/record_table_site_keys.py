"""Records the paid-cache key of every table site for fixed inputs, with the model never reached.

Run from ``backend/python`` of ANY tree: ``PYTHONPATH=. python tests/unit/services/paid_calls/golden/record_table_site_keys.py``.
It drives each of the nine table sites through the entry point that tree has (the parsers' and the library's own functions),
swaps the paid cache for one that records the key and answers from a canned stored value, and prints the keys as JSON. The
committed ``table_site_keys.json`` was recorded on the commit before the paid-call endpoint was added (796355926b) by this script, so a test that
runs the same cases on the current tree and compares proves the rendered prompts, kinds and parameters (the key's digests)
are the sites' own, byte for byte: a one-character edit of a template changes a digest.

``excel_header_generation`` is recorded with 0, 1 and 2 earlier attempts: the cache answers the first n calls with a header
list of the wrong length, so the parser asks again with the wrong answer in the conversation.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("SECRET_KEY", "x" * 40)

KEY_FIELDS = ("kind", "kind_version", "model_identity", "prompt_digest", "params_digest", "input_digest")


class _Answered(Exception):
    pass


class RecordingCache:
    """A paid cache that records each key and answers the first ``canned`` calls with a stored value."""

    def __init__(self) -> None:
        self.keys: list[dict[str, Any]] = []
        self.canned: list[Any] = []

    async def get_or_compute(self, key: Any, compute: Any, *, wait_s: float = 0, validate: Any = None) -> Any:  # noqa: ANN401
        self.keys.append({f: getattr(key, f) for f in KEY_FIELDS})
        if self.canned:
            return self.canned.pop(0)
        raise _Answered(key.kind)


class Llm:
    model_name = "golden-model"
    metadata: dict[str, Any] = {}


def _rows() -> list[list[Any]]:
    return [["name", "qty", "city"], ["bolt", 10, "Pune"], ["nut", 20, "Leeds"], ["screw", 30, "Lyon"]]


def cases(cache: RecordingCache) -> list[tuple[str, Any, list[Any]]]:
    """``(name, coroutine factory, canned answers)`` for every case."""
    from app.modules.parsers.csv.csv_parser import CSVParser
    from app.modules.parsers.excel.excel_parser import ExcelParser
    from app.utils import table_enrichment as te

    log = logging.getLogger("golden")
    csv = CSVParser(config_service=AsyncMock())
    xls = ExcelParser(log, AsyncMock())
    llm = Llm()
    xls.llm = llm
    wrong = {"headers": ["only-one"]}
    sample = [(1, ["a", "b"], 0), (2, ["c", "d"], 0)]
    table = {"headers": ["name", "qty"], "data": [[{"header": "name", "value": "bolt"}, {"header": "qty", "value": 10}]]}
    dict_rows = [{"a": "1", "b": 2}, {"a": "3", "b": None}, {None: True, "b": 1.5}]
    grid = [["1", "2"], ["3", "4"]]
    return [
        ("csv_header_detection", lambda: csv.detect_headers_with_llm(_rows(), llm), []),
        ("csv_header_generation", lambda: csv.generate_headers_with_llm([["1", "2"], ["3", "4"]], 2, llm), []),
        ("csv_summary", lambda: csv.get_table_summary(llm, [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}]), []),
        ("excel_header_detection", lambda: xls.detect_excel_headers_with_llm(_rows(), llm), []),
        ("excel_header_generation_0", lambda: xls.generate_excel_headers_with_llm(sample, 2, llm), []),
        ("excel_header_generation_1", lambda: xls.generate_excel_headers_with_llm(sample, 2, llm), [wrong]),
        ("excel_header_generation_2", lambda: xls.generate_excel_headers_with_llm(sample, 2, llm), [wrong, wrong]),
        ("excel_summary", lambda: xls.get_table_summary(table), []),
        ("table_first", lambda: te._first_call(llm, grid, te.row_keys([{"a": "1"}, {"a": "3"}]), None), []),
        ("table_first_known_headers", lambda: te._first_call(llm, grid, te.row_keys([{"a": "1"}, {"a": "3"}]), ["A", "B"]), []),
        ("table_summary_headers", lambda: te._summary_and_headers_call(llm, grid, None), []),
        ("table_summary_headers_known", lambda: te._summary_and_headers_call(llm, grid, ["A", "B"]), []),
        ("table_rows", lambda: te.describe_row_dicts(llm, dict_rows, "A table of things.", log), []),
    ]


def record() -> list[dict[str, Any]]:
    """Every case's recorded keys, on the tree this runs in."""
    from app.services.model_identity.call_context import (
        ModelCallContext,
        bind_call_context,
    )
    from app.services.model_identity.principal import service_principal
    from app.services.model_identity.workload import Workload
    from app.services.paid_cache import access

    cache = RecordingCache()
    previous = (access.paid_cache_for, access.ambient_cache)
    access.paid_cache_for = lambda *_a, **_k: cache  # type: ignore[assignment]
    access.ambient_cache = lambda *_a, **_k: cache  # type: ignore[assignment]
    previous_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    ctx = ModelCallContext(principal=service_principal("indexing", "org-g"), workload=Workload.INDEXING, record_id="rec-g")
    result: list[dict[str, Any]] = []
    try:
        with bind_call_context(ctx):
            for name, factory, canned in cases(cache):
                before = len(cache.keys)
                cache.canned = list(canned)
                with contextlib.suppress(Exception):
                    asyncio.run(factory())
                result.append({"case": name, "keys": cache.keys[before:]})
    finally:
        access.paid_cache_for, access.ambient_cache = previous
        logging.disable(previous_disable)
    return result


if __name__ == "__main__":
    MagicMock  # noqa: B018 - kept importable for ad-hoc edits
    json.dump(record(), sys.stdout, indent=1, sort_keys=True)

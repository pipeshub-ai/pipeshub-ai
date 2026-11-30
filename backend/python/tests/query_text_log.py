"""Records every distinct Cypher text the Neo4j client sends, when PIPESHUB_QUERY_TEXT_LOG names a file (QA-N1a-26).

The file gets one JSON string per line, each distinct text once. replay_vocabulary.py sends them to a store to measure what
the PipesHub vocabulary costs the parser cache. Off unless the variable is set; nothing in product code knows about it.

Limitations (QA-N1a-50), to read before trusting a count:
- A text's origin is recorded when its FIRST sender in a process sends it. A text a test sends first is "test-only" even if product
  code sends it later in the same process, and is then left out of the production replay. Across processes the files are appended, so a
  later process that sends it from product code adds a second row with ``app`` set (the replay keeps any text with one such row).
  Measured on 2,986 + 687 + 1,887 rows: no overlap, so the effect on the production set is not observed, but it is not excluded.
- "Production" means an application frame was on the stack. A test that calls a provider method with an argument combination
  production never uses still counts, so the production set is an upper bound on what product code sends.
- The replay sends ``EXPLAIN <text>``: it measures what parsing and planning keep on the heap, not what running the statement adds.
- Product senders no suite exercises are not in the log at all; ``text_coverage`` style listings of them are a separate check.
"""

from __future__ import annotations

import functools
import json
import os
import sys


def _origin(skip: int) -> dict[str, object]:
    """Who sent this statement: the application functions on the stack (innermost first, as module.qualname) and the first test
    frame (file::function). It says whether a text can come from production code or only from a test sending Cypher itself."""
    app: list[str] = []
    test = ""
    frame = sys._getframe(skip)
    while frame is not None:
        name, filename = frame.f_globals.get("__name__", ""), frame.f_code.co_filename
        if name.startswith("app.") and not name.endswith(("neo4j_client", "db_query_log")):
            app.append(f"{name}.{frame.f_code.co_qualname}")
        elif not test and "/tests/" in filename:
            test = f"{filename.rsplit('/tests/', 1)[1]}::{frame.f_code.co_name}"
        frame = frame.f_back
    return {"app": app[:6], "test": test}


def install() -> None:
    path = os.environ.get("PIPESHUB_QUERY_TEXT_LOG")
    if not path:
        return
    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

    if getattr(Neo4jClient.execute_query, "_text_log", False):
        return
    seen: set[str] = set()
    original = Neo4jClient.execute_query
    # The query log names the caller as the first frame outside the client's own module, so the wrapper must live in that module's
    # namespace or it would be named as the caller of every statement (tests/integration/graph_db/test_query_log_real_backends.py).
    namespace = {"__name__": original.__module__, "original": original, "seen": seen, "path": path, "json": json, "origin": _origin}
    exec(  # noqa: S102 - a fixed template, no input
        "async def logged(self, query, *args, **kwargs):\n"
        "    if isinstance(query, str) and query not in seen:\n"
        "        seen.add(query)\n"
        "        with open(path, 'a', encoding='utf-8') as out:\n"
        "            out.write(json.dumps(query) + '\\n')\n"
        "        with open(path + '.origins', 'a', encoding='utf-8') as out:\n"
        "            out.write(json.dumps({'text': query, **origin(2)}) + '\\n')\n"
        "    return await original(self, query, *args, **kwargs)\n",
        namespace,
    )
    logged = functools.wraps(original)(namespace["logged"])
    logged._text_log = True  # type: ignore[attr-defined]
    Neo4jClient.execute_query = logged  # type: ignore[method-assign]

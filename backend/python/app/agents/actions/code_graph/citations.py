"""Citations for the code files the code-graph tools show.

`read_code`, `outline` and the searches address files by path, so none of them
handed the answer a Citation ID, and an answer built from code cited nothing.
Each file a tool shows is registered here as a record-level citation through
the same path a knowledge-graph listing uses (`cite_listed_records`): the
citation opens the record and quotes the file path with the line span the tool
showed.

`cite_named_code_records` is the other half: after the answer is written, a
retrieved file the answer names but does not cite gets its marker. It is
text matching against this turn's registered records; it adds no model call and
never cites a file the turn did not retrieve.

Only records a tool already showed can be registered, and every code tool shows
a record only after `RecordAccess` admitted it, so a citation never names a
record the user cannot open.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.listing_citations import cite_listed_records
from app.utils.citations import _extract_record_id_from_url

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

# Private handle a code tool's impl puts on a result (and on each match): the
# record the item came from. The tool wrapper strips it before the model sees it.
RECORD_ID_KEY = "_record_id"
# Run state: the code files this turn's tools showed, Record ID -> {"path", "ref"} (the path it was
# shown at and the Citation ID its citation carries). Kept apart from `tool_records`, whose entry for
# a record a listing shows again is rebuilt.
CODE_FILES_KEY = "code_files_retrieved"

_MAX_SPANS = 6
# A tail of a path names the file only from this many components: `src/index.ts` is in every package.
_MIN_TAIL_PARTS = 3


def _span(item: Mapping[str, Any]) -> str | None:
    """The line span an item (a result, a symbol or a match) shows, or None."""
    start, end = item.get("start_line"), item.get("end_line")
    if isinstance(start, int):
        return f"{start}-{end}" if isinstance(end, int) and end != start else str(start)
    if isinstance(item.get("line"), int):
        return str(item["line"])
    if isinstance(item.get("lines"), str) and item["lines"]:
        return item["lines"]
    blocks = item.get("blocks")
    if isinstance(blocks, list) and blocks:
        starts = [b["start_line"] for b in blocks if isinstance(b, dict) and isinstance(b.get("start_line"), int)]
        ends = [b["end_line"] for b in blocks if isinstance(b, dict) and isinstance(b.get("end_line"), int)]
        if starts and ends:
            return f"{min(starts)}-{max(ends)}"
    return None


def _items(result: dict[str, Any]) -> list[dict[str, Any]]:
    out = [result] if RECORD_ID_KEY in result else []
    out += [m for m in result.get("matches") or [] if isinstance(m, dict) and RECORD_ID_KEY in m]
    return out


async def cite_code_results(
    state: Any,  # noqa: ANN401 - ChatState
    graph_provider: Any,  # noqa: ANN401
    org_id: str,
    result: Any,  # noqa: ANN401
) -> None:
    """Register the files in a code tool's *result* as citable records.

    Sets ``citation_id`` on the result and on each match whose file was
    registered, and strips the private record handle either way. A failure
    leaves the result as it was: the answer stands without a citation.
    """
    if not isinstance(result, dict):
        return
    items = _items(result)
    try:
        facts: dict[str, str] = {}
        paths: dict[str, str] = {}
        spans: dict[str, list[str]] = {}
        for item in items:
            rid, path = item[RECORD_ID_KEY], item.get("file_path")
            if not rid or not path or "error" in item:
                continue
            paths[rid] = path
            if (span := _span(item)) and span not in spans.setdefault(rid, []) and len(spans[rid]) < _MAX_SPANS:
                spans[rid].append(span)
        for rid, path in paths.items():
            lines = ", ".join(spans.get(rid, []))
            facts[rid] = f"{path} lines {lines}" if lines else path
        refs = await cite_listed_records(state, graph_provider, org_id, facts) if facts else {}
        retrieved = state.get(CODE_FILES_KEY)
        if not isinstance(retrieved, dict):
            retrieved = state[CODE_FILES_KEY] = {}
        for rid, ref in refs.items():
            retrieved[rid] = {"path": paths[rid], "ref": ref}
        for item in items:
            if ref := refs.get(item[RECORD_ID_KEY]):
                item["citation_id"] = ref
    except Exception:
        logger.warning("Could not register code files as citable records", exc_info=True)
    finally:
        for item in items:
            item.pop(RECORD_ID_KEY, None)


_PATH_TOKEN = re.compile(r"[\w.+\-]+(?:/[\w.+\-]+)*")
# Every way an answer written before normalization can hold a Citation ID: `[x](ref1)`, `[ref1]`, bare
# `ref1`, `https://ref1.xyz`.
_REF_TOKEN = re.compile(r"(?:(?<![\w/.\-])|(?<=://))ref(\d+)(?:\.xyz)?(?![\w\-])")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")


def _code_lines(text: str) -> list[tuple[str, bool]]:
    """``(line, is_code)`` for each line: fenced blocks (``` and ~~~) and indented code blocks."""
    out: list[tuple[str, bool]] = []
    fence: tuple[str, int] | None = None
    prev_blank, prev_indented = True, False
    for line in text.split("\n"):
        if fence:
            m = _FENCE.match(line)
            if m and m[1][0] == fence[0] and len(m[1]) >= fence[1] and not m[2].strip():
                fence = None
            out.append((line, True))
            continue
        if m := _FENCE.match(line):
            fence = (m[1][0], len(m[1]))
            out.append((line, True))
            continue
        indented = line.startswith(("    ", "\t")) and bool(line.strip()) and not _LIST_ITEM.match(line)
        code = indented and (prev_blank or prev_indented)
        out.append((line, code))
        prev_blank, prev_indented = not line.strip(), code
    return out


def _lookup(files: Mapping[str, Mapping[str, str]]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """``(full path -> record ids, tail -> record ids)``; a tail that more than one path ends in is dropped."""
    full: dict[str, list[str]] = {}
    for rid, info in files.items():
        full.setdefault(info["path"].replace("\\", "/").strip("/"), []).append(rid)
    tails: dict[str, set[str]] = {}
    for path in full:
        parts = path.split("/")
        for i in range(1, len(parts) - _MIN_TAIL_PARTS + 1):
            tails.setdefault("/".join(parts[i:]), set()).add(path)
    return full, {t: full[next(iter(paths))] for t, paths in tails.items() if len(paths) == 1 and t not in full}


def _named_in(line: str, full: Mapping[str, list[str]], tails: Mapping[str, list[str]]) -> list[str]:
    """Record ids of the files *line* names, each once, in order."""
    found: list[str] = []
    for token in _PATH_TOKEN.findall(line.replace("\\", "/")):
        name = token.removeprefix("./").rstrip(".-")
        for rid in full.get(name) or tails.get(name) or ():
            if rid not in found:
                found.append(rid)
    return found


def _with_markers(line: str, refs: list[str]) -> str:
    markers = "".join(f" [source]({ref})" for ref in refs)
    stripped = line.rstrip()
    if stripped.startswith("|") and stripped.endswith("|") and len(stripped) > 1:
        # A table row: the marker belongs in a cell, or it renders as nothing or as an extra column.
        return f"{stripped[:-1].rstrip()}{markers} |"
    # Two trailing spaces are a hard line break: the marker goes before them.
    hard_break = "  " if line.endswith("  ") else ""
    return f"{stripped}{markers}{hard_break}"


def cite_named_code_records(
    answer: str,
    files: Mapping[str, Mapping[str, str]] | None,
    ref_to_url: Mapping[str, str] | None,
    records: list[dict[str, Any]] | None = None,
) -> str:
    """Cite, in *answer*, each code file this turn retrieved that it names and does not cite.

    *files* is the run's ``CODE_FILES_KEY``: Record ID -> {"path", "ref"}. The marker,
    ``[source](refN)``, goes at the end of the first line that names the file (inside the cell, in a
    table row), outside code blocks. A file is named by its full path, or by a tail of three or more
    components that no other retrieved file ends in; a bare file name or a shorter tail, which two files
    can share, names nothing. ``\\`` counts as ``/``. With *records* (``tool_records``), a file counts
    only while its record is still there. Only files the code tools registered are candidates, so nothing
    the turn did not retrieve is ever cited. One pass over the text; cost grows with its length.
    """
    if not answer or not files:
        return answer
    if records is not None:
        held = {r.get("id") for r in records if isinstance(r, dict)}
        files = {rid: info for rid, info in files.items() if rid in held}
    cited_refs = {f"ref{n}" for n in _REF_TOKEN.findall(answer)}
    cited_records = {
        rid for ref in cited_refs if (url := (ref_to_url or {}).get(ref)) and (rid := _extract_record_id_from_url(url))
    }
    pending = {
        rid: info for rid, info in files.items()
        if rid not in cited_records and info["ref"] not in cited_refs
    }
    if not pending:
        return answer
    full, tails = _lookup(pending)
    done: set[str] = set()
    out = []
    for line, is_code in _code_lines(answer):
        if is_code or not line.strip():
            out.append(line)
            continue
        fresh = [rid for rid in _named_in(line, full, tails) if rid not in done]
        done.update(fresh)
        out.append(_with_markers(line, [pending[rid]["ref"] for rid in fresh]) if fresh else line)
    return "\n".join(out)

"""impact_of_diff: what a patch changes, and what that breaks.

A unified diff names lines; the graph names symbols. Each changed line on the old side -- the indexed commit -- is
mapped to the innermost symbol around it, and each changed symbol is walked with ``impact``. The results merge by
file, so one call answers "what does this PR break" without a walk per symbol from the agent.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.agents.agent_loop.public_error import public_error
from app.modules.parsers.code_parser.models import FILLER_KINDS

from .diff_parse import FileDiff, parse_unified_diff
from .neighbours import DEFAULT_IMPACT_DEPTH, impact_impl
from .ops import (
    _BLOCKS,
    AmbiguousRepoError,
    RecordAccess,
    _choose_records,
    _records_for_path,
    _unwrap,
    coverage_for,
)
from .results import touched

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    Walk = Callable[..., Awaitable[dict[str, Any]]]

__all__ = ["impact_of_diff_impl"]

# Changed symbols walked per call; the rest are counted. Each is one impact walk.
_MAX_SYMBOLS = 25
# Direct callers checked for a test that reaches them; each check is one more walk.
_MAX_UNTESTED_CHECKS = 10
_WALKS_AT_ONCE = 4
# Filler a change can sit in without changing what depends on the file: its imports, comments and header.
_NOT_READ_BY_DEPENDENTS = FILLER_KINDS - {"statements"}

_NOTE = ("Changed lines are matched against the indexed commit; when the patch's base is "
         "another commit, line numbers can drift onto a neighbouring symbol.")


async def impact_of_diff_impl(
    *,
    graph_provider: IGraphDBProvider,
    connector_id: str,
    org_id: str,
    user_id: str,
    patch: str,
    depth: int = DEFAULT_IMPACT_DEPTH,
    include_tests: bool = False,
    repo: str | None = None,
) -> dict[str, Any]:
    """The symbols *patch* changes, the files and tests their change reaches, and the direct callers no test reaches.

    ``changed`` holds one row per changed symbol (innermost around each changed line), or ``whole_file`` for a
    changed file whose changes fall outside every symbol. A file the graph does not hold -- or the caller cannot
    read; the two read the same -- is listed in ``not_indexed``; a new file in ``added_files``.
    """
    files = parse_unified_diff(patch or "")
    if not files:
        return public_error("No file changes found: pass a unified diff (`git diff` output), with ---/+++ headers.")
    access = RecordAccess(graph_provider, org_id, user_id)
    changed: list[dict[str, Any]] = []
    blocks_seen: list[dict[str, Any]] = []
    not_indexed: list[str] = []
    mode_only: list[str] = []
    for diff in files:
        if diff.old_path is None:
            continue
        if diff.status == "modified" and not diff.hunks and not diff.binary:
            mode_only.append(diff.old_path)  # a chmod: no line changed, so no symbol did
            continue
        found = await _file_blocks(graph_provider, org_id, connector_id, diff.old_path, repo, access)
        if found is None:
            not_indexed.append(diff.old_path)
            continue
        path, blocks = found
        blocks_seen += blocks
        changed += _changed_symbols(diff, path, blocks)
    walked, omitted = changed[:_MAX_SYMBOLS], len(changed) - _MAX_SYMBOLS

    gate = asyncio.Semaphore(_WALKS_AT_ONCE)

    async def walk(row: dict[str, Any], scope: str | None = None, **kwargs: object) -> dict[str, Any]:
        async with gate:
            return await impact_impl(graph_provider=graph_provider, connector_id=connector_id, org_id=org_id,
                                     user_id=user_id, file_path=row["file_path"],
                                     qualified_name=row.get("qualified_name"), repo=repo or scope, **kwargs)

    walks = await asyncio.gather(*(walk(r, depth=depth, include_tests=include_tests) for r in walked))
    untested, unchecked, failed_direct = await _untested_callers(walked, walk)
    out: dict[str, Any] = {
        "changed": walked,
        "added_files": [d.path for d in files if d.old_path is None],
        "not_indexed": not_indexed,
        **({"mode_only": mode_only} if mode_only else {}),
        "impacted_files": _merge(w.get("impacted_files") for w in walks),
        "impacted_tests": _merge(w.get("impacted_tests") for w in walks),
        "untested_callers": untested,
        "note": _NOTE,
    }
    # Each walk names the gaps of its own files' languages: one check over all of them says them for the diff.
    gaps = [w.get("coverage") or {} for w in walks]
    if gap := coverage_for({"language": lang} for g in gaps
                           for lang in (*g.get("languages", ()), *g.get("no_heritage_edges", ()))):
        out["coverage"] = gap
    # Every walk is asked the same depth, so one walk's cap is every walk's.
    if capped := next((w["depth_capped"] for w in walks if w.get("depth_capped")), None):
        out["depth_capped"] = capped
    # A walk can fail (the symbol was re-indexed away since its blocks were read): name it, never drop it.
    failed = list({(f["file_path"], f["qualified_name"]): f
                   for f in [*_failures(walked, walks), *failed_direct]}.values())
    if failed:
        out.update(failed_walks=failed, truncated=True)
    if unchecked:
        out.update(untested_unchecked=unchecked, truncated=True)
    if omitted > 0:
        out.update(changed_omitted=omitted, truncated=True)
    cut = [r for r, w in zip(walked, walks) if w.get("next")]
    if any(w.get("truncated") for w in walks):
        out["truncated"] = True
    if cut:
        # A walk past impact's row cap: name the symbols whose impact lists the rest, page by page.
        out["next"] = "impact lists the rest of what reaches " + ", ".join(
            f"{r.get('qualified_name') or 'the whole file'} in {r['file_path']}" for r in cut
        ) + " (follow its `next`)."
    return touched(out, blocks_seen)


async def _file_blocks(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, file_path: str, repo: str | None,
    access: RecordAccess,
) -> tuple[str, list[dict[str, Any]]] | None:
    """The indexed path and its blocks (symbols and the filler between them), or None when no readable file in this
    connector has the path."""
    async def choose(keys: list[str]) -> list[str]:
        return await _choose_records(graph_provider, org_id, keys, connector_id, file_path=file_path, repo=repo,
                                     access=access)

    record_ids, path = await _records_for_path(graph_provider, org_id, file_path, choose=choose, connector_id=connector_id, repo=repo)
    if not record_ids:
        return None
    rows = await graph_provider.get_nodes_by_field_in(
        collection=_BLOCKS, field_name="recordId", field_values=record_ids, raise_on_error=True,
        return_fields=["qualifiedName", "kind", "startLine", "endLine", "recordGroupId"],
    ) or []
    # The records are already this org's, this connector's and readable (`_choose_records`), so are their blocks:
    # valid while record ids are globally unique.
    blocks = [b for b in (_unwrap(r) for r in rows)
              if b.get("qualifiedName")
              and isinstance(b.get("startLine"), int) and isinstance(b.get("endLine"), int)]
    return path, blocks


def _changed_symbols(diff: FileDiff, path: str, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The innermost symbol around each removed line and each insertion point, in line order, and the whole file
    when a change is module-level code (or nothing else changed).

    An insertion after line A is inside a block that spans A, its last line included: an append to a Python
    function lands after its last line, and nothing in the diff says whether it stayed inside."""
    def innermost(line: int) -> dict[str, Any] | None:
        # Spans tile a file byte for byte, so a member ends on the next member's first line: of the blocks
        # holding a line, the one that starts latest is the innermost and owns that shared line.
        around = [b for b in blocks if b["startLine"] <= line <= b["endLine"]]
        return max(around, key=lambda b: (b["startLine"], -(b["endLine"] - b["startLine"])), default=None)

    hits: dict[str, dict[str, Any]] = {}
    module_level = False
    for line in sorted({*diff.removed, *diff.inserted_after}):
        block = innermost(line)
        kind = (block or {}).get("kind")
        if block is not None and kind not in FILLER_KINDS:
            hits.setdefault(block["qualifiedName"], block)
        elif kind not in _NOT_READ_BY_DEPENDENTS:
            module_level = True  # a module-level constant or statement: whatever uses the file can read it
    rows = [{"file_path": path, "qualified_name": b["qualifiedName"], "kind": b.get("kind"),
             "lines": f"{b['startLine']}-{b['endLine']}"}
            for b in sorted(hits.values(), key=lambda b: b["startLine"])]
    if module_level or not rows:
        rows.append({"file_path": path, "whole_file": True})
    return rows


def _merge(groups: Iterable[list[dict[str, Any]] | None]) -> list[dict[str, Any]]:
    """Per-symbol ``impacted_files`` lists as one: a file reached from two changes is listed once, at its nearest."""
    by_file: dict[str, dict[str, Any]] = {}
    for rows in groups:
        for row in rows or ():
            entry = by_file.setdefault(row["file_path"], {**row, "symbols": []})
            entry["nearest_hop"] = min(entry["nearest_hop"], row["nearest_hop"])
            entry["symbols"] += [s for s in row.get("symbols", ()) if s not in entry["symbols"]]
            if row.get("built_on"):
                entry["built_on"] = list(dict.fromkeys([*entry.get("built_on", ()), *row["built_on"]]))
            for why in ("via_override", "via_binding", "binding"):   # per-symbol reasons, from every change
                if row.get(why):
                    entry[why] = {**row[why], **entry.get(why, {})}
    return sorted(by_file.values(), key=lambda f: (f["nearest_hop"], f["file_path"]))


def _failures(rows: list[dict[str, Any]], walks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The walks that failed, named by the symbol they started from."""
    return [{"file_path": r["file_path"], "qualified_name": r.get("qualified_name"), "error": w["error"]}
            for r, w in zip(rows, walks) if w.get("error")]


async def _untested_callers(
    changed: list[dict[str, Any]], walk: Walk,
) -> tuple[list[dict[str, str]], int, list[dict[str, Any]]]:
    """Direct callers of a changed symbol that no test reaches within two hops (the change's unguarded edges), how
    many callers were not checked (past the cap, or their check failed or was cut before it found a test), and the caller lookups that failed (their
    callers are unknown)."""
    symbols = [r for r in changed if r.get("qualified_name")]
    direct = await asyncio.gather(*(walk(r, depth=1, include_tests=False, edge_types=["CALLS"]) for r in symbols))
    # Keyed by the walk's repo too: two repos can hold one path, and each caller is checked in its own repo.
    callers = list(dict.fromkeys((f["file_path"], s, w.get("repo"))
                                 for w in direct for f in w.get("impacted_files") or () for s in f.get("symbols", ())))
    # A walk whose callers span repos names none (None), so a caller it shares with a one-repo walk comes twice:
    # that copy goes last, past the distinct callers, and is dropped below unless its check fails (ambiguous).
    known = {(p, q) for p, q, r in callers if r}
    again = [r is None and (p, q) in known for p, q, r in callers]
    callers = [c for c, a in zip(callers, again) if not a] + [c for c, a in zip(callers, again) if a]
    checked = callers[:_MAX_UNTESTED_CHECKS]
    several = len({r for *_, r in callers}) > 1  # one repo is the call's: said once, not per row

    async def check(p: str, q: str, r: str | None) -> dict[str, Any]:
        try:
            return await walk({"file_path": p, "qualified_name": q}, r, depth=2, include_tests=False)
        except AmbiguousRepoError:  # a repo name two repos match: unknown, not a failed call
            return {"error": "ambiguous repo"}

    reached = await asyncio.gather(*(check(*c) for c in checked))
    # A failed check, or a cut one that found no test, proves nothing either way: unchecked, not untested.
    unknown = [bool(w.get("error") or (w.get("truncated") and not w.get("impacted_tests"))) for w in reached]
    # A repeat resolved without ambiguity is the known caller again: not listed nor counted twice.
    repeat = [r is None and (p, q) in known and not w.get("error") for (p, q, r), w in zip(checked, reached)]
    unknown = [u and not d for u, d in zip(unknown, repeat)]
    untested = [{"file_path": p, "qualified_name": q, **({"repo": r} if several and r else {})}
                for (p, q, r), w, u, d in zip(checked, reached, unknown, repeat)
                if not u and not d and not w.get("impacted_tests")]
    # A repeat past the cap was never checked, so nothing shows it is the known caller: unchecked like the rest.
    past_cap = len(callers) - len(checked)
    return untested, past_cap + sum(unknown), _failures(symbols, direct)

"""Merging the answers of one search that ran once per chunk of a long id list (``VectorNarrowing.chunks``).

Each chunk is an ordinary search under the same permission filter with one more condition (the chunk's ids), so every hit of every chunk was decided by the
access check on its own. Here the answers are put together: the hits of all chunks ranked by score, the best ``limit`` kept, each record once, the flags
joined. A chunk that failed (any status other than success or "nothing found") is returned as it is: a failure is never merged away.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.exceptions.fastapi_responses import Status

if TYPE_CHECKING:
    from collections.abc import Sequence

_FLAGS = ("searchIncomplete", "searchDegraded", "narrowingIncomplete")
_NOTHING_FOUND = frozenset({Status.EMPTY_RESPONSE.value, Status.ACCESSIBLE_RECORDS_NOT_FOUND.value})


def _is_success(response: Any) -> bool:  # noqa: ANN401
    return isinstance(response, dict) and response.get("status") == Status.SUCCESS.value


def _is_nothing_found(response: Any) -> bool:  # noqa: ANN401
    return isinstance(response, dict) and response.get("status") in _NOTHING_FOUND


def _dedupe_notices(notices: Sequence[Any]) -> list[Any]:
    """Deduplicate string or dict access notices while preserving order."""
    deduped: list[Any] = []
    for notice in notices:
        if notice not in deduped:
            deduped.append(notice)
    return deduped


def _point(hit: dict[str, Any]) -> Any:  # noqa: ANN401
    meta = hit.get("metadata") or {}
    return meta.get("point_id") or (meta.get("virtualRecordId"), hit.get("content"))


def _merged_narrowing_reason(responses: Sequence[dict[str, Any]], *, incomplete: bool = False) -> str | None:
    """Return 'cutoff' if any chunk was cut short, else 'coarser' if any carried coarser narrowing."""
    if incomplete or any(r.get("narrowingIncompleteReason") == "cutoff" for r in responses):
        return "cutoff"
    return next((r["narrowingIncompleteReason"] for r in responses if r.get("narrowingIncompleteReason")), None)


def merge_chunk_responses(responses: Sequence[dict[str, Any]], limit: int, *, incomplete: bool = False) -> dict[str, Any]:
    """One answer from the answers of the chunks, in chunk order. ``incomplete``: some chunks were not run (the time ran out)."""
    for response in responses:
        if not _is_success(response) and not _is_nothing_found(response):
            return response
    wins = [r for r in responses if _is_success(r)]
    if not wins:
        out = dict(responses[0])
        for flag in _FLAGS:
            if not out.get(flag) and (value := next((r[flag] for r in responses if r.get(flag)), None)):
                out[flag] = value
        if incomplete:
            out["narrowingIncomplete"] = True
        if reason := _merged_narrowing_reason(responses, incomplete=incomplete):
            out["narrowingIncompleteReason"] = reason
        return out
    seen: set[Any] = set()
    hits: list[dict[str, Any]] = []
    for response in wins:
        for hit in response.get("searchResults") or []:
            key = _point(hit) if isinstance(hit, dict) else id(hit)
            if key not in seen:
                seen.add(key)
                hits.append(hit)
    hits.sort(key=lambda hit: -((hit.get("score") if isinstance(hit, dict) else 0.0) or 0.0))     # stable: ties keep the chunk order
    hits = hits[: max(int(limit), 0)]
    kept = {(h.get("metadata") or {}).get("recordId") for h in hits if isinstance(h, dict)}
    records: dict[Any, dict[str, Any]] = {}
    for response in wins:
        for record in response.get("records") or []:
            records.setdefault(record.get("_key"), record)
    first: dict[Any, int] = {}
    for hit in hits:
        first.setdefault((hit.get("metadata") or {}).get("recordId"), len(first))
    ordered = sorted((r for k, r in records.items() if k in kept), key=lambda r: (first.get(r.get("_key"), len(first)), str(r.get("_key"))))
    out = dict(wins[0])
    out["searchResults"] = hits
    out["records"] = ordered
    out["virtual_to_record_map"] = {k: v for r in wins for k, v in (r.get("virtual_to_record_map") or {}).items()}
    omitted: dict[Any, int] = {}
    for response in wins:
        for rid, n in (response.get("omittedPassages") or {}).items():
            omitted[rid] = omitted.get(rid, 0) + int(n)
    if omitted:
        out["omittedPassages"] = omitted
    for flag in _FLAGS:
        value = next((r[flag] for r in responses if r.get(flag)), None)     # every accepted answer, an empty chunk's too: its flag says what it could not search
        if value:
            out[flag] = value
    if incomplete:
        out["narrowingIncomplete"] = True
    if reason := _merged_narrowing_reason(responses, incomplete=incomplete):
        out["narrowingIncompleteReason"] = reason
    notices = [n for r in wins for n in (r.get("accessNotices") or [])]
    if notices:
        out["accessNotices"] = _dedupe_notices(notices)
    return out


def candidate_virtual_ids(responses: Sequence[dict[str, Any]], cap: int) -> list[str] | None:
    """The records the chunks found, best score first, each once, at most ``cap`` of them (the best): the candidates of the one search that fuses them (``None`` when there are none).

    Each chunk's search ranked its own hits, and a rank-fused score (the default fusion) is a function of the rank inside ONE query, so scores of different chunks do not
    compare. The candidates are searched together once, the dense and the sparse ranks are fused over all of them in that one query, and the answer is the one-query
    answer whenever the global top hits are among the candidates (always when each chunk's answer holds every record of the chunk; for a pure dense score always)."""
    hits = [h for r in responses if _is_success(r) for h in (r.get("searchResults") or []) if isinstance(h, dict)]
    hits.sort(key=lambda h: -(h.get("score") or 0.0))
    ids = list(dict.fromkeys(v for h in hits if isinstance(v := (h.get("metadata") or {}).get("virtualRecordId"), str) and v))
    return ids[: max(int(cap), 1)] if ids else None


def join_flags(final: dict[str, Any], earlier: dict[str, Any]) -> dict[str, Any]:
    """``final`` (the fusing search) with the flags and notices the earlier merged answer carried."""
    out = dict(final)
    for flag in _FLAGS:
        if earlier.get(flag) and not out.get(flag):
            out[flag] = earlier[flag]
    if reason := _merged_narrowing_reason((out, earlier)):
        out["narrowingIncompleteReason"] = reason
    notices = [*(out.get("accessNotices") or []), *(earlier.get("accessNotices") or [])]
    if notices:
        out["accessNotices"] = _dedupe_notices(notices)
    return out

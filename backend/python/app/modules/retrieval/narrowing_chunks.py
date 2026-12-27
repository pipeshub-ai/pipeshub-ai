"""Merging the answers of one search that ran once per chunk of a long id list (``VectorNarrowing.chunks``).

Each chunk is an ordinary search under the same permission filter with one more condition (the chunk's ids), so every hit of every chunk was decided by the
access check on its own. Here the answers are put together: the hits of all chunks ranked by score, the best ``limit`` kept, each record once, the flags
joined. A chunk that failed (any status other than success or "nothing found") is returned as it is: a failure is never merged away. The one
exception is a chunk storage could read none of the matches of (``storage_unavailable``): it is merged as a chunk with no passages that
carries its incomplete flags, so the readable chunks still answer; when no chunk has a readable record, the merged answer is that outage.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from app.exceptions.fastapi_responses import Status
from app.modules.retrieval import degraded_notice
from app.modules.retrieval.degraded_notice import (
    STORAGE_INCOMPLETE_FLAG,
    STORAGE_INCOMPLETE_MESSAGE,
    STORAGE_OUTAGE_MESSAGE,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_FLAGS = ("searchIncomplete", "searchDegraded", "narrowingIncomplete", STORAGE_INCOMPLETE_FLAG)
# ``sparseOnly``: one part ranked by its words alone, so the merged ranking is never read as one by meaning. It says how an order was
# made, so it goes with that order only: ``join_flags`` keeps the flag of the answer it returns, not of the one it replaces.
_MERGED_FLAGS = (*_FLAGS, "sparseOnly")
_NOTHING_FOUND = frozenset({Status.EMPTY_RESPONSE.value, Status.ACCESSIBLE_RECORDS_NOT_FOUND.value})


def _is_success(response: Any) -> bool:  # noqa: ANN401
    return isinstance(response, dict) and response.get("status") == Status.SUCCESS.value


def _is_nothing_found(response: Any) -> bool:  # noqa: ANN401
    return isinstance(response, dict) and response.get("status") in _NOTHING_FOUND


def is_storage_outage(response: Any) -> bool:  # noqa: ANN401
    return isinstance(response, dict) and response.get("status") == Status.STORAGE_UNAVAILABLE.value


def lost_to_storage(response: Any) -> bool:  # noqa: ANN401
    """Storage could not read some or all of this answer's matches: its structured flag (or an outage status), never its
    wording. Only one ``searchIncomplete`` survives a merge and messages are rewritten, so the words prove nothing."""
    return isinstance(response, dict) and (is_storage_outage(response) or response.get(STORAGE_INCOMPLETE_FLAG) is True)


def storage_outage(out: dict[str, Any]) -> dict[str, Any]:
    """``out`` with no readable record left after storage lost some of it: an outage (503), never an empty 200 that reads as
    "no documents match". The other flags it carried stay."""
    return {
        **out, "searchResults": [], "records": [], "status": Status.STORAGE_UNAVAILABLE.value, "status_code": 503,
        "message": STORAGE_OUTAGE_MESSAGE, "searchIncomplete": out.get("searchIncomplete") or STORAGE_INCOMPLETE_MESSAGE,
        "searchDegraded": True, STORAGE_INCOMPLETE_FLAG: True,
    }


def said_incomplete(out: dict[str, Any]) -> dict[str, Any]:
    """``out`` lost passages to storage: its message says the results are incomplete, never "nothing found" or "retrieved"."""
    out[STORAGE_INCOMPLETE_FLAG] = True
    message = out.get("message") or ""
    if out.get("status") == Status.SUCCESS.value:
        out["message"] = STORAGE_INCOMPLETE_MESSAGE
    elif not message.startswith(STORAGE_INCOMPLETE_MESSAGE):
        out["message"] = f"{STORAGE_INCOMPLETE_MESSAGE} {message}".strip()
    return out


def _point(hit: dict[str, Any]) -> Any:  # noqa: ANN401
    meta = hit.get("metadata") or {}
    return meta.get("point_id") or (meta.get("virtualRecordId"), hit.get("content"))


def merge_chunk_responses(responses: Sequence[dict[str, Any]], limit: int, *, incomplete: bool = False) -> dict[str, Any]:
    """One answer from the answers of the chunks, in chunk order. ``incomplete``: some chunks were not run (the time ran out)."""
    if responses and all(is_storage_outage(r) for r in responses):
        return responses[0]
    for response in responses:
        if not _is_success(response) and not _is_nothing_found(response) and not is_storage_outage(response):
            return response
    # Storage could not read some matches in a chunk (all of them, or some beside readable ones).
    outage = any(lost_to_storage(r) for r in responses)
    wins = [r for r in responses if _is_success(r)]
    if not wins:
        out = dict(next(r for r in responses if not is_storage_outage(r)))
        for flag in _MERGED_FLAGS:
            if not out.get(flag) and (value := next((r[flag] for r in responses if r.get(flag)), None)):
                out[flag] = value
        if incomplete:
            out["narrowingIncomplete"] = True
        # No chunk has a readable record: with storage lost anywhere, that is an outage, not "nothing found".
        return storage_outage(out) if outage else out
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
    for flag in _MERGED_FLAGS:
        value = next((r[flag] for r in responses if r.get(flag)), None)     # every accepted answer, an empty chunk's too: its flag says what it could not search
        if value:
            out[flag] = value
    if incomplete:
        out["narrowingIncomplete"] = True
    notices = [n for r in wins for n in (r.get("accessNotices") or [])]
    if notices:
        out["accessNotices"] = list(dict.fromkeys(n if isinstance(n, str) else repr(n) for n in notices)) if all(isinstance(n, str) for n in notices) else notices
    return said_incomplete(out) if outage else out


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
    """``final`` (the fusing search) with the flags and notices the earlier merged answer carried. When either lost matches to
    storage, the message says so too: the fusing search reads only the records the readable chunks found, so it cannot win back
    what storage could not read."""
    out = dict(final)
    for flag in _FLAGS:
        if earlier.get(flag) and not out.get(flag):
            out[flag] = earlier[flag]
    notices = [*(out.get("accessNotices") or []), *(earlier.get("accessNotices") or [])]
    if notices:
        out["accessNotices"] = [n for i, n in enumerate(notices) if n not in notices[:i]]
    if lost_to_storage(final) or lost_to_storage(earlier):
        return said_incomplete(out)
    return out


#: What an answer says when one of its two searches (the reader's own access, what is published beside it) failed.
PUBLISHED_SEARCH_INCOMPLETE = "Some sources could not be searched, so these results may be incomplete."


def found_records(answer: dict[str, Any]) -> dict[str, str]:
    """The records an answer's passages come from, virtual record id -> record id."""
    metas = [hit.get("metadata") or {} for hit in answer.get("searchResults") or [] if isinstance(hit, dict)]
    return {m["virtualRecordId"]: m["recordId"] for m in metas if m.get("virtualRecordId") and m.get("recordId")}


def _beside_a_failed(answer: dict[str, Any], failed: dict[str, Any] | None) -> dict[str, Any]:
    """``answer``, said to be incomplete: the other search (None: it raised) failed. Noted for the turn's final answer too."""
    degraded_notice.note("published_search")
    if is_storage_outage(failed):
        return join_flags(answer, failed)
    return {**answer, "searchIncomplete": answer.get("searchIncomplete") or PUBLISHED_SEARCH_INCOMPLETE, "searchDegraded": True}


def is_refusal(answer: dict[str, Any]) -> bool:
    """The request itself was refused (too many records for an exact scan, a filter too broad): not an outage, so nothing
    else found may stand in for it."""
    return bool(answer.get("exactRefused")) or answer.get("status") == Status.INVALID_FILTER.value


def _sections(answer: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """The passages of an answer in its order, those of one matched section (a table, a thread) together."""
    sections: dict[Any, list[dict[str, Any]]] = {}
    for hit in answer.get("searchResults") or []:
        meta, group = hit.get("metadata") or {}, hit.get("block_group_index")
        sections.setdefault(id(hit) if group is None else (meta.get("virtualRecordId"), group), []).append(hit)
    return list(sections.values())


def _matches(section: list[dict[str, Any]]) -> int:
    """How many places of the limit a section takes: its matched passages, not the neighbours it brought along."""
    return max(1, sum(hit.get("distanceFromMatch") == 0 for hit in section))


def _placed(own: dict[str, Any], joint: dict[str, Any], published: set[str], limit: int) -> dict[str, Any]:
    """``own`` with the ``published`` passages of ``joint`` at the places ``joint`` ranks them. The own passages keep their
    order and fill the other places; the limit cuts the last of them. ``joint`` never reorders them: it ranks them among
    fewer passages than their own search did. A placed section's score lies between those of the own sections around it,
    as later steps sort by score and the two searches' scores do not compare."""
    rest, page, used, place = iter(_sections(own)), [], 0, 0

    def fill(until: int) -> None:
        nonlocal used
        while used < until and (section := next(rest, None)) is not None:
            page.append((section, section[0].get("score") or 0.0))
            used += _matches(section)

    for section in _sections(joint):
        if (section[0].get("metadata") or {}).get("virtualRecordId") in published:
            fill(place)
            page.append((section, None))
            used += _matches(section)
        place += _matches(section)
    fill(limit)
    hits: list[dict[str, Any]] = []
    for at, (section, score) in enumerate(page):
        above = next((s for _, s in reversed(page[:at]) if s is not None), None)
        below = next((s for _, s in page[at + 1:] if s is not None), None)
        if score is None and (above is not None or below is not None):
            between = math.nextafter(below, math.inf) if above is None else math.nextafter(above, -math.inf) if below is None else (above + below) / 2
            hits.extend({**hit, "score": between} for hit in section)
        else:
            hits.extend(section)
    order = list(dict.fromkeys((hit.get("metadata") or {}).get("recordId") for hit in hits))
    records = {r.get("_key"): r for r in [*(joint.get("records") or []), *(own.get("records") or [])]}
    out = {**own, "searchResults": hits, "records": [records[key] for key in order if key in records],
           "virtual_to_record_map": {**(joint.get("virtual_to_record_map") or {}), **(own.get("virtual_to_record_map") or {})}}
    omitted = {**(joint.get("omittedPassages") or {}), **(own.get("omittedPassages") or {})}
    if omitted:
        out["omittedPassages"] = {key: n for key, n in omitted.items() if key in order}
    if joint.get("sparseOnly"):
        out["sparseOnly"] = joint["sparseOnly"]  # its places come from the words alone, so the order is not one by meaning
    return out


def join_published(own: dict[str, Any], joint: dict[str, Any] | None, limit: int) -> dict[str, Any]:
    """The answer to a reader's search from ``own``, over their own access, and ``joint``, over the records ``own`` found
    and what is published to them (None: it raised): ``own`` with the published passages ``joint`` found placed in it
    (``_placed``). When one of them failed, the other's passages stand and the answer says it may be incomplete; with
    none, the failure is the answer."""
    own_failed = not (_is_success(own) or _is_nothing_found(own))
    if not (_is_success(joint) or _is_nothing_found(joint)):
        return _beside_a_failed(own, joint) if joint is None or _is_success(own) else own if own_failed else joint
    published = found_records(joint).keys() - found_records(own).keys()
    if not published:
        # Its notices are those of a search that found nothing; its flags say what it could not search.
        return own if own_failed else join_flags(own, {k: v for k, v in joint.items() if k != "accessNotices"})
    if own_failed:
        return _beside_a_failed(joint, own)
    return join_flags(_placed(own, joint, published, limit), joint) if _is_success(own) else join_flags(joint, own)

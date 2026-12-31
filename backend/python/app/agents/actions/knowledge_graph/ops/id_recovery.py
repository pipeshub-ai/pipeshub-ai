"""What to tell the model when a record id it passed does not resolve.

Models mistype UUIDs: the first groups come out right and the rest is
invented. A bare "not available" leaves them nowhere to go, so the reply also
lists the records this conversation already returned and names the closest
one when the match is clear.

Built only from `known_record_names` (see `remember_record_ids`), which holds
ids that permission-checked tools already showed this model; the caller passes
those the person can still read. The ids asked for are never part of that
check, so the reply cannot differ between an id that does not exist and one
this person may not read.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import TYPE_CHECKING, Any

from app.utils.error_class import log_failure
from harness_core.deadline import extra_s

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.agents.qna.chat_state import ChatState
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

MAX_LISTED_RECORDS = 20
# The latest records, and the latest other nodes, whose access is read again before navigate lists some of them.
_NODES_CHECKED = 200
# The most navigate waits for that check: its reply stands without the list.
_NODES_SECONDS = 2.0
_MIN_SHARED_PREFIX = 8
_MAX_EDITS = 2
# Below this an id is a short label like "R3", where two edits reach almost any other label.
_MIN_COMPARABLE_LENGTH = 16
_MAX_NAME_CHARS = 80


def _bounded_edits(a: str, b: str, limit: int) -> int:
    """Levenshtein distance, or `limit + 1` once it is known to exceed `limit`."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        if min(current) > limit:
            return limit + 1
        previous = current
    return min(previous[-1], limit + 1)


def closest_record_id(requested: str, candidates: Iterable[str]) -> str | None:
    """The one candidate clearly meant by `requested`, or None.

    Clear means a long shared prefix (the mistyped-tail case) or at most two
    edits (a slip anywhere). A tie names nothing rather than guess.
    """
    wanted = requested.strip().lower()
    if len(wanted) < _MIN_COMPARABLE_LENGTH:
        return None
    best: str | None = None
    best_key: tuple[int, int] | None = None
    tied = False
    for candidate in candidates:
        have = candidate.lower()
        if have == wanted:
            continue
        prefix = len(os.path.commonprefix([wanted, have]))
        edits = _bounded_edits(wanted, have, _MAX_EDITS)
        if prefix < _MIN_SHARED_PREFIX and edits > _MAX_EDITS:
            continue
        key = (-edits, prefix)
        if best_key is None or key > best_key:
            best, best_key, tied = candidate, key, False
        elif key == best_key:
            tied = True
    return None if tied else best


def _label(record_id: str, names: Mapping[str, str], shortener: Any) -> str:  # noqa: ANN401
    shown_id = shortener.shorten_if_known(record_id) if shortener is not None else record_id
    name = re.sub(r"\s+", " ", names.get(record_id) or "").strip()
    if len(name) > _MAX_NAME_CHARS:
        name = name[: _MAX_NAME_CHARS - 1] + "…"
    return f"{shown_id} ({name})" if name else shown_id


def unresolved_id_hint(
    unresolved: list[str],
    *,
    requested: Iterable[str],
    known_record_names: Any,  # noqa: ANN401
    shortener: Any = None,  # noqa: ANN401
    lead: str | None = None,
) -> str:
    """Text to append for ids that resolved to no readable record, or "".

    `lead` replaces the line above the list, for a reply that already said what was not found.

    Ids requested in this same call are left out of the list: they were
    either just read or just failed.
    """
    if not unresolved or not isinstance(known_record_names, dict):
        return ""
    skip = set(requested)
    shown = [rid for rid in known_record_names if rid not in skip]
    if not shown:
        return ""

    def as_shown(rid: str) -> str:
        return shortener.shorten_if_known(rid) if shortener is not None else rid

    listed = shown[::-1][:MAX_LISTED_RECORDS]
    quoted = ", ".join(f"'{as_shown(rid)}'" for rid in unresolved)
    noun = "id" if len(unresolved) == 1 else "ids"
    lines = [
        "",
        "",
        lead or f"No record you can read has the {noun} {quoted}. "
        "Records returned earlier in this conversation:",
    ]
    lines.extend(f"- {_label(rid, known_record_names, shortener)}" for rid in listed)

    for wanted in unresolved:
        # Judged among all of them, so a tie with one the cut left out names nothing; and named only when listed.
        match = closest_record_id(wanted, shown)
        if match is None or match not in listed:
            continue
        label = _label(match, known_record_names, shortener)
        if len(unresolved) == 1:
            lines.append(f"The closest to the id you used is {label}.")
        else:
            lines.append(f"The closest to '{as_shown(wanted)}' is {label}.")
    lines.append("Use an id from this list exactly as shown, or search again.")
    return "\n".join(lines)


async def unknown_node_hint(
    state: ChatState,
    graph_provider: IGraphDBProvider,
    user_key: str,
    org_id: str,
    node_id: str,
    shortener: Any = None,  # noqa: ANN401
) -> str:
    """Text to append when navigate cannot open `node_id`, or "": what this conversation showed that it can open.

    Every id is checked again for this user and the turn's sources, people and dates, and those of a switched-off
    demo app are left out: navigate reads them as not there. Where that fails, or takes too long, nothing is listed.
    """
    # Runtime import: scope pulls in the retrieval stack, which the callers of the text above do not need.
    from app.agents.actions.knowledge_graph.ops.scope import (
        ids_not_in_hidden_apps,
        ids_the_user_can_read,
        ids_within_scope,
    )

    known: dict[str, str] = {}
    # Apps and groups last, so they are listed first: one long listing of files would otherwise push them all out.
    for key in ("known_record_names", "known_node_names"):
        shown = state.get(key)
        if isinstance(shown, dict):
            for rid in list(shown)[-_NODES_CHECKED:]:
                earlier = known.pop(rid, "")
                known[rid] = shown[rid] or earlier
    known.pop(node_id, None)
    if not known:
        return ""
    try:
        async with asyncio.timeout(extra_s(_NODES_SECONDS)):
            inside = await ids_within_scope(state, graph_provider, user_key, org_id, list(known), with_dates=True)
            visible = await ids_not_in_hidden_apps(state, graph_provider, [rid for rid in known if rid in inside])
            readable = await ids_the_user_can_read(graph_provider, user_key, org_id, visible)
    except Exception as exc:
        log_failure(logger, "navigate.recovery_list_unchecked", exc, include_error_text=False)
        return ""
    names = {rid: name for rid, name in known.items() if rid in readable}
    match = closest_record_id(node_id, names)
    if match is not None:
        names[match] = names.pop(match)  # the reply names it, so the cut list must hold it
    return unresolved_id_hint(
        [node_id], requested=[node_id], known_record_names=names, shortener=shortener,
        lead="Items shown earlier in this conversation:",
    )

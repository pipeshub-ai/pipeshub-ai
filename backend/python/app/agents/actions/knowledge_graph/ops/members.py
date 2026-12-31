"""``find_members`` operation: the workspace's active members a name or email fits, with their addresses, so that a mail
or an invitation goes to the person the user means.

Unlike ``find_records_by_person`` it names members no readable record links to: every member may list them already (the
people pickers, ``GET /users/graph/list``). People who are not members are never returned.

With emails hidden (``HIDE_EMAIL``) that list carries no address, so neither does this: members are matched and named by
their name alone, and the agent is told to ask the user for the address.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.entity_records import LOOKUP_FAILED_MSG
from app.agents.actions.knowledge_graph.views import _trunc
from app.core.org_context import current_org_id
from app.modules.retrieval.person_identity import UNNAMED, Viewer
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from app.modules.agents.qna.chat_state import ChatState

logger = logging.getLogger(__name__)

_MAX_NAMES = 10
_READ = 1000
_SHOWN = 5
# ``similar_members``: a word shorter than this is an initial or a particle, and so many words of a name are looked up.
_MIN_SHARED, _WORDS_TRIED = 3, 3
_EMAILS_NOT_SHOWN = "Members' emails are not shown here: when you need an address, ask the user for it."


async def execute_find_members(state: "ChatState", names: list[str] | None) -> tuple[bool, str]:
    graph = state.get("graph_provider") if state else None
    if not graph:
        return False, "Graph provider not available."
    given = [names] if isinstance(names, str) else names or []
    asked = list(dict.fromkeys(" ".join(str(n).split()) for n in given if _words(str(n))))
    if not 0 < len(asked) <= _MAX_NAMES:
        return False, f"names takes 1 to {_MAX_NAMES} names, one per person to look up."
    viewer = Viewer.of_install()
    try:
        lines = await asyncio.gather(*(_look_up(graph, name, viewer) for name in asked))
    except Exception as exc:
        log_failure(logger, "find_members.failed", exc, include_error_text=False)
        return False, LOOKUP_FAILED_MSG
    return True, "\n".join(lines if viewer.shows_member_email else [*lines, _EMAILS_NOT_SHOWN])


async def _look_up(graph: Any, name: str, viewer: Viewer) -> str:  # noqa: ANN401 - the graph provider the chat state carries
    label = f'"{_trunc(name)}"'
    if "@" in name and not viewer.shows_member_email:  # the same answer whether or not a member has the address
        return f"{label}: members are looked up by name only here, not by email."
    # A name by one word of it: "Ann Lee" may be kept as "Lee, Ann" or with a middle name, and two members as both.
    text = name.lower() if "@" in name else max(_words(name), key=len)
    users, total = await graph.get_organization_users(
        current_org_id(), search=text, limit=_READ, raise_on_error=True, match_email=viewer.shows_member_email,
    )
    named = [u for u in users if _has_name(u, name)]
    if not users:
        return (
            f"{label}: no member has this name. Ask the user for the address: one found in a mail or document may be "
            "someone else's."
        )
    all_read = total == len(users) < _READ  # a full page may leave out a member added after the count was read
    if named and all_read:  # "Ann" is Ann Lee, not Joanna; undecided while matches are unread
        users, total = named, len(named)
        if total == 1:
            return f"{label}: {_label(named[0], viewer)}"
    shown = "; ".join(_label(u, viewer) for u in sorted(users, key=lambda u: u not in named)[:_SHOWN])
    more = f" and {total - _SHOWN} more" if total > _SHOWN else ""
    if all_read and not named:
        return f"{label}: no member has exactly this name. Similar: {shown}{more}. Ask the user whether one of them is meant."
    return f"{label}: {total} members: {shown}{more}. Ask the user which one."


async def similar_members(state: "ChatState", org_id: str, name: str) -> str:
    """A sentence naming the members who share a word of ``name``, for a caller that found no records of that name: none but
    those ``find_members`` lists for that word, and none in a run it is kept from (a service account agent). One of exactly
    this name was looked up already and is not repeated. It is advice, so a failed read says nothing."""
    if "@" in name or state.get("service_agent") or state.get("is_service_account"):
        return ""
    viewer = Viewer.of_install()
    for word in sorted((w for w in _words(name) if len(w) >= _MIN_SHARED), key=len, reverse=True)[:_WORDS_TRIED]:
        try:
            users, _ = await state["graph_provider"].get_organization_users(
                org_id, search=word, limit=_READ, raise_on_error=True, match_email=viewer.shows_member_email,
            )
        except Exception as exc:
            log_failure(logger, "find_members.similar_failed", exc, level=logging.WARNING, include_error_text=False)
            return ""
        like = [u for u in users if word in _words(_own_words(u, viewer))
                and (u.get("name") or "").casefold().split() != name.casefold().split()]
        if like:
            more = f" and {len(like) - _SHOWN} more" if len(like) > _SHOWN else ""
            again = "email" if viewer.shows_member_email else "name"
            return (f"Members with a similar name: {'; '.join(_label(u, viewer) for u in like[:_SHOWN])}{more}. "
                    f"If one of them is meant, ask again with that {again}.")
    return ""


def _own_words(user: dict[str, Any], viewer: Viewer) -> str:
    """What ``find_members`` finds a member by: the name and, where emails are shown, the address before its "@"."""
    address = (user.get("email") or "").partition("@")[0] if viewer.shows_member_email else ""
    return f"{user.get('name') or ''} {address}"


def _has_name(user: dict[str, Any], name: str) -> bool:
    """Whole words of the member's name, or of the address of one who never set a name."""
    email = (user.get("email") or "").lower()
    own = ((user.get("name") or "").strip() or email).partition("@")[0]
    return name.lower() == email or set(_words(name)) <= set(_words(own))


def _words(text: str) -> list[str]:
    return re.findall(r"[^\s.,_-]+", text.lower())


def _label(user: dict[str, Any], viewer: Viewer) -> str:
    name = _trunc((user.get("name") or "").strip())
    email = (user.get("email") or "") if viewer.shows_member_email else ""
    return f"{name} ({email})" if name and email else name or email or UNNAMED


__all__ = ["execute_find_members", "similar_members"]

"""``find_members`` operation: the workspace's active members a name or email fits, with their addresses, so that a mail
or an invitation goes to the person the user means.

Unlike ``find_records_by_person`` it names members no readable record links to: every member may list them already (the
people pickers, ``GET /users/graph/list``). People who are not members are never returned.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.entity_records import LOOKUP_FAILED_MSG
from app.agents.actions.knowledge_graph.views import _trunc
from app.core.org_context import current_org_id
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from app.modules.agents.qna.chat_state import ChatState

logger = logging.getLogger(__name__)

_MAX_NAMES = 10
_READ = 1000
_SHOWN = 5


async def execute_find_members(state: "ChatState", names: list[str] | None) -> tuple[bool, str]:
    graph = state.get("graph_provider") if state else None
    if not graph:
        return False, "Graph provider not available."
    given = [names] if isinstance(names, str) else names or []
    asked = list(dict.fromkeys(" ".join(str(n).split()) for n in given if _words(str(n))))
    if not 0 < len(asked) <= _MAX_NAMES:
        return False, f"names takes 1 to {_MAX_NAMES} names, one per person to look up."
    try:
        return True, "\n".join(await asyncio.gather(*(_look_up(graph, name) for name in asked)))
    except Exception as exc:
        log_failure(logger, "find_members.failed", exc, include_error_text=False)
        return False, LOOKUP_FAILED_MSG


async def _look_up(graph: Any, name: str) -> str:  # noqa: ANN401 - the graph provider the chat state carries
    label = f'"{_trunc(name)}"'
    # A name by one word of it: "Ann Lee" may be kept as "Lee, Ann" or with a middle name, and two members as both.
    text = name.lower() if "@" in name else max(_words(name), key=len)
    users, total = await graph.get_organization_users(current_org_id(), search=text, limit=_READ, raise_on_error=True)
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
            return f"{label}: {_label(named[0])}"
    shown = "; ".join(_label(u) for u in sorted(users, key=lambda u: u not in named)[:_SHOWN])
    more = f" and {total - _SHOWN} more" if total > _SHOWN else ""
    if all_read and not named:
        return f"{label}: no member has exactly this name. Similar: {shown}{more}. Ask the user whether one of them is meant."
    return f"{label}: {total} members: {shown}{more}. Ask the user which one."


def _has_name(user: dict[str, Any], name: str) -> bool:
    """Whole words of the member's name, or of the address of one who never set a name."""
    email = (user.get("email") or "").lower()
    own = ((user.get("name") or "").strip() or email).partition("@")[0]
    return name.lower() == email or set(_words(name)) <= set(_words(own))


def _words(text: str) -> list[str]:
    return re.findall(r"[^\s.,_-]+", text.lower())


def _label(user: dict[str, Any]) -> str:
    name, email = _trunc((user.get("name") or "").strip()), user.get("email") or ""
    return f"{name} ({email})" if name and email else name or email


__all__ = ["execute_find_members"]
